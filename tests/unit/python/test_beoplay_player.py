"""Tests for the BeoPlay player backend and the radio source's B&O Radio
browse hook.

The player is exercised with a fake pybeoplay BeoPlay object injected
directly — no network. Pins the milestone-1 contract: netRadio station
playback via the synthetic beoplay://netradio/<id> URL, rejection of
generic stream URLs, capability gating, and the favourites → station-dict
mapping the radio source relies on.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from players.beoplay import BeoplayPlayer, NETRADIO_URL_PREFIX
from sources.radio.service import RadioService


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeBeoPlay:
    """Minimal stand-in for pybeoplay.BeoPlay."""

    def __init__(self, on=True):
        self.on = on
        self.volume = 0.42
        self.state = None
        self.media_track = None
        self.media_artist = None
        self.media_album = None
        self.media_url = None
        self.source = None
        self.async_turn_on = AsyncMock()
        self.sourcesID = ["beoradio:1234.5678@products.bang-olufsen.com"]
        self.async_get_sources = AsyncMock()
        self.async_play_beoradio_station = AsyncMock(return_value=True)
        self.async_play = AsyncMock()
        self.async_pause = AsyncMock()
        self.async_stop = AsyncMock()
        self.async_forward = AsyncMock()
        self.async_backward = AsyncMock()
        self.async_set_volume = AsyncMock()
        self.async_borrow_source = AsyncMock()


@pytest.fixture
def player():
    # The player manages several speakers now and picks the device from the
    # current target, so register the fake as a speaker rather than assigning
    # _device (which is a read-only property onto _speakers).
    p = BeoplayPlayer()
    p._speakers = {"33092911": {"ip": "10.0.0.1", "dev": FakeBeoPlay(),
                                "name": "Stage"}}
    p._target_id = "33092911"
    return p


def test_play_netradio_station(player):
    ok = _run(player.play(url=f"{NETRADIO_URL_PREFIX}s12345", radio=True))
    assert ok is True
    player._device.async_play_beoradio_station.assert_awaited_once_with(
        "beoradio:1234.5678@products.bang-olufsen.com", "s12345")
    # Speaker was already on — no turn_on
    player._device.async_turn_on.assert_not_awaited()
    assert _run(player.get_track_uri()) == f"{NETRADIO_URL_PREFIX}s12345"


def test_play_netradio_wakes_speaker_from_standby(player):
    player._device.on = False
    ok = _run(player.play(url=f"{NETRADIO_URL_PREFIX}s1", radio=True))
    assert ok is True
    player._device.async_turn_on.assert_awaited_once()


def test_play_rejects_plain_stream_url(player):
    ok = _run(player.play(url="http://example.com/stream.mp3", radio=True))
    assert ok is False
    player._device.async_play_beoradio_station.assert_not_awaited()


def test_play_without_a_station_activates_the_speakers_own_radio(player):
    """The source with no station means "hand it back to the speaker":
    it resumes the station it last played, which is knowledge we would
    otherwise have had to keep — and lose on every restart."""
    ok = _run(player.play(url=NETRADIO_URL_PREFIX, radio=True))
    assert ok is True
    player._device.async_borrow_source.assert_awaited_once_with(
        "beoradio:1234.5678@products.bang-olufsen.com")
    # No station named, so no contentId POST.
    player._device.async_play_beoradio_station.assert_not_awaited()
    assert _run(player.get_track_uri()) == NETRADIO_URL_PREFIX


def test_activating_the_radio_wakes_a_speaker_in_standby(player):
    player._device.on = False
    assert _run(player.play(url=NETRADIO_URL_PREFIX, radio=True)) is True
    player._device.async_turn_on.assert_awaited_once()


def test_activating_the_radio_fails_when_the_speaker_has_no_such_source(player):
    player._device.sourcesID = ["spotify:1234@products.bang-olufsen.com"]
    assert _run(player.play(url=NETRADIO_URL_PREFIX, radio=True)) is False
    player._device.async_borrow_source.assert_not_awaited()


def test_play_meta_seeds_cached_media(player):
    _run(player.play(url=f"{NETRADIO_URL_PREFIX}s2", radio=True,
                     meta={"title": "P1", "artist": "B&O Radio"}))
    assert player._cached_media_data["title"] == "P1"
    assert player._cached_media_data["state"] == "playing"


def test_capabilities_is_bo_radio_only(player):
    assert _run(player.get_capabilities()) == ["bo_radio"]


def test_transport_maps_to_pybeoplay(player):
    assert _run(player.pause()) is True
    player._device.async_pause.assert_awaited_once()
    assert _run(player.resume()) is True
    player._device.async_play.assert_awaited_once()
    assert _run(player.next_track()) is True
    player._device.async_forward.assert_awaited_once()
    assert _run(player.prev_track()) is True
    player._device.async_backward.assert_awaited_once()
    assert _run(player.stop()) is True
    player._device.async_stop.assert_awaited_once()


# ── Radio source B&O Radio hook ──────────────────────────────────────────


@pytest.fixture
def radio_svc(mock_config, monkeypatch):
    mock_config({"player": {"type": "beoplay", "ip": "192.0.2.10"}})
    monkeypatch.setattr(RadioService, "_load_favourites", lambda self: None)
    monkeypatch.setattr(RadioService, "_load_last_station", lambda self: None)
    return RadioService()


def test_root_categories_beoplay_mode(radio_svc):
    items = radio_svc._root_categories()["items"]
    paths = [i["path"] for i in items]
    assert paths == ["bo_radio", "favourites"]


def test_root_categories_normal_mode(mock_config, monkeypatch):
    mock_config({"player": {"type": "sonos", "ip": "192.0.2.11"}})
    monkeypatch.setattr(RadioService, "_load_favourites", lambda self: None)
    monkeypatch.setattr(RadioService, "_load_last_station", lambda self: None)
    svc = RadioService()
    paths = [i["path"] for i in svc._root_categories()["items"]]
    assert "bo_radio" not in paths
    assert "popular" in paths


def test_browse_bo_radio_maps_favourites(radio_svc, monkeypatch):
    favs = [
        {"name": "NRK P1", "station": "s101"},
        {"name": "NRK P2", "station": "s102"},
    ]

    async def fake_fetch(self):
        return [
            {
                "stationuuid": f"beoplay-{f['station']}",
                "name": f["name"],
                "url_resolved": f"beoplay://netradio/{f['station']}",
                "favicon": "", "country": "", "tags": "B&O Radio",
                "codec": "", "bitrate": 0,
            }
            for f in favs
        ]

    monkeypatch.setattr(RadioService, "_fetch_beoplay_favorites", fake_fetch)
    result = _run(radio_svc._browse("bo_radio"))
    assert result["name"] == "B&O Radio"
    assert [i["name"] for i in result["items"]] == ["NRK P1", "NRK P2"]
    assert result["items"][0]["url_resolved"] == "beoplay://netradio/s101"
    # Browse context snapshotted for next/prev cycling
    assert len(radio_svc._browse_stations) == 2


def test_fetch_beoplay_favorites_maps_payload(radio_svc):
    """The HTTP payload {"favorites": [{"name","station"}]} maps to the
    station-dict shape with a synthetic beoplay:// URL."""
    resp = MagicMock()
    resp.status = 200
    resp.json = AsyncMock(return_value={"favorites": [
        {"name": "P3", "station": "s303"},
        {"name": "broken", "station": ""},   # skipped — no station id
    ]})
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    radio_svc._http_session = MagicMock()
    radio_svc._http_session.get = MagicMock(return_value=ctx)

    stations = _run(radio_svc._fetch_beoplay_favorites())
    assert stations == [{
        "stationuuid": "beoplay-s303",
        "name": "P3",
        "url_resolved": "beoplay://netradio/s303",
        "favicon": "", "country": "", "tags": "B&O Radio",
        "codec": "", "bitrate": 0,
    }]


