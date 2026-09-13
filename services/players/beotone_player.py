#!/usr/bin/env python3
"""
BeoSound 5c Beotone Player (beo-player-beotone)

Plays through Beotone — an external FastAPI backend (default port 8000)
that owns a merged local+Tidal library and drives B&O NetworkLink
speakers over DLNA. Unlike players/beoplay.py, which talks to one
speaker directly and can only do B&O Radio, this delegates queue and
streaming to Beotone and therefore supports the whole library.

Transport is plain REST; state arrives push-style over Beotone's
/ws feed (single event type: player_state).

Beotone's transport endpoints require an *active speaker* to be set
first (503 "No active speaker" otherwise) — see _set_active_speaker().

Port: 8766 (the fixed player port; only one player service runs).
"""

import asyncio
import json
import logging
import os
import sys
import time

# Ensure services/ is on the path for sibling imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aiohttp

from lib.beotone_client import BeotoneClient, BeotoneError
from lib.config import cfg
from lib.endpoints import (
    BEOPLAY_PLAYER_PORT,
    BEOTONE_PLAYER_PORT,
    beotone_base_url,
    player_url_for,
)
from lib.player_base import PlayerBase

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('beo-player-beotone')

BEOTONE_URI_PREFIX = "beotone://"

# Container URIs Beotone resolves server-side. Enqueue (option=next/add)
# only accepts single tracks, so these are rejected on that path.
_CONTAINER_KINDS = {"album", "artist", "genre", "beoradio", "radio"}

_STATE_MAP = {"play": "playing", "pause": "paused", "stop": "stopped"}

# Seconds to wait between WebSocket reconnect attempts, doubling up to
# the cap. Beotone restarts (deploys, container rebuilds) are routine, so
# the player must survive them without a systemd restart.
_WS_BACKOFF_START = 1.0
_WS_BACKOFF_MAX = 30.0

# Tracks pulled in by a genre play. Beotone samples the tracks table.
_GENRE_LIMIT = 50


def parse_beotone_uri(uri: str) -> tuple[str, str]:
    """Split ``beotone://<kind>/<value>`` into ``(kind, value)``.

    ``value`` is percent-decoded — album keys ("artist::album") and
    artist names routinely contain ``::``, spaces and ``/``.
    Returns ``("", "")`` for anything that is not a well-formed
    Beotone URI, so callers can reject foreign schemes in one check.
    """
    from urllib.parse import unquote
    if not uri or not uri.startswith(BEOTONE_URI_PREFIX):
        return "", ""
    rest = uri[len(BEOTONE_URI_PREFIX):]
    kind, sep, value = rest.partition("/")
    if not sep or not kind or not value:
        return "", ""
    return kind, unquote(value)


def _as_int(value: str) -> int | None:
    """Beotone ids are integers; a non-numeric one means a malformed URI."""
    try:
        return int(value)
    except (TypeError, ValueError):
        logger.warning("Not a numeric Beotone id: %r", value)
        return None


def _mmss(ms) -> str:
    """Format milliseconds as m:ss for the now-playing view."""
    try:
        total = max(0, int(ms or 0)) // 1000
    except (TypeError, ValueError):
        total = 0
    return f"{total // 60}:{total % 60:02d}"


