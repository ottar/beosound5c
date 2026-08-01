"""Tests for the beets library reader (browse grammar + path handling).

Runs against a synthetic sqlite DB built to beets' real schema — no beets
install, no network, no device.  Pins the things that are easy to get wrong
and expensive to debug on the device:

  * paths are BLOBs and must survive a round trip through os.fsdecode
  * ``albums`` has no path column, so album dirs come from an item
  * artist keys must tolerate '/' in the name ("AC/DC")
  * genres legitimately contain '/' ("Rock/Metal") and must stay one segment
  * items outside music_dir are skipped rather than fed to MPD as garbage
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from sources.beets.beets_library import (
    BeetsLibrary,
    artist_key,
    artist_unkey,
    _sort_key,
)

# (id, albumartist, albumartist_sort, album, genre, year)
ALBUMS = [
    (1, "The Beatles", "Beatles, The", "Abbey Road", "Rock", 1969),
    (2, "AC/DC", "AC/DC", "Back in Black", "Rock/Metal", 1980),
    (3, "Miles Davis", "Davis, Miles", "Kind of Blue", "Jazz", 1959),
    (4, "The Beatles", "Beatles, The", "Revolver", "Rock", 1966),
]
# (id, album_id, title, track)
TRACKS = [
    (1, 1, "Come Together", 1),
    (2, 1, "Something", 2),
    (3, 2, "Hells Bells", 1),
    (4, 2, "Back in Black", 2),
    (5, 3, "So What", 1),
    (6, 4, "Taxman", 1),
]


@pytest.fixture
def library(tmp_path):
    """A populated BeetsLibrary over a synthetic beets-schema DB."""
    music = tmp_path / "music"
    music.mkdir()
    db = tmp_path / "library.db"

    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE albums (
            id INTEGER PRIMARY KEY, artpath BLOB, albumartist TEXT,
            albumartist_sort TEXT, album TEXT, genre TEXT, year INTEGER,
            comp INTEGER);
        CREATE TABLE items (
            id INTEGER PRIMARY KEY, path BLOB, album_id INTEGER, title TEXT,
            artist TEXT, album TEXT, albumartist TEXT, albumartist_sort TEXT,
            genre TEXT, year INTEGER, track INTEGER, disc INTEGER,
            length REAL, format TEXT);
    """)

    for aid, aa, aas, alb, genre, year in ALBUMS:
        d = music / aa.replace("/", "_") / alb
        d.mkdir(parents=True)
        art = None
        if aid in (1, 3):
            art = d / "cover.jpg"
            art.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
        conn.execute(
            "INSERT INTO albums (id,artpath,albumartist,albumartist_sort,album,"
            "genre,year,comp) VALUES (?,?,?,?,?,?,?,0)",
            (aid, os.fsencode(str(art)) if art else None, aa, aas, alb, genre, year),
        )

    for tid, aid, title, trk in TRACKS:
        _, aa, aas, alb, genre, year = next(a for a in ALBUMS if a[0] == aid)
        p = music / aa.replace("/", "_") / alb / f"{trk:02d} {title}.flac"
        p.write_bytes(b"fLaC")
        conn.execute(
            "INSERT INTO items (id,path,album_id,title,artist,album,albumartist,"
            "albumartist_sort,genre,year,track,disc,length,format) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,1,180.0,'FLAC')",
            (tid, os.fsencode(str(p)), aid, title, aa, alb, aa, aas, genre, year, trk),
        )
    conn.commit()
    conn.close()

    lib = BeetsLibrary(db, music_dir=str(music))
    lib.open()
    yield lib
    lib.close()


# ── artist keys ──

@pytest.mark.parametrize("name", [
    "AC/DC", "The Beatles", "Björk", "Sigur Rós", "?uestlove",
    "A#B&C", "Tom/Jerry?x#y", "",
])
def test_artist_key_round_trips(name):
    assert artist_unkey(artist_key(name)) == name


def test_artist_key_is_path_safe():
    key = artist_key("AC/DC?x#y&z")
    assert "/" not in key and "?" not in key and "#" not in key and "&" not in key


def test_artist_unkey_rejects_garbage():
    assert artist_unkey("!!!not-base64!!!") == ""


# ── sorting ──