def test_fetch_beoplay_favorites_degrades_on_error(radio_svc):
    radio_svc._http_session = MagicMock()
    radio_svc._http_session.get = MagicMock(side_effect=RuntimeError("down"))
    assert _run(radio_svc._fetch_beoplay_favorites()) == []


# ── Speakers / topology (the GO menu) ──
#
# Grouping is read from the speakers themselves, so a group formed in the
# Beo app or by Music Assistant shows up here identically.

class _MemStore:
    """TokenStore stand-in — target persistence without touching disk."""

    def __init__(self):
        self.data = {}

    def load(self):
        return self.data

    def save(self, data):
        self.data = data


def _req(body: dict):
    class _R:
        async def json(self):
            return body
    return _R()


class _TopoBeoPlay(FakeBeoPlay):
    def __init__(self, source_id="", level=0.2):
        super().__init__()
        self._src = source_id
        self.async_get_active_sources = AsyncMock(return_value={
            "primaryExperience": {"source": {"id": source_id}}} if source_id
            else {})
        self.async_get_volume = AsyncMock(return_value=level)
        self.async_borrow_source = AsyncMock()
        self.async_leave_experience = AsyncMock()


def _multi(**speakers):
    p = BeoplayPlayer()
    p._speakers = {sid: {"ip": f"10.0.0.{i+1}", "dev": dev, "name": sid.title()}
                   for i, (sid, dev) in enumerate(speakers.items())}
    return p


def test_network_marks_target_and_group():
    """Two speakers sharing the target's experience are the group."""
    p = _multi(stage=_TopoBeoPlay("beoradio:x"), kaffi=_TopoBeoPlay("beoradio:x"),
               bok=_TopoBeoPlay(""))
    p._target_id = "stage"
    rows = {r["id"]: r for r in _run(p._network_rows())}
    assert rows["stage"]["is_target"] is True
    assert rows["stage"]["in_group"] is False   # the target isn't its own member
    assert rows["kaffi"]["in_group"] is True
    assert rows["bok"]["in_group"] is False
    assert rows["bok"]["state"] == "stopped"


def test_nothing_can_join_an_idle_target():
    """Borrowing needs an experience to borrow — offering Join with the
    target silent would just fail against the speaker."""
    p = _multi(stage=_TopoBeoPlay(""), kaffi=_TopoBeoPlay(""))
    p._target_id = "stage"
    rows = _run(p._network_rows())
    assert all(r["can_join"] is False for r in rows)


def test_join_borrows_the_targets_source():
    p = _multi(stage=_TopoBeoPlay("beoradio:abc"), kaffi=_TopoBeoPlay(""))
    p._target_id = "stage"
    resp = _run(p._handle_join(_req({"id": "kaffi"})))
    assert resp.status == 200
    p._speakers["kaffi"]["dev"].async_borrow_source.assert_awaited_once_with(
        "beoradio:abc")


def test_join_is_refused_when_target_plays_nothing():
    p = _multi(stage=_TopoBeoPlay(""), kaffi=_TopoBeoPlay(""))
    p._target_id = "stage"
    resp = _run(p._handle_join(_req({"id": "kaffi"})))
    assert resp.status == 409
    p._speakers["kaffi"]["dev"].async_borrow_source.assert_not_awaited()


def test_unjoin_leaves_the_experience():
    p = _multi(stage=_TopoBeoPlay("beoradio:abc"), kaffi=_TopoBeoPlay("beoradio:abc"))
    p._target_id = "stage"
    resp = _run(p._handle_unjoin(_req({"id": "kaffi"})))
    assert resp.status == 200
    p._speakers["kaffi"]["dev"].async_leave_experience.assert_awaited_once()


def test_unknown_speaker_is_404_not_a_crash():
    p = _multi(stage=_TopoBeoPlay("beoradio:abc"))
    p._target_id = "stage"
    for handler in (p._handle_join, p._handle_unjoin, p._handle_select_target):
        assert _run(handler(_req({"id": "nope"}))).status == 404


