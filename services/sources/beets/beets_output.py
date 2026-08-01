"""Where the beets source sends its audio.

Two destinations, both driven by MPD audio outputs so that switching never
disturbs the queue or the play position:

``local``
    MPD's PipeWire output → sound card.  On a PowerLink device that feeds the
    PC2 card (via S/PDIF), which is what puts audio on PowerLink speakers and
    the MasterLink bus.  Nothing MasterLink-specific happens here — the
    router/volume adapter and masterlink.py own that, exactly as they do for
    the local mpv player.

``beoplay``
    MPD's ``httpd`` output encodes the same stream to mp3, and the speaker is
    told to play that URL as a DLNA queue item.  Because MPD still drives the
    queue, next/prev/gapless keep working with no per-track push.

Outputs are matched by *name* rather than by id: MPD numbers them in
config-file order, and a hand-edited mpd.conf would otherwise silently point
us at the wrong one.
"""

import json
import logging
import os

from lib.config import cfg
from lib.vendor import add_vendor_path

log = logging.getLogger('beo-beets')

add_vendor_path("pybeoplay")
try:
    from pybeoplay import BeoPlay
except ImportError:  # pragma: no cover - vendored submodule missing
    BeoPlay = None

# Persisted across restarts next to the other per-source state files.
STATE_PATHS = [
    '/etc/beosound5c/beets_state.json',
    os.path.expanduser('~/.config/beosound5c/beets_state.json'),
]


class OutputManager:
    """Selects and applies the beets source's audio destination."""

    MODES = {
        'local': 'Local',
        'beoplay': 'BeoPlay',
    }

    # Substrings identifying each MPD output in mpd.conf.
    _OUTPUT_MATCH = {
        'local': ('pipewire', 'pulse', 'alsa', 'local'),
        'beoplay': ('httpd', 'beoplay', 'stream'),
    }

    def __init__(self, mpd, session=None):
        self.mpd = mpd
        self._session = session
        self.mode = 'local'
        self._device = None
        self._streaming = False

    # ── configuration ──

    @property
    def label(self):
        if self.mode == 'beoplay':
            return cfg("beets", "beoplay_name", default="") or self.MODES['beoplay']
        return self.MODES['local']

    @property
    def wants_auto_power(self):
        """Only the local path runs through the router's volume adapter.

        In beoplay mode auto_power would power on whatever `volume.type`
        points at (the MA player), not the Stage — so we do it ourselves.
        """
        return self.mode == 'local'

    @property
    def beoplay_ip(self):
        return cfg("beets", "beoplay_ip", default="") or ""

    @property
    def stream_port(self):
        return int(cfg("beets", "stream_port", default=8092))

    async def load(self):
        """Restore the persisted mode, falling back to config then 'local'."""
        mode = None
        for p in STATE_PATHS:
            try:
                with open(p) as f:
                    mode = (json.load(f) or {}).get('output')
                break
            except (OSError, ValueError):
                continue
        if mode not in self.MODES:
            mode = cfg("beets", "output", default="local")
        if mode not in self.MODES:
            mode = 'local'
        self.mode = mode
        try:
            await self._apply()
        except Exception as e:
            log.warning("Could not apply initial output %s: %s", mode, e)
        log.info("Beets output: %s", self.label)

    def _persist(self):
        for p in STATE_PATHS:
            try:
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, 'w') as f:
                    json.dump({'output': self.mode}, f)
                return
            except OSError:
                continue
        log.debug("Could not persist beets output mode")

    # ── MPD output plumbing ──

    async def _output_ids(self):
        """Map mode → MPD output id, matched on the output's configured name."""
        rows = await self.mpd.outputs()
        ids = {}
        for r in rows or []:
            name = str(r.get('outputname', '')).lower()
            plugin = str(r.get('plugin', '')).lower()
            for mode, needles in self._OUTPUT_MATCH.items():
                if mode in ids:
                    continue
                if any(n in name or n in plugin for n in needles):
                    ids[mode] = r.get('outputid')
        return ids

    async def _apply(self):
        """Enable the output for the current mode, disable the other."""
        ids = await self._output_ids()
        if not ids:
            log.warning("MPD reports no recognisable audio outputs")
            return
        for mode, oid in ids.items():
            if oid is None:
                continue
            cmd = 'enableoutput' if mode == self.mode else 'disableoutput'
            try:
                await self.mpd.call(cmd, oid)
            except Exception as e:
                log.warning("%s %s failed: %s", cmd, oid, e)

    # ── BeoPlay ──

    def _beoplay(self):
        if BeoPlay is None or not self.beoplay_ip:
            return None
        if self._device is None:
            try:
                self._device = BeoPlay(self.beoplay_ip, session=self._session)
            except Exception as e:
                log.warning("BeoPlay init failed for %s: %s", self.beoplay_ip, e)
                return None
        return self._device

    def stream_url(self, host=None):
        return f"http://{host or _local_ip(self.beoplay_ip)}:{self.stream_port}/"

    async def _push_to_beoplay(self):
        """Hand the speaker our mp3 stream as a DLNA queue item."""
        dev = self._beoplay()
        if dev is None:
            log.warning("No BeoPlay device configured (beets.beoplay_ip)")
            return False
        url = self.stream_url()
        item = {"playQueueItem": {"behaviour": "impulsive",
                                  "track": {"dlna": {"url": url}}}}
        try:
            if not getattr(dev, 'on', True):
                await dev.async_turn_on()
            await dev.async_play_queue_item(True, item)
            self._streaming = True
            log.info("BeoPlay instantplay -> %s", url)
            return True
        except Exception as e:
            log.error("BeoPlay instantplay failed (%s): %s", url, e)
            return False

    async def _stop_beoplay(self):
        if not self._streaming:
            return
        dev = self._beoplay()
        self._streaming = False
        if dev is None:
            return
        try:
            await dev.async_stop()
        except Exception as e:
            log.debug("BeoPlay stop failed: %s", e)

    # ── public API used by the service ──

    async def set_mode(self, mode):
        """Switch destination without disturbing MPD's queue or position."""
        if mode not in self.MODES:
            raise ValueError(mode)
        if mode == self.mode:
            return
        prev, self.mode = self.mode, mode
        log.info("Beets output %s -> %s", prev, mode)
        await self._apply()
        if mode == 'beoplay':
            await self._push_to_beoplay()
        else:
            await self._stop_beoplay()
        self._persist()

    async def prepare_for_play(self):
        """Make sure the right MPD output is live before playback starts."""
        await self._apply()

    async def after_play_started(self):
        """Point the speaker at the stream once MPD is actually producing it."""
        if self.mode == 'beoplay' and not self._streaming:
            await self._push_to_beoplay()

    async def stop(self):
        await self._stop_beoplay()


def _local_ip(peer_ip):
    """This device's address as seen by ``peer_ip`` (for the stream URL)."""
    if not peer_ip:
        return 'localhost'
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((peer_ip, 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return 'localhost'
