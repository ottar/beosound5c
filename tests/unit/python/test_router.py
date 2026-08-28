"""Tests for EventRouter: canvas generation, media handling."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

SERVICES_DIR = Path(__file__).resolve().parents[3] / "services"
sys.path.insert(0, str(SERVICES_DIR))


def make_router():
    """Create an EventRouter with mocked dependencies (no I/O)."""
    def fake_cfg(*keys, default=None):
        return default

    with patch("lib.config.cfg", side_effect=fake_cfg), \
         patch("lib.transport.Transport"), \
         patch("lib.volume_adapters.create_volume_adapter"), \
         patch("lib.volume_adapters.infer_volume_type", return_value="sonos"), \
         patch("lib.lydbro.LydbroHandler"):
        import importlib
        if "router" in sys.modules:
            import router as router_mod
            with patch.object(router_mod, "router_instance", MagicMock()):
                router = router_mod.EventRouter()
        else:
            import router as router_mod
            router = router_mod.EventRouter()
    return router


class TestCanvasGeneration:
    """Canvas injection uses a generation counter to prevent stale injection."""

    def test_generation_starts_at_zero(self):
        router = make_router()
        assert router._canvas_generation == 0

    def test_inject_canvas_bails_on_stale_generation(self):
        """If generation changed during fetch, canvas is not injected."""
        router = make_router()
        router._session = MagicMock()

        async def run():
            # Set up media state
            router.media._state = {"title": "Song", "artist": "Art", "canvas_url": ""}

            # Mock HTTP calls: player track_uri + spotify canvas
            track_resp = MagicMock()
            track_resp.status = 200
            track_resp.json = AsyncMock(return_value={"track_uri": "spotify:track:01RdEXps15f3VmQMV6OuTM"})
            track_resp.__aenter__ = AsyncMock(return_value=track_resp)
            track_resp.__aexit__ = AsyncMock(return_value=False)

            canvas_resp = MagicMock()
            canvas_resp.status = 200
            canvas_resp.json = AsyncMock(return_value={"canvas_url": "https://canvas.mp4"})
            canvas_resp.__aenter__ = AsyncMock(return_value=canvas_resp)
            canvas_resp.__aexit__ = AsyncMock(return_value=False)

            call_count = [0]
            def mock_get(url, **kwargs):
                call_count[0] += 1
                if "track_uri" in url:
                    return track_resp
                return canvas_resp

            router._session.get = mock_get

            # Inject with generation 1, but advance to 2 before it finishes
            router._canvas_generation = 2
            await router._inject_canvas({"title": "Song"}, generation=1)

            # Canvas should NOT have been applied
            assert router.media._state["canvas_url"] == ""

        asyncio.run(run())

    def test_inject_canvas_succeeds_on_matching_generation(self):
        """If generation matches, canvas is injected into media state."""
        router = make_router()
        router._session = MagicMock()

        async def run():
            router.media._state = {"title": "Song", "artist": "Art", "canvas_url": ""}
            router.media.push_media = AsyncMock()

            track_resp = MagicMock()
            track_resp.status = 200
            track_resp.json = AsyncMock(return_value={"track_uri": "spotify:track:01RdEXps15f3VmQMV6OuTM"})
            track_resp.__aenter__ = AsyncMock(return_value=track_resp)
            track_resp.__aexit__ = AsyncMock(return_value=False)

            canvas_resp = MagicMock()
            canvas_resp.status = 200
            canvas_resp.json = AsyncMock(return_value={"canvas_url": "https://canvas.mp4"})
            canvas_resp.__aenter__ = AsyncMock(return_value=canvas_resp)
            canvas_resp.__aexit__ = AsyncMock(return_value=False)

            def mock_get(url, **kwargs):
                if "track_uri" in url:
                    return track_resp
                return canvas_resp

            router._session.get = mock_get

            # Same generation — should succeed
            router._canvas_generation = 5
            await router._inject_canvas({"title": "Song"}, generation=5)

            assert router.media._state["canvas_url"] == "https://canvas.mp4"
            router.media.push_media.assert_called_once()

        asyncio.run(run())


class TestVolumeReportCooldown:
    """Player-reported volume races with local wheel-driven commands.

    The Sonos monitor polls the speaker every 500ms and reports the
    hardware-read volume back to the router. Mid-transition reads race
    with the target set by set_volume(), which flickers the UI arc
    between old and new values as the user turns the wheel.

    Fix: after a local set_volume(), ignore player-reported volume for
    a short cooldown so the mid-transition read doesn't feed back into
    the UI broadcast.
    """

    def _attach_adapter(self, router, max_volume=100):
        """Attach a mock adapter with the given hw max — default 100
        makes UI↔hw scaling a no-op so pre-scaling tests still read
        naturally."""
        router._volume = MagicMock()
        router._volume._max_volume = max_volume
        router._volume.set_volume = AsyncMock()
        router._volume.is_on_cached = MagicMock(return_value=True)
        return router._volume

    def test_report_suppressed_within_cooldown(self):
        router = make_router()
        router._accept_player_volume = True
        router.media.broadcast = AsyncMock()
        self._attach_adapter(router)

        async def run():
            # User wheels volume up to 50 (UI scale).
            await router.set_volume(50)
            await asyncio.sleep(0.01)
            broadcast_calls_after_set = router.media.broadcast.await_count

            # Player monitor polls mid-transition and reports hw 47.
            # With max_volume=100 this is UI 47 — which differs from
            # the router's 50 and would flicker the UI if not
            # suppressed by the cooldown.
            await router.report_volume(47)

            assert router.volume == 50, (
                f"router.volume should stay 50, got {router.volume}")
            assert router.media.broadcast.await_count == broadcast_calls_after_set

        asyncio.run(run())

    def test_report_accepted_after_cooldown(self):
        router = make_router()
        router._accept_player_volume = True
        router.media.broadcast = AsyncMock()
        self._attach_adapter(router)

        async def run():
            # Simulate a local set_volume long ago.
            router._last_local_volume_set = 0.0
            router.volume = 40

            # Player reports a real external change (e.g. Sonos app).
            await router.report_volume(55)
            assert router.volume == 55
            router.media.broadcast.assert_awaited()

        asyncio.run(run())

    def test_report_dedup_same_value(self):
        """A report that matches current volume is a no-op (no broadcast)."""
        router = make_router()
        router._accept_player_volume = True
        router._last_local_volume_set = 0.0  # no cooldown
        router.volume = 42
        router.media.broadcast = AsyncMock()
        self._attach_adapter(router)

        async def run():
            await router.report_volume(42)
            router.media.broadcast.assert_not_awaited()

        asyncio.run(run())


class TestVolumeOutputName:
    """Player-reported output name follows the wheel's real target.

    The MA player reports which speaker/group the master volume drives
    ("Beosound Stage", "Bokhylle +1"). The router must adopt the name and
    push it to the UI overlay even when the volume value itself is
    deduped or inside the local-set cooldown — otherwise a PLAY ON
    target switch leaves the overlay naming the old speaker.
    """

    def _make_router(self):
        router = make_router()
        router._accept_player_volume = True
        router._volume = MagicMock()
        router._volume._max_volume = 100
        router._volume.set_volume = AsyncMock()
        router._volume.is_on_cached = MagicMock(return_value=True)
        router.media.broadcast = AsyncMock()
        return router

    def test_name_change_broadcast_despite_volume_dedup(self):
        router = self._make_router()
        router._last_local_volume_set = 0.0
        router.volume = 42
        router.output_device = "Beoplay M3"

        async def run():
            await router.report_volume(42, "Beosound Stage")
            assert router.output_device == "Beosound Stage"
            router.media.broadcast.assert_awaited_once()
            event, payload = router.media.broadcast.await_args.args
            assert event == "volume_update"
            assert payload["output_device"] == "Beosound Stage"

        asyncio.run(run())

    def test_name_change_broadcast_despite_cooldown(self):
        router = self._make_router()
        router.output_device = "Beosound Stage"

        async def run():
            await router.set_volume(50)
            router.media.broadcast.reset_mock()
            # Mid-cooldown report: volume value must be suppressed but
            # the group-size change ("+1") must still reach the UI.
            await router.report_volume(47, "Beosound Stage +1")
            assert router.volume == 50
            assert router.output_device == "Beosound Stage +1"
            router.media.broadcast.assert_awaited_once()

        asyncio.run(run())

    def test_report_without_name_keeps_configured_output(self):
        router = self._make_router()
        router._last_local_volume_set = 0.0
        router.volume = 40
        router.output_device = "Beoplay M3"

        async def run():
            await router.report_volume(55)
            assert router.output_device == "Beoplay M3"
            payload = router.media.broadcast.await_args.args[1]
            assert payload == {"volume": 55, "output_device": "Beoplay M3"}

        asyncio.run(run())

    def test_same_name_same_volume_no_broadcast(self):
        router = self._make_router()
        router._last_local_volume_set = 0.0
        router.volume = 42
        router.output_device = "Beosound Stage"

        async def run():
            await router.report_volume(42, "Beosound Stage")
            router.media.broadcast.assert_not_awaited()

        asyncio.run(run())


class TestVolumeScaling:
    """UI 0–100 ↔ hardware 0–max_volume scaling.

    Office's PowerLink/BeoLab 8000 runs with max_volume=65 out of a
    PC2 range of 0–127. Before scaling, wheel positions above UI 65
    were clipped to the cap (dead zone) and mid-positions like UI 50
    felt unnaturally quiet because they sat at only 39% of the PC2
    scale. After scaling, the full UI wheel maps linearly onto
    0..max_volume, giving the user the whole range plus a safety cap.
    """

    def _make_router_with_adapter(self, max_volume):
        router = make_router()
        router._volume = MagicMock()
        router._volume._max_volume = max_volume
        router._volume.set_volume = AsyncMock()
        router._volume.is_on_cached = MagicMock(return_value=True)
        router.media.broadcast = AsyncMock()
        return router

    def test_set_volume_scales_ui_to_hw(self):
        """UI 50% with max_volume=70 must send hw 35 to the adapter."""
        router = self._make_router_with_adapter(max_volume=70)

        async def run():
            await router.set_volume(50)
            await asyncio.sleep(0.01)
            router._volume.set_volume.assert_awaited_once()
            hw_value = router._volume.set_volume.await_args.args[0]
            assert hw_value == 35.0, (
                f"UI 50 with max 70 should send hw 35, got {hw_value}")
            # self.volume stays in UI scale
            assert router.volume == 50

        asyncio.run(run())

    def test_set_volume_ui_100_hits_max(self):
        """UI 100% always lands exactly at the configured hw max."""
        router = self._make_router_with_adapter(max_volume=70)

        async def run():
            await router.set_volume(100)
            await asyncio.sleep(0.01)
            hw_value = router._volume.set_volume.await_args.args[0]
            assert hw_value == 70.0

        asyncio.run(run())

    def test_report_volume_unscales_hw_to_ui(self):
        """Player reports in hw scale; router stores in UI scale."""
        router = self._make_router_with_adapter(max_volume=70)
        router._accept_player_volume = True
        router._last_local_volume_set = 0.0  # no cooldown
        router.volume = 0

        async def run():
            # Player reports hw 35 (half of max 70).
            await router.report_volume(35)
            # Should register as UI 50.
            assert router.volume == 50.0, (
                f"hw 35 with max 70 should become UI 50, got {router.volume}")

        asyncio.run(run())

    def test_scaling_roundtrip(self):
        """set→report cycle must not drift the stored UI volume."""
        router = self._make_router_with_adapter(max_volume=70)
        router._accept_player_volume = True
        router._last_local_volume_set = 0.0

        async def run():
            # Router commanded UI 42; adapter got a hw value.
            await router.set_volume(42)
            await asyncio.sleep(0.01)
            hw = router._volume.set_volume.await_args.args[0]
            # Player reads hw back from speaker and reports it.
            await router.report_volume(hw)
            # UI value rounds back to 42.
            assert round(router.volume) == 42

        asyncio.run(run())


class TestSpawnIntegration:
    """_spawn is used throughout route_event — verify it tracks tasks."""

    def test_spawn_in_event_routing(self):
        router = make_router()

        async def run():
            # Verify the tracking set exists and is empty
            assert len(router._background_tasks) == 0

            # Spawn a task and verify it's tracked
            task = router._spawn(asyncio.sleep(0.01), name="test")
            assert len(router._background_tasks) == 1
            await task
            # After completion, auto-removed
            assert len(router._background_tasks) == 0

        asyncio.run(run())


class TestVolumeAdapterFollowsActiveSource:
    """Music Assistant and Beotone reach the same speaker's volume by
    different routes and can now both be running, so the wheel and the
    players' own reports have to follow whichever source is playing."""

    @staticmethod
    def _router_with_two_adapters():
        router = make_router()
        ma, beotone = MagicMock(name="ma"), MagicMock(name="beotone")
        ma._max_volume = beotone._max_volume = 70
        router._volume = ma
        router._volume_adapters = {"music_assistant": ma, "beotone": beotone}
        router._accept_player_volume = True
        return router, ma, beotone

    @staticmethod
    def _activate(router, source_id):
        src = router.registry.create_from_config(source_id, set())
        src._state = "playing"
        router.registry._active_id = source_id
        return src

    def test_default_adapter_when_nothing_is_active(self):
        router, ma, _ = self._router_with_two_adapters()
        assert router._active_volume_adapter() is ma

    def test_active_source_selects_its_own_adapter(self):
        router, _, beotone = self._router_with_two_adapters()
        self._activate(router, "beotone")
        assert router._active_volume_adapter() is beotone

    def test_source_without_an_adapter_keeps_the_default(self):
        # Radio/CD play through the default player, so they keep its adapter.
        router, ma, _ = self._router_with_two_adapters()
        self._activate(router, "radio")
        assert router._active_volume_adapter() is ma

    def test_idle_players_report_is_rejected(self):
        # Beotone keeps reporting its own speaker volume while MA plays;
        # accepting it would drag the arc to the wrong backend's value.
        router, _, _ = self._router_with_two_adapters()
        self._activate(router, "music_assistant")
        assert router._accepts_volume_from("music_assistant") is True
        assert router._accepts_volume_from("beotone") is False

    def test_report_follows_the_switch(self):
        router, _, _ = self._router_with_two_adapters()
        self._activate(router, "beotone")
        assert router._accepts_volume_from("beotone") is True
        assert router._accepts_volume_from("music_assistant") is False

    def test_unnamed_report_falls_back_to_the_startup_match(self):
        """Single-player backends never stamp a player_id — they must keep
        the old adapter/player-type gate rather than being dropped."""
        router, _, _ = self._router_with_two_adapters()
        router._accept_player_volume = True
        assert router._accepts_volume_from(None) is True
        router._accept_player_volume = False
        assert router._accepts_volume_from(None) is False

    def test_unknown_player_falls_back_to_the_startup_match(self):
        router, _, _ = self._router_with_two_adapters()
        router._accept_player_volume = False
        assert router._accepts_volume_from("sonos") is False

    def test_wheel_drives_the_active_backend(self):
        router, ma, beotone = self._router_with_two_adapters()
        beotone.is_on_cached = MagicMock(return_value=True)
        beotone.set_volume = AsyncMock()
        ma.set_volume = AsyncMock()
        self._activate(router, "beotone")
        router._spawn = MagicMock()
        asyncio.run(router.set_volume(42, broadcast=False))
        beotone.set_volume.assert_awaited()
        ma.set_volume.assert_not_awaited()