def test_select_target_only_rebinds_control():
    """Picking a room changes what the wheel and buttons act on. It must
    not move the music: no borrow, no queue transfer, nothing sent to the
    speaker that is already playing."""
    p = _multi(stage=_TopoBeoPlay(""), kaffi=_TopoBeoPlay(""))
    p._selected_id = "stage"
    p._state_store = _MemStore()
    assert _run(p._handle_select_target(_req({"id": "kaffi"}))).status == 200
    assert p._selected_id == "kaffi"
    assert p._state_store.data == {"player_id": "kaffi"}   # persisted
    # Control follows...
    assert p._device is p._speakers["kaffi"]["dev"]
    assert p.ip == "10.0.0.2"
    # ...but nothing was asked of either speaker.
    for entry in p._speakers.values():
        entry["dev"].async_borrow_source.assert_not_awaited()
        entry["dev"].async_play.assert_not_awaited()


# ── Favourite artwork ──
#
# pybeoplay reduces each favourite to name + id, which is all playback needs
# but leaves the arc list without covers, so the raw resource is re-read.

_FAV_LISTS = {"favoriteListList": {"favoriteList": [{"id": "favorite"}]}}
_FAV_STATIONS = {"station": [
    {"id": "4744806739035994", "name": "ABC Lounge Radio",
     "liveDescription": "Sea, love and soft music",
     "image": [
         {"url": "http://cdn/large.png", "size": "large"},
         {"url": "http://cdn/medium.png", "size": "medium"},
         {"url": "http://cdn/small.png", "size": "small"},
     ]},
    {"id": "999", "name": "No Art Radio"},
]}


def _art_player():
    dev = FakeBeoPlay()
    dev.async_get_radio_favorites = AsyncMock(return_value=[
        {"name": "ABC Lounge Radio", "station": "4744806739035994"},
        {"name": "No Art Radio", "station": "999"},
    ])

    async def get(path):
        return _FAV_STATIONS if path.endswith("favoriteListStation") else _FAV_LISTS

    dev.async_getReq = AsyncMock(side_effect=get)
    p = BeoplayPlayer()
    p._speakers = {"s1": {"ip": "10.0.0.1", "dev": dev, "name": "Stage"}}
    p._target_id = "s1"
    return p


def _favs(player):
    import json as _json
    resp = _run(player._handle_radio_favorites(_req({})))
    return {f["name"]: f for f in _json.loads(resp.text)["favorites"]}


def test_favourites_carry_artwork_and_description():
    favs = _favs(_art_player())
    abc = favs["ABC Lounge Radio"]
    assert abc["image"] == "http://cdn/medium.png"   # preferred size
    assert abc["description"] == "Sea, love and soft music"


def test_station_without_artwork_still_listed():
    """A missing cover must not drop the station from the list."""
    favs = _favs(_art_player())
    assert favs["No Art Radio"]["image"] == ""
    assert len(favs) == 2


def test_artwork_failure_degrades_to_a_plain_list():
    """The favourites are the feature; artwork is a bonus and must never
    take the list down with it."""
    p = _art_player()
    p._device.async_getReq = AsyncMock(side_effect=RuntimeError("no BeoContent"))
    favs = _favs(p)
    assert set(favs) == {"ABC Lounge Radio", "No Art Radio"}
    assert all(f["image"] == "" for f in favs.values())


# ── Station blurb (the third line) ──
#
# The speaker sends the blurb with the favourites and the live programme
# with the now-playing notifications, so the two lines come from different
# places and the blurb has to be remembered.

def test_blurb_prefers_what_the_source_supplied():
    p = _art_player()
    p._station_description = "from meta"
    assert _run(p._blurb_for("ABC Lounge Radio")) == "from meta"


def test_blurb_falls_back_to_a_lookup_by_station_name():
    """Nothing from the source — playback we did not start, or a restart
    mid-stream. The name is all the notifications give us."""
    p = _art_player()
    assert _run(p._blurb_for("ABC Lounge Radio")) == "Sea, love and soft music"


def test_blurb_is_empty_for_an_unknown_station():
    p = _art_player()
    assert _run(p._blurb_for("Some Other Station")) == ""


def test_blurb_lookup_is_cached():
    """The favourites barely change; re-reading them on every track change
    would put two HTTP calls on the speaker per song."""
    p = _art_player()
    _run(p._blurb_for("ABC Lounge Radio"))
    calls = p._device.async_getReq.await_count
    _run(p._blurb_for("ABC Lounge Radio"))
    assert p._device.async_getReq.await_count == calls


def test_meta_album_is_remembered_as_the_blurb():
    p = _art_player()
    p._cache_media_from_meta({"title": "NRK P3", "artist": "B&O Radio",
                              "album": "Musikkradio for deg"})
    assert p._station_description == "Musikkradio for deg"
    assert p._cached_media_data["album"] == "Musikkradio for deg"


# ── External-takeover detection vs. live radio ──

def _netradio_player(monkeypatch):
    p = _art_player()
    p._current_track_uri = f"{NETRADIO_URL_PREFIX}8877923347987235"
    p._device.source_id = "beoradio:1234@products.bang-olufsen.com"
    p._device.media_artist = "NRK P3 Musikk"
    p._device.media_track = "Sommer med Helen"
    p._device.media_album = ""
    p._device.state = "play"
    # Already playing: a programme change is a track change, not a
    # transition into playback (that branch legitimately flags an external
    # start when we didn't command it).
    p._current_playback_state = "playing"
    p.notify_router_playback_override = AsyncMock()
    p.broadcast_media_update = AsyncMock()
    p._spawn = lambda coro, name=None: asyncio.ensure_future(coro)
    return p


def test_radio_programme_change_is_not_a_takeover(monkeypatch):
    """A live stream changes 'track' whenever the programme does, with no
    command from us. Treating that as someone hijacking the speaker
    dropped our own source minutes into playback, after which the router
    believed nothing was playing at all."""
    p = _netradio_player(monkeypatch)
    p._latest_action_ts = 0.0        # our last command was long ago

    async def go():
        await p._process_device_state()
        await asyncio.sleep(0)

    _run(go())
    p.notify_router_playback_override.assert_not_awaited()


