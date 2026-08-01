"""Minimal asyncio MPD client.

MPD speaks a line-based ASCII protocol, so this is a ~200-line module rather
than a dependency.  That matches how the repo handles other simple protocols
(``lib/ma_client.py``, ``lib/masterlink_*.py``) and keeps the systemd unit
running on a bare ``python3`` with no pip packages.

Two connections, because MPD will not accept commands on a connection parked
in ``idle``:

  * **command** — every request, serialised behind a lock so concurrent HTTP
    handlers can't interleave their replies.
  * **idle** — blocks in ``idle`` and wakes the caller on state changes.

Protocol shape::

    C: status
    S: volume: 100
    S: state: play
    S: OK                       <- success
    ...
    S: ACK [50@0] {play} No such song      <- failure
"""

import asyncio
import logging

log = logging.getLogger('beo-beets')

DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 6600

# Objects in a multi-object response start at these keys.  MPD has no
# framing for repeated records — a new record begins when its leading key
# reappears, and the key differs per command.
_DELIMITERS = {
    'playlistinfo': 'file',
    'playlistid': 'file',
    'listplaylistinfo': 'file',
    'search': 'file',
    'find': 'file',
    'outputs': 'outputid',
    'decoders': 'plugin',
    'listplaylists': 'playlist',
}

# Keys whose values are integers/floats when present.
_INT_KEYS = {'volume', 'song', 'songid', 'nextsong', 'nextsongid', 'playlist',
             'playlistlength', 'bitrate', 'xfade', 'track', 'disc', 'time',
             'outputid', 'outputenabled', 'pos', 'id', 'updating_db'}
_FLOAT_KEYS = {'elapsed', 'duration', 'mixrampdb', 'mixrampdelay'}


class MPDError(Exception):
    """MPD answered ACK, or the connection failed."""


def quote(value):
    """Quote an argument for the MPD protocol.

    Every path goes through here — filenames contain spaces and quotes far
    more often than they contain anything else interesting.
    """
    s = str(value)
    return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _coerce(key, value):
    try:
        if key in _INT_KEYS:
            return int(value)
        if key in _FLOAT_KEYS:
            return float(value)
    except (TypeError, ValueError):
        return value
    return value


def parse_lines(lines, delimiter=None):
    """Parse ``key: value`` lines into a dict, or a list of dicts.

    With ``delimiter`` set, a new record starts each time that key appears.
    Without it, everything collapses into one dict (last value wins).
    """
    if delimiter is None:
        out = {}
        for line in lines:
            if ': ' not in line:
                continue
            k, v = line.split(': ', 1)
            out[k] = _coerce(k, v)
        return out

    records, cur = [], None
    for line in lines:
        if ': ' not in line:
            continue
        k, v = line.split(': ', 1)
        if k == delimiter:
            if cur is not None:
                records.append(cur)
            cur = {}
        if cur is None:
            cur = {}
        cur[k] = _coerce(k, v)
    if cur:
        records.append(cur)
    return records


