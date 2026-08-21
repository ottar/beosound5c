"""Tests for the Music Assistant source (library browse + playback).

Exercised with a fake MAClient and mocked player proxies — no network.
Pins the browse tree shape the iframe browser consumes and the
source→player play payload contract (parent_uri + track start_item).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from lib.ma_client import MAClientError
from sources.music_assistant.service import MusicAssistantSource


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _media_item(item_id, name, media_type, artists=None, image_path=None,
                provider="library"):
    item = {
        "item_id": str(item_id),
        "provider": provider,
        "name": name,
        "sort_name": name.lower(),
        "media_type": media_type,
        "uri": f"{provider}://{media_type}/{item_id}",
        "metadata": {},
    }
    if artists:
        item["artists"] = [{"name": a} for a in artists]
    if image_path:
        item["metadata"]["images"] = [
            {"type": "thumb", "path": image_path, "provider": "library",
             "remotely_accessible": False}]
    return item


class FakeMAClient:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}
        self.connected = True
        self.ws_url = "ws://10.0.0.10:8095/ws"

    async def call(self, command, **args):
        self.calls.append((command, args))
        return self.responses.get(command, [])

    def image_url_for(self, image, size=256):
        if image.get("remotely_accessible") and image.get("path", "").startswith("http"):
            return image["path"]
        if image.get("proxy_id"):
            return f"http://10.0.0.10:8095/imageproxy/{image['proxy_id']}?size={size}&fmt=jpg"
        return (f"http://10.0.0.10:8095/imageproxy?path={image.get('path')}"
                f"&provider={image.get('provider')}&size={size}")

    async def close(self):
        pass


@pytest.fixture
def source(mock_config):
    # Isolate from the device's live /etc config — _discover reads
    # music_assistant.discover_rows from global cfg, and a saved live
    # selection would otherwise filter out the tests' fake row ids.
    mock_config({})
    s = MusicAssistantSource()
    s._client = FakeMAClient()
    s.register = AsyncMock()
    s.post_media_update = AsyncMock()
    s.player_play = AsyncMock(return_value=True)
    s.player_set_shuffle = AsyncMock(return_value=True)
    s.player_pause = AsyncMock(return_value=True)
    s.player_resume = AsyncMock(return_value=True)
    s.player_next = AsyncMock(return_value=True)
    s.player_prev = AsyncMock(return_value=True)
    s.player_stop = AsyncMock(return_value=True)
    s.player_state = AsyncMock(return_value="stopped")
    return s


# ── Browse tree ──

def test_browse_root_categories(source):
    result = _run(source._browse(""))
    ids = [i["id"] for i in result["items"]]
    # No "radios": radio is the speaker's own source (sources/beoradio) and
    # has its own top-level menu entry, so MA offering a second one would
    # put two RADIO rows in the same menu.
    assert ids == ["discover", "artists", "albums", "playlists", "tracks"]
    assert all(i["type"] == "category" for i in result["items"])


def test_browse_discover_flattens_folders_with_headers(source):
    """Discover interleaves a header row per non-empty recommendation folder
    followed by its (playable) items; empty folders are dropped."""
    source._client.responses["music/recommendations"] = [
        {"item_id": "rp", "name": "Recently Played", "items": [
            _media_item(1, "Song A", "track", artists=["Artist A"]),
            _media_item(2, "An Album", "album"),
        ]},
        {"item_id": "empty", "name": "Empty Folder", "items": []},
        {"item_id": "ra", "name": "Random Artists", "items": [
            _media_item(3, "Some Artist", "artist"),
        ]},
    ]
    result = _run(source._browse("discover"))
    rows = [(i["type"], i["name"], i.get("subtitle")) for i in result["items"]]
    assert rows == [
        ("header", "Recently Played", None),
        ("track", "Song A", "Artist A"),
        ("track", "An Album", "Album"),      # media-type label when no artist
        ("header", "Random Artists", None),
        ("track", "Some Artist", "Artist"),
    ]
    # Content rows carry a playable URI + cover flag; headers do not
    items = result["items"]
    assert items[1]["uri"] == "library://track/1"
    assert items[1]["cover"] is True
    assert "uri" not in items[0] or not items[0].get("uri")


def test_discover_rows_filtered_by_config(source, mock_config):
    mock_config({"music_assistant": {"discover_rows": ["random_artists"]}})
    source._client.responses["music/recommendations"] = [
        {"item_id": "recently_played", "name": "Recently Played", "items": [
            _media_item(1, "Song A", "track"),
        ]},
        {"item_id": "random_artists", "name": "Random Artists", "items": [
            _media_item(3, "Some Artist", "artist"),
        ]},
    ]
    result = _run(source._browse("discover"))
    assert [i["name"] for i in result["items"]] == ["Random Artists", "Some Artist"]


def test_discover_uses_top_level_image(source):
    """Recommendation items store artwork in a top-level `image` dict (not
    metadata.images); _image_of must fall back to it so covers show."""
    item = _media_item(1, "Song A", "track", artists=["Artist A"])
    item["metadata"] = {}  # no metadata.images
    item["image"] = {"type": "thumb", "path": "some/cover.jpg",
                     "provider": "filesystem_local"}
    source._client.responses["music/recommendations"] = [
        {"item_id": "rp", "name": "Recently Played", "items": [item]},
    ]
    result = _run(source._browse("discover"))
    track = result["items"][1]
    assert track["image"].startswith("http://10.0.0.10:8095/imageproxy?")


def test_browse_artists_lists_containers(source):
    source._client.responses["music/artists/library_items"] = [
        _media_item(1, "ABBA", "artist", image_path="img/abba.jpg"),
        _media_item(2, "Beatles", "artist"),
    ]
    result = _run(source._browse("artists"))
    assert [i["name"] for i in result["items"]] == ["ABBA", "Beatles"]
    first = result["items"][0]
    assert first["type"] == "category"
    assert first["path"] == "artists/1"
    assert first["image"].startswith("http://10.0.0.10:8095/imageproxy?")
    _, args = source._client.calls[0]
    assert args["limit"] == 500
    # Album artists only — guest/track artists stay out of the arc list
    assert args["album_artists_only"] is True


def test_library_pages_through_full_library(source):
    # 1137 artists = pages of 500 + 500 + 137; a single page used to
    # truncate the list around "D" on large libraries.
    all_items = [_media_item(i, f"Artist {i:04d}", "artist")
                 for i in range(1137)]

    async def paged_call(command, **args):
        source._client.calls.append((command, args))
        if command == "music/artists/library_items":
            off = args.get("offset", 0)
            return all_items[off:off + args.get("limit", 500)]
        return []

    source._client.call = paged_call
    result = _run(source._browse("artists"))
    assert len(result["items"]) == 1137
    offsets = [a["offset"] for c, a in source._client.calls
               if c == "music/artists/library_items"]
    assert offsets == [0, 500, 1000]


def test_browse_artist_albums(source):
    source._client.responses["music/artists/artist_albums"] = [
        _media_item(10, "Waterloo", "album", artists=["ABBA"]),
    ]
    result = _run(source._browse("artists/1"))
    assert result["items"][0]["path"] == "albums/10"
    assert result["items"][0]["subtitle"] == "ABBA"
    cmd, args = source._client.calls[0]
    assert cmd == "music/artists/artist_albums"
    assert args == {"item_id": "1",
                    "provider_instance_id_or_domain": "library"}


def test_browse_album_tracks_have_parent_uri(source):
    source._client.responses["music/albums/album_tracks"] = [
        _media_item(100, "Waterloo", "track", artists=["ABBA"]),
    ]
    result = _run(source._browse("albums/10"))
    track = result["items"][0]
    assert track["type"] == "track"
    assert track["uri"] == "library://track/100"
    assert track["parent_uri"] == "library://album/10"


def test_browse_radios_flagged_radio(source):
    source._client.responses["music/radios/library_items"] = [
        _media_item(5, "NRK P1", "radio"),
    ]
    result = _run(source._browse("radios"))
    assert result["items"][0]["radio"] is True


# ── Playlist dedupe ──
# Live MA server observation (2026-07-12): Apple Music reissues catalog ids
# for its curated "... essentials" playlists, and MA's library sync adds a
# second library row for the reissued id instead of updating the original —
# 79 of 219 playlists were duplicated this way, both rows provider="library"
# with different item_ids. See MusicAssistantSource._dedupe_by_name.

def test_browse_playlists_dedupes_same_name_by_lowest_item_id(source):
    source._client.responses["music/playlists/library_items"] = [
        _media_item(132, "'70s singer-songwriter essentials", "playlist"),
        _media_item(213, "'70s singer-songwriter essentials", "playlist"),
        _media_item(4, "500 Random tracks", "playlist"),
    ]
    result = _run(source._browse("playlists"))
    names = [i["name"] for i in result["items"]]
    assert names.count("'70s singer-songwriter essentials") == 1
    ids = [i["id"] for i in result["items"]]
    assert "132" in ids and "213" not in ids


def test_browse_playlists_dedupe_is_case_insensitive_and_order_preserving(source):
    source._client.responses["music/playlists/library_items"] = [
        _media_item(1, "Chill", "playlist"),
        _media_item(2, "chill", "playlist"),
        _media_item(3, "Barnesanger", "playlist"),
    ]
    result = _run(source._browse("playlists"))
    ids = [i["id"] for i in result["items"]]
    # First-seen name kept at its original position; the reissue (id 2) dropped.
    assert ids == ["1", "3"]


def test_dedupe_by_name_keeps_non_numeric_item_ids_safely():
    items = [
        {"item_id": "abc", "name": "Weird"},
        {"item_id": "def", "name": "weird"},
    ]
    result = MusicAssistantSource._dedupe_by_name(items)
    assert len(result) == 1
    assert result[0]["item_id"] == "abc"  # non-numeric → first wins, no crash


# ── Playback ──

def test_play_item_track_in_album_uses_start_item(source):
    res = _run(source.handle_command("play_item", {
        "uri": "library://track/100", "parent_uri": "library://album/10",
        "name": "Waterloo", "artist": "ABBA"}))
    assert res["status"] == "ok"
    kwargs = source.player_play.await_args.kwargs
    assert kwargs["uri"] == "library://album/10"
    assert kwargs["track_uri"] == "library://track/100"
    assert kwargs["radio"] is False
    source.register.assert_any_await("playing", auto_power=True)


def test_play_item_standalone_track(source):
    _run(source.handle_command("play_item", {"uri": "library://track/1",
                                             "name": "Song"}))
    kwargs = source.player_play.await_args.kwargs
    assert kwargs["uri"] == "library://track/1"
    assert kwargs["track_uri"] is None


def test_play_item_radio(source):
    # A radio station plays its stream directly — never radio_mode=True, which
    # MA refuses for a Radio MediaItem ("Dynamic tracks not supported").
    _run(source.handle_command("play_item", {"uri": "library://radio/5",
                                             "name": "NRK P1", "radio": True}))
    kwargs = source.player_play.await_args.kwargs
    assert kwargs["radio"] is False
    assert kwargs["uri"] == "library://radio/5"


def test_play_item_failure_rolls_back(source):
    source.player_play = AsyncMock(return_value=False)
    res = _run(source.handle_command("play_item", {"uri": "library://track/1"}))
    assert res["status"] == "error"
    source.register.assert_any_await("available")


def test_toggle_pauses_when_playing(source):
    source.player_state = AsyncMock(return_value="playing")
    _run(source.handle_command("toggle", {}))
    source.player_pause.assert_awaited_once()


def test_toggle_resumes_when_paused(source):
    source.player_state = AsyncMock(return_value="paused")
    _run(source.handle_command("toggle", {}))
    source.player_resume.assert_awaited_once()


def test_toggle_replays_last_item_when_stopped(source):
    source._current = {"uri": "library://track/1", "name": "Song"}
    _run(source.handle_command("toggle", {}))
    source.player_play.assert_awaited_once()


def test_transport_commands(source):
    _run(source.handle_command("next", {}))
    _run(source.handle_command("prev", {}))
    _run(source.handle_command("stop", {}))
    source.player_next.assert_awaited_once()
    source.player_prev.assert_awaited_once()
    source.player_stop.assert_awaited_once()
    source.register.assert_any_await("available")


# ── Context-menu metadata on serialized rows ──

def test_container_item_carries_context_fields(source):
    source._client.responses["music/artists/library_items"] = [
        _media_item(1, "ABBA", "artist"),
    ]
    it = _run(source._browse("artists"))["items"][0]
    assert it["media_type"] == "artist"
    assert it["provider"] == "library"
    assert it["in_library"] is True
    assert it["favorite"] is False


def test_discover_apple_music_item_not_in_library(source):
    """A Discover item from a non-library provider serializes with
    in_library:false so the context menu offers 'Add to library'."""
    item = _media_item(1, "Song", "track", artists=["A"], provider="apple_music")
    source._client.responses["music/recommendations"] = [
        {"item_id": "rp", "name": "RP", "items": [item]}]
    track = _run(source._browse("discover"))["items"][1]
    assert track["provider"] == "apple_music"
    assert track["in_library"] is False
    assert track["media_type"] == "track"


def test_track_item_carries_artist_and_album_uri(source):
    album_track = {
        "item_id": "100", "provider": "library", "name": "Waterloo",
        "sort_name": "waterloo", "media_type": "track",
        "uri": "library://track/100", "metadata": {},
        "artists": [{"name": "ABBA", "uri": "library://artist/1"}],
        "album": {"name": "Waterloo", "uri": "library://album/10"},
    }
    source._client.responses["music/albums/album_tracks"] = [album_track]
    it = _run(source._browse("albums/10"))["items"][0]
    assert it["artist_uri"] == "library://artist/1"
    assert it["album_uri"] == "library://album/10"


# ── URI browse (Go to artist/album, non-library providers) ──

def test_browse_uri_album_uses_item_provider(source):
    source._client.responses["music/albums/album_tracks"] = [
        _media_item(100, "Track", "track", artists=["A"], provider="apple_music"),
    ]
    result = _run(source._browse("uri/apple_music://album/xyz"))
    cmd, args = source._client.calls[0]
    assert cmd == "music/albums/album_tracks"
    assert args == {"item_id": "xyz",
                    "provider_instance_id_or_domain": "apple_music"}
    # tracks carry the album URI as parent so "Play from here" works
    assert result["items"][0]["parent_uri"] == "apple_music://album/xyz"


def test_browse_uri_artist_lists_albums_with_uri_paths(source):
    source._client.responses["music/artists/artist_albums"] = [
        _media_item(5, "Alb", "album", provider="apple_music"),
    ]
    result = _run(source._browse("uri/apple_music://artist/9"))
    cmd, args = source._client.calls[0]
    assert cmd == "music/artists/artist_albums"
    assert args == {"item_id": "9",
                    "provider_instance_id_or_domain": "apple_music"}
    # children keep uri/ paths so further drilling continues
    assert result["items"][0]["path"] == "uri/apple_music://album/5"


# ── play_item queue options ──

def test_play_item_next_enqueues_bare_uri_no_broadcast(source):
    res = _run(source.handle_command("play_item", {
        "uri": "library://track/100", "parent_uri": "library://album/10",
        "name": "T", "option": "next"}))
    assert res["status"] == "ok"
    kwargs = source.player_play.await_args.kwargs
    assert kwargs["uri"] == "library://track/100"  # bare, ignores parent
    assert kwargs["option"] == "next"
    assert kwargs.get("track_uri") is None
    # nothing starts playing → no PLAYING pre-broadcast
    source.register.assert_not_awaited()
    source.post_media_update.assert_not_awaited()


def test_play_item_add_enqueues(source):
    _run(source.handle_command("play_item", {
        "uri": "library://album/10", "name": "Alb", "option": "add"}))
    assert source.player_play.await_args.kwargs["option"] == "add"
    source.register.assert_not_awaited()


def test_play_item_play_now_broadcasts_and_bare_uri(source):
    _run(source.handle_command("play_item", {
        "uri": "library://track/100", "parent_uri": "library://album/10",
        "name": "T", "option": "play"}))
    kwargs = source.player_play.await_args.kwargs
    assert kwargs["uri"] == "library://track/100"  # bare, ignores parent
    assert kwargs["track_uri"] is None
    assert kwargs["option"] == "play"
    source.register.assert_any_await("playing", auto_power=True)


def test_play_item_radio_mode_sets_radio_no_expansion(source):
    res = _run(source.handle_command("play_item", {
        "uri": "library://artist/9", "name": "Artist", "radio_mode": True}))
    assert res["status"] == "ok"
    kwargs = source.player_play.await_args.kwargs
    assert kwargs["radio"] is True
    assert kwargs["uri"] == "library://artist/9"
    # MA builds the dynamic queue itself → no artist_tracks expansion
    assert source._client.calls == []
    source.register.assert_any_await("playing", auto_power=True)


def test_play_item_replace_still_expands_artist(source):
    """Default (replace) path keeps the artist-track expansion — the classic
    'Play from here' behaviour is unchanged."""
    source._client.responses["music/artists/artist_tracks"] = [
        _media_item(1, "t1", "track"), _media_item(2, "t2", "track")]
    _run(source.handle_command("play_item", {
        "uri": "library://artist/9", "name": "Artist"}))
    kwargs = source.player_play.await_args.kwargs
    assert kwargs["track_uris"] == ["library://track/1", "library://track/2"]


# ── play_item shuffle (context-menu "Shuffle play") ──

def test_play_item_shuffle_enables_shuffle_after_play(source):
    res = _run(source.handle_command("play_item", {
        "uri": "library://album/10", "name": "Alb",
        "option": "replace", "shuffle": True}))
    assert res["status"] == "ok"
    source.player_play.assert_awaited_once()
    source.player_set_shuffle.assert_awaited_once_with(True)


def test_play_item_without_shuffle_flag_leaves_shuffle_untouched(source):
    _run(source.handle_command("play_item", {
        "uri": "library://album/10", "name": "Alb", "option": "replace"}))
    source.player_set_shuffle.assert_not_awaited()


def test_play_item_shuffle_not_applied_on_enqueue_variants(source):
    """Shuffle only makes sense when a fresh queue actually starts — the
    next/add enqueue variants return before the shuffle flag is consulted."""
    _run(source.handle_command("play_item", {
        "uri": "library://track/1", "name": "T",
        "option": "add", "shuffle": True}))
    source.player_set_shuffle.assert_not_awaited()


def test_play_item_shuffle_failure_does_not_fail_play(source):
    """A player that rejects /player/shuffle still leaves the item playing —
    shuffle is best-effort, not a precondition for playback."""
    source.player_set_shuffle = AsyncMock(return_value=False)
    res = _run(source.handle_command("play_item", {
        "uri": "library://album/10", "name": "Alb",
        "option": "replace", "shuffle": True}))
    assert res["status"] == "ok"


def test_play_item_shuffle_skipped_when_play_fails(source):
    source.player_play = AsyncMock(return_value=False)
    _run(source.handle_command("play_item", {
        "uri": "library://album/10", "name": "Alb",
        "option": "replace", "shuffle": True}))
    source.player_set_shuffle.assert_not_awaited()


# ── favorites / library commands ──

def test_favorite_add_uses_uri(source):
    res = _run(source.handle_command("favorite", {
        "uri": "library://track/1", "media_type": "track",
        "item_id": "1", "add": True}))
    assert res["status"] == "ok"
    cmd, args = source._client.calls[0]
    assert cmd == "music/favorites/add_item"
    assert args == {"item": "library://track/1"}


def test_library_remove_uses_item_id(source):
    _run(source.handle_command("library", {
        "uri": "library://album/2", "media_type": "album",
        "item_id": "2", "add": False}))
    cmd, args = source._client.calls[0]
    assert cmd == "music/library/remove_item"
    assert args == {"media_type": "album", "library_item_id": "2"}


def test_favorite_error_returns_status(source):
    async def boom(command, **a):
        raise MAClientError("nope")
    source._client.call = boom
    res = _run(source.handle_command("favorite", {
        "uri": "library://track/1", "add": True}))
    assert res["status"] == "error"


# ── Browse cache ──
#
# The categories share one preloaded iframe, and re-parenting it on a view
# switch reloads the document — so every ARTISTS→ALBUMS hop refetched the
# whole listing (20s for a 10k-track library). See BROWSE_CACHE_TTL.

def _count_calls(source, name):
    return sum(1 for c, _ in source._client.calls if c == name)


def test_browse_is_cached_between_requests(source):
    async def go():
        first = await source._browse_cached("artists")
        second = await source._browse_cached("artists")
        return first, second

    first, second = _run(go())
    assert second is first  # served from cache, not rebuilt
    assert _count_calls(source, "music/artists/library_items") == 1


def test_browse_cache_is_keyed_per_path(source):
    async def go():
        await source._browse_cached("artists")
        await source._browse_cached("albums")

    _run(go())
    assert _count_calls(source, "music/artists/library_items") == 1
    assert _count_calls(source, "music/albums/library_items") == 1


def test_concurrent_browse_shares_one_fetch(source):
    """The arc list re-sends 'open-path' a few times per view switch; those
    must not stack duplicate library listings on the MA connection."""
    async def go():
        return await asyncio.gather(*(source._browse_cached("tracks")
                                      for _ in range(4)))

    results = _run(go())
    assert all(r is results[0] for r in results)
    assert _count_calls(source, "music/tracks/library_items") == 1


def test_stale_entry_is_served_immediately_and_refreshed(source, monkeypatch):
    from sources.music_assistant import service as svc
    monkeypatch.setattr(svc, "BROWSE_CACHE_TTL", 0.0)  # everything is stale
    refreshed = []
    source._spawn = lambda coro, name=None: refreshed.append(
        asyncio.ensure_future(coro))

    async def go():
        first = await source._browse_cached("artists")
        second = await source._browse_cached("artists")
        await asyncio.gather(*refreshed)
        return first, second

    first, second = _run(go())
    assert second is first          # stale copy served without waiting
    assert len(refreshed) == 1      # and a background refresh was kicked off


@pytest.mark.parametrize("event", ["media_item_added", "media_item_updated",
                                   "media_item_deleted"])
def test_library_event_drops_cached_listings(source, event):
    async def go():
        await source._browse_cached("artists")
        await source._on_ma_event({"event": event})
        await source._browse_cached("artists")

    _run(go())
    assert _count_calls(source, "music/artists/library_items") == 2


@pytest.mark.parametrize("event", ["queue_time_updated", "media_item_played"])
def test_unrelated_event_keeps_cache(source, event):
    """media_item_played fires on every track change and changes no listing.
    Dropping the cache on it left DISCOVER with nothing to serve when the MA
    server's apple_music provider wedged — see LIBRARY_EVENTS."""
    async def go():
        await source._browse_cached("artists")
        await source._on_ma_event({"event": event})
        await source._browse_cached("artists")

    _run(go())
    assert _count_calls(source, "music/artists/library_items") == 1