def test_airplay_after_radio_is_not_still_radio(monkeypatch):
    """The live bug: the station we started was remembered for ever, so
    when AirPlay took the speaker over its track kept being dressed as
    radio — the song's artist swapped onto the title line, under the old
    station's blurb and logo."""
    p = _netradio_player(monkeypatch)
    p._device.source_id = "airplay:1234@products.bang-olufsen.com"
    p._device.source = "AirPlay"
    p._device.media_artist = "Tame Impala"
    p._device.media_track = "On Track"
    p._station_description = "NRKs barneradio!"

    _run(p._process_device_state())

    published = p.broadcast_media_update.await_args[0][0]
    assert published["title"] == "On Track"        # the song, not its artist
    assert published["artist"] == "Tame Impala"
    assert published["album"] != "NRKs barneradio!"  # station's blurb let go
    assert p._current_track_uri is None


def test_a_speaker_that_has_not_said_its_source_keeps_the_station(monkeypatch):
    """An empty source_id means "not said yet", not "changed" — clearing on
    it would break the just-started case the URI exists for."""
    p = _netradio_player(monkeypatch)
    p._device.source_id = ""

    _run(p._process_device_state())

    assert p._current_track_uri is not None
    published = p.broadcast_media_update.await_args[0][0]
    assert published["title"] == "NRK P3 Musikk"   # still the station


def test_airplay_after_radio_is_reported_as_a_takeover(monkeypatch):
    """Same stickiness suppressed the takeover notice: 'ours' was true for
    ever, so the router never learned the speaker had been taken."""
    p = _netradio_player(monkeypatch)
    p._device.source_id = "airplay:1234@products.bang-olufsen.com"
    p._device.media_artist = "Tame Impala"
    p._device.media_track = "On Track"
    p._latest_action_ts = 0.0        # our last command was long ago

    async def go():
        await p._process_device_state()
        await asyncio.sleep(0)

    _run(go())
    p.notify_router_playback_override.assert_awaited()


def test_track_change_without_a_station_of_ours_still_counts(monkeypatch):
    """Nothing of ours playing — a change really is someone else."""
    p = _netradio_player(monkeypatch)
    p._current_track_uri = None
    p._device.source_id = "spotify:1234@products.bang-olufsen.com"
    p._latest_action_ts = 0.0

    async def go():
        await p._process_device_state()
        await asyncio.sleep(0)

    _run(go())
    p.notify_router_playback_override.assert_awaited()


class _Spk:
    """Stand-in for a pybeoplay device. ``jid`` is the speaker's own id;
    ``primary_jid`` is the id of whatever experience it is part of, which is
    how B&O expresses grouping."""

    def __init__(self, state=None, role=None, primary_jid=None,
                 source=None, source_id=None):
        self.state = state
        self.role = role
        self.primary_jid = primary_jid
        self.source = source
        self.source_id = source_id


def _jid(serial):
    return f"2730.1200322.{serial}@products.bang-olufsen.com"


def _with_speakers(**kw):
    p = BeoplayPlayer()
    p._speakers = {name: {"ip": f"10.0.0.{i+1}", "dev": dev, "name": name.title()}
                   for i, (name, dev) in enumerate(kw.items())}
    return p


# ── Which speaker BeoSound 5 mirrors ──


def test_idle_stays_on_the_last_selected_speaker():
    """Rule 4: nothing playing keeps your pick, so the next thing you start
    lands in the room you chose."""
    p = _with_speakers(stage=_Spk(), kaffi=_Spk())
    p._selected_id = "kaffi"
    assert p._active_serial() == "kaffi"


def test_idle_with_no_selection_falls_back_to_the_default(mock_config):
    mock_config({"beoplay": {"speakers": ["10.0.0.1", "10.0.0.2"],
                             "default_speaker": "10.0.0.1"}})
    p = _with_speakers(stage=_Spk(), kaffi=_Spk())
    p._selected_id = None
    assert p._active_serial() == "stage"


def test_the_only_room_playing_wins_when_nothing_is_picked():
    """With no pick, playback anywhere is mirrored — including a DLNA push
    we had nothing to do with."""
    p = _with_speakers(stage=_Spk(), bokhylle=_Spk("play"))
    p._selected_id = None
    assert p._active_serial() == "bokhylle"


def test_no_saved_pick_leaves_the_selection_unset(mock_config):
    """Seeding the configured default here is what silently broke the wheel
    twice: a pick wins rule 1 outright, so writing one on every boot left
    rules 2-4 unreachable and the system could never follow the room that
    was actually playing."""
    mock_config({"beoplay": {"speakers": ["10.0.0.1", "10.0.0.2"],
                             "default_speaker": "10.0.0.1"}})
    p = _with_speakers(stage=_Spk(), kaffi=_Spk())
    p._state_store = _MemStore()
    p._restore_selection()
    assert p._selected_id is None


def test_a_deliberate_pick_still_survives_restart():
    """The other half of the rule: a real GO-menu choice is remembered."""
    p = _with_speakers(stage=_Spk(), kaffi=_Spk())
    p._state_store = _MemStore()
    p._state_store.data = {"player_id": "kaffi"}
    p._restore_selection()
    assert p._selected_id == "kaffi"


def test_a_pick_for_a_speaker_that_is_gone_is_not_restored():
    p = _with_speakers(stage=_Spk(), kaffi=_Spk())
    p._state_store = _MemStore()
    p._state_store.data = {"player_id": "sold-last-year"}
    p._restore_selection()
    assert p._selected_id is None


