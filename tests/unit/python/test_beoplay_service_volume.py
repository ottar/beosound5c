"""Tests for the BeoPlay speaker-service volume adapter.

The adapter is a dumb pipe to beo-player-beoplay: which speaker is being
listened to changes, and the player service is the one that knows. These
pin the power path — the session is mocked, so no speaker is touched.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from lib.volume_adapters.beoplay_service import BeoplayServiceVolume


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _session(status=200, body=None):
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(return_value=body if body is not None else {})
    resp.text = AsyncMock(return_value="")
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post = MagicMock(return_value=resp)
    return session


@pytest.fixture
def adapter():
    return BeoplayServiceVolume(100, _session(body={"status": "ok",
                                                   "speaker": "Kaffi"}))


def test_power_off_asks_the_player_service_to_stand_by(adapter):
    _run(adapter.power_off())
    url, kwargs = adapter._session.post.call_args
    assert url[0] == "http://127.0.0.1:8785/player/standby"
    assert kwargs["json"] == {"on": False}


def test_power_on_asks_the_player_service_to_wake(adapter):
    _run(adapter.power_on())
    assert adapter._session.post.call_args[1]["json"] == {"on": True}


def test_a_refused_standby_is_not_an_error():
    """The player service declines to power off a speaker playing the
    television. That is a normal answer — the adapter must not treat it
    as a failure or retry around it."""
    adapter = BeoplayServiceVolume(
        100, _session(body={"status": "skipped", "reason": "source_in_use",
                            "speaker": "Stage"}))
    _run(adapter.power_off())   # must not raise


def test_an_unreachable_player_service_is_survivable():
    session = MagicMock()
    session.post = MagicMock(side_effect=RuntimeError("down"))
    adapter = BeoplayServiceVolume(100, session)
    _run(adapter.power_off())   # must not raise


def test_a_failing_http_status_is_survivable():
    adapter = BeoplayServiceVolume(100, _session(status=500))
    _run(adapter.power_off())   # must not raise
