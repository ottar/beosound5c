"""Tests for the Beotone library source.

Browse is exercised against a fake BeotoneClient with canned library
payloads copied from a live Beotone instance — no network. Pins the
path → endpoint mapping and the beotone:// URIs handed to the player.

The genre tree gets the most attention: it is three levels deep
(genre → subgenre → albums), most subgenres are empty and must be
filtered, and the "Play <genre>" row is only valid for ids that exist
as *raw track genres* — play-genre 404s on editorial ids and slugs.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from lib.beotone_client import BeotoneError
from sources.beotone.service import BeotoneSource, ROOT_CATEGORIES


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


ARTISTS = [
    {"name": "Radiohead", "album_count": 4,
     "artwork_url": "artist-images/Radiohead.jpg",
     "source": "both", "tidal_id": 1234},
    {"name": "AC/DC", "album_count": 2, "artwork_url": "",
     "source": "local", "tidal_id": None},
]

ALBUMS = [
    {"id": "radiohead::in rainbows", "artist": "Radiohead",
     "name": "In Rainbows", "year": 2007, "track_count": 10,
     "artwork_url": "album-art/Radiohead-In_Rainbows.jpg",
     "first_track_id": 14902, "source": "both", "tidal_id": 61799588},
    {"id": "::Are You Serious", "artist": "", "name": "Are You Serious",
     "year": 2016, "track_count": None, "artwork_url": "album-art/a.jpg",
     "source": "tidal", "tidal_id": 77736305},
]

TRACKS_LOCAL = [
    {"id": 14902, "title": "All I Need", "artist": "Radiohead",
     "album": "In Rainbows", "duration_ms": 228335, "track_number": 5,
     "artwork_url": "album-art/Radiohead-In_Rainbows.jpg", "source": "local"},
]

TRACKS_TIDAL = [
    {"id": 77736306, "title": "Capsized", "artist": "Andrew Bird",
     "album": "Are You Serious", "duration_ms": 220000, "track_number": 1,
     "artwork_url": "https://resources.tidal.com/images/a/640x640.jpg",
     "source": "tidal"},
]

# Editorial genre tree (/api/genres) — 25 live, two here.
EDITORIAL_GENRES = [
    {"id": "jazz", "name": "Jazz", "album_count": 172,
     "image_url": None, "cover_url": "album-art/Kind_of_Blue.jpg"},
    {"id": "classical music", "name": "Classical Music", "album_count": 20,
     "image_url": None, "cover_url": "album-art/Discreet_Music.jpg"},
]

# /api/genres/jazz/subgenres — live returns 38, only 14 in_library.
SUBGENRES = [
    {"id": "afro-jazz", "name": "afro-jazz", "album_count": 0,
     "in_library": False},
    {"id": "bebop", "name": "bebop", "album_count": 11, "in_library": True},
    {"id": "big band", "name": "big band", "album_count": 1,
     "in_library": True},
]

GENRE_ALBUMS = [
    {"id": "Miles Davis::Milestones", "name": "Milestones",
     "artist": "Miles Davis", "artwork_url": "album-art/Milestones.jpg",
     "year": 2006, "source": "both", "tidal_id": 1741406},
]

# Raw track genres (/api/library/genres) — gates the "Play <genre>" row,
# because play-genre 404s on anything not in this list.
RAW_GENRES = [
    {"genre": "jazz", "track_count": 597, "album_count": 65},
    {"genre": "rock", "track_count": 2997, "album_count": 190},
]

MOST_PLAYED = [
    {"id": 14467, "title": "Adagio sostenuto", "artist": "Rachmaninov",
     "album": "Great Piano Concertos CD9", "play_count": 5,
     "duration_ms": 680400, "artwork_url": "album-art/g.jpg"},
]

# Shapes taken from the live Beotone backend: the two radio lists differ —
# B&O favourites carry image_url and long numeric ids, TuneIn ones carry
# logo_url and "s"-prefixed ids.
BO_FAVORITES = [
    {"station_id": "4744806739035994", "name": "ABC Lounge Radio",
     "description": "Sea, love and soft music",
     "image_url": "http://static.airable.io/21/18/516130.png"},
    {"station_id": "4744806739035995", "name": "NRK P1",
     "description": "", "image_url": ""},
]

LOCAL_STATIONS = [
    {"station_id": "s271780", "name": "Country Hits Radio",
     "description": "Just Great Country Songs!",
     "logo_url": "http://cdn.example/s271780q.png", "type": "audio"},
    # Beotone's lists overlap — this one is already a B&O favourite.
    {"station_id": "4744806739035994", "name": "ABC Lounge Radio (dup)",
     "description": "", "logo_url": "", "type": "audio"},
]


class FakeClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []
        self.base_url = "http://10.0.0.10:8000"

    def image_url(self, url):
        if not url:
            return ""
        if url.startswith(("http://", "https://", "data:")):
            return url
        return f"{self.base_url}/{url.lstrip('/')}"

    async def get(self, path, **params):
        self.calls.append((path, params or None))
        if path not in self.responses:
            raise AssertionError(f"unexpected GET {path}")
        return self.responses[path]

    async def post(self, path, payload=None, **kw):
        self.calls.append((path, payload))
        return {"status": "ok"}


@pytest.fixture
def source(mock_config):
    mock_config({"player": {"type": "beotone", "ip": "10.0.0.10"},
                 "beotone": {"speaker_ip": "10.0.0.1"},
                 "menu": {"MUSIC": "beotone"}})
    s = BeotoneSource()
    s._client = FakeClient({
        "/api/library/artists": ARTISTS,
        "/api/library/artists/Radiohead/albums": ALBUMS[:1],
        "/api/library/artists/AC%2FDC/albums": [],
        "/api/library/albums": ALBUMS,
        "/api/library/albums/radiohead%3A%3Ain%20rainbows/tracks": TRACKS_LOCAL,
        "/api/library/albums/%3A%3AAre%20You%20Serious/tracks": TRACKS_TIDAL,
        "/api/genres": EDITORIAL_GENRES,
        "/api/genres/jazz/subgenres": SUBGENRES,
        "/api/genres/classical%20music/subgenres": [],
        "/api/genres/jazz/albums": GENRE_ALBUMS,
        "/api/genres/bebop/albums": GENRE_ALBUMS,
        "/api/genres/big%20band/albums": GENRE_ALBUMS,
        "/api/library/genres": RAW_GENRES,
        "/api/library/recent": ALBUMS,
        "/api/library/most-played": MOST_PLAYED,
        "/api/radio/bo-favorites": BO_FAVORITES,
        "/api/radio/local": LOCAL_STATIONS,
    })
    return s


# ── Identity ──

def test_identity():
    assert BeotoneSource.id == "beotone"
    # 8781 is beo-homeassistant, 8782 the beets source.
    assert BeotoneSource.port == 8783
    assert BeotoneSource.manages_queue is True


def test_root_lists_categories(source):
    result = _run(source._browse(""))
    assert result["name"] == "Beotone"
    assert [i["path"] for i in result["items"]] == [
        c["path"] for c in ROOT_CATEGORIES]


# ── Artists ──

def test_browse_artists(source):
    result = _run(source._browse("artists"))
    assert result["name"] == "Artists"
    assert [i["name"] for i in result["items"]] == ["Radiohead", "AC/DC"]
    assert result["items"][0]["path"] == "artists/Radiohead"
    assert result["items"][0]["image"] == \
        "http://10.0.0.10:8000/artist-images/Radiohead.jpg"


def test_artist_path_encodes_slash(source):
    """AC/DC would otherwise split into two path segments."""
    result = _run(source._browse("artists"))
    assert result["items"][1]["path"] == "artists/AC%2FDC"


def test_browse_artist_albums(source):
    result = _run(source._browse("artists/Radiohead"))
    assert [i["name"] for i in result["items"]] == ["In Rainbows"]
    assert result["parent"] == "artists"


def test_browse_artist_albums_decodes_slash(source):
    _run(source._browse("artists/AC%2FDC"))
    assert source._client.calls[0][0] == "/api/library/artists/AC%2FDC/albums"


def test_slash_artist_falls_back_to_filtering_all_albums(source):
    """Beotone's artist route 404s on names with a slash — Starlette
    decodes the path before routing, so AC%2FDC becomes two segments.
    Verified live. Fall back to filtering the full album list."""
    acdc = {"id": "AC/DC::Iron Man 2", "artist": "AC/DC", "name": "Iron Man 2",
            "year": 2010, "artwork_url": "", "source": "local"}
    responses = dict(source._client.responses)
    responses["/api/library/albums"] = ALBUMS + [acdc]
    source._client = FakeClient(responses)

    async def _get(path, **params):
        source._client.calls.append((path, params or None))
        if path == "/api/library/artists/AC%2FDC/albums":
            raise BeotoneError("GET ... -> HTTP 404: Not Found")
        return responses[path]
    source._client.get = _get

    result = _run(source._browse("artists/AC%2FDC"))
    assert [i["name"] for i in result["items"]] == ["Iron Man 2"]
    assert "/api/library/albums" in [c[0] for c in source._client.calls]


def test_non_slash_artist_error_is_not_swallowed(source):
    """The fallback is only for the slash case — a genuine backend error
    on a normal artist must still surface."""
    async def _boom(path, **params):
        raise BeotoneError("HTTP 500")
    source._client.get = _boom
    with pytest.raises(BeotoneError):
        _run(source._browse("artists/Radiohead"))


# ── Albums ──

@pytest.fixture
def unfiltered(source, mock_config):
    """Source with hide_tidal off — for tests about mapping, not filtering."""
    mock_config({"player": {"type": "beotone", "ip": "10.0.0.10"},
                 "beotone": {"speaker_ip": "10.0.0.1", "hide_tidal": False},
                 "menu": {"MUSIC": "beotone"}})
    return source


def test_browse_albums(unfiltered):
    result = _run(unfiltered._browse("albums"))
    assert [i["name"] for i in result["items"]] == \
        ["In Rainbows", "Are You Serious"]
    assert result["items"][0]["path"] == "albums/radiohead%3A%3Ain%20rainbows"
    assert result["items"][0]["cover"] is True
    assert result["items"][0]["uri"] == \
        "beotone://album/radiohead%3A%3Ain%20rainbows"


def test_album_subtitle_falls_back_to_year(unfiltered):
    """Tidal rows sometimes have an empty artist (album_key '::Title')."""
    result = _run(unfiltered._browse("albums"))
    assert result["items"][1]["subtitle"] == "2016"


def test_browse_album_tracks_local(source):
    result = _run(source._browse("albums/radiohead%3A%3Ain%20rainbows"))
    item = result["items"][0]
    assert item["type"] == "track"
    assert item["name"] == "All I Need"
    assert item["uri"] == "beotone://track/14902"
    assert item["parent_uri"] == "beotone://album/radiohead%3A%3Ain%20rainbows"
    assert item["duration"] == 228335


def test_browse_album_tracks_tidal_uses_tidal_uri(source):
    result = _run(source._browse("albums/%3A%3AAre%20You%20Serious"))
    assert result["items"][0]["uri"] == "beotone://tidal-track/77736306"


# ── Genres: editorial tree → subgenres → albums ──

def test_browse_genres_lists_editorial_genres(source):
    result = _run(source._browse("genres"))
    assert result["name"] == "Genres"
    assert [i["name"] for i in result["items"]] == ["Jazz", "Classical Music"]
    item = result["items"][0]
    assert item["type"] == "category"       # drills into subgenres
    assert item["path"] == "genres/jazz"
    assert item["subtitle"] == "172 albums"
    assert item["image"] == "http://10.0.0.10:8000/album-art/Kind_of_Blue.jpg"


def test_genre_path_encodes_space(source):
    result = _run(source._browse("genres"))
    assert result["items"][1]["path"] == "genres/classical%20music"


def test_browse_genre_offers_all_albums_and_subgenres(source):
    result = _run(source._browse("genres/jazz"))
    assert result["name"] == "Jazz"
    assert result["parent"] == "genres"
    paths = [i["path"] for i in result["items"] if i["type"] == "category"]
    # "All albums" first, then the in-library subgenres
    assert paths == ["genres/jazz/_all", "genres/jazz/bebop",
                     "genres/jazz/big%20band"]


def test_browse_genre_hides_empty_subgenres(source):
    """jazz has 38 subgenres live but only 14 with albums — the arc list
    must not fill up with dead ends."""
    result = _run(source._browse("genres/jazz"))
    names = [i["name"] for i in result["items"]]
    assert "afro-jazz" not in names


def test_subgenre_subtitle_shows_album_count(source):
    result = _run(source._browse("genres/jazz"))
    bebop = next(i for i in result["items"] if i["name"] == "bebop")
    assert bebop["subtitle"] == "11 albums"


def test_all_albums_row_shows_genre_total(source):
    result = _run(source._browse("genres/jazz"))
    # Track rows (the "Play <genre>" row) carry a uri but no path, same
    # convention as the Music Assistant source — hence .get().
    all_row = next(i for i in result["items"]
                   if i.get("path", "").endswith("/_all"))
    assert all_row["name"] == "All albums"
    assert all_row["subtitle"] == "172 albums"


def test_genre_offers_play_row_when_raw_genre_exists(source):
    """'jazz' is a real track genre, so play-genre will work."""
    result = _run(source._browse("genres/jazz"))
    play = result["items"][0]
    assert play["type"] == "track"
    assert play["name"] == "Play Jazz"
    assert play["uri"] == "beotone://genre/jazz"


def test_genre_omits_play_row_when_not_a_raw_genre(source):
    """'classical music' is an editorial id with no matching track genre —
    play-genre would 404, so no play row."""
    result = _run(source._browse("genres/classical%20music"))
    assert all(i["type"] != "track" for i in result["items"])


def test_browse_genre_all_albums(source):
    result = _run(source._browse("genres/jazz/_all"))
    assert result["items"][0]["path"] == "albums/Miles%20Davis%3A%3AMilestones"
    assert result["parent"] == "genres/jazz"


def test_browse_subgenre_albums(source):
    result = _run(source._browse("genres/jazz/bebop"))
    assert result["name"] == "Bebop"        # slug ids are heading-cased
    assert result["parent"] == "genres/jazz"
    assert result["items"][0]["name"] == "Milestones"
    # Subgenre ids resolve directly against /api/genres/<id>/albums
    assert source._client.calls[-1][0] == "/api/genres/bebop/albums"


def test_browse_subgenre_with_space_in_id(source):
    _run(source._browse("genres/jazz/big%20band"))
    assert source._client.calls[-1][0] == "/api/genres/big%20band/albums"


def test_subgenre_offers_no_play_row(source):
    """bebop is not a raw track genre — navigation only."""
    result = _run(source._browse("genres/jazz/bebop"))
    assert all(i["type"] != "track" for i in result["items"])


def test_album_from_subgenre_drills_to_tracks(source):
    """The full chain the user asked for: genre → subgenre → album →
    tracks. Album rows from a subgenre must carry the normal album path."""
    albums = _run(source._browse("genres/jazz/bebop"))
    album_path = albums["items"][0]["path"]
    assert album_path.startswith("albums/")
    assert albums["items"][0]["uri"].startswith("beotone://album/")


def test_raw_genres_fetched_once_and_cached(source):
    _run(source._browse("genres/jazz"))
    _run(source._browse("genres/jazz"))
    assert source._client.calls.count(("/api/library/genres", None)) == 1


def test_raw_genres_cache_attribute_does_not_shadow_method(source):
    """The cache must not be named _raw_genres — an attribute of that
    name shadows the coroutine and makes `await self._raw_genres()`
    raise 'NoneType is not callable' on the first genre browse."""
    assert callable(source._raw_genres)
    _run(source._browse("genres/jazz"))
    assert callable(source._raw_genres)


# ── Tidal filtering ──

def test_tidal_only_albums_hidden_by_default(source):
    """ALBUMS holds one 'both' and one 'tidal' row; only the first shows."""
    result = _run(source._browse("albums"))
    assert [i["name"] for i in result["items"]] == ["In Rainbows"]


def test_tidal_only_artists_hidden_by_default(source):
    """Both fixture artists are local/both, so add a tidal-only one."""
    source._client.responses["/api/library/artists"] = ARTISTS + [
        {"name": "Tidal Only", "album_count": 3, "artwork_url": "",
         "source": "tidal", "tidal_id": 9}]
    result = _run(source._browse("artists"))
    assert [i["name"] for i in result["items"]] == ["Radiohead", "AC/DC"]


def test_both_source_is_kept(source):
    """'both' exists locally too — hiding it would lose real local music."""
    result = _run(source._browse("albums"))
    assert result["items"][0]["name"] == "In Rainbows"   # source == "both"


def test_missing_source_treated_as_local(source):
    """Beotone omits the field on some endpoints; absent must not mean gone."""
    source._client.responses["/api/library/albums"] = [
        {"id": "x::y", "artist": "X", "name": "No Source Field",
         "year": 2000, "artwork_url": ""}]
    result = _run(source._browse("albums"))
    assert [i["name"] for i in result["items"]] == ["No Source Field"]


def test_genre_albums_are_filtered_too(source):
    source._client.responses["/api/genres/bebop/albums"] = GENRE_ALBUMS + [
        {"id": "::T", "name": "Tidal Album", "artist": "T",
         "artwork_url": "", "year": 2020, "source": "tidal"}]
    result = _run(source._browse("genres/jazz/bebop"))
    assert "Tidal Album" not in [i["name"] for i in result["items"]]


def test_recent_is_filtered_too(source):
    result = _run(source._browse("recent"))
    assert [i["name"] for i in result["items"]] == ["In Rainbows"]


def test_artist_albums_are_filtered_too(source):
    source._client.responses["/api/library/artists/Radiohead/albums"] = ALBUMS
    result = _run(source._browse("artists/Radiohead"))
    assert [i["name"] for i in result["items"]] == ["In Rainbows"]


def test_hide_tidal_can_be_disabled(unfiltered):
    result = _run(unfiltered._browse("albums"))
    assert [i["name"] for i in result["items"]] == \
        ["In Rainbows", "Are You Serious"]


# ── Recent / most played ──

def test_browse_recent(source):
    result = _run(source._browse("recent"))
    assert result["name"] == "Recently added"
    assert result["items"][0]["path"] == "albums/radiohead%3A%3Ain%20rainbows"


def test_browse_most_played(source):
    result = _run(source._browse("most-played"))
    item = result["items"][0]
    assert item["uri"] == "beotone://track/14467"
    assert item["type"] == "track"


# ── Errors ──

def test_browse_unknown_path_returns_empty(source):
    result = _run(source._browse("nonsense"))
    assert result["items"] == []


def test_browse_propagates_backend_error(source):
    source._client.get = AsyncMock(side_effect=BeotoneError("down"))
    with pytest.raises(BeotoneError):
        _run(source._browse("artists"))


# ── Playback commands ──

@pytest.fixture
def playing(source):
    """Source with SourceBase's outbound calls stubbed."""
    source.register = AsyncMock()
    source.post_media_update = AsyncMock()
    source.player_play = AsyncMock(return_value=True)
    source.player_pause = AsyncMock(return_value=True)
    source.player_resume = AsyncMock(return_value=True)
    source.player_next = AsyncMock(return_value=True)
    source.player_prev = AsyncMock(return_value=True)
    source.player_stop = AsyncMock(return_value=True)
    source.player_state = AsyncMock(return_value="stopped")
    return source


