#!/usr/bin/env python3
"""
BeoSound 5c Beotone Source (beo-source-beotone)

Browses the Beotone library (artists, albums, genres, recently added,
most played) over Beotone's REST API and plays selections through the
player service using beotone:// URIs. Requires player.type=beotone —
no other player can resolve those URIs.

Genres use Beotone's *editorial* tree, three levels deep:

    genres                 -> ~25 top-level genres, with cover art
    genres/<gid>           -> [Play <Genre>] + [All albums] + subgenres
    genres/<gid>/_all      -> every album in the genre
    genres/<gid>/<sub_id>  -> albums in that subgenre
    albums/<album_key>     -> tracks

Port: 8783 (8781 is beo-homeassistant, 8782 the beets source).
"""

import asyncio
import logging
import os
import sys
from urllib.parse import quote, unquote

from aiohttp import web

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from lib.beotone_client import BeotoneClient, BeotoneError
from lib.config import cfg
from lib.endpoints import (BEOTONE_PLAYER_PORT, BEOTONE_SOURCE_PORT,
                           beotone_base_url)
from lib.source_base import SourceBase

logging.basicConfig(level=logging.INFO, format='[%(levelname)s] %(message)s')
log = logging.getLogger('beo-beotone')

# Beotone returns whole library listings in one response (2170 albums,
# 801 artists live) — the arc list needs the complete alphabet, so there
# is no paging, only this safety cap.
BROWSE_MAX_ITEMS = 10000

RECENT_LIMIT = 100
MOST_PLAYED_LIMIT = 100

# Reserved subgenre slot meaning "every album in this genre".  Real
# subgenre ids are RYM slugs ("bebop", "hard bop"), so no collision.
ALL_ALBUMS_SEGMENT = "_all"

# Hide Tidal-only rows by default.  Beyond being a taste preference this
# removes dead ends: a Tidal-only album's /tracks endpoint answers with an
# empty list, so drilling into one lands on a blank arc list.
HIDE_TIDAL_DEFAULT = True

ROOT_CATEGORIES = [
    {"type": "category", "name": "Artists", "id": "artists",
     "path": "artists", "icon": "microphone-stage", "color": "#FD79A8"},
    {"type": "category", "name": "Albums", "id": "albums",
     "path": "albums", "icon": "vinyl-record", "color": "#74B9FF"},
    {"type": "category", "name": "Genres", "id": "genres",
     "path": "genres", "icon": "music-notes", "color": "#F9CA24"},
    {"type": "category", "name": "Recently added", "id": "recent",
     "path": "recent", "icon": "compass", "color": "#00CEC9"},
    {"type": "category", "name": "Most played", "id": "most-played",
     "path": "most-played", "icon": "playlist", "color": "#A29BFE"},
    {"type": "category", "name": "Radio", "id": "radio",
     "path": "radio", "icon": "radio", "color": "#E17055"},
]

# Radio is why Beotone is here at all: B&O radio is a per-speaker source
# rather than library media, which is exactly what Music Assistant models
# badly. Beotone drives it natively, so the stations are one flat list —
# the B&O favourites first because they are the ones actually wanted, with
# the local TuneIn stations appended rather than hidden a level deeper.
#
# The two halves are *not* interchangeable: a B&O favourite plays through
# /api/player/play-beoradio (the speaker's own B&O Radio source) and a
# TuneIn one through /api/player/play-radio, so each row carries the URI
# kind that routes it — see beotone_player._play_uri.
RADIO_LISTS = [
    ("/api/radio/bo-favorites", "beoradio", "B&O Radio"),
    ("/api/radio/local", "radio", "Local"),
]


def _q(value: str) -> str:
    """Percent-encode a path segment.

    Album keys are "artist::album" and artist names can contain "/"
    (AC/DC) — both would otherwise break the "/"-split in _browse() and
    the URL path on Beotone's side.
    """
    return quote(value or "", safe="")