def test_after_a_restart_with_no_pick_the_playing_room_takes_the_wheel(mock_config):
    """The live regression: B&O radio started on the speaker itself, with
    nothing ever chosen in the GO menu. Volume and controls have to land on
    the room making sound, not on the configured default."""
    mock_config({"beoplay": {"speakers": ["10.0.0.1", "10.0.0.2"],
                             "default_speaker": "10.0.0.1"}})
    p = _with_speakers(stage=_Spk(), kaffi=_Spk("play"))
    p._state_store = _MemStore()
    p._restore_selection()
    assert p._active_serial() == "kaffi"


def test_group_credits_the_master_not_a_follower():
    """Rule 2: members of one experience share the master's primary_jid and
    report the same music, so a follower must not claim it."""
    p = _with_speakers(
        stage=_Spk(),
        kaffi=_Spk("play", role="listener", primary_jid=_jid("bokhylle")),
        bokhylle=_Spk("play", role="primary", primary_jid=_jid("bokhylle")))
    p._selected_id = None
    assert p._active_serial() == "bokhylle"


def test_group_master_found_without_any_role():
    """role is cleared on stop and is None before the first notification —
    the jid still names the owner, so grouping must not depend on it."""
    p = _with_speakers(
        kaffi=_Spk("play", primary_jid=_jid("bokhylle")),
        bokhylle=_Spk("play", primary_jid=_jid("bokhylle")))
    assert p._active_serial() == "bokhylle"


def test_two_rooms_playing_differently_go_to_the_last_one_controlled():
    """Rule 3. Note both are 'primary' for their own experience, so role
    cannot decide this — only which one you last touched from here."""
    p = _with_speakers(
        kaffi=_Spk("play", role="primary", primary_jid=_jid("kaffi")),
        bokhylle=_Spk("play", role="primary", primary_jid=_jid("bokhylle")))
    p._controlled_at = {"bokhylle": 10.0, "kaffi": 20.0}
    assert p._active_serial() == "kaffi"
    p._controlled_at["bokhylle"] = 30.0
    assert p._active_serial() == "bokhylle"


def test_two_rooms_untouched_are_resolved_deterministically(mock_config):
    """Never probe order: _speakers is filled by a concurrent gather, so
    without config ordering this would differ between boots."""
    mock_config({"beoplay": {"speakers": ["10.0.0.1", "10.0.0.2"]}})
    p = _with_speakers(kaffi=_Spk("play", primary_jid=_jid("kaffi")),
                       stage=_Spk("play", primary_jid=_jid("stage")))
    p._speakers["kaffi"]["ip"] = "10.0.0.2"
    p._speakers["stage"]["ip"] = "10.0.0.1"
    p._controlled_at = {}
    assert p._active_serial() == "stage"


def test_a_pick_keeps_control_for_as_long_as_it_stands():
    """A GO-menu pick is a deliberate statement, not a hint that decays:
    the picked room keeps the wheel and the screen even while another room
    plays, until another room is picked. It used to expire after 60s, and
    control then slid over to whatever was audible — a speaker alarm in
    the kitchen was enough to take the wheel away from the room you were
    sitting in."""
    import players.beoplay as bp
    p = _with_speakers(stage=_Spk("play", primary_jid=_jid("stage")),
                       kaffi=_Spk())
    p._selected_id = "kaffi"
    p._controlled_at = {"kaffi": bp.time.monotonic() - 3600}
    assert p._active_serial() == "kaffi"

    # Picking the other room moves control there, and nowhere else does.
    p._selected_id = "stage"
    assert p._active_serial() == "stage"


def test_selection_never_survives_the_speaker_disappearing():
    p = _with_speakers(stage=_Spk())
    p._selected_id = "gone-from-network"
    assert p._active_serial() == "stage"


# ── Ignored sources (the TV on a speaker that also plays music) ──


def test_an_ignored_source_does_not_count_as_playing():
    p = _with_speakers(stage=_Spk("play", source="Apple TV",
                                  source_id="HDMI_A:4541.1.33092911@x"),
                       kaffi=_Spk("play", primary_jid=_jid("kaffi")))
    p._ignored = frozenset({"hdmi_a"})
    assert p._active_serial() == "kaffi"


def test_the_name_apple_tv_alone_must_not_silence_music():
    """Beosound Stage names *two* sources "Apple TV": the real one on
    HDMI_A, and the music slot Music Assistant plays through. Matching the
    name would hide the music."""
    p = _with_speakers(stage=_Spk("play", source="Apple TV",
                                  source_id="music:4541.1.33092911@x"))
    p._ignored = frozenset({"hdmi_a", "tv"})
    assert p._active_serial() == "stage"


def test_matching_is_exact_never_substring():
    p = _with_speakers(stage=_Spk())
    p._ignored = frozenset({"tv"})
    assert p._is_ignored(_Spk(source_id="TV:4541.1.33092911@x")) is True
    assert p._is_ignored(_Spk(source="Apple TV",
                              source_id="music:4541.1.33092911@x")) is False
    assert p._is_ignored(_Spk(source_id="HDMI_A:4541.1.33092911@x")) is False


def test_matching_is_case_insensitive_across_name_and_id():
    p = _with_speakers(stage=_Spk())
    p._ignored = frozenset({"apple tv"})
    assert p._is_ignored(_Spk(source="APPLE TV")) is True
    p._ignored = frozenset({"hdmi_a"})
    assert p._is_ignored(_Spk(source_id="hdmi_a:4541.1.1@x")) is True


def test_no_ignore_list_ignores_nothing():
    p = _with_speakers(stage=_Spk())
    p._ignored = frozenset()
    assert p._is_ignored(_Spk(source="Apple TV", source_id="HDMI_A:x@y")) is False


# ── Power follows the room the wheel drives ──
#
# Power is a property of the speaker, exactly like volume, so it goes to
# the room being listened to rather than a config-pinned IP that is wrong
# the moment you listen somewhere else.

