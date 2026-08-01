#!/usr/bin/env python3
"""BeoSound 5c Beets source (beo-source-beets, :8782).

Browses a beets library and plays it through MPD.  Unlike every other source
this one does **not** delegate to the player service on :8766 — it owns its
output, so Music Assistant can stay the configured player.  The nearest
precedent is the USB source owning an mpv FilePlayer when the active player
lacks ``url_stream`` (sources/usb/service.py).

Audio path:

    MPD ──> PipeWire ──> sound card ──(S/PDIF)──> PC2 ──> PowerLink / MasterLink
        └─> httpd (mp3) ──────────────────────────────> BeoPlay (DLNA push)

MasterLink needs nothing beets-specific: registering with the router and
posting media updates is what lets masterlink.py's provider role announce us
as N.MUSIC, exactly as it does for the local/mpv player.  Getting audio onto
PowerLink is a matter of MPD's PipeWire output landing on the device that
feeds the PC2, plus ``volume.type = "powerlink"``.
"""

import asyncio
import logging
import os
import sys

# services/ on the path so both `lib.*` and our own package resolve.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from aiohttp import web

from lib.config import cfg
from lib.source_base import SourceBase
# Package-qualified, NOT flat sibling imports: a flat `import beets_mpd` loads
# a second copy of the module under a different name, so its MPDError is a
# different class object and `except MPDError` silently stops catching.
from sources.beets.beets_library import BeetsLibrary
from sources.beets.beets_mpd import MPDClient, MPDError
from sources.beets.beets_output import OutputManager

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
log = logging.getLogger('beo-beets')

# Where extracted embedded covers are cached (tmpfs — see transcode_cache).
ART_CACHE = '/dev/shm/beo-beets-art'


