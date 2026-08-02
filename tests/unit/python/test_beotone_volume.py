"""Tests for the Beotone volume adapter.

Volume goes through Beotone rather than straight at the speaker so a
change follows Beotone's multiroom grouping. The BeotoneClient is mocked
— no network, no speaker.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from lib.beotone_client import BeotoneError
from lib.volume_adapters import create_volume_adapter, infer_volume_type
from lib.volume_adapters.beotone import BeotoneVolume


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def adapter():
    a = BeotoneVolume("http://10.0.0.10:8000", "10.0.0.1", 70, MagicMock())
    a._client = MagicMock()
    a._client.put = AsyncMock()
    a._client.get = AsyncMock(return_value={})
    return a


# ── Volume ──

def test_apply_volume_puts_level(adapter):
    _run(adapter._apply_volume(42))
    adapter._client.put.assert_awaited_once_with(
        "/api/player/volume", {"volume": 42})


def test_apply_volume_rounds_and_clamps(adapter):
    _run(adapter._apply_volume(42.6))
    assert adapter._client.put.await_args[0][1] == {"volume": 43}
    adapter._client.put.reset_mock()
    _run(adapter._apply_volume(150))
    assert adapter._client.put.await_args[0][1] == {"volume": 100}
    adapter._client.put.reset_mock()
    _run(adapter._apply_volume(-5))
    assert adapter._client.put.await_args[0][1] == {"volume": 0}


def test_apply_volume_survives_backend_down(adapter):
    adapter._client.put = AsyncMock(side_effect=BeotoneError("refused"))
    _run(adapter._apply_volume(30))          # must not raise


def test_get_volume_reads_player_state(adapter):
    adapter._client.get = AsyncMock(return_value={"volume": 11})
    assert _run(adapter.get_volume()) == 11.0


def test_get_volume_none_when_absent(adapter):
    adapter._client.get = AsyncMock(return_value={})
    assert _run(adapter.get_volume()) is None


def test_get_volume_none_on_error(adapter):
    adapter._client.get = AsyncMock(side_effect=BeotoneError("down"))
    assert _run(adapter.get_volume()) is None


# ── Power ──

def test_is_on_reads_speaker_flag(adapter):
    adapter._client.get = AsyncMock(
        return_value={"speaker": {"is_on": True}})
    assert _run(adapter.is_on()) is True


def test_is_on_false_when_speaker_missing(adapter):
    adapter._client.get = AsyncMock(return_value={})
    assert _run(adapter.is_on()) is False


def test_is_on_false_on_error(adapter):
    adapter._client.get = AsyncMock(side_effect=BeotoneError("down"))
    assert _run(adapter.is_on()) is False


def test_power_on_puts_standby_true(adapter):
    _run(adapter.power_on())
    adapter._client.put.assert_awaited_once_with(
        "/api/speakers/10.0.0.1/standby", {"on": True})


def test_power_off_puts_standby_false(adapter):
    _run(adapter.power_off())
    adapter._client.put.assert_awaited_once_with(
        "/api/speakers/10.0.0.1/standby", {"on": False})


def test_power_noop_without_speaker_ip():
    a = BeotoneVolume("http://10.0.0.10:8000", "", 70, MagicMock())
    a._client = MagicMock()
    a._client.put = AsyncMock()
    _run(a.power_on())
    a._client.put.assert_not_awaited()


def test_power_survives_backend_down(adapter):
    adapter._client.put = AsyncMock(side_effect=BeotoneError("down"))
    _run(adapter.power_on())                 # must not raise


# ── Registration in the factory ──

def test_infer_volume_type_from_beotone_player(mock_config):
    mock_config({"player": {"type": "beotone"}})
    assert infer_volume_type() == "beotone"


def test_explicit_volume_type_wins(mock_config):
    mock_config({"player": {"type": "beotone"}, "volume": {"type": "beolab5"}})
    assert infer_volume_type() == "beolab5"


def test_factory_builds_beotone_adapter(mock_config):
    mock_config({"player": {"type": "beotone", "ip": "10.0.0.10"},
                 "volume": {"type": "beotone", "max": 70},
                 "beotone": {"speaker_ip": "10.0.0.1"}})
    a = create_volume_adapter(MagicMock())
    assert isinstance(a, BeotoneVolume)
    assert a._speaker_ip == "10.0.0.1"
    # URL comes from beotone_base_url(), not volume.host
    assert a._client.base_url == "http://10.0.0.10:8000"