class TestIsPlayerActiveReflectsTheSpeakers:
    """Auto-standby blanks the screen and cuts power when this says no, so
    it has to answer for the speakers rather than for whichever source the
    registry happens to hold."""

    @staticmethod
    def _router_with(state_playing, network_playing):
        router = make_router()
        router._session = MagicMock()

        def get(url, **kw):
            resp = MagicMock()
            resp.status = 200
            if url.endswith("/network"):
                resp.json = AsyncMock(return_value=[
                    {"id": "a", "state": "playing" if network_playing else "stopped"},
                    {"id": "b", "state": "stopped"},
                ])
            else:
                resp.json = AsyncMock(return_value={
                    "state": "playing" if state_playing else "stopped"})
            resp.__aenter__ = AsyncMock(return_value=resp)
            resp.__aexit__ = AsyncMock(return_value=False)
            return resp

        router._session.get = MagicMock(side_effect=get)
        return router

    def test_active_players_playback_counts(self):
        assert asyncio.run(self._router_with(True, False)._is_player_active())

    def test_a_speaker_playing_counts_even_with_no_active_source(self):
        """Radio started from the B&O app, or our own source dropped: the
        default player says 'stopped' while the speakers are in use."""
        assert asyncio.run(self._router_with(False, True)._is_player_active())

    def test_all_quiet_is_quiet(self):
        assert not asyncio.run(self._router_with(False, False)._is_player_active())

    def test_unreachable_speaker_service_is_not_fatal(self):
        router = make_router()
        router._session = MagicMock()
        router._session.get = MagicMock(side_effect=RuntimeError("down"))
        assert not asyncio.run(router._is_player_active())


