"""BeetsLibrary — read-only SQLite browser for a beets library.

Reads beets' ``library.db`` directly rather than importing the ``beets``
package: the service runs under a bare ``python3`` with ``PYTHONNOUSERSITE=1``
(see beo-source-beets.service), so pulling in confuse/mediafile/pyyaml would
both bloat the unit and pin us to a beets release.  We only ever read.

The whole DB is copied into RAM on open (same trick as
``sources/usb/bm5_library.py``) so a browse never touches the SD card and a
concurrent ``beet import`` can't block us.  Unlike BM5 we open *without*
``immutable=1`` — beets writes to this file while we run, and immutable would
risk a torn read.

Two beets schema facts drive most of the code below:
  * ``items.path`` and ``albums.artpath`` are BLOBs (raw filesystem bytes),
    not text — they must go through ``os.fsdecode``.
  * ``albums`` has **no** path column, so an album's directory has to be
    derived from one of its items.
"""

import base64
import logging
import os
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path

from lib.file_playback import ARTWORK_NAMES, ARTWORK_EXTS

log = logging.getLogger('beo-beets')

# Guard against a pathological library producing a 40 MB browse response.
# ArcList needs the whole list in one go (it cannot paginate), so this is a
# ceiling rather than a page size.
BROWSE_MAX_ITEMS = 10000

# Leading words ignored when sorting titles ("The Wall" files under W).
_SORT_ARTICLES = ('the ', 'a ', 'an ')


def _sort_key(title):
    """Case-insensitive sort key with a leading article stripped.

    beets ships ``*_sort`` columns for artists but nothing equivalent for
    album titles, so this is computed Python-side.
    """
    t = (title or '').strip().lower()
    for art in _SORT_ARTICLES:
        if t.startswith(art):
            return t[len(art):]
    return t


def artist_key(name):
    """Encode an artist name as an opaque, path-safe browse key.

    beets has no artist id table — the name *is* the key.  base64url rather
    than percent-encoding because artist names legitimately contain '/', '?',
    '#' and '&' ("AC/DC"), any of which would corrupt a browse path or the
    ArcList item id.
    """
    return base64.urlsafe_b64encode((name or '').encode('utf-8')).decode('ascii').rstrip('=')


def artist_unkey(key):
    """Inverse of :func:`artist_key`. Returns '' on malformed input."""
    try:
        pad = '=' * (-len(key) % 4)
        return base64.urlsafe_b64decode(key + pad).decode('utf-8')
    except Exception:
        return ''