def test_play_item_sends_uri_to_player(playing):
    r = _run(playing.handle_command("play_item", {
        "uri": "beotone://album/radiohead%3A%3Ain%20rainbows",
        "name": "In Rainbows", "subtitle": "Radiohead",
        "image": "http://10.0.0.10:8000/album-art/x.jpg"}))
    assert r["status"] == "ok"
    kwargs = playing.player_play.await_args.kwargs
    assert kwargs["uri"] == "beotone://album/radiohead%3A%3Ain%20rainbows"
    assert kwargs["meta"]["title"] == "In Rainbows"
    assert kwargs["meta"]["artist"] == "Radiohead"


def test_play_item_registers_playing_and_prebroadcasts(playing):
    _run(playing.handle_command("play_item", {
        "uri": "beotone://track/1", "name": "One", "subtitle": "A"}))
    playing.register.assert_awaited_with("playing", auto_power=True)
    playing.post_media_update.assert_awaited_once()


def test_play_from_here_passes_parent_and_track(playing):
    """GO on a track inside an album plays the album from that track."""
    _run(playing.handle_command("play_item", {
        "uri": "beotone://track/14902",
        "parent_uri": "beotone://album/radiohead%3A%3Ain%20rainbows",
        "name": "All I Need"}))
    kwargs = playing.player_play.await_args.kwargs
    assert kwargs["uri"] == "beotone://album/radiohead%3A%3Ain%20rainbows"
    assert kwargs["track_uri"] == "beotone://track/14902"