class TestSpeakerVolumeAlwaysGoesToTheSpeaker:
    """Volume is a property of the speaker, not of whatever streams to it.
    With B&O speakers configured, the wheel therefore always drives the
    speaker service over NetworkLink — asking Music Assistant to relay a
    command about hardware it does not own worked for MA's own playback
    and silently did nothing for the speaker's own radio."""

    @staticmethod
    def _router():
        router = make_router()
        ma, beoplay = MagicMock(name="ma"), MagicMock(name="beoplay")
        ma._max_volume = beoplay._max_volume = 100
        router._volume = ma
        router._volume_adapters = {"music_assistant": ma, "beoplay": beoplay}
        return router, ma, beoplay

    def test_music_assistant_playback_still_uses_the_speaker(self):
        router, _, beoplay = self._router()
        router._player_type = "music_assistant"
        src = router.registry.create_from_config("music_assistant", set())
        src._state = "playing"
        router.registry._active_id = "music_assistant"
        assert router._active_volume_adapter() is beoplay

    def test_media_stamped_by_music_assistant_still_uses_the_speaker(self):
        router, _, beoplay = self._router()
        router.media._state = {"title": "x", "player_id": "music_assistant"}
        assert router._active_volume_adapter() is beoplay

    def test_beoradio_uses_the_speaker(self):
        router, _, beoplay = self._router()
        src = router.registry.create_from_config("beoradio", set())
        src.player_port = 8785
        src._state = "playing"
        router.registry._active_id = "beoradio"
        assert router._active_volume_adapter() is beoplay