@pytest.mark.parametrize("title,expected", [
    ("The Wall", "wall"),
    ("A Night at the Opera", "night at the opera"),
    ("An Awesome Album", "awesome album"),
    ("Revolver", "revolver"),
    ("  Padded  ", "padded"),
    (None, ""),
])
def test_sort_key_strips_articles(title, expected):
    assert _sort_key(title) == expected


def test_albums_sorted_ignoring_articles(library):
    names = [i["name"] for i in library.browse("albums")["items"]]
    assert names == ["Abbey Road", "Back in Black", "Kind of Blue", "Revolver"]


def test_artists_sorted_by_sort_name(library):
    # albumartist_sort puts Beatles under B and Davis under D.
    names = [i["name"] for i in library.browse("artists")["items"]]
    assert names == ["AC/DC", "The Beatles", "Miles Davis"]


# ── browse tree ──

def test_root_lists_categories_with_counts(library):
    items = {i["id"]: i for i in library.browse("")["items"]}
    assert items["albums"]["count"] == 4
    assert items["artists"]["count"] == 3
    assert items["genres"]["count"] == 3      # Rock, Rock/Metal, Jazz
    assert items["years"]["count"] == 4


def test_unknown_path_returns_none(library):
    assert library.browse("nonsense") is None
    assert library.browse("albums/9999") is None


def test_album_tracks_ordered_by_track_number(library):
    listing = library.browse("albums/1")
    assert listing["name"] == "Abbey Road"
    assert listing["parent"] == "albums"
    assert [i["name"] for i in listing["items"]] == ["Come Together", "Something"]
    assert [i["track_number"] for i in listing["items"]] == [1, 2]


def test_artist_albums_reached_by_key(library):
    listing = library.browse(f"artists/{artist_key('The Beatles')}")
    assert listing["name"] == "The Beatles"
    # ordered by year: Revolver (1966) before Abbey Road (1969)
    assert [i["name"] for i in listing["items"]] == ["Revolver", "Abbey Road"]


def test_slash_in_artist_name_survives_browse(library):
    listing = library.browse(f"artists/{artist_key('AC/DC')}")
    assert listing is not None
    assert listing["name"] == "AC/DC"
    assert [i["name"] for i in listing["items"]] == ["Back in Black"]


def test_slash_in_genre_stays_one_segment(library):
    genres = library.browse("genres")["items"]
    rock_metal = next(i for i in genres if i["name"] == "Rock/Metal")
    # encoded, so splitting the browse path on '/' can't break it
    assert "/" not in rock_metal["path"].split("genres/", 1)[1]
    listing = library.browse(rock_metal["path"])
    assert listing["name"] == "Rock/Metal"
    assert [i["name"] for i in listing["items"]] == ["Back in Black"]


def test_albums_from_any_direction_share_one_path(library):
    """An album reached via artist, genre or year keeps one identity."""
    via_artist = library.browse(f"artists/{artist_key('AC/DC')}")["items"][0]
    via_genre = library.browse("genres/Rock%2FMetal")["items"][0]
    via_year = library.browse("years/1980")["items"][0]
    assert via_artist["path"] == via_genre["path"] == via_year["path"] == "albums/2"


def test_years_listed_newest_first(library):
    years = [i["name"] for i in library.browse("years")["items"]]
    assert years == ["1980", "1969", "1966", "1959"]


# ── artwork ──

def test_artwork_from_artpath_and_folder_scan(library):
    assert library.artwork_path(1) is not None       # has cover.jpg
    assert library.artwork_path(2) is None           # none on disk
    flags = {i["name"]: i["artwork"] for i in library.browse("albums")["items"]}
    assert flags["Abbey Road"] is True
    assert flags["Back in Black"] is False


def test_album_dir_derived_from_item(library):
    """albums has no path column — the dir comes from a track."""
    d = library.album_dir(1)
    assert d is not None and d.endswith(os.path.join("The Beatles", "Abbey Road"))
    assert os.path.isdir(d)


def test_set_artwork_records_extracted_cover(library):
    assert library.artwork_path(2) is None
    library.set_artwork(2, "/dev/shm/beo-beets-art/2.jpg")
    assert library.artwork_path(2) == "/dev/shm/beo-beets-art/2.jpg"


# ── playback resolution ──