class _PwrSpk(_Spk):
    def __init__(self, state=None, source=None, source_id=None,
                 live_source=None, live_name=None, unreachable=False):
        super().__init__(state=state, source=source, source_id=source_id)
        self.async_turn_on = AsyncMock()
        self.async_standby = AsyncMock()
        if unreachable:
            self.async_get_active_sources = AsyncMock(
                side_effect=RuntimeError("no answer"))
        else:
            self.async_get_active_sources = AsyncMock(return_value={
                "primaryExperience": {"source": {
                    "id": live_source or "",
                    "friendlyName": live_name or ""}}})


def test_standby_powers_off_the_room_being_driven():
    p = _with_speakers(stage=_PwrSpk(), kaffi=_PwrSpk())
    p._selected_id = "kaffi"
    resp = _run(p._handle_standby(_req({"on": False})))
    assert resp.status == 200
    p._speakers["kaffi"]["dev"].async_standby.assert_awaited_once()
    # The room you are not listening to is not touched.
    p._speakers["stage"]["dev"].async_standby.assert_not_awaited()


def test_standby_refuses_a_speaker_playing_the_television():
    """The live hazard: a Beosound Stage on HDMI reports itself stopped —
    that is what ignore_sources is for — so auto-standby thinks nothing is
    playing. Following the active room blindly would cut the TV."""
    p = _with_speakers(stage=_PwrSpk(state="play", source="Apple TV",
                                     source_id="HDMI_A:4541.1.33092911@x"))
    p._ignored = frozenset({"hdmi_a"})
    p._selected_id = "stage"
    resp = _run(p._handle_standby(_req({"on": False})))
    assert resp.status == 200
    assert resp.text and '"skipped"' in resp.text
    p._speakers["stage"]["dev"].async_standby.assert_not_awaited()


def test_powering_on_is_allowed_even_on_an_ignored_source():
    """Only taking power away is refused — waking a speaker harms nothing,
    and the wheel is meant to work as a TV remote."""
    p = _with_speakers(stage=_PwrSpk(source_id="HDMI_A:4541.1.33092911@x"))
    p._ignored = frozenset({"hdmi_a"})
    p._selected_id = "stage"
    assert _run(p._handle_standby(_req({"on": True}))).status == 200
    p._speakers["stage"]["dev"].async_turn_on.assert_awaited_once()


def test_standby_refuses_when_only_the_speaker_knows_it_is_on_tv():
    """The dangerous gap: source_id is filled by the notification stream,
    so a speaker already on HDMI when the service started carries nothing
    in cache. Asking the speaker itself is what closes it."""
    p = _with_speakers(stage=_PwrSpk(
        live_source="HDMI_A:4541.1200463.33092911@products.bang-olufsen.com",
        live_name="Apple TV"))
    p._ignored = frozenset({"hdmi_a"})
    p._selected_id = "stage"
    assert p._is_ignored(p._speakers["stage"]["dev"]) is False   # cache says nothing
    resp = _run(p._handle_standby(_req({"on": False})))
    assert '"skipped"' in resp.text
    p._speakers["stage"]["dev"].async_standby.assert_not_awaited()


def test_a_speaker_that_cannot_be_asked_keeps_its_power():
    p = _with_speakers(stage=_PwrSpk(unreachable=True))
    p._ignored = frozenset({"hdmi_a"})
    p._selected_id = "stage"
    resp = _run(p._handle_standby(_req({"on": False})))
    assert '"skipped"' in resp.text
    p._speakers["stage"]["dev"].async_standby.assert_not_awaited()


def test_a_speaker_that_cannot_be_asked_is_still_stopped():
    """The opposite default to power, deliberately: pressing OFF must not
    be defeated by a network blip on a read, and a stop we could not send
    fails by itself anyway."""
    p = _with_speakers(stage=_PwrSpk(unreachable=True))
    p._ignored = frozenset({"hdmi_a"})
    p._selected_id = "stage"
    dev = p._speakers["stage"]["dev"]
    dev.async_stop = AsyncMock()

    assert _run(p.stop()) is True
    dev.async_stop.assert_awaited_once()


def test_a_speaker_playing_our_own_music_still_powers_off():
    """The guard must not become a blanket refusal — ordinary standby is
    the whole point of the endpoint."""
    p = _with_speakers(kaffi=_PwrSpk(live_source="beoradio:1234@x",
                                     live_name="B&O Radio"))
    p._ignored = frozenset({"hdmi_a", "tv"})
    p._selected_id = "kaffi"
    assert _run(p._handle_standby(_req({"on": False}))).status == 200
    p._speakers["kaffi"]["dev"].async_standby.assert_awaited_once()


def test_stop_refuses_a_speaker_playing_the_television():
    """Auto-standby reads an ignored source as "nothing playing" — that is
    what keeps a film from holding our screen on — and then sent the
    speaker a stop. Blanking our own screen is the intended half."""
    p = _with_speakers(stage=_PwrSpk(
        live_source="HDMI_A:4541.1200463.33092911@products.bang-olufsen.com",
        live_name="Apple TV"))
    p._ignored = frozenset({"hdmi_a"})
    p._selected_id = "stage"
    dev = p._speakers["stage"]["dev"]
    dev.async_stop = AsyncMock()

    assert _run(p.stop()) is True
    dev.async_stop.assert_not_awaited()


def test_stop_still_stops_our_own_radio():
    p = _with_speakers(kaffi=_PwrSpk(live_source="beoradio:1234@x"))
    p._ignored = frozenset({"hdmi_a", "tv"})
    p._selected_id = "kaffi"
    dev = p._speakers["kaffi"]["dev"]
    dev.async_stop = AsyncMock()

    assert _run(p.stop()) is True
    dev.async_stop.assert_awaited_once()


def test_standby_rejects_a_body_without_a_boolean():
    p = _with_speakers(stage=_PwrSpk())
    p._selected_id = "stage"
    assert _run(p._handle_standby(_req({}))).status == 400
    assert _run(p._handle_standby(_req({"on": "yes"}))).status == 400


def test_standby_with_no_speaker_is_a_conflict():
    p = _with_speakers()
    assert _run(p._handle_standby(_req({"on": False}))).status == 409


