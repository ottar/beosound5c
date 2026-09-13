"""Tests for the Beotone player backend.

The player is exercised with a fake BeotoneClient injected directly —
no network, no speaker. Pins the transport contract (which REST verb and
path each PlayerBase method maps to), the beotone:// dispatch table, the
WebSocket state translation, and the startup active-speaker handshake
that every Beotone transport call depends on.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from lib.beotone_client import BeotoneError
from lib.endpoints import BEOTONE_PLAYER_PORT, PLAYER_PORT
from players.beotone_player import BeotonePlayer, parse_beotone_uri


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeClient:
    """Records calls; returns canned bodies keyed by path."""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []           # list of (method, path, payload)
        self.base_url = "http://10.0.0.10:8000"
        self.ws_url = "ws://10.0.0.10:8000/ws"

    def image_url(self, url):
        if not url:
            return ""
        if url.startswith(("http://", "https://", "data:")):
            return url
        return f"{self.base_url}/{url.lstrip('/')}"

    async def get(self, path, **params):
        self.calls.append(("GET", path, params or None))
        return self.responses.get(path, {})

    async def post(self, path, payload=None, **kw):
        self.calls.append(("POST", path, payload))
        return self.responses.get(path, {"status": "ok"})

    async def put(self, path, payload=None, **kw):
        self.calls.append(("PUT", path, payload))
        return self.responses.get(path, {"status": "ok"})

    def paths(self):
        return [p for _, p, _ in self.calls]


@pytest.fixture
def player(mock_config):
    mock_config({"player": {"type": "beotone", "ip": "10.0.0.10"},
                 "beotone": {"speaker_ip": "10.0.0.1"}})
    p = BeotonePlayer()
    p._client = FakeClient()
    return p


# ── Transport ──

def test_pause_puts_player_pause(player):
    assert _run(player.pause()) is True
    assert player._client.calls[0][:2] == ("PUT", "/api/player/pause")


def test_resume_puts_player_play(player):
    assert _run(player.resume()) is True
    assert player._client.calls[0][:2] == ("PUT", "/api/player/play")


def test_next_posts_player_next(player):
    assert _run(player.next_track()) is True
    assert player._client.calls[0][:2] == ("POST", "/api/player/next")


def test_prev_posts_player_previous(player):
    """Beotone's endpoint is /previous, not /prev."""
    assert _run(player.prev_track()) is True
    assert player._client.calls[0][:2] == ("POST", "/api/player/previous")


def test_stop_pauses_because_beotone_has_no_stop(player):
    """Beotone exposes no /stop — pause is the closest transport."""
    assert _run(player.stop()) is True
    assert player._client.calls[0][:2] == ("PUT", "/api/player/pause")


def test_transport_returns_false_on_backend_error(player):
    player._client.put = AsyncMock(side_effect=BeotoneError("503"))
    assert _run(player.pause()) is False


def test_transport_returns_false_without_client(mock_config):
    mock_config({"player": {"type": "beotone", "ip": "10.0.0.10"}})
    p = BeotonePlayer()          # _client stays None
    assert _run(p.pause()) is False


# ── Capabilities / identity ──

def test_capabilities(player):
    assert _run(player.get_capabilities()) == [
        "beotone_library", "tidal", "bo_radio"]


def test_identity():
    assert BeotonePlayer.id == "beotone"
    # Its own port, not the shared PLAYER_PORT — Beotone runs alongside
    # Music Assistant so both sources stay selectable without a restart.
    assert BeotonePlayer.port == BEOTONE_PLAYER_PORT
    assert BeotonePlayer.port != PLAYER_PORT


def test_track_uri_empty_before_play(player):
    assert _run(player.get_track_uri()) == ""


# ── Active-speaker handshake ──

def test_set_active_speaker_uses_configured_ip(player):
    assert _run(player._set_active_speaker()) is True
    assert player._client.calls[0] == (
        "PUT", "/api/speakers/active", {"ip": "10.0.0.1"})


def test_set_active_speaker_noop_without_config(mock_config):
    """No beotone.speaker_ip — don't guess, just report failure."""
    mock_config({"player": {"type": "beotone", "ip": "10.0.0.10"}})
    p = BeotonePlayer()
    p._client = FakeClient()
    assert _run(p._set_active_speaker()) is False
    assert p._client.calls == []