def test_play_now_option_plays_only_the_track(playing):
    """Context-menu 'Play now' ignores the album context."""
    _run(playing.handle_command("play_item", {
        "uri": "beotone://track/14902",
        "parent_uri": "beotone://album/radiohead%3A%3Ain%20rainbows",
        "name": "All I Need", "option": "play"}))
    kwargs = playing.player_play.await_args.kwargs
    assert kwargs["uri"] == "beotone://track/14902"
    assert kwargs["track_uri"] is None


def test_enqueue_option_skips_prebroadcast(playing):
    """'Add to queue' must not claim the PLAYING view."""
    r = _run(playing.handle_command("play_item", {
        "uri": "beotone://track/5", "name": "Five", "option": "add"}))
    assert r["status"] == "ok"
    playing.post_media_update.assert_not_awaited()
    assert playing.player_play.await_args.kwargs["option"] == "add"


def test_invalid_option_falls_back_to_replace(playing):
    _run(playing.handle_command("play_item", {
        "uri": "beotone://track/5", "name": "Five", "option": "bogus"}))
    assert playing.player_play.await_args.kwargs["option"] == "replace"


def test_play_item_without_uri_errors(playing):
    r = _run(playing.handle_command("play_item", {"name": "nope"}))
    assert r["status"] == "error"
    playing.player_play.assert_not_awaited()


