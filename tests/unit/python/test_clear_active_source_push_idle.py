"""Regression tests for ``SourceRegistry.clear_active_source(push_idle=...)``
and the ``push_idle`` field on ``POST /router/playback_override``.

Background: the Sonos player's eager-broadcast-on-external-start path
calls the override first, then immediately posts fresh media. Before
this fix, ``clear_active_source`` always broadcast an idle
media_update, which landed after the real media had been cached and
wiped ``MediaState._state`` back to None — leaving the UI on the
playing view with empty mediaInfo.

These tests lock the contract so the idle-push can be suppressed on
demand, and the HTTP handler plumbs the flag end-to-end.
"""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

import router as router_module
from lib.source_registry import SourceRegistry


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _FakeRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class _FakeRouter:
    """Minimal router stand-in that records media broadcasts."""

    def __init__(self):
        self.media = MagicMock()
        self.media.broadcast = AsyncMock()
        self.media.push_idle = AsyncMock()


class TestClearActiveSource:
    def test_push_idle_true_default(self, tmp_path, monkeypatch):
        reg = SourceRegistry()
        reg._active_id = "spotify"
        reg._persist_active = lambda: None  # disable persistence I/O
        fake = _FakeRouter()
        _run(reg.clear_active_source(fake))
        assert fake.media.push_idle.await_count == 1
        assert reg._active_id is None

    def test_push_idle_false_suppresses_idle(self, tmp_path):
        """With push_idle=False the registry still clears the source
        and broadcasts source_change, but does NOT push idle media.
        This is what keeps MediaState._state intact so the player's
        eager broadcast stays visible to the UI."""
        reg = SourceRegistry()
        reg._active_id = "spotify"
        reg._persist_active = lambda: None
        fake = _FakeRouter()
        _run(reg.clear_active_source(fake, push_idle=False))
        assert fake.media.push_idle.await_count == 0
        # source_change was still broadcast — the UI needs to know
        # the active source has changed even if media stays intact.
        assert fake.media.broadcast.await_count == 1
        args, _ = fake.media.broadcast.call_args
        assert args[0] == "source_change"
        assert reg._active_id is None

    def test_no_active_source_noop(self):
        reg = SourceRegistry()
        reg._active_id = None
        fake = _FakeRouter()
        result = _run(reg.clear_active_source(fake, push_idle=False))
        assert result is False
        assert fake.media.push_idle.await_count == 0
        assert fake.media.broadcast.await_count == 0


class TestPlaybackOverrideHandler:
    """POST /router/playback_override must forward push_idle to registry."""

    def test_push_idle_false_forwarded(self, monkeypatch):
        from router import handle_playback_override

        fake = MagicMock()
        fake.registry = MagicMock()
        fake.registry.active_source = MagicMock(
            id="spotify", manages_queue=False)
        fake.registry.clear_active_source = AsyncMock(return_value=True)
        fake._latest_action_ts = 0.0
        monkeypatch.setattr(router_module, "router_instance", fake)

        resp = _run(handle_playback_override(_FakeRequest({
            "force": True, "action_ts": 100.0, "push_idle": False,
        })))
        body = json.loads(resp.text)
        assert body["cleared"] is True
        _, kwargs = fake.registry.clear_active_source.call_args
        assert kwargs.get("push_idle") is False

    def test_push_idle_defaults_to_true(self, monkeypatch):
        """Backwards-compat: clients that don't pass push_idle must
        still get the original (idle-pushing) behavior."""
        from router import handle_playback_override

        fake = MagicMock()
        fake.registry = MagicMock()
        fake.registry.active_source = MagicMock(
            id="spotify", manages_queue=False)
        fake.registry.clear_active_source = AsyncMock(return_value=True)
        fake._latest_action_ts = 0.0
        monkeypatch.setattr(router_module, "router_instance", fake)

        _run(handle_playback_override(_FakeRequest({
            "force": True, "action_ts": 100.0,
        })))
        _, kwargs = fake.registry.clear_active_source.call_args
        assert kwargs.get("push_idle") is True

    def test_manages_queue_not_cleared(self, monkeypatch):
        """If the active source manages its own playback, override
        is rejected regardless of push_idle — that path is untouched
        by this fix."""
        from router import handle_playback_override

        fake = MagicMock()
        fake.registry = MagicMock()
        fake.registry.active_source = MagicMock(
            id="plex", manages_queue=True)
        fake.registry.clear_active_source = AsyncMock()
        fake._latest_action_ts = 0.0
        monkeypatch.setattr(router_module, "router_instance", fake)

        resp = _run(handle_playback_override(_FakeRequest({
            "force": True, "push_idle": False,
        })))
        body = json.loads(resp.text)
        assert body["cleared"] is False
        assert fake.registry.clear_active_source.await_count == 0