class TestVolumeFollowsWhatIsAudible:
    """Without B&O speakers there is no one true route to the hardware, so
    the adapter follows the player behind whatever is playing."""

    @staticmethod
    def _router():
        router = make_router()
        ma, beotone = MagicMock(name="ma"), MagicMock(name="beotone")
        ma._max_volume = beotone._max_volume = 100
        router._volume = ma
        router._volume_adapters = {"music_assistant": ma, "beotone": beotone}
        return router, ma, beotone

    def test_media_from_the_playing_backend_routes_there(self):
        router, _, beotone = self._router()
        router.media._state = {"title": "x", "player_id": "beotone"}
        assert router._active_volume_adapter() is beotone

    def test_media_from_music_assistant_routes_there(self):
        router, ma, _ = self._router()
        router.media._state = {"title": "x", "player_id": "music_assistant"}
        assert router._active_volume_adapter() is ma

    def test_unstamped_media_keeps_the_default(self):
        """Backends that don't name themselves must not be misrouted."""
        router, ma, _ = self._router()
        router.media._state = {"title": "x"}
        assert router._active_volume_adapter() is ma

    def test_a_source_on_its_own_player_selects_that_adapter(self):
        """Adapters are keyed by player, not by source id — a source whose
        name matches no adapter must still reach its own backend."""
        router, _, beotone = self._router()
        src = router.registry.create_from_config("beotone_browse", set())
        src.player_port = 8784
        src._state = "playing"
        router.registry._active_id = "beotone_browse"
        assert router._active_volume_adapter() is beotone

    def test_a_source_on_the_shared_player_keeps_the_default_adapter(self):
        router, ma, _ = self._router()
        router._player_type = "music_assistant"
        src = router.registry.create_from_config("music_assistant", set())
        src._state = "playing"
        router.registry._active_id = "music_assistant"
        assert router._active_volume_adapter() is ma

    def test_an_active_source_still_wins(self):
        """A source we started is a stronger signal than who last posted."""
        router, ma, _ = self._router()
        router.media._state = {"title": "x", "player_id": "beotone"}
        src = router.registry.create_from_config("music_assistant", set())
        src._state = "playing"
        router.registry._active_id = "music_assistant"
        assert router._active_volume_adapter() is ma