def test_play_item_reverts_state_when_player_rejects(playing):
    playing.player_play = AsyncMock(return_value=False)
    r = _run(playing.handle_command("play_item", {
        "uri": "beotone://track/1", "name": "One"}))
    assert r["status"] == "error"
    assert playing._playing_state == "stopped"
    playing.register.assert_awaited_with("available")


def test_play_genre_row_is_playable(playing):
    """The 'Play Jazz' row carries a genre URI the player can dispatch."""
    result = _run(playing._browse("genres/jazz"))
    play = result["items"][0]
    _run(playing.handle_command("play_item", {
        "uri": play["uri"], "name": play["name"]}))
    assert playing.player_play.await_args.kwargs["uri"] == \
        "beotone://genre/jazz"


# ── Transport commands ──

def test_toggle_pauses_when_playing(playing):
    playing.player_state = AsyncMock(return_value="playing")
    _run(playing.handle_command("toggle", {}))
    playing.player_pause.assert_awaited_once()
    playing.register.assert_awaited_with("paused")


def test_toggle_resumes_when_paused(playing):
    playing.player_state = AsyncMock(return_value="paused")
    _run(playing.handle_command("toggle", {}))
    playing.player_resume.assert_awaited_once()
    playing.register.assert_awaited_with("playing")