class BeetsLibrary:
    """Browse a beets library.db by album, artist, genre, year and playlist."""

    def __init__(self, db_path, music_dir=None, playlist_dir=None):
        self.db_path = Path(db_path).expanduser()
        self._music_dir = str(Path(music_dir).expanduser()) if music_dir else None
        self.playlist_dir = Path(playlist_dir).expanduser() if playlist_dir else None
        self._conn = None
        self._mtime = None
        self._album_art = {}     # {album_id: path str or None} — preloaded
        self._item_cols = set()
        self._album_cols = set()
        # Browses run in the aiohttp executor, so the connection is used from
        # pool threads rather than the one that opened it.  Reentrant because
        # browse() → _album_rows() nest.
        self._lock = threading.RLock()

    # ── lifecycle ──

    @property
    def available(self):
        return self.db_path.is_file()

    @property
    def music_dir(self):
        """Root that MPD's ``music_directory`` must match.

        Configured value wins; otherwise derived from the common prefix of a
        sample of item paths, which is what beets' ``directory:`` resolves to
        in practice.
        """
        return self._music_dir

    def open(self):
        if self._conn:
            return
        if not self.db_path.is_file():
            raise FileNotFoundError(f"beets library not found: {self.db_path}")

        t0 = time.monotonic()
        st = self.db_path.stat()

        # mode=ro (not immutable) — beet import may be writing concurrently.
        file_conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        # check_same_thread=False: queries run in executor threads. The copy is
        # read-only from here on and every query holds self._lock, so there is
        # no concurrent writer to race with.
        mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
        file_conn.backup(mem_conn)
        file_conn.close()

        self._conn = mem_conn
        self._conn.row_factory = sqlite3.Row
        self._mtime = st.st_mtime

        self._item_cols = self._columns('items')
        self._album_cols = self._columns('albums')
        if not self._item_cols:
            raise RuntimeError(f"{self.db_path} has no 'items' table — not a beets library?")

        if not self._music_dir:
            self._music_dir = self._derive_music_dir()

        self._preload_artwork()

        log.info("beets library loaded in %.2fs (%.1f MB, %d albums, music_dir=%s)",
                 time.monotonic() - t0, st.st_size / (1024 * 1024),
                 len(self._album_art), self._music_dir)

    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None

    def maybe_reload(self):
        """Re-open if library.db changed on disk. Returns True if reloaded."""
        try:
            mtime = self.db_path.stat().st_mtime
        except OSError:
            return False
        with self._lock:
            if self._mtime is not None and mtime == self._mtime:
                return False
            log.info("beets library.db changed — reloading")
            self.close()
            self._album_art.clear()
            self.open()
            return True

    def _columns(self, table):
        try:
            return {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error:
            return set()

    def _derive_music_dir(self):
        """Longest common directory prefix over a sample of item paths."""
        rows = self._conn.execute("SELECT path FROM items LIMIT 500").fetchall()
        paths = [os.path.dirname(_decode_path(r['path'])) for r in rows if r['path']]
        paths = [p for p in paths if p]
        if not paths:
            return None
        common = os.path.commonpath(paths) if len(paths) > 1 else paths[0]
        return common or None

    # ── artwork ──

    def _preload_artwork(self):
        """Resolve every album's cover once, so browse does no disk I/O."""
        if not self._album_cols:
            return
        has_art = 'artpath' in self._album_cols
        cols = "id, artpath" if has_art else "id"
        for r in self._conn.execute(f"SELECT {cols} FROM albums"):
            self._album_art[r['id']] = self._resolve_art(
                r['artpath'] if has_art else None, r['id'])

    def _resolve_art(self, artpath_blob, album_id):
        # 1. beets' own fetchart result
        if artpath_blob:
            p = _decode_path(artpath_blob)
            if p and os.path.isfile(p):
                return p
        # 2. folder.jpg / cover.png / ... next to the audio
        d = self.album_dir(album_id)
        if d and os.path.isdir(d):
            for name in ARTWORK_NAMES:
                for ext in ARTWORK_EXTS:
                    cand = os.path.join(d, f"{name}{ext}")
                    if os.path.isfile(cand):
                        return cand
        # 3. embedded art — extracted lazily by the service (ffmpeg)
        return None

    def album_dir(self, album_id):
        """Directory of an album, derived from its first item (albums has no path)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT path FROM items WHERE album_id = ? LIMIT 1", (album_id,)).fetchone()
            if not row or not row['path']:
                return None
            return os.path.dirname(_decode_path(row['path']))

    def artwork_path(self, album_id):
        try:
            album_id = int(album_id)
        except (TypeError, ValueError):
            return None
        return self._album_art.get(album_id)

    def first_track_path(self, album_id):
        """Absolute path of an album's first item — ffmpeg embedded-art source."""
        with self._lock:
            row = self._conn.execute(
                "SELECT path FROM items WHERE album_id = ? ORDER BY disc, track LIMIT 1",
                (album_id,)).fetchone()
            return _decode_path(row['path']) if row and row['path'] else None

    def set_artwork(self, album_id, path):
        """Record an extracted cover so later browses report artwork: true."""
        try:
            self._album_art[int(album_id)] = path
        except (TypeError, ValueError):
            pass

    # ── path helpers ──

    def relpath(self, abs_path):
        """Absolute item path → path relative to music_dir, for MPD.

        Returns None when the file lies outside music_dir — that is the
        "beets directory: != MPD music_directory" misconfiguration, and the
        caller should surface it rather than silently skip.
        """
        if not abs_path or not self._music_dir:
            return None
        try:
            rel = os.path.relpath(abs_path, self._music_dir)
        except ValueError:
            return None
        if rel.startswith(os.pardir):
            return None
        return rel

    def sample_paths(self, n=3):
        """A few absolute item paths — used at startup to sanity-check music_dir."""
        with self._lock:
            rows = self._conn.execute("SELECT path FROM items LIMIT ?", (n,)).fetchall()
            return [_decode_path(r['path']) for r in rows if r['path']]

    # ── browse ──

    def browse(self, path=""):
        """Route a virtual path. Returns a listing dict, or None if unknown."""
        with self._lock:
            if not path:
                return self._root()
            # Split on the FIRST slash only — genres and playlists contain slashes.
            parts = path.split('/', 1)
            category, rest = parts[0], (parts[1] if len(parts) > 1 else "")
            handlers = {
                'albums': self._browse_albums,
                'artists': self._browse_artists,
                'genres': self._browse_genres,
                'years': self._browse_years,
                'playlists': self._browse_playlists,
            }
            handler = handlers.get(category)
            return handler(rest) if handler else None

    def _listing(self, name, path, parent, items):
        if len(items) > BROWSE_MAX_ITEMS:
            log.warning("browse %s truncated: %d > %d items", path, len(items), BROWSE_MAX_ITEMS)
            items = items[:BROWSE_MAX_ITEMS]
        return {"path": path, "parent": parent, "name": name, "items": items}

    def _root(self):
        c = self._conn
        albums = c.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
        artists = c.execute(
            "SELECT COUNT(DISTINCT albumartist) FROM albums "
            "WHERE albumartist IS NOT NULL AND albumartist != ''").fetchone()[0]
        genres = c.execute(
            "SELECT COUNT(DISTINCT genre) FROM albums "
            "WHERE genre IS NOT NULL AND genre != ''").fetchone()[0]
        years = c.execute(
            "SELECT COUNT(DISTINCT year) FROM albums WHERE year > 0").fetchone()[0]
        items = [
            {"type": "category", "name": "Albums", "id": "albums", "path": "albums",
             "icon": "vinyl-record", "count": albums},
            {"type": "category", "name": "Artists", "id": "artists", "path": "artists",
             "icon": "microphone-stage", "count": artists},
            {"type": "category", "name": "Genres", "id": "genres", "path": "genres",
             "icon": "music-notes-simple", "count": genres},
            {"type": "category", "name": "Years", "id": "years", "path": "years",
             "icon": "calendar", "count": years},
        ]
        if self._playlists():
            items.append({"type": "category", "name": "Playlists", "id": "playlists",
                          "path": "playlists", "icon": "playlist",
                          "count": len(self._playlists())})
        return self._listing("Beets", "", None, items)

    # albums ---------------------------------------------------------------

    def _browse_albums(self, rest):
        if not rest:
            return self._all_albums()
        return self._album_tracks(rest)

    def _album_rows(self, where="", params=()):
        year = "year" if 'year' in self._album_cols else "0 AS year"
        sql = f"""
            SELECT a.id, a.album, a.albumartist, a.{year},
                   (SELECT COUNT(*) FROM items i WHERE i.album_id = a.id) AS track_count
            FROM albums a {where}
        """
        return self._conn.execute(sql, params).fetchall()

    def _album_item(self, r):
        year = r['year'] or 0
        artist = r['albumartist'] or 'Unknown Artist'
        subtitle = f"{artist} ({year})" if year else artist
        return {
            "type": "album",
            "name": r['album'] or 'Unknown Album',
            "id": str(r['id']),
            "path": f"albums/{r['id']}",
            "subtitle": subtitle,
            "artist": artist,
            "year": year,
            "track_count": r['track_count'],
            "artwork": self._album_art.get(r['id']) is not None,
        }

    def _all_albums(self):
        rows = self._album_rows()
        items = [self._album_item(r) for r in
                 sorted(rows, key=lambda r: _sort_key(r['album']))]
        return self._listing("Albums", "albums", "", items)

    def _album_tracks(self, album_id):
        try:
            aid = int(album_id)
        except ValueError:
            return None
        alb = self._conn.execute(
            "SELECT id, album, albumartist FROM albums WHERE id = ?", (aid,)).fetchone()
        if not alb:
            return None
        rows = self._conn.execute("""
            SELECT id, title, artist, track, disc, length, path
            FROM items WHERE album_id = ? ORDER BY disc, track, title
        """, (aid,)).fetchall()
        items = [{
            "type": "track",
            "name": r['title'] or _basename(r['path']),
            "id": str(r['id']),
            "path": f"albums/{aid}/{r['id']}",
            "subtitle": r['artist'] or alb['albumartist'] or '',
            "track_number": r['track'] or 0,
            "disc": r['disc'] or 0,
            "duration": int(r['length'] or 0),
            "album_id": str(aid),
        } for r in rows]
        return self._listing(alb['album'] or 'Album', f"albums/{aid}", "albums", items)

    # artists --------------------------------------------------------------

    def _browse_artists(self, rest):
        if not rest:
            return self._all_artists()
        return self._artist_albums(rest)

    def _all_artists(self):
        sort_col = 'albumartist_sort' if 'albumartist_sort' in self._album_cols else 'albumartist'
        rows = self._conn.execute(f"""
            SELECT albumartist AS name,
                   MIN(COALESCE(NULLIF({sort_col}, ''), albumartist)) AS sort_name,
                   COUNT(*) AS album_count
            FROM albums
            WHERE albumartist IS NOT NULL AND albumartist != ''
            GROUP BY albumartist
        """).fetchall()
        items = [{
            "type": "artist",
            "name": r['name'],
            "id": artist_key(r['name']),
            "path": f"artists/{artist_key(r['name'])}",
            "subtitle": f"{r['album_count']} album" + ("s" if r['album_count'] != 1 else ""),
            "album_count": r['album_count'],
        } for r in sorted(rows, key=lambda r: _sort_key(r['sort_name']))]
        return self._listing("Artists", "artists", "", items)

    def _artist_albums(self, key):
        name = artist_unkey(key)
        if not name:
            return None
        rows = self._album_rows("WHERE a.albumartist = ?", (name,))
        if not rows:
            return None
        items = [self._album_item(r) for r in
                 sorted(rows, key=lambda r: (r['year'] or 0, _sort_key(r['album'])))]
        return self._listing(name, f"artists/{key}", "artists", items)

    # genres / years -------------------------------------------------------

    def _browse_genres(self, rest):
        if not rest:
            rows = self._conn.execute("""
                SELECT genre, COUNT(*) AS n FROM albums
                WHERE genre IS NOT NULL AND genre != '' GROUP BY genre
            """).fetchall()
            items = [{
                "type": "category",
                "name": r['genre'],
                "id": _enc(r['genre']),
                "path": f"genres/{_enc(r['genre'])}",
                "count": r['n'],
            } for r in sorted(rows, key=lambda r: _sort_key(r['genre']))]
            return self._listing("Genres", "genres", "", items)

        genre = urllib.parse.unquote(rest)
        rows = self._album_rows("WHERE a.genre = ?", (genre,))
        if not rows:
            return None
        items = [self._album_item(r) for r in
                 sorted(rows, key=lambda r: _sort_key(r['album']))]
        return self._listing(genre, f"genres/{rest}", "genres", items)

    def _browse_years(self, rest):
        if not rest:
            rows = self._conn.execute("""
                SELECT year, COUNT(*) AS n FROM albums WHERE year > 0
                GROUP BY year ORDER BY year DESC
            """).fetchall()
            items = [{
                "type": "category",
                "name": str(r['year']),
                "id": str(r['year']),
                "path": f"years/{r['year']}",
                "count": r['n'],
            } for r in rows]
            return self._listing("Years", "years", "", items)

        try:
            year = int(rest)
        except ValueError:
            return None
        rows = self._album_rows("WHERE a.year = ?", (year,))
        if not rows:
            return None
        items = [self._album_item(r) for r in
                 sorted(rows, key=lambda r: _sort_key(r['album']))]
        return self._listing(str(year), f"years/{year}", "years", items)

    # playlists ------------------------------------------------------------

    def _playlists(self):
        if not self.playlist_dir or not self.playlist_dir.is_dir():
            return []
        try:
            return sorted(p for p in self.playlist_dir.glob('*.m3u*') if p.is_file())
        except OSError:
            return []

    def _browse_playlists(self, rest):
        pls = self._playlists()
        if not rest:
            items = [{
                "type": "category",
                "name": p.stem,
                "id": _enc(p.name),
                "path": f"playlists/{_enc(p.name)}",
            } for p in pls]
            return self._listing("Playlists", "playlists", "", items)

        fname = urllib.parse.unquote(rest)
        target = next((p for p in pls if p.name == fname), None)
        if not target:
            return None
        items = []
        for i, abs_path in enumerate(self._read_m3u(target)):
            row = self._conn.execute(
                "SELECT id, title, artist, length, album_id FROM items WHERE path = ?",
                (os.fsencode(abs_path),)).fetchone()
            if row:
                items.append({
                    "type": "track",
                    "name": row['title'] or _basename(abs_path),
                    "id": str(row['id']),
                    "path": f"playlists/{rest}/{i}",
                    "subtitle": row['artist'] or '',
                    "duration": int(row['length'] or 0),
                    "album_id": str(row['album_id'] or ''),
                })
            else:
                items.append({
                    "type": "track",
                    "name": _basename(abs_path),
                    "id": f"ext:{i}",
                    "path": f"playlists/{rest}/{i}",
                    "subtitle": "",
                    "_abs": abs_path,
                })
        return self._listing(target.stem, f"playlists/{rest}", "playlists", items)

    def _read_m3u(self, path):
        out = []
        try:
            text = path.read_text(encoding='utf-8', errors='replace')
        except OSError as e:
            log.warning("playlist %s unreadable: %s", path, e)
            return out
        base = path.parent
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            out.append(line if os.path.isabs(line) else str((base / line).resolve()))
        return out

    # ── playback resolution ──

    def tracks_for(self, path):
        """Resolve a browse path to an ordered list of playable tracks.

        Returns ``[{id, relpath, title, artist, album, album_id, duration}]``
        — ``relpath`` is what MPD's ``add`` takes.  Empty list if the path
        holds nothing playable.
        """
        if not path:
            return []
        with self._lock:
            return self._tracks_for(path)

    def _tracks_for(self, path):
        parts = path.split('/', 1)
        cat, rest = parts[0], (parts[1] if len(parts) > 1 else "")

        if cat == 'albums' and rest:
            seg = rest.split('/')
            if len(seg) == 1:
                return self._tracks_by_album(seg[0])
            return self._tracks_by_ids([seg[1]])
        if cat == 'artists' and rest:
            name = artist_unkey(rest.split('/')[0])
            return self._tracks_where("albumartist = ?", (name,))
        if cat == 'genres' and rest:
            genre = urllib.parse.unquote(rest.split('/')[0])
            return self._tracks_where("genre = ?", (genre,))
        if cat == 'years' and rest:
            try:
                return self._tracks_where("year = ?", (int(rest.split('/')[0]),))
            except ValueError:
                return []
        if cat == 'playlists' and rest:
            return self._tracks_by_playlist(rest)
        return []

    def _row_to_track(self, r):
        abs_path = _decode_path(r['path'])
        rel = self.relpath(abs_path)
        if not rel:
            log.warning("item %s is outside music_dir (%s) — skipping", abs_path, self._music_dir)
            return None
        return {
            "id": str(r['id']),
            "relpath": rel,
            "abspath": abs_path,
            "title": r['title'] or _basename(abs_path),
            "artist": r['artist'] or '',
            "album": r['album'] or '',
            "album_id": str(r['album_id'] or ''),
            "duration": int(r['length'] or 0),
        }

    _TRACK_COLS = "id, path, title, artist, album, album_id, length, track, disc"

    def _tracks_by_album(self, album_id):
        try:
            aid = int(album_id)
        except ValueError:
            return []
        rows = self._conn.execute(
            f"SELECT {self._TRACK_COLS} FROM items WHERE album_id = ? "
            "ORDER BY disc, track, title", (aid,)).fetchall()
        return [t for t in (self._row_to_track(r) for r in rows) if t]

    def _tracks_by_ids(self, ids):
        out = []
        for i in ids:
            try:
                iid = int(i)
            except ValueError:
                continue
            r = self._conn.execute(
                f"SELECT {self._TRACK_COLS} FROM items WHERE id = ?", (iid,)).fetchone()
            if r:
                t = self._row_to_track(r)
                if t:
                    out.append(t)
        return out

    def _tracks_where(self, clause, params):
        rows = self._conn.execute(
            f"SELECT {self._TRACK_COLS} FROM items "
            f"WHERE album_id IN (SELECT id FROM albums WHERE {clause}) "
            "ORDER BY album_id, disc, track, title", params).fetchall()
        return [t for t in (self._row_to_track(r) for r in rows) if t]

    def _tracks_by_playlist(self, rest):
        seg = rest.split('/')
        fname = urllib.parse.unquote(seg[0])
        target = next((p for p in self._playlists() if p.name == fname), None)
        if not target:
            return []
        paths = self._read_m3u(target)
        if len(seg) > 1:  # a single entry within the playlist
            try:
                paths = [paths[int(seg[1])]]
            except (ValueError, IndexError):
                return []
        out = []
        for abs_path in paths:
            r = self._conn.execute(
                f"SELECT {self._TRACK_COLS} FROM items WHERE path = ?",
                (os.fsencode(abs_path),)).fetchone()
            t = self._row_to_track(r) if r else None
            if t:
                out.append(t)
                continue
            # Not in the beets DB, but may still sit under music_dir.
            rel = self.relpath(abs_path)
            if rel:
                out.append({"id": "", "relpath": rel, "abspath": abs_path,
                            "title": _basename(abs_path), "artist": "", "album": "",
                            "album_id": "", "duration": 0})
        return out

    def track_by_relpath(self, rel):
        """MPD's current song (relative path) → beets metadata, or None."""
        if not rel or not self._music_dir:
            return None
        abs_path = os.path.join(self._music_dir, rel)
        with self._lock:
            r = self._conn.execute(
                f"SELECT {self._TRACK_COLS} FROM items WHERE path = ?",
                (os.fsencode(abs_path),)).fetchone()
            return self._row_to_track(r) if r else None


def _decode_path(blob):
    """beets stores paths as raw filesystem bytes."""
    if blob is None:
        return ''
    if isinstance(blob, bytes):
        return os.fsdecode(blob)
    return str(blob)


def _basename(p):
    return os.path.basename(_decode_path(p)) if p else ''


def _enc(s):
    """Percent-encode a free-text path segment ('Rock/Pop' is a real genre)."""
    return urllib.parse.quote(s or '', safe='')