class BeetsSource(SourceBase):
    """Beets library browser backed by MPD."""

    id = "beets"
    name = "Beets"
    port = 8782
    # Deliberately NOT set via _detect_player(): that would report "remote"
    # because player.type is music_assistant, but our audio never goes near
    # the player service.
    player = "local"
    manages_queue = True

    action_map = {
        "play": "toggle",
        "pause": "toggle",
        "go": "toggle",
        "stop": "stop",
        "next": "next",
        "prev": "prev",
        "up": "next",
        "down": "prev",
        "right": "next",
        "left": "prev",
    }

    def __init__(self):
        super().__init__()
        self.library = None
        self.mpd = MPDClient(
            host=cfg("beets", "mpd_host", default="127.0.0.1"),
            port=int(cfg("beets", "mpd_port", default=6600)),
        )
        self.output = None
        self._last_key = None      # dedupe key for media updates
        self._art_tasks = set()

    # ── lifecycle ──

    async def on_start(self):
        db = cfg("beets", "library_db",
                 default=os.path.expanduser("~/.config/beets/library.db"))
        self.library = BeetsLibrary(
            db,
            music_dir=cfg("beets", "music_dir", default="") or None,
            playlist_dir=cfg("beets", "playlist_dir", default="") or None,
        )
        os.makedirs(ART_CACHE, exist_ok=True)

        if not self.library.available:
            log.error("beets library not found at %s — source unavailable", db)
            await self.register('gone')
            return

        try:
            self.library.open()
        except Exception as e:
            log.error("Cannot open beets library %s: %s", db, e)
            await self.register('gone')
            return

        self._check_music_dir()

        self.output = OutputManager(self.mpd, self._http_session)
        await self.output.load()

        self._spawn(self._watch_mpd(), name="mpd-idle")
        await self.register('available')
        log.info("Beets source ready (%s)", db)

    def _check_music_dir(self):
        """Fail loudly when beets' directory: and MPD's music_directory differ.

        Silent failure here looks like "browse works, playback does nothing",
        which is expensive to diagnose on the device.
        """
        missing = [p for p in self.library.sample_paths(3) if not os.path.exists(p)]
        if missing:
            log.error("Sample tracks missing from disk (%s) — is music_dir (%s) right?",
                      missing[0], self.library.music_dir)
        if not self.library.music_dir:
            log.error("No music_dir resolved — MPD paths cannot be built")

    async def on_stop(self):
        try:
            await self.mpd.close()
        except Exception:
            pass
        if self.library:
            self.library.close()

    def add_routes(self, app):
        app.router.add_get('/browse', self._handle_browse)
        app.router.add_get('/artwork', self._handle_artwork)
        app.router.add_get('/now_playing', self._handle_now_playing)

    async def handle_status(self):
        st = {}
        try:
            st = await self.mpd.status()
        except MPDError as e:
            log.debug("status: MPD unreachable: %s", e)
        return {
            "source": self.id,
            "available": bool(self.library and self.library.available),
            "music_dir": self.library.music_dir if self.library else None,
            "output": self.output.mode if self.output else None,
            "mpd_connected": self.mpd.connected,
            "state": _state(st.get('state')),
        }

    async def handle_resync(self):
        """Re-register so the menu entry survives a router restart."""
        if not (self.library and self.library.available):
            return {"status": "ok", "resynced": False}
        await self.register(self._registered_state or 'available')
        if self._last_media:
            await self.post_media_update(**self._last_media, reason="resync")
        return {"status": "ok", "resynced": True}

    # ── browse ──

    async def _handle_browse(self, request):
        if not (self.library and self.library.available):
            return web.json_response({"error": "library unavailable"}, status=503)
        path = request.query.get('path', '')

        # Virtual branch: output selection.
        if path == 'output' or path.startswith('output/'):
            return web.json_response(self._output_listing())

        await asyncio.get_running_loop().run_in_executor(None, self.library.maybe_reload)
        listing = await asyncio.get_running_loop().run_in_executor(
            None, self.library.browse, path)
        if listing is None:
            return web.json_response({"error": f"unknown path: {path}"}, status=404)
        if not path:
            listing["items"].append({
                "type": "category", "name": "Output", "id": "output",
                "path": "output", "icon": "speaker-high",
                "subtitle": self.output.label if self.output else "",
            })
        return web.json_response(listing)

    def _output_listing(self):
        cur = self.output.mode if self.output else 'local'
        items = [{
            "type": "option",
            "name": label,
            "id": mode,
            "path": f"output/{mode}",
            "subtitle": "current" if mode == cur else "",
            "selected": mode == cur,
        } for mode, label in OutputManager.MODES.items()]
        return {"path": "output", "parent": "", "name": "Output", "items": items}

    async def _handle_artwork(self, request):
        album_id = request.query.get('album_id', '')
        if not album_id or not self.library:
            return web.Response(status=404)
        path = self.library.artwork_path(album_id)
        if not path:
            path = await self._extract_art(album_id)
        if not path or not os.path.isfile(path):
            return web.Response(status=404)
        ct = 'image/png' if path.lower().endswith('.png') else 'image/jpeg'
        return web.FileResponse(path, headers={'Content-Type': ct,
                                               'Cache-Control': 'max-age=3600'})

    async def _extract_art(self, album_id):
        """Pull embedded cover art out of the first track with ffmpeg."""
        src = self.library.first_track_path(album_id)
        if not src or not os.path.isfile(src):
            return None
        out = os.path.join(ART_CACHE, f"{album_id}.jpg")
        if os.path.isfile(out):
            self.library.set_artwork(album_id, out)
            return out
        try:
            proc = await asyncio.create_subprocess_exec(
                'ffmpeg', '-loglevel', 'error', '-y', '-i', src,
                '-an', '-vcodec', 'copy', out,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(proc.wait(), timeout=15)
        except (FileNotFoundError, asyncio.TimeoutError, OSError) as e:
            log.debug("artwork extract failed for album %s: %s", album_id, e)
            return None
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            self.library.set_artwork(album_id, out)
            return out
        return None

    async def _handle_now_playing(self, request):
        return web.json_response(await self._now_playing())

    # ── commands ──

    async def handle_command(self, cmd, data):
        if cmd == 'play_path':
            return await self._play_path(data.get('path', ''),
                                         option=data.get('option', 'replace'))
        if cmd == 'play_index':
            return await self._call(lambda: self.mpd.call('play', int(data.get('index', 0))))
        if cmd == 'toggle':
            return await self._toggle()
        if cmd == 'next':
            return await self._call(lambda: self.mpd.call('next'))
        if cmd == 'prev':
            return await self._call(lambda: self.mpd.call('previous'))
        if cmd == 'stop':
            return await self._stop()
        if cmd == 'set_output':
            return await self._set_output(data.get('output', 'local'))
        if cmd == 'rescan':
            return await self._rescan()
        return {"error": f"unknown command: {cmd}"}

    async def _call(self, fn):
        try:
            await fn()
            return {"ok": True}
        except MPDError as e:
            log.warning("MPD command failed: %s", e)
            return {"error": str(e)}

    async def _play_path(self, path, option='replace'):
        """Play (or enqueue) everything under a browse path."""
        if not path:
            return {"error": "no path"}
        tracks = await asyncio.get_running_loop().run_in_executor(
            None, self.library.tracks_for, path)
        if not tracks:
            return {"error": f"nothing playable at {path}"}

        relpaths = [t['relpath'] for t in tracks]
        try:
            if option in ('next', 'add'):
                await self.mpd.enqueue_paths(relpaths)
                return {"ok": True, "queued": len(relpaths)}

            # A track path inside an album plays the whole album from that
            # track — classic BeoSound behaviour, and what makes `next` useful.
            start = 0
            seg = path.split('/')
            if seg[0] == 'albums' and len(seg) == 3:
                album_tracks = await asyncio.get_running_loop().run_in_executor(
                    None, self.library.tracks_for, f"albums/{seg[1]}")
                if album_tracks:
                    ids = [t['id'] for t in album_tracks]
                    if seg[2] in ids:
                        start = ids.index(seg[2])
                        relpaths = [t['relpath'] for t in album_tracks]

            await self.output.prepare_for_play()
            await self.mpd.play_paths(relpaths, start=start)
        except MPDError as e:
            log.warning("play %s failed: %s", path, e)
            return {"error": str(e)}

        await self.register('playing', auto_power=self.output.wants_auto_power)
        await self.output.after_play_started()
        return {"ok": True, "tracks": len(relpaths), "start": start}

    async def _toggle(self):
        try:
            st = await self.mpd.status()
            state = st.get('state')
            if state == 'play':
                await self.mpd.call('pause', 1)
            elif state == 'pause':
                await self.mpd.call('pause', 0)
            else:
                if not st.get('playlistlength'):
                    return {"error": "queue empty"}
                await self.output.prepare_for_play()
                await self.mpd.call('play')
                await self.output.after_play_started()
            return {"ok": True}
        except MPDError as e:
            return {"error": str(e)}

    async def _stop(self):
        try:
            await self.mpd.call('stop')
        except MPDError as e:
            log.debug("stop: %s", e)
        # The router hands `stop` to the outgoing source when another source
        # activates — the Stage must be released too, or music keeps playing.
        await self.output.stop()
        await self.register('available')
        return {"ok": True}

    async def _set_output(self, mode):
        if mode not in OutputManager.MODES:
            return {"error": f"unknown output: {mode}"}
        try:
            await self.output.set_mode(mode)
        except MPDError as e:
            return {"error": str(e)}
        await self._push_state(force=True)
        await self.broadcast('beets_update', await self._now_playing())
        return {"ok": True, "output": mode}

    async def _rescan(self):
        await asyncio.get_running_loop().run_in_executor(None, self.library.maybe_reload)
        return await self._call(lambda: self.mpd.call('update'))

    async def activate_playback(self):
        """Source button pressed — resume whatever is queued."""
        try:
            st = await self.mpd.status()
            if st.get('state') == 'pause':
                await self.output.prepare_for_play()
                await self.mpd.call('pause', 0)
                await self.output.after_play_started()
            elif st.get('state') != 'play' and st.get('playlistlength'):
                await self.output.prepare_for_play()
                await self.mpd.call('play')
                await self.output.after_play_started()
        except MPDError as e:
            log.warning("activate failed: %s", e)

    # ── queue ──

    async def get_queue(self, start=0, max_items=50):
        try:
            st = await self.mpd.status()
            rows = await self.mpd.playlist_slice(start, max_items)
        except MPDError:
            return {"tracks": [], "current_index": -1, "total": 0}
        cur = st.get('song', -1)
        cur = cur if isinstance(cur, int) else -1
        tracks = []
        for i, r in enumerate(rows):
            pos = r.get('Pos', start + i)
            pos = pos if isinstance(pos, int) else start + i
            tracks.append({
                "id": f"q:{pos}",
                "title": r.get('Title') or os.path.basename(r.get('file', '')),
                "artist": r.get('Artist', ''),
                "album": r.get('Album', ''),
                "artwork": self._artwork_url_for_file(r.get('file', '')),
                "index": pos,
                "current": pos == cur,
            })
        return {"tracks": tracks, "current_index": cur,
                "total": st.get('playlistlength', len(tracks))}

    # ── MPD state → router ──

    async def _watch_mpd(self):
        async for changed in self.mpd.watch():
            try:
                await self._push_state()
            except Exception as e:
                log.warning("state push failed after %s: %s", changed, e)

    async def _push_state(self, force=False):
        """Mirror MPD's state onto the router (deduped)."""
        try:
            st = await self.mpd.status()
            song = await self.mpd.current_song()
        except MPDError:
            return

        state = _state(st.get('state'))
        elapsed = st.get('elapsed', 0) or 0

        # MPD fires `player` events continuously while playing; collapse to a
        # 5-second bucket so the router isn't POSTed several times a second.
        key = (state, song.get('file', ''), int(elapsed) // 5,
               self.output.mode if self.output else '')
        if not force and key == self._last_key:
            return
        self._last_key = key

        if state == 'stopped' and not st.get('playlistlength'):
            if self._registered_state == 'playing':
                await self.register('available')
            return

        meta = self._meta_for(song)
        await self.post_media_update(
            title=meta['title'], artist=meta['artist'], album=meta['album'],
            artwork=meta['artwork'], state=state,
            duration=int(st.get('duration', song.get('Time', 0)) or 0),
            position=int(elapsed),
            track_number=meta['track'],
            reason="track_change",
        )
        want = 'playing' if state == 'playing' else (
            'paused' if state == 'paused' else 'available')
        if want != self._registered_state:
            await self.register(want)

    def _meta_for(self, song):
        rel = song.get('file', '')
        title = song.get('Title') or os.path.basename(rel)
        artist = song.get('Artist', '')
        album = song.get('Album', '')
        track = song.get('Track', 0)
        return {
            "title": title,
            "artist": artist,
            "album": album,
            "track": track if isinstance(track, int) else 0,
            "artwork": self._artwork_url_for_file(rel),
        }

    def _artwork_url_for_file(self, rel):
        if not rel or not self.library:
            return ""
        t = self.library.track_by_relpath(rel)
        if not t or not t.get('album_id'):
            return ""
        return f"http://localhost:{self.port}/artwork?album_id={t['album_id']}"

    async def _now_playing(self):
        try:
            st = await self.mpd.status()
            song = await self.mpd.current_song()
        except MPDError:
            st, song = {}, {}
        meta = self._meta_for(song)
        return {
            "state": _state(st.get('state')),
            "output": self.output.mode if self.output else 'local',
            "output_label": self.output.label if self.output else '',
            "track_name": meta['title'],
            "artist": meta['artist'],
            "album": meta['album'],
            "artwork": meta['artwork'],
            "current_track": (st.get('song', 0) or 0) + 1,
            "total_tracks": st.get('playlistlength', 0),
            "duration": int(st.get('duration', 0) or 0),
            "position": int(st.get('elapsed', 0) or 0),
        }


def _state(mpd_state):
    return {'play': 'playing', 'pause': 'paused'}.get(mpd_state, 'stopped')


if __name__ == '__main__':
    service = BeetsSource()
    try:
        asyncio.run(service.start())
    except KeyboardInterrupt:
        log.info("Interrupted")