def test_toggle_replays_last_item_when_stopped(playing):
    playing._current = {"uri": "beotone://track/7", "name": "Seven"}
    _run(playing.handle_command("toggle", {}))
    assert playing.player_play.await_args.kwargs["uri"] == "beotone://track/7"


def test_toggle_when_stopped_with_no_history_is_ok(playing):
    r = _run(playing.handle_command("toggle", {}))
    assert r["status"] == "ok"
    playing.player_play.assert_not_awaited()


def test_next_and_prev(playing):
    _run(playing.handle_command("next", {}))
    playing.player_next.assert_awaited_once()
    _run(playing.handle_command("prev", {}))
    playing.player_prev.assert_awaited_once()


def test_stop_returns_to_available(playing):
    _run(playing.handle_command("stop", {}))
    playing.player_stop.assert_awaited_once()
    assert playing._playing_state == "stopped"
    playing.register.assert_awaited_with("available")


def test_unknown_command_errors(playing):
    r = _run(playing.handle_command("frobnicate", {}))
    assert r["status"] == "error"


# ── Resync / activate ──

def test_resync_reregisters_current_state(playing):
    playing._playing_state = "playing"
    r = _run(playing.handle_resync())
    assert r["resynced"] is True
    playing.register.assert_awaited_with("playing")