class TestTransportFollowsWhatIsAudible:
    """After an external takeover the active source is cleared, so the
    fallback decides where GO/pause/next land. Aiming it at the shared
    default commands a backend that is silent while the speakers play on."""

    @staticmethod
    def _router(*, speakers: bool):
        # make_router() binds router.cfg to a defaults-only stub, so the
        # config-reading helper is stubbed directly rather than through
        # mock_config, which that stub never consults.
        router = make_router()
        router._source_configured = lambda sid: speakers and sid == "beoplay"
        router.registry._active_id = None
        return router

    def test_external_playback_goes_to_the_speakers(self):
        """With B&O speakers there is nothing else it could be: no source
        of ours is playing, so the audio is the speaker's own. Trusting
        the media stamp instead sent transport to Music Assistant, which
        narrates the same speakers and won that race about half the time."""
        router = self._router(speakers=True)
        router.media._state = {"title": "x", "player_id": "music_assistant"}
        assert ":8785/player" in router._player_base()

    def test_without_speakers_the_media_owner_still_decides(self):
        router = self._router(speakers=False)
        router.media._state = {"title": "x", "player_id": "beotone"}
        assert ":8784/player" in router._player_base()

    def test_idle_with_no_media_owner_uses_the_default(self):
        router = self._router(speakers=False)
        router.media._state = {}
        assert ":8766/player" in router._player_base()

    def test_an_active_source_still_decides(self):
        """A source of ours outranks whoever last published media."""
        router = make_router()
        src = router.registry.create_from_config("beoradio", set())
        src._state = "playing"
        src.player_port = 8785
        router.registry._active_id = "beoradio"
        router.media._state = {"title": "x", "player_id": "music_assistant"}
        assert ":8785/player" in router._player_base()

    def test_explicit_source_argument_wins_over_everything(self):
        router = make_router()
        src = router.registry.create_from_config("music_assistant", set())
        src.player_port = 8766
        router.media._state = {"title": "x", "player_id": "beoplay"}
        assert ":8766/player" in router._player_base(src)