class MPDConnection:
    """One socket to MPD, with request/response framing."""

    def __init__(self, host=DEFAULT_HOST, port=DEFAULT_PORT):
        self.host = host
        self.port = port
        self._reader = None
        self._writer = None
        self.version = None

    @property
    def connected(self):
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self, timeout=5.0):
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout)
        greeting = (await asyncio.wait_for(self._reader.readline(), timeout)).decode().strip()
        if not greeting.startswith('OK MPD '):
            await self.close()
            raise MPDError(f"unexpected greeting: {greeting!r}")
        self.version = greeting[len('OK MPD '):]
        log.info("MPD connected (%s:%s, protocol %s)", self.host, self.port, self.version)

    async def close(self):
        w, self._writer, self._reader = self._writer, None, None
        if w is None:
            return
        try:
            w.close()
            await w.wait_closed()
        except (OSError, asyncio.CancelledError):
            pass

    async def _send(self, line):
        if not self.connected:
            raise MPDError("not connected")
        self._writer.write((line + '\n').encode('utf-8'))
        await self._writer.drain()

    async def _read_response(self, timeout=None):
        """Read until OK / ACK. Returns the payload lines."""
        lines = []
        while True:
            coro = self._reader.readline()
            raw = await (asyncio.wait_for(coro, timeout) if timeout else coro)
            if not raw:
                await self.close()
                raise MPDError("connection closed by MPD")
            line = raw.decode('utf-8', 'replace').rstrip('\n')
            if line == 'OK':
                return lines
            if line.startswith('ACK '):
                raise MPDError(line)
            lines.append(line)

    async def execute(self, command, *args, timeout=10.0):
        """Run one command and return its parsed response."""
        line = command if not args else command + ' ' + ' '.join(quote(a) for a in args)
        await self._send(line)
        lines = await self._read_response(timeout)
        return parse_lines(lines, _DELIMITERS.get(command.split()[0]))

    async def execute_many(self, commands, timeout=30.0):
        """Run a command list in one round trip.

        ``commands`` is a list of pre-formatted command strings.  Used for
        "clear + add xN + play", which would otherwise be N round trips.
        """
        if not commands:
            return []
        await self._send('command_list_begin')
        for c in commands:
            await self._send(c)
        await self._send('command_list_end')
        return await self._read_response(timeout)

    async def idle(self, subsystems=()):
        """Block until MPD reports a change. Returns the changed subsystems."""
        line = 'idle' + (' ' + ' '.join(subsystems) if subsystems else '')
        await self._send(line)
        lines = await self._read_response(timeout=None)
        return [l.split(': ', 1)[1] for l in lines if l.startswith('changed: ')]

    async def noidle(self):
        """Cancel a pending idle (the response is drained by the idle reader)."""
        if self.connected:
            await self._send('noidle')


class MPDClient:
    """Command + idle connection pair with reconnect."""

    def __init__(self, host=DEFAULT_HOST, port=DEFAULT_PORT):
        self.host = host
        self.port = port
        self._cmd = MPDConnection(host, port)
        self._idle = MPDConnection(host, port)
        self._lock = asyncio.Lock()

    @property
    def connected(self):
        return self._cmd.connected

    async def connect(self):
        async with self._lock:
            if not self._cmd.connected:
                await self._cmd.connect()

    async def close(self):
        await self._cmd.close()
        await self._idle.close()

    async def call(self, command, *args, **kw):
        """Run a command, reconnecting once if the socket went away."""
        async with self._lock:
            for attempt in (1, 2):
                try:
                    if not self._cmd.connected:
                        await self._cmd.connect()
                    return await self._cmd.execute(command, *args, **kw)
                except MPDError:
                    raise
                except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as e:
                    await self._cmd.close()
                    if attempt == 2:
                        raise MPDError(f"{command} failed: {e}") from e
            return None

    async def call_many(self, commands, **kw):
        async with self._lock:
            for attempt in (1, 2):
                try:
                    if not self._cmd.connected:
                        await self._cmd.connect()
                    return await self._cmd.execute_many(commands, **kw)
                except MPDError:
                    raise
                except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError) as e:
                    await self._cmd.close()
                    if attempt == 2:
                        raise MPDError(f"command list failed: {e}") from e
            return None

    async def watch(self, subsystems=('player', 'playlist', 'mixer', 'output', 'options')):
        """Yield changed-subsystem lists forever, reconnecting with backoff.

        Async generator so the caller owns the task (spawned via
        ``SourceBase._spawn``) and cancellation just works.
        """
        delay = 1.0
        while True:
            try:
                if not self._idle.connected:
                    await self._idle.connect()
                    delay = 1.0
                    # Report once on (re)connect so state is never stale.
                    yield list(subsystems)
                changed = await self._idle.idle(subsystems)
                if changed:
                    yield changed
            except asyncio.CancelledError:
                await self._idle.close()
                raise
            except (MPDError, OSError, asyncio.TimeoutError) as e:
                await self._idle.close()
                log.warning("MPD idle lost (%s) — retrying in %.0fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    # ── convenience wrappers ──

    async def status(self):
        return await self.call('status')

    async def current_song(self):
        return await self.call('currentsong')

    async def playlist_slice(self, start, count):
        end = start + count
        return await self.call('playlistinfo', f"{start}:{end}")

    async def outputs(self):
        return await self.call('outputs')

    async def play_paths(self, relpaths, start=0):
        """Replace the queue with ``relpaths`` and start at ``start``."""
        cmds = ['clear'] + [f"add {quote(p)}" for p in relpaths]
        cmds.append(f"play {int(start)}")
        return await self.call_many(cmds)

    async def enqueue_paths(self, relpaths):
        return await self.call_many([f"add {quote(p)}" for p in relpaths])