def test_resync_reports_available_when_stopped(playing):
    playing._playing_state = "stopped"
    _run(playing.handle_resync())
    playing.register.assert_awaited_with("available")


def test_activate_resumes_last_item(playing):
    playing._current = {"uri": "beotone://track/7", "name": "Seven"}
    _run(playing.activate_playback())
    assert playing.player_play.await_args.kwargs["uri"] == "beotone://track/7"


def test_activate_noop_when_already_playing(playing):
    playing.player_state = AsyncMock(return_value="playing")
    playing._current = {"uri": "beotone://track/7", "name": "Seven"}
    _run(playing.activate_playback())
    playing.player_play.assert_not_awaited()


# ── Radio ──
#
# B&O radio is the reason Beotone is a source at all: MA models it as a
# per-speaker input rather than library media, which is exactly what it
# handles badly.

def test_radio_is_a_root_category(source):
    root = _run(source._browse(""))
    ids = [i["id"] for i in root["items"]]
    assert "radio" in ids


def test_radio_lists_bo_favourites_first(source):
    items = _run(source._browse("radio"))["items"]
    assert items[0]["name"] == "ABC Lounge Radio"
    assert items[0]["uri"] == "beotone://beoradio/4744806739035994"
    assert items[0]["radio"] is True
    assert items[0]["media_type"] == "radio"


