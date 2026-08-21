#!/usr/bin/env python3
# BeoSound 5c
# Copyright (C) 2024-2026 Markus Kirsten
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Attribution required — see LICENSE, Section 7(b).

"""
BeoSound 5c B&O Radio source (beo-source-beoradio)

Browses the speaker's own B&O Radio favourites and plays them through
beo-player-beoplay (:8785), which reaches the speaker over NetworkLink.

Why this lives here rather than inside a library backend: B&O radio is not
library media, it is one of the *speaker's own sources*. Asking the speaker
directly is both simpler and more complete — the favourites come back
exactly as the B&O app shows them, and there is no second catalogue to keep
in sync.

One flat list, no drill-down: favourites are a short list and the arc list
is at its best when GO on a row just plays.
"""

import asyncio
import logging
import os
import sys
import time

from aiohttp import web

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
from lib.endpoints import BEOPLAY_PLAYER_PORT, BEORADIO_SOURCE_PORT
from lib.source_base import SourceBase

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
log = logging.getLogger('beo-beoradio')

# Synthetic URL scheme the BeoPlay player already understands (it maps to
# the speaker's BEO RADIO source with this station's contentId).
NETRADIO_URL_PREFIX = "beoplay://netradio/"

# How often we ask the player what the speaker is actually doing, and how
# long after our OWN command we refuse to believe the answer (a play/stop
# takes a moment to show up in the speaker's notification stream, and a
# stale "stopped" read during that window would release the source we are
# in the middle of claiming).
PLAYER_POLL_S = 5
COMMAND_GRACE_S = 8