def test_set_active_speaker_survives_backend_error(player):
    player._client.put = AsyncMock(side_effect=BeotoneError("boom"))
    assert _run(player._set_active_speaker()) is False


# ── New playback lands in the room picked in the GO menu ──
#
# "Ny avspilling lander i valgt rom" (docs/onsket-oppforsel.md). The pick
# lives in the speaker service and names rooms by B&O serial; Beotone's own
# speaker list carries the same serial, which is what lets the two systems
# mean one speaker without matching names.

def _rooms_session(rows, status=200):
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=rows)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=resp)
    return session


_SPEAKERS = [{"ip": "10.0.0.2", "serial": "28726453", "name": "Kaffi"},
             {"ip": "10.0.0.1", "serial": "33092911", "name": "Stage"}]


def _picking(player, rows):
    player._http_session = _rooms_session(rows)
    player._client.responses["/api/speakers"] = _SPEAKERS
    return player


def test_playback_goes_to_the_picked_room_not_the_configured_one(player):
    """The config pin says Stage; the GO menu says Kaffi. The pick wins."""
    _picking(player, [{"id": "33092911", "is_target": False},
                      {"id": "28726453", "is_target": True}])
    assert _run(player._set_active_speaker()) is True
    assert ("PUT", "/api/speakers/active", {"ip": "10.0.0.2"}) \
        in player._client.calls


def test_an_unreachable_speaker_service_keeps_the_configured_room(player):
    """Never silently relocate the music because a local read failed."""
    session = MagicMock()
    session.get = MagicMock(side_effect=RuntimeError("down"))
    player._http_session = session
    assert _run(player._set_active_speaker()) is True
    assert ("PUT", "/api/speakers/active", {"ip": "10.0.0.1"}) \
        in player._client.calls


def test_a_room_beotone_does_not_know_falls_back(player):
    _picking(player, [{"id": "99999999", "is_target": True}])
    assert _run(player._set_active_speaker()) is True
    assert ("PUT", "/api/speakers/active", {"ip": "10.0.0.1"}) \
        in player._client.calls


def test_starting_playback_sets_the_room_first(player):
    """The handshake has to happen before the play call, or Beotone starts
    the music in whichever room it still had active."""
    _picking(player, [{"id": "28726453", "is_target": True}])
    assert _run(player.play(uri="beotone://track/14902")) is True
    paths = player._client.paths()
    assert paths.index("/api/speakers/active") < paths.index(
        "/api/player/play-track")


def test_enqueueing_does_not_relocate_the_running_queue(player):
    """Adding to what is already playing is not new playback — switching
    rooms is a separate act, and must not move music mid-queue."""
    _picking(player, [{"id": "28726453", "is_target": True}])
    _run(player.play(uri="beotone://track/14902", option="next"))
    assert "/api/speakers/active" not in player._client.paths()


# ── Status ──

def test_get_status_reports_speaker_and_state(player):
    player._current_playback_state = "playing"
    player._cached_media_data = {"title": "T", "artist": "A", "album": "B",
                                 "volume": 30}
    st = _run(player.get_status())
    assert st["speaker_ip"] == "10.0.0.1"
    assert st["state"] == "playing"
    assert st["current_track"]["title"] == "T"


# ── URI parsing ──

def test_parse_uri_track():
    assert parse_beotone_uri("beotone://track/14902") == ("track", "14902")


def test_parse_uri_unquotes_album_key():
    """Album keys contain '::' and arbitrary punctuation — they are
    percent-encoded in the URI and must round-trip exactly."""
    uri = "beotone://album/radiohead%3A%3Ain%20rainbows"
    assert parse_beotone_uri(uri) == ("album", "radiohead::in rainbows")


def test_parse_uri_unquotes_slash_in_value():
    uri = "beotone://artist/AC%2FDC"
    assert parse_beotone_uri(uri) == ("artist", "AC/DC")


def test_parse_uri_rejects_foreign_scheme():
    assert parse_beotone_uri("library://album/12") == ("", "")
    assert parse_beotone_uri("") == ("", "")
    assert parse_beotone_uri("beotone://track") == ("", "")