class BeotonePlayer(PlayerBase):
    """Player backed by the Beotone FastAPI service."""

    id = "beotone"
    name = "Beotone"
    # Not the shared PLAYER_PORT: Beotone runs alongside Music Assistant so
    # both sources stay selectable without a restart (see endpoints.py).
    port = BEOTONE_PLAYER_PORT
    # Hence no player.type guard — this player is meant to run whenever
    # BEOTONE is in the menu, whatever player.type names.
    exclusive = False

    def __init__(self):
        super().__init__()
        self._client: BeotoneClient | None = None
        # Fallback room, for when the speaker service cannot be reached.
        # The live answer is the GO-menu pick — see _picked_room_ip().
        self._speaker_ip: str = cfg("beotone", "speaker_ip", default="")
        # Only to keep the log quiet: the handshake runs before every play,
        # and re-announcing the same room each time says nothing.
        self._active_speaker_ip: str = ""
        self._current_track_uri: str | None = None
        self._current_track_id: str | None = None
        self._ws_task: asyncio.Task | None = None

    # ── Playback ──

    async def play(self, uri=None, url=None, track_uri=None, meta=None,
                   radio=False, track_uris=None, option=None) -> bool:
        """Start playback from a ``beotone://`` URI.

        Containers (album / artist / genre) are resolved by Beotone
        itself, so ``track_uris`` is never needed; if a caller sends one
        it is logged and ignored rather than silently changing the queue.
        """
        if self._client is None:
            logger.warning("Play ignored — Beotone client not ready")
            return False
        if track_uris:
            logger.warning("Ignoring track_uris (%d items) — Beotone "
                           "resolves containers server-side", len(track_uris))
        if url:
            logger.warning("Beotone player cannot stream arbitrary URL %s "
                           "— use a beotone:// URI", url)
            return False
        if not uri:
            return await self.resume()

        kind, value = parse_beotone_uri(uri)
        if not kind:
            logger.warning("Not a Beotone URI: %s", uri)
            return False

        if option in ("next", "add"):
            return await self._enqueue(kind, value, option)

        # Land in the room you picked. Done per play rather than once at
        # startup, because the pick changes while we run — and only for
        # playback that is starting: switching rooms in the GO menu moves
        # control, not the music (see beoplay's select_target), so an
        # enqueue onto the running queue above must not relocate it.
        await self._set_active_speaker()

        try:
            ok = await self._dispatch_play(kind, value, track_uri)
        except BeotoneError as e:
            logger.error("Play %s failed: %s", uri, e)
            return False
        if not ok:
            return False

        self._current_track_uri = uri
        if meta:
            self._cache_media_from_meta(meta)
        logger.info("Playing %s", uri)
        return True

    async def _dispatch_play(self, kind: str, value: str,
                             track_uri: str | None) -> bool:
        """Map one (kind, value) pair to a Beotone play endpoint."""
        if kind == "track":
            track_id = _as_int(value)
            if track_id is None:
                return False
            await self._client.post("/api/player/play-track",
                                    {"track_id": track_id})
            return True

        if kind == "tidal-track":
            tidal_id = _as_int(value)
            if tidal_id is None:
                return False
            # Beotone's field is track_id; the value is the Tidal id.
            await self._client.post("/api/player/play-tidal",
                                    {"track_id": tidal_id})
            return True

        if kind == "album":
            payload = {"album_key": value}
            start = self._start_track_id(track_uri)
            if start is not None:
                payload["start_track_id"] = start
            await self._client.post("/api/player/play-album", payload)
            return True

        if kind == "artist":
            await self._client.post("/api/player/play-artist",
                                    {"artist_name": value, "shuffle": False})
            return True

        if kind == "genre":
            await self._client.post("/api/player/play-genre",
                                    {"genre": value, "limit": _GENRE_LIMIT})
            return True

        if kind == "beoradio":
            await self._client.post("/api/player/play-beoradio",
                                    {"station_id": value})
            return True

        if kind == "radio":
            # A TuneIn station, not a B&O favourite: different Beotone
            # endpoint, and the ids are from different namespaces, so the
            # two must not be collapsed (see RADIO_LISTS in the source).
            await self._client.post("/api/player/play-radio",
                                    {"station_id": value})
            return True

        logger.warning("Unknown Beotone URI kind: %s", kind)
        return False

    @staticmethod
    def _start_track_id(track_uri: str | None) -> int | None:
        """Offset within an album, from a track or tidal-track URI.

        Beotone matches ``start_track_id`` against local track ids for
        local albums and against Tidal ids for Tidal-only albums, so both
        kinds map to the same field.
        """
        if not track_uri:
            return None
        kind, value = parse_beotone_uri(track_uri)
        if kind not in ("track", "tidal-track"):
            return None
        return _as_int(value)

    async def _enqueue(self, kind: str, value: str, option: str) -> bool:
        """Append / insert one track without disturbing playback."""
        if kind in _CONTAINER_KINDS:
            logger.warning("Cannot enqueue container %s%s/%s — Beotone's "
                           "queue endpoints take a single track",
                           BEOTONE_URI_PREFIX, kind, value)
            return False
        item_id = _as_int(value)
        if item_id is None:
            return False
        if kind == "track":
            payload = {"track_id": item_id}
        elif kind == "tidal-track":
            payload = {"tidal_id": item_id}
        else:
            logger.warning("Cannot enqueue kind %s", kind)
            return False
        path = "/api/queue/add-next" if option == "next" else "/api/queue/add"
        try:
            await self._client.post(path, payload)
        except BeotoneError as e:
            logger.error("Enqueue %s failed: %s", value, e)
            return False
        logger.info("Enqueued (%s) %s", option, value)
        return True

    def _cache_media_from_meta(self, meta: dict):
        """Seed cached media from the source's meta until the WS feed
        refines it (see _apply_player_state)."""
        self._cached_media_data = {
            "title": meta.get("title", "—"),
            "artist": meta.get("artist", "—"),
            "album": meta.get("album", "—"),
            "artwork": self._client.image_url(meta.get("artwork_url", "")),
            "artwork_size": None,
            "position": "0:00",
            "duration": "0:00",
            "state": "playing",
            "volume": (self._cached_media_data or {}).get("volume", 0),
            "speaker_ip": self._speaker_ip,
            "service": "beotone",
            "uri": self._current_track_uri or "",
            "timestamp": int(time.time()),
        }

    # ── Transport ──

    async def pause(self) -> bool:
        return await self._transport("PUT", "/api/player/pause", "Paused")

    async def resume(self) -> bool:
        return await self._transport("PUT", "/api/player/play", "Resumed")

    async def next_track(self) -> bool:
        return await self._transport("POST", "/api/player/next", "Next track")

    async def prev_track(self) -> bool:
        return await self._transport("POST", "/api/player/previous",
                                     "Previous track")

    async def stop(self) -> bool:
        # Beotone exposes no /stop; pause is the closest transport and
        # leaves the queue intact so a later resume works.
        return await self._transport("PUT", "/api/player/pause", "Stopped")

    async def clear_queue(self) -> bool:
        """Not possible today — Beotone's API has no queue-clear endpoint.

        Its whole queue surface is additive (/api/queue, /api/queue/add,
        /api/queue/add-next, /api/player/queue/jump|shuffle), and stop() is
        really a pause, so after handing the speaker to Music Assistant a
        paused Beotone queue stays resumable on the Beotone side.  In
        practice MA taking over switches the speaker's NetworkLink source,
        which Beotone notices as ``source_mode == "external"`` and reports
        as an override — so this is a narrowing, not an open hole.  Closing
        it properly needs a clear/flush endpoint on the Beotone server; log
        loudly rather than pretend, and never guess at a URL that would 404.
        """
        logger.warning("Handoff: Beotone cannot clear its queue "
                       "(no server endpoint) — it stays paused and resumable")
        return False

    async def _transport(self, method: str, path: str, log_msg: str) -> bool:
        if self._client is None:
            logger.warning("%s ignored — Beotone client not ready", log_msg)
            return False
        try:
            if method == "PUT":
                await self._client.put(path)
            else:
                await self._client.post(path)
            logger.info("%s", log_msg)
            return True
        except BeotoneError as e:
            logger.error("%s failed: %s", log_msg, e)
            return False

    # ── Identity ──

    async def get_capabilities(self) -> list:
        return ["beotone_library", "tidal", "bo_radio"]

    async def get_track_uri(self) -> str:
        return self._current_track_uri or ""

    async def get_status(self) -> dict:
        base = await super().get_status()
        cached = self._cached_media_data or {}
        base.update({
            "speaker_ip": self._speaker_ip,
            "beotone_url": self._client.base_url if self._client else "",
            "state": self._current_playback_state or "stopped",
            "volume": cached.get("volume"),
            "current_track": {
                "title": cached.get("title", "—"),
                "artist": cached.get("artist", "—"),
                "album": cached.get("album", "—"),
            } if cached else None,
        })
        return base

    # ── Active speaker handshake ──

    async def _picked_room_ip(self) -> str | None:
        """The room the BS5c drives, as an IP Beotone understands.

        The GO menu's pick lives in the speaker service, which is the one
        thing that knows which room owns the wheel whatever is playing.
        It names rooms by B&O serial, and Beotone's own speaker list
        carries the same serial — that shared key is what lets the two
        systems mean one speaker without matching names.

        ``None`` means "no opinion", and the caller keeps the configured
        speaker: an unreachable speaker service must not silently move
        the music to whatever Beotone happened to have active.
        """
        if self._client is None or self._http_session is None:
            return None
        try:
            async with self._http_session.get(
                player_url_for(BEOPLAY_PLAYER_PORT, "/player/network"),
                timeout=aiohttp.ClientTimeout(total=3.0),
            ) as resp:
                if resp.status != 200:
                    return None
                rows = await resp.json()
        except Exception as e:
            logger.debug("Could not read the picked room: %s", e)
            return None
        serial = next((str(r.get("id")) for r in rows
                       if isinstance(r, dict) and r.get("is_target")), None)
        if not serial:
            return None
        try:
            speakers = await self._client.get("/api/speakers")
        except BeotoneError as e:
            logger.debug("Could not list Beotone speakers: %s", e)
            return None
        for spk in speakers if isinstance(speakers, list) else []:
            if str(spk.get("serial") or "") == serial:
                return spk.get("ip") or None
        logger.info("Picked room %s is not a speaker Beotone knows", serial)
        return None

    async def _set_active_speaker(self) -> bool:
        """Point Beotone at the speaker this BS5c drives.

        Beotone tracks one "active" speaker per backend and rejects every
        transport / play call with 503 until it is set.  The room comes
        from the GO-menu pick, so new playback lands where you chose;
        ``beotone.speaker_ip`` is the fallback for when nothing can be
        read.  We still never guess: without either, starting music would
        mean starting it in an arbitrary room.
        """
        if self._client is None:
            return False
        ip = await self._picked_room_ip() or self._speaker_ip
        if not ip:
            logger.error("No room to play to (no picked room, no "
                         "beotone.speaker_ip) — Beotone will reject "
                         "transport with 503 until one is set")
            return False
        if ip == self._active_speaker_ip:
            return True     # already pointed there; don't spend a round-trip
        try:
            await self._client.put("/api/speakers/active", {"ip": ip})
            logger.info("Beotone active speaker set to %s", ip)
            self._active_speaker_ip = ip
            return True
        except BeotoneError as e:
            logger.error("Could not set active speaker %s: %s", ip, e)
            return False

    # ── State sync (Beotone WebSocket) ──

    async def _watch_state(self):
        """Consume Beotone's /ws player_state feed, reconnecting forever.

        Beotone replays the last state immediately on connect, so a
        reconnect re-syncs without a separate GET /api/player.
        """
        backoff = _WS_BACKOFF_START
        while self.running:
            ws_url = self._client.ws_url if self._client else ""
            if not ws_url:
                await asyncio.sleep(backoff)
                continue
            try:
                async with self._http_session.ws_connect(
                    ws_url, heartbeat=30
                ) as ws:
                    logger.info("Connected to Beotone state feed %s", ws_url)
                    backoff = _WS_BACKOFF_START
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            payload = json.loads(msg.data)
                        except ValueError:
                            logger.debug("Non-JSON frame from Beotone")
                            continue
                        if payload.get("type") != "player_state":
                            continue
                        await self._apply_player_state(payload.get("data") or {})
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning("Beotone state feed lost (%s) — retry in %.0fs",
                               e, backoff)
            if not self.running:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _WS_BACKOFF_MAX)

    async def _apply_player_state(self, state: dict):
        """Translate one Beotone player_state snapshot into BS5c updates."""
        raw_state = state.get("state") or ""
        new_state = _STATE_MAP.get(raw_state, "stopped")
        prev_state = self._current_playback_state

        # Wake the screen when playback starts from idle.
        if new_state == "playing" and prev_state in ("paused", "stopped", None):
            logger.info("Playback started (was: %s), triggering wake",
                        prev_state)
            self._spawn(self.trigger_wake(), name="trigger_wake")

        # Beotone reports source_mode="external" when the speaker was
        # switched to HDMI / AirPlay / Bluetooth / line-in outside our
        # control. The BS5c menu must stop showing Beotone as active.
        if state.get("source_mode") == "external":
            self._spawn(self.notify_router_playback_override(force=True),
                        name="playback_override")

        self._current_playback_state = new_state

        volume = state.get("volume")
        if volume is not None:
            self._spawn(self.report_volume_to_router(int(volume)),
                        name="report_volume")

        title = state.get("title") or ""
        artist = state.get("artist") or ""
        album = state.get("album") or ""
        if not (title or artist):
            return

        track_id = f"{title}|{artist}|{album}"
        if track_id == self._current_track_id:
            # Same track — refresh the cheap fields in place so a later
            # /player/media read is accurate, but don't re-broadcast.
            if self._cached_media_data:
                self._cached_media_data["state"] = new_state
                if volume is not None:
                    self._cached_media_data["volume"] = int(volume)
                self._cached_media_data["position"] = _mmss(
                    state.get("item_progress_ms"))
            return

        self._current_track_id = track_id
        media_data = {
            "title": title or "—",
            "artist": artist or "—",
            "album": album or "—",
            "artwork": self._client.image_url(state.get("artwork_url") or ""),
            "artwork_size": None,
            "position": _mmss(state.get("item_progress_ms")),
            "duration": _mmss(state.get("item_length_ms")),
            "state": new_state,
            "volume": int(volume) if volume is not None else 0,
            "speaker_ip": self._speaker_ip,
            "service": state.get("data_kind") or "beotone",
            "uri": self._current_track_uri or "",
            "timestamp": int(time.time()),
        }
        self._cached_media_data = media_data
        await self.broadcast_media_update(media_data, "track_change")
        logger.info("Track changed: %s — %s", artist, title)

    # ── Queue ──

    async def get_queue(self, start=0, max_items=50) -> dict:
        """Beotone's queue, sliced for the BS5c queue view.

        Beotone returns the whole queue in one payload (``items``) with
        no offset support, so the slice happens here. ``total`` stays the
        full queue length so the UI can show "n of N".
        """
        if self._client is None:
            return {"tracks": [], "current_index": -1, "total": 0}
        try:
            body = await self._client.get("/api/queue")
        except BeotoneError as e:
            logger.warning("Queue fetch failed: %s", e)
            return {"tracks": [], "current_index": -1, "total": 0}

        items = body.get("items") or []
        window = items[start:start + max_items]
        tracks = [{
            "title": it.get("title") or "—",
            "artist": it.get("artist") or "",
            "album": it.get("album") or "",
            "artwork": self._client.image_url(it.get("artwork_url") or ""),
            "duration": it.get("duration_ms") or 0,
            "uri": self._queue_item_uri(it),
        } for it in window]
        return {
            "tracks": tracks,
            "current_index": body.get("current_index", -1),
            "total": body.get("total") or len(items),
        }

    @staticmethod
    def _queue_item_uri(item: dict) -> str:
        """Best-effort beotone:// URI for a queue row.

        Rows sourced from the speaker's own PlayQueue arrive with
        ``data_kind="dlna"`` and no ids — those get an empty URI, which
        the UI treats as "not separately playable".
        """
        if item.get("track_id"):
            return f"{BEOTONE_URI_PREFIX}track/{item['track_id']}"
        if item.get("tidal_id"):
            return f"{BEOTONE_URI_PREFIX}tidal-track/{item['tidal_id']}"
        return ""

    async def play_from_queue(self, position: int) -> bool:
        if self._client is None:
            return False
        try:
            await self._client.post("/api/player/queue/jump",
                                    {"index": int(position)})
        except BeotoneError as e:
            logger.error("Queue jump to %s failed: %s", position, e)
            return False
        logger.info("Jumped to queue position %s", position)
        return True

    # ── Shuffle ──

    async def set_shuffle(self, enabled: bool) -> bool:
        """Beotone's /queue/shuffle is a *toggle* — read, compare, flip."""
        if self._client is None:
            return False
        try:
            current = bool((await self._client.get("/api/player"))
                           .get("shuffle"))
            if current == bool(enabled):
                return True
            result = await self._client.post("/api/player/queue/shuffle")
        except BeotoneError as e:
            logger.warning("Shuffle %s failed: %s", enabled, e)
            return False
        return bool(result.get("shuffle")) == bool(enabled)

    # ── Volume ──

    async def fade_volume(self, target: float, duration: float = 0.5):
        """Duck / restore for TTS announce.

        ``PlayerBase._announce_with_duck`` calls this with 60 then 100,
        meaning "60% of current" and "back to 100%". Beotone's volume
        endpoint is absolute, so scale against the last known level.
        """
        if self._client is None:
            return
        cached = self._cached_media_data or {}
        current = cached.get("volume")
        if not current:
            logger.debug("fade_volume skipped — no known volume level")
            return
        level = int(round(max(0.0, min(float(target), 100.0)) / 100.0
                          * float(current)))
        try:
            await self._client.put("/api/player/volume", {"volume": level})
        except BeotoneError as e:
            logger.warning("fade_volume failed: %s", e)

    # ── Lifecycle ──

    async def on_start(self):
        base = beotone_base_url()
        if base.startswith("http://:") or base.startswith("https://:") \
                or base.endswith(":"):
            logger.error("No Beotone host configured (set beotone.host or "
                         "player.ip)")
            sys.exit(1)
        self._client = BeotoneClient(base, self._http_session)
        logger.info("Starting Beotone player against %s", base)
        await self._set_active_speaker()
        # _monitor_task is what PlayerBase.shutdown() cancels; pointing it
        # at the feed means it is torn down cleanly on stop.
        self._ws_task = self._spawn(self._watch_state(), name="beotone_ws")
        self._monitor_task = self._ws_task

    async def on_stop(self):
        if self._ws_task:
            self._ws_task.cancel()
            self._ws_task = None


async def main():
    player = BeotonePlayer()
    await player.run()


if __name__ == "__main__":
    asyncio.run(main())