# ── Volume scales against each speaker's own ceiling ──
#
# B&O speakers carry their own maximum — Beosound Stage 50, the CA17s 40 —
# and a level past it just clips. Scaling every speaker against one shared
# number wasted most of the wheel: at max 100 the top half did nothing on
# Stage and the top 60% nothing on the others.

class _VolSpk(_Spk):
    def __init__(self, max_volume=None, volume=None):
        super().__init__()
        self.max_volume = max_volume
        self.volume = volume


def test_full_wheel_reaches_the_speakers_own_maximum():
    p = BeoplayPlayer()
    stage, kaffi = _VolSpk(0.50), _VolSpk(0.40)
    assert p._to_speaker_level(stage, 100) == pytest.approx(0.50)
    assert p._to_speaker_level(kaffi, 100) == pytest.approx(0.40)
    # ...and half the wheel is half of each speaker's range, not a shared one
    assert p._to_speaker_level(stage, 50) == pytest.approx(0.25)
    assert p._to_speaker_level(kaffi, 50) == pytest.approx(0.20)


def test_reported_volume_is_a_percentage_of_that_range():
    """Level 16 on Stage is 32% of its usable range — reporting the raw 16
    made the arc read half of what you were hearing."""
    p = BeoplayPlayer()
    assert p._to_percent(_VolSpk(0.50, 0.16)) == 32
    assert p._to_percent(_VolSpk(0.40, 0.16)) == 40


def test_volume_is_clamped_to_the_wheel_range():
    p = BeoplayPlayer()
    stage = _VolSpk(0.50)
    assert p._to_speaker_level(stage, 140) == pytest.approx(0.50)
    assert p._to_speaker_level(stage, -20) == pytest.approx(0.0)


def test_unknown_range_is_left_unscaled():
    """max_volume is None until the first volume notification; scaling by
    zero would silence the speaker, so treat it as no ceiling."""
    p = BeoplayPlayer()
    assert p._to_speaker_level(_VolSpk(None), 100) == pytest.approx(1.0)
    assert p._to_percent(_VolSpk(None, 0.42)) == 42


def test_no_volume_reported_yet_is_not_zero():
    p = BeoplayPlayer()
    assert p._to_percent(_VolSpk(0.50, None)) is None


# ── Where a new play lands ────────────────────────────────────────
# The GO-menu pick is control-only for volume and transport, but it must
# decide where a *fresh* station starts. Live: a speaker alarm had the
# kitchen playing, so `_active_serial()` rule 2 handed it that room and
# the station started there instead of in the room just picked — which
# also made the wheel look broken, since it followed the audible room.


@pytest.fixture
def two_rooms():
    p = BeoplayPlayer()
    kitchen, stage = FakeBeoPlay(), FakeBeoPlay()
    kitchen.state = "play"          # already playing, e.g. a speaker alarm
    stage.state = "stop"
    p._speakers = {
        "28726453": {"ip": "10.0.0.2", "dev": kitchen, "name": "Kaffi"},
        "33092911": {"ip": "10.0.0.1", "dev": stage, "name": "Stage"},
    }
    return p, kitchen, stage


def test_a_new_station_starts_in_the_picked_room(two_rooms):
    p, kitchen, stage = two_rooms
    p._selected_id = "33092911"     # picked Stage in the GO menu
    assert _run(p.play(url=f"{NETRADIO_URL_PREFIX}s9", radio=True)) is True
    stage.async_play_beoradio_station.assert_awaited_once()
    kitchen.async_play_beoradio_station.assert_not_awaited()


def test_the_picked_room_becomes_the_controlled_one(two_rooms):
    """Volume and transport follow playback afterwards — otherwise the
    wheel would keep addressing the room the alarm woke."""
    p, _, _ = two_rooms
    p._selected_id = "33092911"
    _run(p.play(url=f"{NETRADIO_URL_PREFIX}s9", radio=True))
    assert p._active_serial() == "33092911"


def test_without_a_pick_a_new_station_follows_what_is_audible(two_rooms):
    p, kitchen, stage = two_rooms
    p._selected_id = None
    assert _run(p.play(url=f"{NETRADIO_URL_PREFIX}s9", radio=True)) is True
    kitchen.async_play_beoradio_station.assert_awaited_once()
    stage.async_play_beoradio_station.assert_not_awaited()


def test_play_without_any_speaker_fails_cleanly(two_rooms):
    p, _, _ = two_rooms
    p._speakers = {}
    p._selected_id = None
    assert _run(p.play(url=f"{NETRADIO_URL_PREFIX}s9", radio=True)) is False


# ── Group volume ──────────────────────────────────────────────────
# Joining on B&O shares a source, not a volume. The wheel moved only the
# room it was aimed at, so joining Kaffi to Stage from the speaker itself
# left Kaffi stuck at whatever level it happened to be on.
#
# Levels here are pybeoplay's own: a fraction of the speaker's range,
# where the range differs per model (Stage 0.50, the CA17s 0.40).


class _GroupSpk(_Spk):
    """A _Spk carrying a volume and recording what it was set to."""

    def __init__(self, volume=None, max_volume=0.50, **kw):
        super().__init__(**kw)
        self.volume = volume
        self.max_volume = max_volume
        self.async_set_volume = AsyncMock()

    @property
    def set_level(self):
        return self.async_set_volume.call_args.args[0]


def test_group_volume_scales_every_member():
    """Stage 28% → 30% is +7%; Kaffi's 22% follows to ~23.6%, so the trim
    between the rooms survives instead of being levelled."""
    stage = _GroupSpk(volume=0.14, state="play", primary_jid=_jid("stage"))
    kaffi = _GroupSpk(volume=0.11, state="play", primary_jid=_jid("stage"))
    p = _with_speakers(stage=stage, kaffi=kaffi)
    p._selected_id = "stage"

    _run(p._apply_volume(stage, 30.0))
    assert stage.set_level == pytest.approx(0.15)                  # 30% of 0.50
    assert kaffi.set_level == pytest.approx(0.50 * 0.22 * 30 / 28, rel=1e-2)