# ── play() dispatch ──

def test_play_local_track(player):
    assert _run(player.play(uri="beotone://track/14902")) is True
    assert ("POST", "/api/player/play-track", {"track_id": 14902}) in player._client.calls
    assert _run(player.get_track_uri()) == "beotone://track/14902"


def test_play_tidal_track(player):
    assert _run(player.play(uri="beotone://tidal-track/77736306")) is True
    assert ("POST", "/api/player/play-tidal", {"track_id": 77736306}) in player._client.calls


def test_play_album(player):
    uri = "beotone://album/radiohead%3A%3Ain%20rainbows"
    assert _run(player.play(uri=uri)) is True
    assert ("POST", "/api/player/play-album",
            {"album_key": "radiohead::in rainbows"}) in player._client.calls


def test_play_album_from_track_sets_start_track_id(player):
    """'Play from here': the album is the queue, the track is the offset."""
    assert _run(player.play(
        uri="beotone://album/radiohead%3A%3Ain%20rainbows",
        track_uri="beotone://track/14902")) is True
    assert ("POST", "/api/player/play-album",
            {"album_key": "radiohead::in rainbows",
             "start_track_id": 14902}) in player._client.calls


def test_play_album_from_tidal_track_sets_start_track_id(player):
    """Tidal-only albums use the tidal id as start_track_id — Beotone
    matches it against the Tidal track list."""
    assert _run(player.play(
        uri="beotone://album/%3A%3AAre%20You%20Serious",
        track_uri="beotone://tidal-track/77736306")) is True
    assert ("POST", "/api/player/play-album",
            {"album_key": "::Are You Serious",
             "start_track_id": 77736306}) in player._client.calls


def test_play_artist(player):
    assert _run(player.play(uri="beotone://artist/Radiohead")) is True
    assert ("POST", "/api/player/play-artist",
            {"artist_name": "Radiohead",
             "shuffle": False}) in player._client.calls


def test_play_genre(player):
    assert _run(player.play(uri="beotone://genre/jazz")) is True
    assert ("POST", "/api/player/play-genre", {"genre": "jazz", "limit": 50}) in player._client.calls


def test_play_beoradio(player):
    assert _run(player.play(uri="beotone://beoradio/s12345")) is True
    assert ("POST", "/api/player/play-beoradio", {"station_id": "s12345"}) in player._client.calls


def test_play_without_uri_resumes(player):
    assert _run(player.play()) is True
    assert player._client.calls[0][:2] == ("PUT", "/api/player/play")


def test_play_rejects_foreign_uri(player):
    assert _run(player.play(uri="spotify:track:abc")) is False
    assert player._client.calls == []


def _played(player) -> list:
    """Play calls only — the room handshake legitimately precedes them."""
    return [p for p in player._client.paths() if p.startswith("/api/player/play")]


def test_play_rejects_unknown_kind(player):
    assert _run(player.play(uri="beotone://podcast/12")) is False
    assert _played(player) == []


def test_play_rejects_non_numeric_track_id(player):
    assert _run(player.play(uri="beotone://track/not-a-number")) is False
    assert _played(player) == []


def test_play_rejects_plain_stream_url(player):
    assert _run(player.play(url="http://example.com/stream.mp3")) is False
    assert player._client.calls == []


def test_play_ignores_track_uris(player):
    """Containers resolve server-side, so the source never sends a
    track list — if one arrives it is a bug, not a fallback path."""
    assert _run(player.play(uri="beotone://album/a%3A%3Ab",
                            track_uris=["beotone://track/1"])) is True
    # Album still played; the track list did not become a queue POST
    assert _played(player) == ["/api/player/play-album"]
    assert not [p for p in player._client.paths() if "queue" in p]


def test_play_returns_false_on_backend_error(player):
    player._client.post = AsyncMock(side_effect=BeotoneError("503"))
    assert _run(player.play(uri="beotone://track/1")) is False