def test_tunein_stations_use_the_other_play_path(source):
    items = _run(source._browse("radio"))["items"]
    tunein = [i for i in items if i["name"] == "Country Hits Radio"]
    assert tunein and tunein[0]["uri"] == "beotone://radio/s271780"


def test_duplicate_station_keeps_the_bo_play_path(source):
    """A station in both lists must keep the B&O route — playing it via
    TuneIn would bypass the speaker's own B&O Radio source."""
    items = _run(source._browse("radio"))["items"]
    dupes = [i for i in items if i["id"] == "4744806739035994"]
    assert len(dupes) == 1
    assert dupes[0]["uri"].startswith("beotone://beoradio/")


def test_station_artwork_from_either_field(source):
    items = _run(source._browse("radio"))["items"]
    assert items[0]["image"] == "http://static.airable.io/21/18/516130.png"
    tunein = next(i for i in items if i["id"] == "s271780")
    assert tunein["image"] == "http://cdn.example/s271780q.png"


def test_a_failing_radio_list_does_not_lose_the_others(source):
    """TuneIn is an external dependency; losing it must not take the B&O
    favourites — the whole point of the category — down with it."""
    async def flaky(path, **params):
        if path == "/api/radio/local":
            raise RuntimeError("tunein down")
        return source._client.responses[path]

    source._client.get = flaky
    items = _run(source._browse("radio"))["items"]
    assert [i["name"] for i in items] == ["ABC Lounge Radio", "NRK P1"]