def test_tracks_for_album_returns_relpaths(library):
    tracks = library.tracks_for("albums/1")
    assert [t["relpath"] for t in tracks] == [
        os.path.join("The Beatles", "Abbey Road", "01 Come Together.flac"),
        os.path.join("The Beatles", "Abbey Road", "02 Something.flac"),
    ]
    assert tracks[0]["title"] == "Come Together"
    assert tracks[0]["album_id"] == "1"


def test_tracks_for_single_track(library):
    tracks = library.tracks_for("albums/1/2")
    assert len(tracks) == 1
    assert tracks[0]["title"] == "Something"


def test_tracks_for_artist_spans_albums(library):
    tracks = library.tracks_for(f"artists/{artist_key('The Beatles')}")
    assert {t["title"] for t in tracks} == {"Come Together", "Something", "Taxman"}


def test_tracks_for_genre_and_year(library):
    assert len(library.tracks_for("genres/Rock%2FMetal")) == 2
    assert len(library.tracks_for("years/1969")) == 2


def test_tracks_for_unknown_returns_empty(library):
    assert library.tracks_for("") == []
    assert library.tracks_for("albums/9999") == []
    assert library.tracks_for("bogus/x") == []


def test_track_by_relpath_round_trips(library):
    rel = os.path.join("The Beatles", "Abbey Road", "01 Come Together.flac")
    track = library.track_by_relpath(rel)
    assert track is not None
    assert track["title"] == "Come Together"
    assert track["id"] == "1"


def test_items_outside_music_dir_are_skipped(tmp_path, library, caplog):
    """A beets `directory:` that drifted from MPD's music_directory must not
    silently produce bogus relative paths."""
    assert library.relpath("/somewhere/else/track.flac") is None
    assert library.relpath("") is None


# ── path decoding ──

def test_non_utf8_path_survives(tmp_path):
    """beets stores raw filesystem bytes; a latin-1 filename must not crash."""
    music = tmp_path / "music"
    (music / "odd").mkdir(parents=True)
    raw = os.path.join(str(music), "odd", b"caf\xe9.flac".decode("latin-1"))
    db = tmp_path / "library.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE albums (id INTEGER PRIMARY KEY, artpath BLOB,
            albumartist TEXT, albumartist_sort TEXT, album TEXT,
            genre TEXT, year INTEGER, comp INTEGER);
        CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, album_id INTEGER,
            title TEXT, artist TEXT, album TEXT, albumartist TEXT,
            albumartist_sort TEXT, genre TEXT, year INTEGER, track INTEGER,
            disc INTEGER, length REAL, format TEXT);
    """)
    conn.execute("INSERT INTO albums (id,albumartist,albumartist_sort,album,genre,year,comp)"
                 " VALUES (1,'X','X','Odd','Rock',2000,0)")
    conn.execute("INSERT INTO items (id,path,album_id,title,artist,album,albumartist,"
                 "albumartist_sort,genre,year,track,disc,length,format) "
                 "VALUES (1,?,1,'Cafe','X','Odd','X','X','Rock',2000,1,1,10.0,'FLAC')",
                 (os.fsencode(raw),))
    conn.commit()
    conn.close()

    lib = BeetsLibrary(db, music_dir=str(music))
    lib.open()
    try:
        tracks = lib.tracks_for("albums/1")
        assert len(tracks) == 1
        assert tracks[0]["relpath"].startswith("odd" + os.sep)
    finally:
        lib.close()


def test_browse_works_from_other_threads(library):
    """Browses run in aiohttp's executor, not the thread that opened the DB.

    Without check_same_thread=False + the lock this raises
    "SQLite objects created in a thread can only be used in that same thread"
    on every single browse.
    """
    import concurrent.futures

    def work(_):
        assert library.browse("albums")["items"]
        assert library.browse("artists")["items"]
        assert library.tracks_for("albums/1")
        assert library.track_by_relpath(
            os.path.join("The Beatles", "Abbey Road", "01 Come Together.flac"))
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(work, range(24)))


def test_missing_library_raises(tmp_path):
    lib = BeetsLibrary(tmp_path / "nope.db")
    assert lib.available is False
    with pytest.raises(FileNotFoundError):
        lib.open()


def test_music_dir_derived_when_not_configured(library, tmp_path):
    """Without an explicit music_dir it is inferred from item paths."""
    lib = BeetsLibrary(library.db_path)
    lib.open()
    try:
        assert lib.music_dir is not None
        assert os.path.isdir(lib.music_dir)
    finally:
        lib.close()
