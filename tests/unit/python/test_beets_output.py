"""Tests for the beets source's output switching (local ↔ beoplay).

No MPD, no speaker — a fake MPD client records the commands issued, and a
fake BeoPlay records the DLNA envelope.  What matters here is that a switch
never leaves both outputs enabled (double audio) or both disabled (silence),
and that the Stage is always released when we leave beoplay mode.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from sources.beets import beets_output
from sources.beets.beets_output import OutputManager


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeMPD:
    """Records commands; reports two outputs like the shipped mpd.conf."""

    def __init__(self, outputs=None):
        self.calls = []
        self._outputs = outputs if outputs is not None else [
            {"outputid": 0, "outputname": "PipeWire", "plugin": "pipewire",
             "outputenabled": 1},
            {"outputid": 1, "outputname": "BeoPlay stream", "plugin": "httpd",
             "outputenabled": 0},
        ]

    async def outputs(self):
        return self._outputs

    async def call(self, command, *args):
        self.calls.append((command, *args))
        return {}

    @property
    def enabled(self):
        """Output ids left enabled, in call order."""
        state = {}
        for c in self.calls:
            if c[0] in ('enableoutput', 'disableoutput'):
                state[c[1]] = (c[0] == 'enableoutput')
        return {k for k, v in state.items() if v}


class FakeBeoPlay:
    def __init__(self, *a, **kw):
        self.played = []
        self.stopped = 0
        self.turned_on = 0
        self.on = True

    async def async_play_queue_item(self, instantplay, item):
        self.played.append((instantplay, item))

    async def async_stop(self):
        self.stopped += 1

    async def async_turn_on(self):
        self.turned_on += 1


@pytest.fixture
def no_state(monkeypatch, tmp_path):
    """Point state persistence at a temp file."""
    p = tmp_path / "beets_state.json"
    monkeypatch.setattr(beets_output, "STATE_PATHS", [str(p)])
    return p


@pytest.fixture
def beoplay(monkeypatch):
    """Replace the vendored BeoPlay class with a recorder."""
    holder = {}

    def _factory(ip, session=None):
        dev = FakeBeoPlay()
        holder['device'] = dev
        return dev

    monkeypatch.setattr(beets_output, "BeoPlay", _factory)
    return holder


@pytest.fixture
def cfg_beets(monkeypatch):
    """Stub cfg() so the manager sees a configured Stage."""
    values = {("beets", "beoplay_ip"): "10.0.0.9",
              ("beets", "stream_port"): 8092,
              ("beets", "output"): "local",
              ("beets", "beoplay_name"): "Beosound Stage"}

    def _cfg(*keys, default=None):
        return values.get(tuple(keys), default)

    monkeypatch.setattr(beets_output, "cfg", _cfg)
    return values


# ── output selection ──

def test_local_mode_enables_pipewire_only(no_state, cfg_beets, beoplay):
    mpd = FakeMPD()
    om = OutputManager(mpd)
    _run(om.load())
    assert om.mode == 'local'
    assert mpd.enabled == {0}


def test_switch_to_beoplay_enables_httpd_and_pushes(no_state, cfg_beets, beoplay):
    mpd = FakeMPD()
    om = OutputManager(mpd)
    _run(om.load())
    _run(om.set_mode('beoplay'))

    assert om.mode == 'beoplay'
    assert mpd.enabled == {1}                     # never both
    dev = beoplay['device']
    assert len(dev.played) == 1
    instantplay, item = dev.played[0]
    assert instantplay is True
    url = item["playQueueItem"]["track"]["dlna"]["url"]
    assert url.endswith(":8092/")
    assert item["playQueueItem"]["behaviour"] == "impulsive"


def test_switch_back_to_local_stops_the_speaker(no_state, cfg_beets, beoplay):
    mpd = FakeMPD()
    om = OutputManager(mpd)
    _run(om.load())
    _run(om.set_mode('beoplay'))
    _run(om.set_mode('local'))

    assert om.mode == 'local'
    assert mpd.enabled == {0}
    assert beoplay['device'].stopped == 1


def test_switching_to_same_mode_is_a_noop(no_state, cfg_beets, beoplay):
    mpd = FakeMPD()
    om = OutputManager(mpd)
    _run(om.load())
    before = len(mpd.calls)
    _run(om.set_mode('local'))
    assert len(mpd.calls) == before


def test_unknown_mode_rejected(no_state, cfg_beets, beoplay):
    om = OutputManager(FakeMPD())
    with pytest.raises(ValueError):
        _run(om.set_mode('bluetooth'))


def test_outputs_matched_by_name_not_position(no_state, cfg_beets, beoplay):
    """A hand-edited mpd.conf may list httpd first — ids must still be right."""
    mpd = FakeMPD(outputs=[
        {"outputid": 0, "outputname": "BeoPlay stream", "plugin": "httpd"},
        {"outputid": 1, "outputname": "PipeWire", "plugin": "pipewire"},
    ])
    om = OutputManager(mpd)
    _run(om.load())
    assert mpd.enabled == {1}          # pipewire is id 1 here
    _run(om.set_mode('beoplay'))
    assert mpd.enabled == {0}


def test_no_recognisable_outputs_does_not_crash(no_state, cfg_beets, beoplay):
    mpd = FakeMPD(outputs=[])
    om = OutputManager(mpd)
    _run(om.load())          # must not raise
    assert om.mode == 'local'


# ── auto_power ──

def test_auto_power_only_in_local_mode(no_state, cfg_beets, beoplay):
    om = OutputManager(FakeMPD())
    _run(om.load())
    assert om.wants_auto_power is True
    _run(om.set_mode('beoplay'))
    assert om.wants_auto_power is False


# ── persistence ──

def test_mode_persists_and_reloads(no_state, cfg_beets, beoplay):
    om = OutputManager(FakeMPD())
    _run(om.load())
    _run(om.set_mode('beoplay'))
    assert json.loads(no_state.read_text())['output'] == 'beoplay'

    om2 = OutputManager(FakeMPD())
    _run(om2.load())
    assert om2.mode == 'beoplay'


def test_corrupt_state_file_falls_back_to_local(no_state, cfg_beets, beoplay):
    no_state.write_text("{ not json")
    om = OutputManager(FakeMPD())
    _run(om.load())
    assert om.mode == 'local'


# ── play lifecycle ──

def test_after_play_started_pushes_once(no_state, cfg_beets, beoplay):
    om = OutputManager(FakeMPD())
    _run(om.load())
    _run(om.set_mode('beoplay'))
    _run(om.after_play_started())          # already streaming — no second push
    assert len(beoplay['device'].played) == 1


def test_after_play_started_is_noop_in_local_mode(no_state, cfg_beets, beoplay):
    om = OutputManager(FakeMPD())
    _run(om.load())
    _run(om.after_play_started())
    assert 'device' not in beoplay


def test_stop_releases_the_speaker(no_state, cfg_beets, beoplay):
    om = OutputManager(FakeMPD())
    _run(om.load())
    _run(om.set_mode('beoplay'))
    _run(om.stop())
    assert beoplay['device'].stopped == 1


def test_missing_beoplay_ip_does_not_crash(no_state, monkeypatch, beoplay):
    monkeypatch.setattr(beets_output, "cfg",
                        lambda *k, default=None: "" if k[-1] == 'beoplay_ip' else default)
    om = OutputManager(FakeMPD())
    om.mode = 'local'
    _run(om.set_mode('beoplay'))     # logs a warning, must not raise
    assert om.mode == 'beoplay'
