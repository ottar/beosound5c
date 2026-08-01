"""Tests for the hand-rolled MPD protocol client.

Runs against a fake asyncio server that speaks the MPD line protocol — never
a real MPD, never the device.  Pins the framing and quoting rules, since a
subtle bug there shows up on the device as "playback silently does nothing".
"""

from __future__ import annotations

import asyncio

import pytest

from sources.beets.beets_mpd import (
    MPDClient,
    MPDConnection,
    MPDError,
    parse_lines,
    quote,
)


class FakeMPD:
    """Minimal scripted MPD server.

    ``responses`` maps a received command line to the raw lines sent back
    (without the trailing OK, which is appended unless the reply is an ACK).
    """

    def __init__(self, responses=None, greeting="OK MPD 0.23.12"):
        self.responses = responses or {}
        self.greeting = greeting
        self.received = []
        self.server = None
        self.port = None

    async def start(self):
        self.server = await asyncio.start_server(self._handle, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(self, reader, writer):
        if self.greeting:
            writer.write((self.greeting + '\n').encode())
            await writer.drain()
        in_list = False
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                line = raw.decode().rstrip('\n')
                self.received.append(line)

                if line == 'command_list_begin':
                    in_list = True
                    continue
                if line == 'command_list_end':
                    in_list = False
                    writer.write(b'OK\n')
                    await writer.drain()
                    continue
                if in_list:
                    continue

                reply = self.responses.get(line, self.responses.get(line.split()[0], []))
                if isinstance(reply, str) and reply.startswith('ACK'):
                    writer.write((reply + '\n').encode())
                else:
                    for l in reply:
                        writer.write((l + '\n').encode())
                    writer.write(b'OK\n')
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── quoting ──

@pytest.mark.parametrize("value,expected", [
    ("simple", '"simple"'),
    ("with space", '"with space"'),
    ('has "quotes"', '"has \\"quotes\\""'),
    ("back\\slash", '"back\\\\slash"'),
    ("AC/DC/Back in Black/01 Hells Bells.flac", '"AC/DC/Back in Black/01 Hells Bells.flac"'),
    (5, '"5"'),
])
def test_quote(value, expected):
    assert quote(value) == expected


# ── response parsing ──

def test_parse_lines_single_object():
    out = parse_lines(["volume: 100", "state: play", "elapsed: 12.5"])
    assert out == {"volume": 100, "state": "play", "elapsed": 12.5}


def test_parse_lines_coerces_known_numerics():
    out = parse_lines(["song: 3", "playlistlength: 42", "duration: 180.25"])
    assert out["song"] == 3 and isinstance(out["song"], int)
    assert out["duration"] == 180.25 and isinstance(out["duration"], float)


def test_parse_lines_leaves_unknown_keys_as_text():
    assert parse_lines(["Title: 1999"])["Title"] == "1999"


def test_parse_lines_multi_object_splits_on_delimiter():
    out = parse_lines([
        "file: a.flac", "Title: A", "Time: 100",
        "file: b.flac", "Title: B", "Time: 200",
    ], delimiter="file")
    assert len(out) == 2
    assert out[0]["Title"] == "A" and out[1]["file"] == "b.flac"


def test_parse_lines_ignores_malformed_lines():
    assert parse_lines(["garbage", "volume: 5"]) == {"volume": 5}


# ── connection framing ──

def test_greeting_and_simple_command():
    async def go():
        srv = FakeMPD({"status": ["volume: 42", "state: play"]})
        port = await srv.start()
        conn = MPDConnection('127.0.0.1', port)
        await conn.connect()
        assert conn.version == "0.23.12"
        out = await conn.execute("status")
        await conn.close()
        await srv.stop()
        return out
    assert _run(go()) == {"volume": 42, "state": "play"}


def test_bad_greeting_rejected():
    async def go():
        srv = FakeMPD(greeting="HTTP/1.1 200 OK")
        port = await srv.start()
        conn = MPDConnection('127.0.0.1', port)
        try:
            with pytest.raises(MPDError):
                await conn.connect()
        finally:
            await srv.stop()
    _run(go())


def test_ack_raises_mpd_error():
    async def go():
        srv = FakeMPD({"play": 'ACK [50@0] {play} No such song'})
        port = await srv.start()
        conn = MPDConnection('127.0.0.1', port)
        await conn.connect()
        try:
            with pytest.raises(MPDError, match="No such song"):
                await conn.execute("play")
        finally:
            await conn.close()
            await srv.stop()
    _run(go())


def test_command_arguments_are_quoted_on_the_wire():
    async def go():
        srv = FakeMPD({"add": []})
        port = await srv.start()
        conn = MPDConnection('127.0.0.1', port)
        await conn.connect()
        await conn.execute("add", 'AC/DC/Back in Black/01 "Live".flac')
        await conn.close()
        await srv.stop()
        return srv.received
    received = _run(go())
    assert received[0] == 'add "AC/DC/Back in Black/01 \\"Live\\".flac"'


def test_outputs_parsed_as_records():
    async def go():
        srv = FakeMPD({"outputs": [
            "outputid: 0", "outputname: PipeWire", "outputenabled: 1",
            "outputid: 1", "outputname: BeoPlay stream", "outputenabled: 0",
        ]})
        port = await srv.start()
        conn = MPDConnection('127.0.0.1', port)
        await conn.connect()
        out = await conn.execute("outputs")
        await conn.close()
        await srv.stop()
        return out
    outs = _run(go())
    assert len(outs) == 2
    assert outs[0]["outputname"] == "PipeWire" and outs[0]["outputenabled"] == 1
    assert outs[1]["outputenabled"] == 0


# ── command lists ──

def test_play_paths_sends_one_command_list():
    async def go():
        srv = FakeMPD()
        port = await srv.start()
        client = MPDClient('127.0.0.1', port)
        await client.connect()
        await client.play_paths(["a/1.flac", "a/2.flac"], start=1)
        await client.close()
        await srv.stop()
        return srv.received
    received = _run(go())
    assert received == [
        'command_list_begin',
        'clear',
        'add "a/1.flac"',
        'add "a/2.flac"',
        'play 1',
        'command_list_end',
    ]


def test_empty_command_list_is_a_noop():
    async def go():
        srv = FakeMPD()
        port = await srv.start()
        client = MPDClient('127.0.0.1', port)
        await client.connect()
        out = await client.call_many([])
        await client.close()
        await srv.stop()
        return out, srv.received
    out, received = _run(go())
    assert out == []
    assert 'command_list_begin' not in received


# ── client-level behaviour ──

def test_call_reconnects_after_server_drop():
    async def go():
        srv = FakeMPD({"status": ["state: stop"]})
        port = await srv.start()
        client = MPDClient('127.0.0.1', port)
        await client.connect()
        assert await client.status() == {"state": "stop"}
        # Kill the socket underneath the client, as a MPD restart would.
        await client._cmd.close()
        out = await client.status()          # must transparently reconnect
        await client.close()
        await srv.stop()
        return out
    assert _run(go()) == {"state": "stop"}


def test_playlist_slice_uses_range_syntax():
    async def go():
        srv = FakeMPD({"playlistinfo": ["file: a.flac", "Title: A"]})
        port = await srv.start()
        client = MPDClient('127.0.0.1', port)
        await client.connect()
        await client.playlist_slice(10, 5)
        await client.close()
        await srv.stop()
        return srv.received
    assert _run(go())[0] == 'playlistinfo "10:15"'


def test_watch_yields_on_connect_then_on_change():
    async def go():
        srv = FakeMPD({"idle": ["changed: player"]})
        port = await srv.start()
        client = MPDClient('127.0.0.1', port)
        seen = []
        agen = client.watch(subsystems=('player',))
        try:
            async for changed in agen:
                seen.append(changed)
                if len(seen) >= 2:
                    break
        finally:
            await agen.aclose()
            await client.close()
            await srv.stop()
        return seen
    seen = _run(go())
    assert seen[0] == ['player']      # initial sync on connect
    assert seen[1] == ['player']      # from the idle response


def test_connection_refused_surfaces_as_mpd_error():
    async def go():
        # Nothing listening on this port.
        client = MPDClient('127.0.0.1', 1)
        with pytest.raises(MPDError):
            await client.status()
    _run(go())