# ── Artwork selection ──

def _album_with_images(images):
    item = _media_item(1, "Album", "album")
    item["metadata"]["images"] = images
    return item


def test_image_prefers_remotely_accessible_thumb(source):
    """MA merges providers: an album held both locally and on a streaming
    service carries two thumbs. The CDN one avoids MA's imageproxy."""
    url = source._image_of(_album_with_images([
        {"type": "thumb", "path": "Local/cover.jpg", "proxy_id": "abc",
         "provider": "filesystem_local--live", "remotely_accessible": False},
        {"type": "thumb", "path": "https://cdn.example/art.jpg",
         "provider": "apple_music--x", "remotely_accessible": True},
    ]))
    assert url == "https://cdn.example/art.jpg"


def test_image_skips_images_from_a_departed_provider(source):
    """Library rows keep the provider instance id they were synced with; MA
    does not rewrite them when a provider is re-added under a new id, and
    its imageproxy then 404s for every one of those images."""
    source._providers = {"filesystem_local--new", "filesystem_local"}
    url = source._image_of(_album_with_images([
        {"type": "thumb", "path": "Old/cover.jpg", "proxy_id": "abc",
         "provider": "filesystem_local--gone", "remotely_accessible": False},
    ]))
    assert url == ""  # placeholder beats a broken image


