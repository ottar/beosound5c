"""Tests for the B&O Radio source.

Exercised against a fake player service — no speaker. Pins the bits that
broke live: surviving a router restart, and the play payload the PLAYING
view is fed from.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from sources.beoradio.service import BeoRadioSource, NETRADIO_URL_PREFIX


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def source(mock_config):
    mock_config({"player": {"type": "music_assistant", "ip": "10.0.0.10"},
                 "beoplay": {"speakers": ["10.0.0.1"]}})
    s = BeoRadioSource()
    s.register = AsyncMock()
    s.post_media_update = AsyncMock()
    s.player_play = AsyncMock(return_value=True)
    s.player_stop = AsyncMock(return_value=True)
    s._player_get = AsyncMock(return_value={"favorites": [
        {"name": "NRK P3", "station": "888", "image": "http://cdn/p3.png",
         "description": "Musikkradio"},
    ]})
    return s


def test_identity_uses_the_speaker_service():
    assert BeoRadioSource.id == "beoradio"
    assert BeoRadioSource.port == 8786
    assert BeoRadioSource.player_port == 8785


def test_resync_re_registers_after_a_router_restart(source):
    """The router rebuilds its registry by probing /resync. Without this
    the RADIO entry vanished on a router restart — and with it the source
    the transport buttons route through, so pause did nothing."""
    source._playing_state = "playing"
    result = _run(source.handle_resync())
    assert result["resynced"] is True
    source.register.assert_awaited_once_with("playing")


def test_resync_reports_idle_when_not_playing(source):
    source._playing_state = "stopped"
    _run(source.handle_resync())
    source.register.assert_awaited_once_with("available")


def test_browse_maps_artwork_and_description(source):
    item = _run(source._handle_browse(None)) if False else None
    items = [source._station_item(s) for s in _run(source._stations())]
    row = items[0]
    assert row["uri"] == f"{NETRADIO_URL_PREFIX}888"
    assert row["image"] == "http://cdn/p3.png"
    assert row["cover"] is True
    assert row["subtitle"] == "Musikkradio"


def test_play_feeds_the_playing_view_before_the_speaker_reports(source):
    """Station, a placeholder for the live programme, and the blurb —
    the same three lines the player settles on, so nothing rearranges."""
    res = _run(source.handle_command("play_item", {
        "uri": f"{NETRADIO_URL_PREFIX}888", "name": "NRK P3",
        "image": "http://cdn/p3.png", "subtitle": "Musikkradio"}))
    assert res["status"] == "ok"
    _, kw = source.post_media_update.call_args
    assert kw["title"] == "NRK P3"
    assert kw["album"] == "Musikkradio"
    assert kw["artwork"] == "http://cdn/p3.png"
    # and the blurb rides along to the player, which keeps it on line three
    _, pkw = source.player_play.call_args
    assert pkw["meta"]["album"] == "Musikkradio"


def test_a_foreign_uri_is_refused(source):
    res = _run(source.handle_command("play_item", {"uri": "spotify:track:1"}))
    assert res["status"] == "error"
    source.player_play.assert_not_awaited()


# ── Following the speaker ─────────────────────────────────────────
# The speaker can be stopped or paused from the B&O app or its own
# buttons, and nothing tells the source. A stale "playing" claim here
# does real damage: the kiosk points its player calls at whichever
# source is playing, so it kept talking to :8785 while Music Assistant
# was the backend with something to say.


def _played(source, *, state="playing"):
    """Put the source in a state where it believes it owns the speaker,
    with the command grace window already expired."""
    source._playing_state = state
    source._last_command = 0.0
    source.register.reset_mock()
    return source


def test_external_stop_releases_the_source(source):
    _played(source)
    source.player_state = AsyncMock(return_value="stopped")
    _run(source._sync_with_player())
    assert source._playing_state == "stopped"
    source.register.assert_awaited_once_with("available")


def test_external_pause_is_followed(source):
    _played(source)
    source.player_state = AsyncMock(return_value="paused")
    _run(source._sync_with_player())
    assert source._playing_state == "paused"
    source.register.assert_awaited_once_with("paused")


def test_resume_on_the_speaker_is_followed(source):
    _played(source, state="paused")
    source.player_state = AsyncMock(return_value="playing")
    _run(source._sync_with_player())
    assert source._playing_state == "playing"
    source.register.assert_awaited_once_with("playing")


def test_agreement_is_not_re_registered(source):
    _played(source)
    source.player_state = AsyncMock(return_value="playing")
    _run(source._sync_with_player())
    source.register.assert_not_awaited()


def test_an_unreachable_player_never_releases_the_source(source):
    """player_state() answers "unknown" when the player service is down.
    Releasing on that would drop the source every time beo-player-beoplay
    restarts."""
    _played(source)
    source.player_state = AsyncMock(return_value="unknown")
    _run(source._sync_with_player())
    assert source._playing_state == "playing"
    source.register.assert_not_awaited()


def test_idle_source_does_not_poll_the_player(source):
    source._playing_state = "stopped"
    source.player_state = AsyncMock(return_value="playing")
    _run(source._sync_with_player())
    source.player_state.assert_not_awaited()


def test_our_own_command_holds_off_the_check(source):
    """A play we just issued has not reached the speaker's notification
    stream yet — believing its "stopped" would release the source we are
    in the middle of claiming."""
    import time as _time
    source._playing_state = "playing"
    source._last_command = _time.monotonic()
    source.player_state = AsyncMock(return_value="stopped")
    _run(source._sync_with_player())
    source.player_state.assert_not_awaited()
    assert source._playing_state == "playing"


def test_play_stamps_the_grace_window(source):
    source._last_command = 0.0
    _run(source.handle_command("play_item", {
        "uri": f"{NETRADIO_URL_PREFIX}888", "name": "NRK P3"}))
    assert source._last_command > 0.0


# ── Source button (RADIO on a Beolink 1000) ───────────────────────
# The button reached the router and the source, but the source had no
# activate_playback(), so the base class registered it as playing and
# nothing made a sound.


def test_source_button_hands_the_speaker_its_own_radio(source):
    """No station id: the speaker resumes the one it last played, so
    there is no "last station" for us to remember — and the speaker's
    memory survives our restarts, which an in-process one did not."""
    _run(source.activate_playback())
    _, kw = source.player_play.call_args
    assert kw["url"] == NETRADIO_URL_PREFIX
    assert source._playing_state == "playing"


def test_source_button_names_the_source_until_the_speaker_reports(source):
    _run(source.activate_playback())
    _, mkw = source.post_media_update.call_args
    assert mkw["title"] == "B&O Radio"
    assert mkw["state"] == "playing"


def test_source_button_that_the_speaker_refuses_goes_idle(source):
    source.player_play = AsyncMock(return_value=False)
    _run(source.activate_playback())
    assert source._playing_state == "stopped"
    source.register.assert_awaited_with("available")


def test_source_button_holds_off_the_state_follower(source):
    """The activation has not reached the notification stream yet — a
    "stopped" read in that window would release the source at once."""
    source._last_command = 0.0
    _run(source.activate_playback())
    assert source._last_command > 0.0
