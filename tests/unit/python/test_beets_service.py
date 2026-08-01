"""Tests for the beets source service (browse routes, commands, queue).

The service is exercised in-process with a fake MPD client and a stubbed
router — nothing registers with the live router, nothing touches MPD, and no
audio is produced.  Focus is on the contracts the rest of the system depends
on: the browse envelope the iframe consumes, the command surface, and the
MPD-status → router-media translation.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3

import pytest

from sources.beets.service import BeetsSource, _state
from sources.beets.beets_library import BeetsLibrary


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeRequest:
    def __init__(self, **query):
        self.query = query


class FakeMPD:
    """Stands in for MPDClient with scriptable status/queue."""

    def __init__(self):
        self.calls = []
        self.played = []
        self.connected = True
        self._status = {"state": "stop", "playlistlength": 0}
        self._song = {}
        self._playlist = []

    async def status(self):
        return dict(self._status)

    async def current_song(self):
        return dict(self._song)

    async def playlist_slice(self, start, count):
        return self._playlist[start:start + count]

    async def outputs(self):
        return [{"outputid": 0, "outputname": "PipeWire", "plugin": "pipewire"},
                {"outputid": 1, "outputname": "BeoPlay stream", "plugin": "httpd"}]

    async def call(self, command, *args):
        self.calls.append((command, *args))
        return {}

    async def call_many(self, commands, **kw):
        self.calls.append(('command_list', tuple(commands)))
        return []

    async def play_paths(self, relpaths, start=0):
        self.played.append((list(relpaths), start))
        self._status = {"state": "play", "playlistlength": len(relpaths), "song": start}
        return []

    async def enqueue_paths(self, relpaths):
        self.played.append(('enqueue', list(relpaths)))
        return []

    async def close(self):
        pass


@pytest.fixture
def library(tmp_path):
    music = tmp_path / "music"
    (music / "The Beatles" / "Abbey Road").mkdir(parents=True)
    db = tmp_path / "library.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE albums (id INTEGER PRIMARY KEY, artpath BLOB,
            albumartist TEXT, albumartist_sort TEXT, album TEXT, genre TEXT,
            year INTEGER, comp INTEGER);
        CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, album_id INTEGER,
            title TEXT, artist TEXT, album TEXT, albumartist TEXT,
            albumartist_sort TEXT, genre TEXT, year INTEGER, track INTEGER,
            disc INTEGER, length REAL, format TEXT);
    """)
    conn.execute("INSERT INTO albums VALUES (1,NULL,'The Beatles','Beatles, The',"
                 "'Abbey Road','Rock',1969,0)")
    for tid, title, trk in ((1, "Come Together", 1), (2, "Something", 2)):
        p = music / "The Beatles" / "Abbey Road" / f"{trk:02d} {title}.flac"
        p.write_bytes(b"fLaC")
        conn.execute("INSERT INTO items (id,path,album_id,title,artist,album,"
                     "albumartist,albumartist_sort,genre,year,track,disc,length,format) "
                     "VALUES (?,?,1,?,'The Beatles','Abbey Road','The Beatles',"
                     "'Beatles, The','Rock',1969,?,1,200.0,'FLAC')",
                     (tid, os.fsencode(str(p)), title, trk))
    conn.commit()
    conn.close()
    lib = BeetsLibrary(db, music_dir=str(music))
    lib.open()
    yield lib
    lib.close()