def test_play_meta_seeds_cached_media(player):
    _run(player.play(uri="beotone://track/14902",
                     meta={"title": "All I Need", "artist": "Radiohead",
                           "artwork_url": "album-art/x.jpg"}))
    assert player._cached_media_data["title"] == "All I Need"
    assert player._cached_media_data["state"] == "playing"
    assert player._cached_media_data["artwork"] == \
        "http://10.0.0.10:8000/album-art/x.jpg"


# ── Enqueue options ──

def test_play_option_add_appends_local_track(player):
    assert _run(player.play(uri="beotone://track/5", option="add")) is True
    assert player._client.calls[0] == (
        "POST", "/api/queue/add", {"track_id": 5})


def test_play_option_next_inserts_local_track(player):
    assert _run(player.play(uri="beotone://track/5", option="next")) is True
    assert player._client.calls[0] == (
        "POST", "/api/queue/add-next", {"track_id": 5})


def test_play_option_add_uses_tidal_id_for_tidal_track(player):
    assert _run(player.play(uri="beotone://tidal-track/99",
                            option="add")) is True
    assert player._client.calls[0] == (
        "POST", "/api/queue/add", {"tidal_id": 99})


def test_play_option_add_rejects_containers(player):
    """Beotone's /queue/add takes a single track id, not an album."""
    assert _run(player.play(uri="beotone://album/a%3A%3Ab",
                            option="add")) is False
    assert player._client.calls == []


# ── WebSocket state translation ──

def _state(**over):
    base = {
        "state": "play", "volume": 30, "muted": False,
        "speaker": {"ip": "10.0.0.1", "name": "Stage", "is_on": True},
        "joined_speakers": ["Stage"], "shuffle": False, "repeat": "off",
        "source_mode": "server", "external_source": None,
        "data_kind": "local",
        "title": "All I Need", "artist": "Radiohead", "album": "In Rainbows",
        "artwork_url": "album-art/Radiohead-In_Rainbows.jpg",
        "item_length_ms": 228335, "item_progress_ms": 41000,
    }
    base.update(over)
    return base


@pytest.fixture
def synced(player, monkeypatch):
    """Player with all outbound router calls stubbed out.

    ``_spawn`` fires-and-forgets onto the running loop, but ``_run``
    closes that loop the moment ``_apply_player_state`` returns — a
    spawned task would never actually execute, so ``assert_awaited``
    on a fire-and-forget mock would always fail. Instead the fake
    ``_spawn`` closes the coroutine and the tests assert on the *call*.
    Methods awaited directly (broadcast_media_update) keep
    ``assert_awaited``.
    """
    player.broadcast_media_update = AsyncMock()
    player.report_volume_to_router = AsyncMock()
    player.trigger_wake = AsyncMock()
    player.notify_router_playback_override = AsyncMock()

    def _fake_spawn(coro, name=None):
        coro.close()          # never runs; suppresses "never awaited" warning
        return None

    monkeypatch.setattr(player, "_spawn", _fake_spawn)
    return player


def test_state_maps_play_to_playing(synced):
    _run(synced._apply_player_state(_state(state="play")))
    assert synced._current_playback_state == "playing"


def test_state_maps_pause_to_paused(synced):
    _run(synced._apply_player_state(_state(state="pause")))
    assert synced._current_playback_state == "paused"


def test_state_maps_stop_to_stopped(synced):
    _run(synced._apply_player_state(_state(state="stop")))
    assert synced._current_playback_state == "stopped"


def test_state_maps_unknown_to_stopped(synced):
    _run(synced._apply_player_state(_state(state="weird")))
    assert synced._current_playback_state == "stopped"


def test_track_change_broadcasts_media(synced):
    _run(synced._apply_player_state(_state()))
    synced.broadcast_media_update.assert_awaited_once()
    media = synced.broadcast_media_update.await_args[0][0]
    assert media["title"] == "All I Need"
    assert media["artist"] == "Radiohead"
    assert media["album"] == "In Rainbows"
    assert media["state"] == "playing"


def test_relative_artwork_is_absolutised(synced):
    _run(synced._apply_player_state(_state()))
    media = synced.broadcast_media_update.await_args[0][0]
    assert media["artwork"] == \
        "http://10.0.0.10:8000/album-art/Radiohead-In_Rainbows.jpg"