def test_group_volume_respects_each_speakers_own_ceiling():
    """Stage tops out at 0.50, the CA17s at 0.40 — each member is sent a
    fraction of its own range, not one shared number."""
    stage = _GroupSpk(volume=0.25, max_volume=0.50, state="play",
                      primary_jid=_jid("stage"))
    kaffi = _GroupSpk(volume=0.16, max_volume=0.40, state="play",
                      primary_jid=_jid("stage"))
    p = _with_speakers(stage=stage, kaffi=kaffi)
    p._selected_id = "stage"

    _run(p._apply_volume(stage, 60.0))          # stage 50% → 60%, ratio 1.2
    assert stage.set_level == pytest.approx(0.30)                  # 60% of 0.50
    assert kaffi.set_level == pytest.approx(0.40 * 0.48, rel=1e-2)  # 40% → 48%


def test_a_room_outside_the_experience_is_left_alone():
    stage = _GroupSpk(volume=0.14, state="play", primary_jid=_jid("stage"))
    kaffi = _GroupSpk(volume=0.11, state="play", primary_jid=_jid("stage"))
    bokhylle = _GroupSpk(volume=0.18, state="stop")
    p = _with_speakers(stage=stage, kaffi=kaffi, bokhylle=bokhylle)
    p._selected_id = "stage"

    _run(p._apply_volume(stage, 30.0))
    bokhylle.async_set_volume.assert_not_awaited()


def test_a_solo_speaker_is_just_set():
    stage = _GroupSpk(volume=0.14, state="play")
    p = _with_speakers(stage=stage)
    p._selected_id = "stage"
    _run(p._apply_volume(stage, 40.0))
    assert stage.set_level == pytest.approx(0.20)


def test_a_muted_target_levels_the_group_rather_than_dividing_by_zero():
    stage = _GroupSpk(volume=0.0, state="play", primary_jid=_jid("stage"))
    kaffi = _GroupSpk(volume=0.11, state="play", primary_jid=_jid("stage"))
    p = _with_speakers(stage=stage, kaffi=kaffi)
    p._selected_id = "stage"

    _run(p._apply_volume(stage, 20.0))
    assert stage.set_level == pytest.approx(0.10)
    assert kaffi.set_level == pytest.approx(0.10)


def test_one_unreachable_member_does_not_sink_the_others():
    stage = _GroupSpk(volume=0.14, state="play", primary_jid=_jid("stage"))
    kaffi = _GroupSpk(volume=0.11, state="play", primary_jid=_jid("stage"))
    bokhylle = _GroupSpk(volume=0.15, state="play", primary_jid=_jid("stage"))
    kaffi.async_set_volume = AsyncMock(side_effect=OSError("unreachable"))
    p = _with_speakers(stage=stage, kaffi=kaffi, bokhylle=bokhylle)
    p._selected_id = "stage"

    _run(p._apply_volume(stage, 30.0))          # must not raise
    assert bokhylle.async_set_volume.await_count == 1


# ── Naming the room the wheel drives ──
#
# With B&O speakers configured the router always routes the wheel through
# this player, and it ignores the MA player's volume reports as coming
# from a bystander. That leaves this player as the only thing that can
# tell the router WHICH room the wheel is on — and when it reported a
# bare number, the volume overlay sat on config's volume.output_name for
# ever, labelling a room the wheel had not driven since boot.


def test_volume_report_names_the_mirrored_room():
    """The speaker's own notifications carry the room name, so the volume
    overlay follows the mirrored room instead of the configured default."""
    stage, kaffi = _Spk(), _Spk()
    kaffi.volume = 0.42
    p = _with_speakers(stage=stage, kaffi=kaffi)
    p._selected_id = "kaffi"
    p.report_volume_to_router = AsyncMock()
    spawned = []
    p._spawn = lambda coro, name=None: spawned.append(coro)

    async def run():
        await p._process_device_state("kaffi")
        for coro in spawned:
            await coro

    _run(run())
    p.report_volume_to_router.assert_awaited_once_with(42, "Kaffi")


def test_a_bystander_room_reports_nothing():
    """Only the mirrored room publishes — otherwise the rooms fight over
    the overlay's label as well as over the screen."""
    stage, kaffi = _Spk(), _Spk()
    p = _with_speakers(stage=stage, kaffi=kaffi)
    p._selected_id = "kaffi"
    p.report_volume_to_router = AsyncMock()
    p._spawn = lambda coro, name=None: coro.close()

    _run(p._process_device_state("stage"))
    p.report_volume_to_router.assert_not_awaited()


def test_selecting_a_room_relabels_the_overlay_at_once():
    """A silent speaker sends no notification, so picking it in the GO
    menu has to push the label itself — or the overlay keeps naming the
    room you just left until something happens to make a sound."""
    stage, kaffi = _Spk(), _Spk()
    kaffi.volume = 0.31
    p = _with_speakers(stage=stage, kaffi=kaffi)
    p._selected_id = "stage"
    p._state_store = MagicMock()
    p.report_volume_to_router = AsyncMock()
    spawned = []
    p._spawn = lambda coro, name=None: spawned.append(coro)

    class _Req:
        async def json(self):
            return {"id": "kaffi"}

    async def run():
        await p._handle_select_target(_Req())
        for coro in spawned:
            await coro

    _run(run())
    p.report_volume_to_router.assert_awaited_once_with(31, "Kaffi")


def test_status_names_the_room_for_the_routers_startup_read():
    """The router pulls this on its own restart. The player only ever
    volunteers the name alongside a volume report, and a silent speaker
    sends none — so without it in the status a router restart would drop
    the overlay back to config's volume.output_name."""
    p = _with_speakers(stage=_Spk(), kaffi=_Spk())
    p._selected_id = "kaffi"
    assert _run(p.get_status())["output_name"] == "Kaffi"