class BeotoneSource(SourceBase):
    """Beotone library browser."""

    id = "beotone"
    name = "Beotone"
    port = BEOTONE_SOURCE_PORT
    # Beotone's own player, not the shared one — it runs alongside Music
    # Assistant's so both sources stay selectable without a restart.
    player_port = BEOTONE_PLAYER_PORT
    manages_queue = True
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
        self._client: BeotoneClient | None = None
        self._playing_state = "stopped"
        self._current: dict | None = None   # last item played via this source
        # Raw track-genre names, fetched lazily on the first genre browse.
        # Gates the "Play <genre>" row — see _raw_genres().  Deliberately
        # NOT named _raw_genres: an attribute of that name would shadow the
        # method and make `await self._raw_genres()` a TypeError.
        self._raw_genre_names: set[str] | None = None

    # ── Lifecycle ──

    async def on_start(self):
        # No player.type check: beotone:// URIs are played by
        # beo-player-beotone on its own port, which reconcile starts
        # alongside whatever player.type names (see reconcile-services.sh),
        # so any player.type is a valid pairing. What does break us is an
        # unconfigured backend address.
        base = beotone_base_url()
        if not base or base.count(":") < 2 or "//:" in base:
            log.warning("Beotone host is not configured (beotone.host / "
                        "player.ip) — browse and playback will fail")
        self._client = BeotoneClient(base, self._http_session)
        await self.register("available")
        log.info("Beotone source ready (%s)", base)

    # ── Browse API ──

    def add_routes(self, app):
        app.router.add_get("/browse", self._handle_browse)

    async def _handle_browse(self, request):
        path = request.query.get("path", "").strip("/")
        try:
            result = await self._browse(path)
            return web.json_response(result, headers=self._cors_headers())
        except BeotoneError as e:
            log.warning("Browse failed for path=%s: %s", path, e)
            return web.json_response({"error": str(e)}, status=502,
                                     headers=self._cors_headers())
        except Exception as e:
            log.exception("Browse error for path=%s", path)
            return web.json_response({"error": str(e)}, status=500,
                                     headers=self._cors_headers())

    async def _browse(self, path: str) -> dict:
        parts = path.split("/") if path else []
        if not parts:
            return self._listing("Beotone", "", None, ROOT_CATEGORIES)

        category = parts[0]
        item_id = parts[1] if len(parts) > 1 else None
        sub_id = parts[2] if len(parts) > 2 else None

        if category == "artists":
            if item_id is None:
                artists = self._drop_tidal(
                    await self._get("/api/library/artists"))
                return self._listing("Artists", "artists", "", [
                    self._artist_item(a) for a in artists])
            albums = self._drop_tidal(await self._artist_albums(item_id))
            return self._listing(unquote(item_id), path, "artists", [
                self._album_item(a) for a in albums])

        if category == "albums":
            if item_id is None:
                albums = self._drop_tidal(
                    await self._get("/api/library/albums"))
                return self._listing("Albums", "albums", "", [
                    self._album_item(a) for a in albums])
            tracks = await self._get(f"/api/library/albums/{item_id}/tracks")
            parent_uri = f"beotone://album/{item_id}"
            return self._listing("Album", path, "albums", [
                self._track_item(t, parent_uri=parent_uri) for t in tracks])

        if category == "genres":
            if item_id is None:
                genres = await self._get("/api/genres")
                return self._listing("Genres", "genres", "", [
                    self._editorial_genre_item(g) for g in genres])
            if sub_id is None:
                return await self._browse_genre(item_id, path)
            return await self._browse_genre_albums(item_id, sub_id, path)

        if category == "recent":
            albums = self._drop_tidal(
                await self._get("/api/library/recent", limit=RECENT_LIMIT))
            return self._listing("Recently added", "recent", "", [
                self._album_item(a) for a in albums])

        if category == "most-played":
            tracks = await self._get("/api/library/most-played",
                                     limit=MOST_PLAYED_LIMIT)
            return self._listing("Most played", "most-played", "", [
                self._track_item(t, cover=True) for t in tracks])

        if category == "radio":
            return self._listing("Radio", "radio", "", await self._radio_items())

        log.warning("Unknown browse path: %s", path)
        return self._listing("Beotone", path, "", [])

    async def _artist_albums(self, artist_seg: str) -> list:
        """Albums for one artist, by percent-encoded name segment.

        ``artist_seg`` stays encoded — Beotone's path param needs it that
        way.  But the route cannot match a name containing a slash:
        Starlette percent-decodes the path *before* routing, so "AC%2FDC"
        becomes two segments and ``/api/library/artists/AC/DC/albums``
        matches nothing.  Verified live — raw ``curl --path-as-is`` 404s
        too, so this is Beotone's routing, not our client, and yarl does
        preserve the escape.  ``?artist=`` is not a real filter (it is
        ignored and returns the whole library), so the only way to serve
        those artists is to filter the full album list.  Rare enough to
        pay for on demand: exactly one artist in the reference library.
        """
        try:
            return await self._get(f"/api/library/artists/{artist_seg}/albums")
        except BeotoneError as e:
            name = unquote(artist_seg)
            if "/" not in name:
                raise
            log.info("Artist %r contains a slash — Beotone cannot route it "
                     "(%s); filtering the album list instead", name, e)
            albums = await self._get("/api/library/albums")
            return [a for a in albums if (a.get("artist") or "") == name]

    # ── Genre drill-down ──

    async def _browse_genre(self, genre_id: str, path: str) -> dict:
        """One editorial genre: optional play row, all-albums, subgenres.

        ``genre_id`` stays percent-encoded — it goes straight back into
        Beotone's URL path.
        """
        subgenres = await self._get(f"/api/genres/{genre_id}/subgenres")
        label = unquote(genre_id)
        items: list[dict] = []

        play_row = await self._play_genre_row(genre_id, label)
        if play_row:
            items.append(play_row)

        # Total for the genre = sum over its subgenres is wrong (albums
        # are multi-tagged), so read it from the editorial listing.
        total = await self._genre_album_count(genre_id)
        items.append({
            "type": "category",
            "name": "All albums",
            "id": f"{genre_id}-all",
            "path": f"{path}/{ALL_ALBUMS_SEGMENT}",
            "uri": "",
            "subtitle": f"{total} albums" if total else "",
            "image": "",
            "cover": False,
            "media_type": "genre",
            "provider": "local",
        })

        # Beotone returns the whole RYM hierarchy — jazz has 38 subgenres
        # but only 14 with anything in the library. Showing the empty ones
        # would fill the arc list with dead ends.
        items.extend(
            self._subgenre_item(s, path)
            for s in subgenres
            if s.get("in_library") and (s.get("album_count") or 0) > 0
        )
        return self._listing(self._title(label), path, "genres", items)

    async def _browse_genre_albums(self, genre_id: str, sub_id: str,
                                   path: str) -> dict:
        """Albums for a genre (``_all``) or one of its subgenres.

        Subgenre ids resolve directly against ``/api/genres/<id>/albums``
        — there is no nested route.
        """
        target = genre_id if sub_id == ALL_ALBUMS_SEGMENT else sub_id
        albums = self._drop_tidal(
            await self._get(f"/api/genres/{target}/albums"))
        label = unquote(genre_id if sub_id == ALL_ALBUMS_SEGMENT else sub_id)
        return self._listing(self._title(label), path, f"genres/{genre_id}",
                             [self._album_item(a) for a in albums])

    async def _genre_album_count(self, genre_id: str) -> int:
        """Album count for one editorial genre, from the genre listing."""
        wanted = unquote(genre_id)
        for g in await self._get("/api/genres"):
            if g.get("id") == wanted:
                return g.get("album_count") or 0
        return 0

    async def _raw_genres(self) -> set[str]:
        """Case-folded set of raw track-genre names, fetched once.

        ``POST /api/player/play-genre`` samples the tracks table by genre
        tag, so it only works for names in ``/api/library/genres`` (105
        live). Editorial ids and subgenre slugs — ``classical music``,
        ``bebop`` — are absent and would return 404.
        """
        if self._raw_genre_names is None:
            rows = await self._get("/api/library/genres")
            self._raw_genre_names = {
                (r.get("genre") or "").casefold() for r in rows}
        return self._raw_genre_names

    async def _play_genre_row(self, genre_id: str, label: str) -> dict | None:
        """A playable 'Play <Genre>' row, or None when play-genre can't
        serve this id."""
        raw = unquote(genre_id)
        if raw.casefold() not in await self._raw_genres():
            return None
        return {
            "type": "track",
            "name": f"Play {self._title(label)}",
            "id": f"{genre_id}-play",
            "uri": f"beotone://genre/{_q(raw)}",
            "parent_uri": "",
            "subtitle": "Shuffled mix",
            "image": "",
            "duration": 0,
            "radio": False,
            "cover": False,
            "media_type": "genre",
            "provider": "local",
        }

    @staticmethod
    def _title(value: str) -> str:
        """Heading-case a genre id.

        Subgenre ids are lowercase slugs ('hard bop'); editorial ids are
        lowercase too ('classical music') while their display *names* are
        already title-cased ('Classical Music'). Capitalize only when the
        value clearly isn't already.
        """
        return value if value[:1].isupper() else value.capitalize()

    def _drop_tidal(self, rows: list) -> list:
        """Remove Tidal-only albums/artists when ``beotone.hide_tidal``.

        ``source`` is ``"local" | "tidal" | "both"``.  ``"both"`` exists in
        the local library as well, so it stays — only ``"tidal"`` is
        dropped.  A missing field is treated as local (Beotone omits it on
        some endpoints).

        On the reference library this hides 1399 of 2170 albums and 637 of
        801 artists, and with them the Tidal-only albums whose /tracks
        endpoint returns nothing.
        """
        if not cfg("beotone", "hide_tidal", default=HIDE_TIDAL_DEFAULT):
            return rows
        return [r for r in rows if (r.get("source") or "local") != "tidal"]

    async def _get(self, path: str, **params) -> list:
        """GET a Beotone list endpoint, capped and shape-normalised.

        Beotone occasionally answers a grouped object instead of a list
        (``?group=`` responses); defensively unwrap so an unexpected
        shape degrades to empty rather than raising deep in a mapper.
        """
        body = await self._client.get(path, **params)
        if isinstance(body, dict):
            body = body.get("items") or []
        if not isinstance(body, list):
            log.warning("Unexpected shape from %s: %s", path, type(body))
            return []
        return body[:BROWSE_MAX_ITEMS]

    # ── Item mappers ──

    def _listing(self, name, path, parent, items) -> dict:
        return {"path": path, "parent": parent, "name": name, "items": items}

    def _artist_item(self, artist: dict) -> dict:
        name = artist.get("name", "Unknown")
        count = artist.get("album_count") or 0
        return {
            "type": "category",
            "name": name,
            "id": name,
            "path": f"artists/{_q(name)}",
            "uri": f"beotone://artist/{_q(name)}",
            "subtitle": f"{count} albums" if count else "",
            "image": self._client.image_url(artist.get("artwork_url")),
            # Artists stay text-only in the arc list, like Music Assistant's.
            "cover": False,
            "media_type": "artist",
            "provider": artist.get("source") or "local",
        }

    def _album_item(self, album: dict) -> dict:
        key = album.get("id", "")
        artist = album.get("artist") or ""
        year = album.get("year")
        return {
            "type": "category",
            "name": album.get("name", "Unknown"),
            "id": key,
            "path": f"albums/{_q(key)}",
            "uri": f"beotone://album/{_q(key)}",
            # Tidal-only rows sometimes have no artist (key looks like
            # "::Title") — fall back to the year so the row isn't blank.
            "subtitle": artist or (str(year) if year else ""),
            "image": self._client.image_url(album.get("artwork_url")),
            "cover": True,
            "media_type": "album",
            "provider": album.get("source") or "local",
        }

    def _track_item(self, track: dict, parent_uri: str = "",
                    cover: bool = False) -> dict:
        # /library/search and /library/most-played omit "source" — those
        # are local rows, so default accordingly.
        is_tidal = (track.get("source") == "tidal")
        kind = "tidal-track" if is_tidal else "track"
        track_id = track.get("id", "")
        return {
            "type": "track",
            "name": track.get("title", "Unknown"),
            "id": str(track_id),
            "uri": f"beotone://{kind}/{_q(str(track_id))}",
            "parent_uri": parent_uri,
            "subtitle": track.get("artist") or "",
            "image": self._client.image_url(track.get("artwork_url")),
            "duration": track.get("duration_ms") or 0,
            "radio": False,
            "cover": cover,
            "media_type": "track",
            "provider": "tidal" if is_tidal else "local",
        }

    async def _radio_items(self) -> list:
        """Every radio station, B&O favourites first (see RADIO_LISTS).

        A failing list is skipped rather than fatal: the TuneIn-backed ones
        depend on an external service, and losing them should not take the
        B&O favourites — the whole point of this category — down with them.
        """
        items = []
        seen = set()
        for endpoint, kind, label in RADIO_LISTS:
            try:
                stations = await self._get(endpoint)
            except Exception as e:
                log.warning("Radio list %s unavailable: %s", endpoint, e)
                continue
            for st in stations or []:
                sid = str(st.get("station_id") or "")
                # Beotone's lists overlap: a B&O favourite can reappear
                # among the local stations. First wins, so it keeps the
                # B&O play path rather than the TuneIn one.
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                items.append(self._radio_item(st, kind, label))
        return items

    def _radio_item(self, station: dict, kind: str, label: str) -> dict:
        """One radio station. A leaf that plays immediately — there is no
        queue behind it, so GO starts the stream rather than drilling in."""
        sid = str(station.get("station_id") or "")
        return {
            "type": "track",
            "name": station.get("name") or "Unknown",
            "id": sid,
            "uri": f"beotone://{kind}/{_q(sid)}",
            "parent_uri": "",
            "subtitle": station.get("description") or label,
            "image": self._client.image_url(
                station.get("image_url") or station.get("logo_url")),
            "duration": 0,
            "radio": True,
            "cover": True,
            "media_type": "radio",
            "provider": "local",
        }

    def _editorial_genre_item(self, genre: dict) -> dict:
        """One of the ~25 top-level editorial genres. A category, not a
        leaf — GO drills into its subgenres."""
        gid = genre.get("id", "")
        count = genre.get("album_count") or 0
        return {
            "type": "category",
            "name": genre.get("name") or gid,
            "id": gid,
            "path": f"genres/{_q(gid)}",
            "uri": "",
            "subtitle": f"{count} albums" if count else "",
            # cover_url is a representative album cover; image_url is a
            # curated genre image and is usually null.
            "image": self._client.image_url(
                genre.get("image_url") or genre.get("cover_url")),
            "cover": True,
            "media_type": "genre",
            "provider": "local",
        }

    def _subgenre_item(self, sub: dict, parent_path: str) -> dict:
        sid = sub.get("id", "")
        count = sub.get("album_count") or 0
        return {
            "type": "category",
            "name": sub.get("name") or sid,
            "id": sid,
            "path": f"{parent_path}/{_q(sid)}",
            "uri": "",
            "subtitle": f"{count} albums" if count else "",
            "image": "",
            "cover": False,
            "media_type": "genre",
            "provider": "local",
        }

    # ── Commands ──

    async def handle_command(self, cmd, data) -> dict:
        if cmd == "play_item":
            return await self._play_item(data)

        if cmd == "toggle":
            state = await self.player_state()
            if state == "playing":
                await self.player_pause()
                self._playing_state = "paused"
                await self.register("paused")
            elif state == "paused":
                await self.player_resume()
                self._playing_state = "playing"
                await self.register("playing")
            elif self._current:
                return await self._play_item(self._current)
            return {"status": "ok"}

        if cmd == "next":
            await self.player_next()
            return {"status": "ok"}

        if cmd == "prev":
            await self.player_prev()
            return {"status": "ok"}

        if cmd == "stop":
            await self.player_stop(clear_queue=self.is_source_switch(data))
            self._playing_state = "stopped"
            await self.register("available")
            return {"status": "ok"}

        return {"status": "error", "message": f"Unknown command: {cmd}"}

    async def _play_item(self, data: dict) -> dict:
        uri = data.get("uri", "")
        if not uri:
            return {"status": "error", "message": "Missing 'uri'"}

        parent_uri = data.get("parent_uri", "")
        title = data.get("name", "")
        artist = data.get("artist") or data.get("subtitle", "")
        image = data.get("image", "")

        option = data.get("option", "replace")
        if option not in ("play", "next", "add", "replace"):
            option = "replace"

        self._current = {"uri": uri, "parent_uri": parent_uri,
                         "name": title, "subtitle": artist, "image": image}
        meta = {"title": title, "artist": artist, "artwork_url": image}

        # Play next / Add to queue: the item joins the queue without
        # interrupting the current track, so nothing new starts playing —
        # skip the PLAYING pre-broadcast and the source activation.
        if option in ("next", "add"):
            ok = await self.player_play(uri=uri, meta=meta, option=option)
            return ({"status": "ok"} if ok else
                    {"status": "error", "message": "player rejected enqueue"})

        # Play from here (option="replace", the classic GO) plays the
        # parent album starting at this track; Play now plays only the
        # item. Beotone resolves both server-side.
        if option == "replace" and parent_uri:
            play_uri, start_uri = parent_uri, uri
        else:
            play_uri, start_uri = uri, None

        # Pre-broadcast so PLAYING shows the selection immediately; the
        # player refines it from Beotone's WebSocket feed.
        await self.register("playing", auto_power=True)
        await self.post_media_update(title=title, artist=artist,
                                     artwork=image, state="playing",
                                     track_uri=uri)

        ok = await self.player_play(uri=play_uri, track_uri=start_uri,
                                    meta=meta, option=option)
        if ok:
            self._playing_state = "playing"
            return {"status": "ok"}

        log.error("Player failed to start %s", play_uri)
        self._playing_state = "stopped"
        await self.register("available")
        return {"status": "error", "message": "player rejected play"}

    async def handle_resync(self) -> dict:
        """Re-register after a router restart (the router probes /resync)
        — without this the menu entry vanishes until this service is
        itself restarted."""
        state = (self._playing_state
                 if self._playing_state in ("playing", "paused")
                 else "available")
        await self.register(state)
        return {"status": "ok", "resynced": True}

    # ── Activation ──

    async def activate_playback(self):
        """Source button pressed while idle — resume the Beotone queue."""
        state = await self.player_state()
        if state in ("playing", "paused"):
            return
        if self._current:
            await self._play_item(self._current)
        else:
            await self.player_resume()


async def main():
    source = BeotoneSource()
    await source.run()


if __name__ == "__main__":
    asyncio.run(main())