class TestSourceButtonMapping:
    """``<source>.source`` in config maps BeoRemote/Beolink buttons to a
    source id. Live, RADIO and N.RADIO on a Beolink 1000 both fell through
    to Home Assistant: the mapping still sat under the retired ``radio``
    section, and only one button per source could be named anyway."""

    @staticmethod
    def _parse(menu, sections):
        import router as router_mod
        router = make_router()
        router._source_buttons = {}
        with patch.object(router_mod, "cfg",
                          side_effect=lambda *k, default=None:
                              sections.get(k[0], {}).get(k[1], default)
                              if len(k) > 1 else
                              (menu if k[0] == "menu" else default)):
            router._parse_menu()
        return router._source_buttons

    def test_one_source_can_own_several_buttons(self):
        buttons = self._parse({"RADIO": "beoradio"},
                              {"beoradio": {"source": ["radio", "n.radio"]}})
        assert buttons == {"radio": "beoradio", "n.radio": "beoradio"}

    def test_a_single_button_still_works_as_a_string(self):
        buttons = self._parse({"MUSIC": "music_assistant"},
                              {"music_assistant": {"source": "a.aux"}})
        assert buttons == {"a.aux": "music_assistant"}

    def test_button_names_are_matched_case_insensitively(self):
        buttons = self._parse({"RADIO": "beoradio"},
                              {"beoradio": {"source": ["  N.Radio "]}})
        assert buttons == {"n.radio": "beoradio"}