class FakeOutput:
    MODES = {'local': 'Local', 'beoplay': 'BeoPlay'}

    def __init__(self):
        self.mode = 'local'
        self.label = 'Local'
        self.wants_auto_power = True
        self.prepared = 0
        self.started = 0
        self.stopped = 0

    async def prepare_for_play(self):
        self.prepared += 1

    async def after_play_started(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1

    async def set_mode(self, mode):
        self.mode = mode


@pytest.fixture
def service(library, monkeypatch):
    svc = BeetsSource()
    svc.library = library
    svc.mpd = FakeMPD()
    svc.output = FakeOutput()

    svc.registered = []
    svc.media = []
    svc.broadcasts = []

    async def _register(state, **kw):
        svc.registered.append((state, kw))
        svc._registered_state = state

    async def _media(**kw):
        svc.media.append(kw)

    async def _broadcast(event, data):
        svc.broadcasts.append((event, data))

    monkeypatch.setattr(svc, "register", _register)
    monkeypatch.setattr(svc, "post_media_update", _media)
    monkeypatch.setattr(svc, "broadcast", _broadcast)
    return svc


# ── browse routes ──

def _body(response):
    return json.loads(response.body.decode())


def test_browse_root_includes_output_entry(service):
    data = _body(_run(service._handle_browse(FakeRequest(path=''))))
    ids = [i["id"] for i in data["items"]]
    assert "albums" in ids and "artists" in ids
    assert "output" in ids           # appended by the service, not the library
    out = next(i for i in data["items"] if i["id"] == "output")
    assert out["subtitle"] == "Local"


def test_browse_album_returns_tracks(service):
    data = _body(_run(service._handle_browse(FakeRequest(path='albums/1'))))
    assert data["name"] == "Abbey Road"
    assert [i["name"] for i in data["items"]] == ["Come Together", "Something"]


def test_browse_unknown_path_404s(service):
    resp = _run(service._handle_browse(FakeRequest(path='nope')))
    assert resp.status == 404


def test_browse_output_lists_both_modes(service):
    data = _body(_run(service._handle_browse(FakeRequest(path='output'))))
    ids = [i["id"] for i in data["items"]]
    assert ids == ["local", "beoplay"]
    local = next(i for i in data["items"] if i["id"] == "local")
    assert local["selected"] is True and local["subtitle"] == "current"


def test_browse_unavailable_library_503s(service):
    service.library = None
    resp = _run(service._handle_browse(FakeRequest(path='')))
    assert resp.status == 503


# ── playback commands ──

def test_play_album_queues_all_tracks_and_registers_playing(service):
    out = _run(service.handle_command('play_path', {"path": "albums/1"}))
    assert out["ok"] is True and out["tracks"] == 2
    relpaths, start = service.mpd.played[0]
    assert len(relpaths) == 2 and start == 0
    assert ("playing", {"auto_power": True}) in [
        (s, {k: v for k, v in kw.items() if k == "auto_power"})
        for s, kw in service.registered]
    assert service.output.prepared == 1 and service.output.started == 1


def test_play_track_plays_whole_album_from_that_track(service):
    """GO on track 2 queues the album and starts at index 1 — so `next` works."""
    out = _run(service.handle_command('play_path', {"path": "albums/1/2"}))
    relpaths, start = service.mpd.played[0]
    assert len(relpaths) == 2
    assert start == 1
    assert out["start"] == 1


def test_play_with_option_next_enqueues_without_starting(service):
    out = _run(service.handle_command('play_path',
                                      {"path": "albums/1", "option": "next"}))
    assert out["queued"] == 2
    assert service.mpd.played[0][0] == 'enqueue'
    assert service.output.prepared == 0        # nothing started


def test_play_empty_path_is_an_error(service):
    assert "error" in _run(service.handle_command('play_path', {"path": ""}))


def test_play_nothing_playable_is_an_error(service):
    assert "error" in _run(service.handle_command('play_path', {"path": "albums/999"}))


def test_stop_releases_output_and_deregisters(service):
    _run(service.handle_command('stop', {}))
    assert ('stop',) in service.mpd.calls
    assert service.output.stopped == 1          # the Stage must be let go
    assert service.registered[-1][0] == 'available'


def test_toggle_pauses_when_playing(service):
    service.mpd._status = {"state": "play", "playlistlength": 2}
    _run(service.handle_command('toggle', {}))
    assert ('pause', 1) in service.mpd.calls


def test_toggle_resumes_when_paused(service):
    service.mpd._status = {"state": "pause", "playlistlength": 2}
    _run(service.handle_command('toggle', {}))
    assert ('pause', 0) in service.mpd.calls


def test_toggle_with_empty_queue_errors(service):
    service.mpd._status = {"state": "stop", "playlistlength": 0}
    assert "error" in _run(service.handle_command('toggle', {}))


def test_unknown_command_reports_error(service):
    assert "error" in _run(service.handle_command('fly_to_the_moon', {}))


def test_set_output_rejects_unknown_mode(service):
    assert "error" in _run(service.handle_command('set_output', {"output": "bt"}))


def test_set_output_switches_and_broadcasts(service):
    out = _run(service.handle_command('set_output', {"output": "beoplay"}))
    assert out["output"] == "beoplay"
    assert service.output.mode == "beoplay"
    assert service.broadcasts and service.broadcasts[-1][0] == 'beets_update'


# ── queue ──

def test_queue_maps_mpd_playlist(service):
    service.mpd._status = {"state": "play", "playlistlength": 2, "song": 1}
    service.mpd._playlist = [
        {"file": "The Beatles/Abbey Road/01 Come Together.flac",
         "Title": "Come Together", "Artist": "The Beatles", "Album": "Abbey Road", "Pos": 0},
        {"file": "The Beatles/Abbey Road/02 Something.flac",
         "Title": "Something", "Artist": "The Beatles", "Album": "Abbey Road", "Pos": 1},
    ]
    q = _run(service.get_queue(0, 50))
    assert q["total"] == 2
    assert q["current_index"] == 1
    assert [t["title"] for t in q["tracks"]] == ["Come Together", "Something"]
    assert [t["current"] for t in q["tracks"]] == [False, True]
    assert q["tracks"][0]["id"] == "q:0"


def test_queue_survives_mpd_being_down(service):
    async def _boom():
        raise __import__('sources.beets.beets_mpd', fromlist=['MPDError']).MPDError("down")
    service.mpd.status = _boom
    q = _run(service.get_queue(0, 50))
    assert q == {"tracks": [], "current_index": -1, "total": 0}


# ── MPD state → router ──

@pytest.mark.parametrize("mpd_state,expected", [
    ("play", "playing"), ("pause", "paused"), ("stop", "stopped"), (None, "stopped"),
])
def test_state_translation(mpd_state, expected):
    assert _state(mpd_state) == expected


def test_push_state_emits_media_update(service):
    service.mpd._status = {"state": "play", "playlistlength": 2, "song": 0,
                           "elapsed": 12.0, "duration": 200}
    service.mpd._song = {"file": "The Beatles/Abbey Road/01 Come Together.flac",
                         "Title": "Come Together", "Artist": "The Beatles",
                         "Album": "Abbey Road", "Track": 1}
    _run(service._push_state())
    assert service.media
    m = service.media[-1]
    assert m["title"] == "Come Together"
    assert m["artist"] == "The Beatles"
    assert m["state"] == "playing"
    assert m["position"] == 12
    assert "artwork?album_id=1" in m["artwork"]


def test_push_state_dedupes_within_a_five_second_bucket(service):
    service.mpd._status = {"state": "play", "playlistlength": 1, "song": 0,
                           "elapsed": 1.0, "duration": 200}
    service.mpd._song = {"file": "x.flac", "Title": "X"}
    _run(service._push_state())
    _run(service._push_state())              # same bucket → suppressed
    assert len(service.media) == 1

    service.mpd._status["elapsed"] = 9.0     # next bucket → emitted
    _run(service._push_state())
    assert len(service.media) == 2


def test_push_state_force_bypasses_dedupe(service):
    service.mpd._status = {"state": "play", "playlistlength": 1, "song": 0,
                           "elapsed": 1.0}
    service.mpd._song = {"file": "x.flac", "Title": "X"}
    _run(service._push_state())
    _run(service._push_state(force=True))
    assert len(service.media) == 2


def test_empty_queue_deregisters_to_available(service):
    service._registered_state = 'playing'
    service.mpd._status = {"state": "stop", "playlistlength": 0}
    _run(service._push_state())
    assert service.registered[-1][0] == 'available'
    assert not service.media


# ── resync ──

def test_resync_reregisters(service):
    service._registered_state = 'available'
    out = _run(service.handle_resync())
    assert out["resynced"] is True
    assert service.registered[-1][0] == 'available'


def test_resync_without_library_reports_false(service):
    service.library = None
    assert _run(service.handle_resync())["resynced"] is False


# ── status ──

def test_status_reports_output_and_music_dir(service):
    st = _run(service.handle_status())
    assert st["source"] == "beets"
    assert st["available"] is True
    assert st["output"] == "local"
    assert st["music_dir"]