def test_absolute_artwork_passes_through(synced):
    url = "https://resources.tidal.com/images/a/640x640.jpg"
    _run(synced._apply_player_state(_state(artwork_url=url)))
    assert synced.broadcast_media_update.await_args[0][0]["artwork"] == url


def test_position_and_duration_formatted_mmss(synced):
    _run(synced._apply_player_state(_state()))
    media = synced.broadcast_media_update.await_args[0][0]
    assert media["duration"] == "3:48"   # 228335 ms
    assert media["position"] == "0:41"   # 41000 ms


def test_same_track_does_not_rebroadcast(synced):
    _run(synced._apply_player_state(_state()))
    _run(synced._apply_player_state(_state(item_progress_ms=60000)))
    assert synced.broadcast_media_update.await_count == 1


def test_new_track_rebroadcasts(synced):
    _run(synced._apply_player_state(_state()))
    _run(synced._apply_player_state(_state(title="Nude")))
    assert synced.broadcast_media_update.await_count == 2


def test_volume_reported_to_router(synced):
    _run(synced._apply_player_state(_state(volume=42)))
    synced.report_volume_to_router.assert_called_with(42)


def test_transition_to_playing_triggers_wake(synced):
    synced._current_playback_state = "stopped"
    _run(synced._apply_player_state(_state(state="play")))
    synced.trigger_wake.assert_called_once()


def test_staying_playing_does_not_retrigger_wake(synced):
    synced._current_playback_state = "playing"
    _run(synced._apply_player_state(_state(state="play")))
    synced.trigger_wake.assert_not_called()


def test_external_source_clears_active_source(synced):
    """Someone switched the speaker to HDMI/AirPlay behind our back —
    the BS5c menu must stop claiming Beotone is the active source."""
    _run(synced._apply_player_state(
        _state(source_mode="external", external_source="hdmi")))
    synced.notify_router_playback_override.assert_called()


def test_server_source_does_not_clear_active_source(synced):
    _run(synced._apply_player_state(_state(source_mode="server")))
    synced.notify_router_playback_override.assert_not_called()


def test_state_without_title_is_ignored_for_media(synced):
    _run(synced._apply_player_state(_state(title="", artist="", album="")))
    synced.broadcast_media_update.assert_not_awaited()


def test_missing_progress_falls_back_to_zero(synced):
    st = _state()
    del st["item_progress_ms"]
    _run(synced._apply_player_state(st))
    assert synced.broadcast_media_update.await_args[0][0]["position"] == "0:00"


# ── Queue ──

_QUEUE_BODY = {
    "items": [
        {"data_kind": "local", "track_id": 1, "title": "One",
         "artist": "A", "album": "X", "artwork_url": "album-art/x.jpg",
         "duration_ms": 1000},
        {"data_kind": "tidal", "tidal_id": 99, "title": "Two",
         "artist": "B", "album": "Y", "artwork_url": "", "duration_ms": 2000},
    ],
    "current_index": 1,
    "total": 2,
}


def test_get_queue_maps_beotone_items(player):
    player._client.responses["/api/queue"] = _QUEUE_BODY
    q = _run(player.get_queue())
    assert q["current_index"] == 1
    assert q["total"] == 2
    assert [t["title"] for t in q["tracks"]] == ["One", "Two"]
    assert q["tracks"][0]["artwork"] == "http://10.0.0.10:8000/album-art/x.jpg"
    assert q["tracks"][1]["artwork"] == ""


def test_queue_item_uris_distinguish_local_and_tidal(player):
    player._client.responses["/api/queue"] = _QUEUE_BODY
    q = _run(player.get_queue())
    assert q["tracks"][0]["uri"] == "beotone://track/1"
    assert q["tracks"][1]["uri"] == "beotone://tidal-track/99"


def test_queue_item_without_ids_gets_empty_uri(player):
    """Rows the speaker itself queued (DLNA) carry no ids."""
    player._client.responses["/api/queue"] = {
        "items": [{"data_kind": "dlna", "title": "Ext"}],
        "current_index": 0, "total": 1}
    q = _run(player.get_queue())
    assert q["tracks"][0]["uri"] == ""