class BeoRadioSource(SourceBase):
    """B&O Radio favourites, read from the speaker itself."""

    id = "beoradio"
    name = "Radio"
    port = BEORADIO_SOURCE_PORT
    # Played by the speaker service, which runs alongside the library
    # player rather than replacing it.
    player_port = BEOPLAY_PLAYER_PORT
    action_map = {
        "play": "toggle",
        "pause": "toggle",
        "go": "toggle",
        "next": "next",
        "prev": "prev",
        "left": "prev",
        "right": "next",
        "up": "next",
        "down": "prev",
        "stop": "stop",
    }

    def __init__(self):
        super().__init__()
        self._playing_state = "stopped"
        self._current: dict | None = None
        self._last_command = 0.0   # monotonic stamp of our own last command

    # ── Lifecycle ──

    async def on_start(self):
        await self.register("available")
        self._spawn(self._follow_player(), name="follow_player")
        log.info("B&O Radio source ready (player :%d)", self.player_port)

    # ── Following the speaker ──
    #
    # Unlike a library source, we do not own playback: the speaker does.
    # It can be stopped or paused from the B&O app, from the speaker's own
    # buttons, or by another room borrowing the experience — and none of
    # that comes back to us. Left alone we kept claiming "playing" long
    # after the speaker went quiet, and since the kiosk points its player
    # calls at whichever source is playing, a stale claim here pointed the
    # UI at :8785 while Music Assistant was the one with something to say.
    #
    # So the player's view of the speaker wins over ours, always.

    async def _follow_player(self):
        """Poll the player for as long as we think we are playing."""
        while True:
            await asyncio.sleep(PLAYER_POLL_S)
            try:
                await self._sync_with_player()
            except Exception as e:      # never let the loop die on one bad read
                log.warning("Player state check failed: %s", e)

    async def _sync_with_player(self):
        """Adopt the speaker's state when it disagrees with ours.

        Only ever gives the source away — it never starts playback — so a
        mistaken read costs a menu entry going idle, not audio.
        """
        if self._playing_state not in ("playing", "paused"):
            return
        if time.monotonic() - self._last_command < COMMAND_GRACE_S:
            return

        state = await self.player_state()
        if state == self._playing_state or state == "unknown":
            return  # agreed, or the player is unreachable — don't guess

        if state == "stopped":
            log.info("Speaker stopped externally (we had %s) — releasing",
                     self._playing_state)
            self._playing_state = "stopped"
            await self.register("available")
            return

        # playing ⇄ paused from the app or the speaker's own buttons.
        log.info("Speaker reports %s (we had %s) — following",
                 state, self._playing_state)
        self._playing_state = state
        await self.register(state)

    async def handle_resync(self) -> dict:
        """Re-register after a router restart (the router probes /resync)
        — without this the RADIO menu entry vanishes until this service is
        itself restarted, and with it the source the transport buttons
        route through."""
        state = (self._playing_state
                 if self._playing_state in ("playing", "paused")
                 else "available")
        await self.register(state)
        return {"status": "ok", "resynced": True}

    def add_routes(self, app):
        app.router.add_get("/browse", self._handle_browse)

    # ── Browse ──

    async def _stations(self) -> list:
        """Favourites straight off the speaker, via the player service."""
        data = await self._player_get("radio_favorites")
        return (data or {}).get("favorites") or []

    def _station_item(self, station: dict) -> dict:
        sid = str(station.get("station") or "")
        image = station.get("image") or ""
        return {
            "type": "track",
            "name": station.get("name") or "Unknown",
            "id": sid,
            "uri": f"{NETRADIO_URL_PREFIX}{sid}",
            "parent_uri": "",
            # The device's own one-liner ("Sea, love and soft music").
            "subtitle": station.get("description") or "",
            "image": image,
            # Only claim a cover row when there is art to put in it —
            # the arc list reserves the image slot for .arc-cover rows.
            "cover": bool(image),
            "duration": 0,
            # A live stream: GO plays it, there is no queue behind it.
            "radio": True,
            "media_type": "radio",
            "provider": "beoplay",
        }

    async def _handle_browse(self, request):
        try:
            stations = await self._stations()
            return web.json_response({
                "path": "", "parent": None, "name": "Radio",
                "items": [self._station_item(s) for s in stations],
            }, headers=self._cors_headers())
        except Exception as e:
            log.exception("Browse failed")
            return web.json_response({"error": str(e)}, status=500,
                                     headers=self._cors_headers())

    # ── Commands ──

    async def activate_playback(self):
        """Source button pressed — RADIO on a Beolink 1000, say.

        Without this the base class registered us as playing and pushed
        the cached metadata, and then nothing made a sound: the button lit
        up a source that played nothing.

        We do NOT pick a station. Selecting BEO RADIO with no station hands
        playback back to the speaker's own radio, and the speaker resumes
        whatever it last played — so the station we would have had to
        remember is already remembered by the thing that played it, and it
        survives our restarts too.
        """
        self._last_command = time.monotonic()
        ok = await self.player_play(url=NETRADIO_URL_PREFIX, radio=True)
        if not ok:
            log.error("Speaker would not activate B&O Radio")
            self._playing_state = "stopped"
            await self.register("available")
            return
        self._playing_state = "playing"
        # Which station it resumed is the speaker's to tell us: its
        # notifications land on the player, which broadcasts the real
        # title within a second or two. Naming the source is enough to
        # stop the view showing whatever played before.
        await self.post_media_update(
            title="B&O Radio", artist="", album="", artwork="",
            state="playing")

    async def handle_command(self, cmd, data) -> dict:
        # Our own commands take a moment to reach the speaker's
        # notification stream — hold off _sync_with_player until they have.
        self._last_command = time.monotonic()

        if cmd == "play_item":
            return await self._play_item(data)

        if cmd == "toggle":
            if self._playing_state == "playing":
                await self.player_pause()
                self._playing_state = "paused"
                await self.register("paused")
            else:
                await self.player_resume()
                self._playing_state = "playing"
                await self.register("playing")
            return {"status": "ok"}

        if cmd in ("next", "prev"):
            # Stations are a flat list; stepping through them is the only
            # sensible meaning of next/prev on a live stream.
            return await self._step(+1 if cmd == "next" else -1)

        if cmd == "stop":
            await self.player_stop(clear_queue=self.is_source_switch(data))
            self._playing_state = "stopped"
            await self.register("available")
            return {"status": "ok"}

        return {"status": "error", "message": f"Unknown command: {cmd}"}

    async def _step(self, delta: int) -> dict:
        stations = await self._stations()
        if not stations or not self._current:
            return {"status": "error", "message": "nothing playing"}
        ids = [str(s.get("station")) for s in stations]
        try:
            idx = ids.index(str(self._current.get("id")))
        except ValueError:
            idx = 0
        nxt = stations[(idx + delta) % len(stations)]
        return await self._play_item({
            "uri": f"{NETRADIO_URL_PREFIX}{nxt.get('station')}",
            "name": nxt.get("name", ""),
        })

    async def _play_item(self, data: dict) -> dict:
        # Also reached from _step() and from the browse view's GO, not just
        # handle_command — stamp here too so the grace window always covers
        # the round trip to the speaker.
        self._last_command = time.monotonic()
        uri = data.get("uri", "")
        if not uri.startswith(NETRADIO_URL_PREFIX):
            return {"status": "error", "message": f"Not a B&O Radio uri: {uri}"}
        title = data.get("name", "")
        self._current = {"id": uri[len(NETRADIO_URL_PREFIX):], "name": title}
        # Claim the source before playing, so the router stops whatever else
        # holds the speaker before we start (the atomic switch in
        # SourceRegistry) rather than both backends talking at once.
        await self.register("playing", auto_power=True)
        # Same three lines the player settles on, so the view doesn't
        # rearrange a second later: station on top, the live programme in
        # the middle (unknown until the speaker reports, so "B&O Radio"
        # holds the slot), and the station's blurb underneath. The logo
        # comes from the browse row, so it is up before playback is.
        description = data.get("subtitle") or ""
        await self.post_media_update(
            title=title,
            artist="B&O Radio",
            album=description,
            artwork=data.get("image", ""),
            state="playing")
        # The player takes the synthetic URL, not a uri — see its play().
        # album carries the blurb to the player, which keeps it on the third
        # line as the now-playing notifications refresh the other two.
        ok = await self.player_play(
            url=uri, radio=True,
            meta={"title": title, "artist": "B&O Radio", "album": description})
        if ok:
            self._playing_state = "playing"
            return {"status": "ok"}
        log.error("Player rejected station %s", uri)
        self._playing_state = "stopped"
        await self.register("available")
        return {"status": "error", "message": "player rejected station"}


async def main():
    source = BeoRadioSource()
    await source.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