def test_image_keeps_local_art_from_a_live_provider(source):
    source._providers = {"filesystem_local--live"}
    url = source._image_of(_album_with_images([
        {"type": "thumb", "path": "Local/cover.jpg", "proxy_id": "abc",
         "provider": "filesystem_local--live", "remotely_accessible": False},
    ]))
    assert "imageproxy/abc" in url


def test_image_filter_disabled_until_providers_are_known(source):
    assert source._providers == set()
    url = source._image_of(_album_with_images([
        {"type": "thumb", "path": "Local/cover.jpg", "proxy_id": "abc",
         "provider": "whatever", "remotely_accessible": False},
    ]))
    assert "imageproxy/abc" in url


def test_refresh_providers_collects_instance_ids_and_domains(source):
    source._client.responses["providers"] = [
        {"instance_id": "apple_music--x", "domain": "apple_music",
         "available": True},
        {"instance_id": "filesystem_local--dead", "domain": "filesystem_local",
         "available": False},
    ]
    _run(source._refresh_providers())
    assert "apple_music--x" in source._providers
    assert "apple_music" in source._providers
    assert "filesystem_local--dead" not in source._providers


def test_refresh_providers_survives_a_failing_call(source):
    async def boom(command, **a):
        raise MAClientError("nope")
    source._client.call = boom
    _run(source._refresh_providers())
    assert source._providers == set()  # filter stays disabled, nothing crashes