class TestPlaybackOverrideOwnership:
    """Only the player driving the active source may declare it overridden.

    Stage is both a beoplay speaker and a Music Assistant player, so
    starting B&O radio on it looks like an external takeover to MA — which
    is watching a player it did not start. Live, that cleared the source
    bs5c had deliberately started two seconds earlier, and transport then
    addressed the silent backend (:8766) instead of the speaker (:8785).
    """

    @staticmethod
    def _router(monkeypatch, *, source_id="beoradio", player_port=8785):
        fake = MagicMock()
        fake.registry = MagicMock()
        fake.registry.active_source = MagicMock(
            id=source_id, manages_queue=False, player_port=player_port)
        fake.registry.clear_active_source = AsyncMock(return_value=True)
        fake._latest_action_ts = 0.0
        monkeypatch.setattr(router_module, "router_instance", fake)
        return fake

    def test_a_bystander_player_cannot_clear_the_source(self, monkeypatch):
        from router import handle_playback_override

        fake = self._router(monkeypatch)
        resp = _run(handle_playback_override(_FakeRequest({
            "force": True, "player_id": "music_assistant",
        })))
        body = json.loads(resp.text)
        assert body["cleared"] is False
        assert "does not drive" in body["reason"]
        fake.registry.clear_active_source.assert_not_awaited()

    def test_the_driving_player_still_clears(self, monkeypatch):
        """A real takeover on the speaker itself must still get through."""
        from router import handle_playback_override

        fake = self._router(monkeypatch)
        resp = _run(handle_playback_override(_FakeRequest({
            "force": True, "player_id": "beoplay",
        })))
        assert json.loads(resp.text)["cleared"] is True
        fake.registry.clear_active_source.assert_awaited()

    def test_the_shared_default_player_drives_its_own_sources(self, monkeypatch):
        """music_assistant isn't in PLAYER_PORTS — it resolves to the
        shared default port, which is what its sources register with."""
        from router import handle_playback_override

        fake = self._router(monkeypatch, source_id="music_assistant",
                            player_port=8766)
        resp = _run(handle_playback_override(_FakeRequest({
            "force": True, "player_id": "music_assistant",
        })))
        assert json.loads(resp.text)["cleared"] is True

    def test_an_unnamed_reporter_keeps_the_old_behaviour(self, monkeypatch):
        """Players that predate the player_id field must still be obeyed,
        or a rolling restart would strand the override entirely."""
        from router import handle_playback_override

        fake = self._router(monkeypatch)
        resp = _run(handle_playback_override(_FakeRequest({"force": True})))
        assert json.loads(resp.text)["cleared"] is True


class TestStartupGrace:
    """A freshly started player may not declare playback external.

    Live: restarting beo-player-beoplay while B&O radio was on made its
    first notification look like a takeover — it had lost the track uri
    that marks the stream as ours — and the router dropped the active
    source, so transport addressed the wrong backend.
    """

    @staticmethod
    def _player():
        from lib.player_base import PlayerBase

        class _P(PlayerBase):
            id = "beoplay"
            name = "Test"

            async def play(self, **kw): return True
            async def pause(self): return True
            async def resume(self): return True
            async def stop(self): return True
            async def next_track(self): return True
            async def prev_track(self): return True
            async def get_state(self): return "stopped"

        p = _P()
        p._http_session = MagicMock()
        p._session_ready = MagicMock(return_value=True)
        return p

    def test_override_suppressed_right_after_startup(self):
        p = self._player()
        _run(p.notify_router_playback_override(force=True))
        p._session_ready.assert_not_called()   # bailed before touching the router

    def test_override_sent_once_the_grace_has_passed(self, monkeypatch):
        from lib import player_base as pb
        from lib.timings import PLAYER_STARTUP_GRACE

        p = self._player()
        p._started_at = time.monotonic() - (PLAYER_STARTUP_GRACE + 1)
        monkeypatch.setattr(pb, "PLAYER_STARTUP_GRACE", PLAYER_STARTUP_GRACE)
        _run(p.notify_router_playback_override(force=True))
        p._session_ready.assert_called()       # got past the grace check