def test_get_queue_slices_by_start_and_max(player):
    player._client.responses["/api/queue"] = _QUEUE_BODY
    q = _run(player.get_queue(start=1, max_items=1))
    assert [t["title"] for t in q["tracks"]] == ["Two"]
    assert q["total"] == 2          # total stays the full length


def test_get_queue_empty_on_backend_error(player):
    player._client.get = AsyncMock(side_effect=BeotoneError("down"))
    assert _run(player.get_queue()) == {
        "tracks": [], "current_index": -1, "total": 0}


def test_play_from_queue_jumps(player):
    assert _run(player.play_from_queue(3)) is True
    assert ("POST", "/api/player/queue/jump", {"index": 3}) in player._client.calls


def test_play_from_queue_false_on_error(player):
    player._client.post = AsyncMock(side_effect=BeotoneError("nope"))
    assert _run(player.play_from_queue(3)) is False


# ── Shuffle (Beotone's endpoint is a toggle, not a setter) ──

def test_set_shuffle_toggles_when_state_differs(player):
    player._client.responses["/api/player"] = {"shuffle": False}
    player._client.responses["/api/player/queue/shuffle"] = {"shuffle": True}
    assert _run(player.set_shuffle(True)) is True
    assert "/api/player/queue/shuffle" in player._client.paths()


def test_set_shuffle_noop_when_already_correct(player):
    player._client.responses["/api/player"] = {"shuffle": True}
    assert _run(player.set_shuffle(True)) is True
    assert "/api/player/queue/shuffle" not in player._client.paths()


def test_set_shuffle_false_when_toggle_lands_wrong(player):
    player._client.responses["/api/player"] = {"shuffle": False}
    player._client.responses["/api/player/queue/shuffle"] = {"shuffle": False}
    assert _run(player.set_shuffle(True)) is False


def test_set_shuffle_false_on_error(player):
    player._client.get = AsyncMock(side_effect=BeotoneError("down"))
    assert _run(player.set_shuffle(True)) is False


# ── Volume ducking (TTS announce) ──

def test_fade_volume_scales_current_volume(player):
    """PlayerBase calls fade_volume(60) meaning 'duck to 60% of current'."""
    player._cached_media_data = {"volume": 40}
    _run(player.fade_volume(60))
    assert player._client.calls[0] == (
        "PUT", "/api/player/volume", {"volume": 24})


def test_fade_volume_restore_clamps_to_100(player):
    player._cached_media_data = {"volume": 90}
    _run(player.fade_volume(100))
    assert player._client.calls[0] == (
        "PUT", "/api/player/volume", {"volume": 90})


def test_fade_volume_without_known_volume_is_noop(player):
    player._cached_media_data = None
    _run(player.fade_volume(60))
    assert player._client.calls == []


def test_runs_alongside_another_player_type():
    """PlayerBase.start() exits when player.type names a different player —
    correct for the players that share PLAYER_PORT, fatal for Beotone,
    which is meant to run next to whatever player.type names. Regression:
    this guard silently killed beo-player-beotone on the live device
    (player.type=music_assistant) after it moved to its own port."""
    assert BeotonePlayer.exclusive is False


def test_shared_port_players_stay_exclusive():
    from players.music_assistant_player import MusicAssistantPlayer
    assert MusicAssistantPlayer.exclusive is True
    assert MusicAssistantPlayer.port == PLAYER_PORT


# ── Radio dispatch ──
#
# B&O favourites and TuneIn stations use different Beotone endpoints and
# different id namespaces, so the URI kind has to keep them apart.

def test_play_beoradio_station(player):
    assert _run(player.play(uri="beotone://beoradio/4744806739035994")) is True
    assert ("POST", "/api/player/play-beoradio",
            {"station_id": "4744806739035994"}) in player._client.calls


def test_play_tunein_radio_station(player):
    assert _run(player.play(uri="beotone://radio/s271780")) is True
    assert ("POST", "/api/player/play-radio", {"station_id": "s271780"}) in player._client.calls


def test_radio_kinds_cannot_be_enqueued(player):
    """Enqueue only accepts single tracks — a station is a live stream
    with no queue behind it."""
    for uri in ("beotone://beoradio/123", "beotone://radio/s1"):
        assert _run(player.play(uri=uri, option="next")) is False