class TestBlueJoinTargetsBeoplay:
    """BLUE->JOIN used to post to the *default* player's own /player/join —
    fine while Music Assistant was the default (it implements its own MA-
    native join), but Beotone's player has no /player/join handler at all.
    Grouping is NetworkLink topology, not a source feature, so it should
    always go to beoplay's canonical join regardless of player.type."""

    @staticmethod
    def _router_with_join_target(name):
        import router as router_mod
        router = make_router()
        router._session = MagicMock()
        router.registry._active_id = None

        resp = MagicMock()
        resp.status = 200
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)
        router._session.post = MagicMock(return_value=resp)

        cfg_patch = patch.object(
            router_mod, "cfg",
            side_effect=lambda *k, default=None:
                {"default_player": name} if k == ("join",) else default)
        return router, cfg_patch

    def test_blue_posts_to_beoplay_join(self):
        router, cfg_patch = self._router_with_join_target("Kitchen")
        with cfg_patch:
            asyncio.run(router.route_event({"action": "blue", "origin": "ui"}))
        url, kwargs = router._session.post.call_args
        assert url[0] == "http://localhost:8785/player/join"
        assert kwargs["json"] == {"name": "Kitchen"}

    def test_blue_does_not_target_the_default_player_port(self):
        router, cfg_patch = self._router_with_join_target("Kitchen")
        with cfg_patch:
            asyncio.run(router.route_event({"action": "blue", "origin": "ui"}))
        url = router._session.post.call_args[0][0]
        assert ":8766" not in url


class TestSourceConfiguredNoLongerPrivilegesMusicAssistant:
    """Music Assistant used to be hardcoded as always 'configured' because
    it was the default player and its secrets live outside config.json.
    Now that it is dormant, nothing should assume it is live just because
    it is Music Assistant — it should behave like any other unconfigured
    source id."""

    def test_music_assistant_is_not_configured_by_default(self):
        router = make_router()
        assert router._source_configured("music_assistant") is False

    def test_beotone_and_beoplay_checks_are_unaffected(self):
        import router as router_mod
        router = make_router()
        with patch.object(router_mod, "cfg",
                          side_effect=lambda *k, default=None:
                              "10.0.0.10" if k == ("beotone", "host") else default):
            assert router._source_configured("beotone") is True
            assert router._source_configured("beoplay") is False
        with patch.object(router_mod, "cfg",
                          side_effect=lambda *k, default=None:
                              ["10.0.0.1"] if k == ("beoplay", "speakers") else default):
            assert router._source_configured("beoplay") is True
