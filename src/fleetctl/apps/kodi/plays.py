"""Watched state for playback that never touches the library, as Kodi itself stores it.

Most viewing in this fleet starts from a TMDbHelper node and plays through a
provider addon, so the item is never a library movie or episode. Kodi still
records it: one `files` row per played `plugin://` URL, carrying `playCount`
and `lastPlayed`, under a `path` row for the addon's root, plus a `bookmark`
row of type 1 for a resume point. Browsing the same URL again is what makes
Kodi draw the watched tick, so moving those rows moves the tick.

`service.watchedlist` does not see any of it: the addon only reconciles
library items. On the home fleet these rows live in the shared `MyVideos*`
database on MariaDB, so every device sees them already; a device that keeps
a local library has its own copy, and nothing else reaches it.

Verified against the live home `MyVideos131` (2026-12-16): the three tables'
columns below, `lastPlayed` as `YYYY-MM-DD HH:MM:SS` text, `playCount` NULL on
an item that was started and not finished, and only type-1 bookmarks. The
same columns exist in Kodi's SQLite schema of the same version, so one store
serves both, differing only in placeholder style.

Only rows under a `plugin://` path are written. Library rows are the addon's
business (see `watched.py`), and their `idFile`s are referenced by library
tables this module must never have to keep consistent.

A play is only matched by its exact URL, and a device without a library shows
ticks only through the URLs its menus use — TMDbHelper's. So home's watched
state is also *translated* into TMDbHelper play rows for a pull: library
episodes and movies by their TMDb ids, and Umbrella plays by the ids in their
own URL. Without that, an episode watched from the library or through Umbrella
reaches such a device and draws nothing (seen 2026-12-16: an episode ticked
at home from the library was absent on the travelling device). Umbrella URLs also embed a
metadata blob that changes between listings, so one episode collects several
rows at home; the translation collapses them onto the one stable URL.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import parse_qs, urlsplit

from fleetctl.core.errors import FleetError

# Kodi's databases, relative to its profile root.
VIDEO_DB_DIR = "userdata/Database"

# `bookmark.type` for a resume point. Chapter and episode bookmarks (0 and 2)
# are per-device navigation, not watched state, and are left alone.
_RESUME = 1

# TMDbHelper's play URLs, as found in the home database: what its menus give
# each item as a path, and so the URL Kodi looks a tick up by.
TMDBHELPER_ROOT = "plugin://plugin.video.themoviedb.helper/"
_UMBRELLA_ROOT = "plugin://plugin.video.umbrella/"

_VIDEO_DB = re.compile(r"^(MyVideos(\d+))\.db$")

_READ = (
    "SELECT p.strPath, f.strFilename, f.playCount, f.lastPlayed, "
    "b.timeInSeconds, b.totalTimeInSeconds, b.player, b.playerState "
    "FROM files f JOIN path p ON p.idPath = f.idPath "
    "LEFT JOIN bookmark b ON b.idFile = f.idFile AND b.type = 1 "
    "WHERE p.strPath LIKE 'plugin://%' AND (f.playCount > 0 OR b.idBookmark IS NOT NULL)"
)


# Library items watched or part-watched, with the TMDb id TMDbHelper keys them by.
# An episode's id is its show's; Kodi keeps season and episode as text.
_LIBRARY_EPISODES = (
    "SELECT u.value, e.c12, e.c13, f.playCount, f.lastPlayed, b.timeInSeconds, b.totalTimeInSeconds, b.player, b.playerState "
    "FROM episode e JOIN files f ON f.idFile = e.idFile "
    "JOIN uniqueid u ON u.media_id = e.idShow AND u.media_type = 'tvshow' AND u.type = 'tmdb' "
    "LEFT JOIN bookmark b ON b.idFile = f.idFile AND b.type = 1 "
    "WHERE f.playCount > 0 OR b.idBookmark IS NOT NULL"
)
_LIBRARY_MOVIES = (
    "SELECT u.value, NULL, NULL, f.playCount, f.lastPlayed, b.timeInSeconds, b.totalTimeInSeconds, b.player, b.playerState "
    "FROM movie m JOIN files f ON f.idFile = m.idFile "
    "JOIN uniqueid u ON u.media_id = m.idMovie AND u.media_type = 'movie' AND u.type = 'tmdb' "
    "LEFT JOIN bookmark b ON b.idFile = f.idFile AND b.type = 1 "
    "WHERE f.playCount > 0 OR b.idBookmark IS NOT NULL"
)


@dataclass(frozen=True, slots=True)
class Resume:
    """Where playback of an item stopped.

    **PARAMETERS:**
        `seconds` (float): Position to resume from.  <br>
        `total_seconds` (float): The item's length, which Kodi uses to draw the progress bar.  <br>
        `player` (str): The player that recorded it, normally ``VideoPlayer``.  <br>
        `player_state` (str): Opaque player state; empty in every row seen.  <br>
    """

    seconds: float
    total_seconds: float
    player: str = "VideoPlayer"
    player_state: str = ""


@dataclass(frozen=True, slots=True)
class PluginPlay:
    """One played `plugin://` URL's state.

    **PARAMETERS:**
        `play_count` (int): Times finished; ``0`` for one only started.  <br>
        `last_played` (str): ``YYYY-MM-DD HH:MM:SS`` as Kodi writes it, or empty. The fixed width is what lets two be compared as text.  <br>
        `resume` (Resume | None): The resume point, if playback stopped part-way.  <br>
    """

    play_count: int
    last_played: str
    resume: Resume | None = None


# (`path.strPath`, `files.strFilename`): Kodi's own lookup key for a played item.
PlayKey = tuple[str, str]
Plays = dict[PlayKey, PluginPlay]


def tmdbhelper_key(tmdb_id: int, season: int | None = None, episode: int | None = None) -> PlayKey:
    """RETURNS: PlayKey: TMDbHelper's play URL for a movie, or for an episode when `season` and `episode` are given."""
    if season is None or episode is None:
        return (TMDBHELPER_ROOT, f"{TMDBHELPER_ROOT}?info=play&tmdb_type=movie&tmdb_id={tmdb_id}")
    return (TMDBHELPER_ROOT, f"{TMDBHELPER_ROOT}?info=play&tmdb_type=tv&tmdb_id={tmdb_id}&season={season}&episode={episode}")


def umbrella_as_tmdbhelper(plays: Plays) -> Plays:
    """Re-key Umbrella plays onto TMDbHelper's URL for the same item.

    Umbrella's URL carries the item's TMDb id (the show's, for an episode)
    and, for an episode, its season and episode. A URL without a numeric
    TMDb id is skipped: there is nothing to key it by.

    **PARAMETERS:**
        `plays` (Plays): Any plays; only those under Umbrella's root are read.  <br>

    **RETURNS:**
        `Plays`: One TMDbHelper row per item, the newest where Umbrella holds several.  <br>
    """
    translated: list[Plays] = []
    for (path, filename), play in plays.items():
        if path != _UMBRELLA_ROOT:
            continue
        query = parse_qs(urlsplit(filename).query)
        tmdb, season, episode = (_number(query, name) for name in ("tmdb", "season", "episode"))
        if tmdb is not None:
            translated.append({tmdbhelper_key(tmdb, season, episode): play})
    return newest(*translated)


def newest(*sources: Plays) -> Plays:
    """RETURNS: Plays: Every key in any source, holding the row last played. On a tie the earlier source's row stays."""
    merged: Plays = {}
    for source in sources:
        merged.update({key: play for key, play in source.items() if key not in merged or play.last_played > merged[key].last_played})
    return merged


def newer_plays(source: Plays, target: Plays) -> Plays:
    """Pick the rows `target` must take from `source`.

    A row moves when `target` lacks it or last played it earlier. The newer
    row wins whole — its play count and its resume point, including the
    absence of one, since finishing an item is what clears its resume point.
    On a tie the target keeps its own. Nothing is removed: a row missing
    from `source` says nothing about `target`'s.

    **PARAMETERS:**
        `source` (Plays): The copy being merged from.  <br>
        `target` (Plays): The copy being merged into.  <br>

    **RETURNS:**
        `Plays`: Only the rows to write into `target`.  <br>
    """
    return {key: play for key, play in source.items() if key not in target or play.last_played > target[key].last_played}


class PlayStore(Protocol):
    """The plugin-playback rows of one Kodi video database."""

    def read(self) -> Plays:
        """RETURNS: Plays: Every played or part-played `plugin://` row."""

    def read_library_as_tmdbhelper(self) -> Plays:
        """RETURNS: Plays: Watched or part-watched library episodes and movies, keyed by TMDbHelper's play URL for each."""

    def upsert(self, changes: Plays) -> None:
        """Write `changes` in one transaction.

        **PARAMETERS:**
            `changes` (Plays): Rows to write, normally from `newer_plays`.  <br>

        **RAISES:**
            `FleetError`: If the write failed. Nothing is committed.  <br>
        """

    def close(self) -> None:
        """Release the connection."""


class KodiPlayStore:
    """Kodi's video database, on SQLite (a device's file) or MariaDB (home).

    The SQL is the same on both — Kodi's own schema is — apart from the
    driver's placeholder. Rows are matched the way Kodi matches them: the
    first `path` row with the exact `strPath`, then the first `files` row
    under it with the exact `strFilename`. A missing one is inserted, as Kodi
    does on first play; neither is ever deleted.

    **PARAMETERS:**
        `connection` (Any): An open DB-API 2.0 connection with autocommit off.  <br>
        `placeholder` (str): ``?`` for `sqlite3`, ``%s`` for PyMySQL.  <br>
    """

    def __init__(self, connection: Any, placeholder: str) -> None:
        self._connection = connection
        self._p = placeholder

    def read(self) -> Plays:
        """RETURNS: Plays: Every played or part-played `plugin://` row. A file with two resume rows keeps the last one read."""
        rows = self._fetch(_READ)
        plays: Plays = {}
        for path, filename, count, last_played, seconds, total, player, state in rows:
            resume = None if seconds is None else Resume(float(seconds), float(total or 0), str(player or ""), str(state or ""))
            plays[(str(path), str(filename))] = PluginPlay(int(count or 0), str(last_played or ""), resume)
        return plays

    def read_library_as_tmdbhelper(self) -> Plays:
        """Library items watched or part-watched, keyed as TMDbHelper would play them.

        An item whose show or movie has no TMDb id in `uniqueid` is skipped:
        TMDbHelper could not have listed it either.

        **RETURNS:**
            `Plays`: One row per item, the newest where the library holds a duplicate.  <br>
        """
        rows: list[Plays] = []
        for tmdb, season, episode, count, last_played, seconds, total, player, state in self._fetch(_LIBRARY_EPISODES) + self._fetch(_LIBRARY_MOVIES):
            tmdb_id, season_no, episode_no = _int_or_none(tmdb), _int_or_none(season), _int_or_none(episode)
            if tmdb_id is None or (season is not None and (season_no is None or episode_no is None)):
                continue
            resume = None if seconds is None else Resume(float(seconds), float(total or 0), str(player or ""), str(state or ""))
            rows.append({tmdbhelper_key(tmdb_id, season_no, episode_no): PluginPlay(int(count or 0), str(last_played or ""), resume)})
        return newest(*rows)

    def upsert(self, changes: Plays) -> None:
        """Write `changes` in one transaction, rolled back whole on failure.

        **PARAMETERS:**
            `changes` (Plays): Rows to write.  <br>

        **RAISES:**
            `FleetError`: If the database refused the write. Nothing is committed.  <br>
        """
        if not changes:
            return
        cursor = self._connection.cursor()
        try:
            for (path, filename), play in changes.items():
                id_file = self._file_id(cursor, self._path_id(cursor, path), filename, play)
                cursor.execute(f"DELETE FROM bookmark WHERE idFile = {self._p} AND type = {_RESUME}", (id_file,))
                if play.resume is not None:
                    cursor.execute(
                        "INSERT INTO bookmark (idFile, timeInSeconds, totalTimeInSeconds, thumbNailImage, player, playerState, type) "
                        f"VALUES ({self._p}, {self._p}, {self._p}, '', {self._p}, {self._p}, {_RESUME})",
                        (id_file, play.resume.seconds, play.resume.total_seconds, play.resume.player, play.resume.player_state),
                    )
            self._connection.commit()
        except Exception as exc:  # sqlite3 and PyMySQL share no error base class
            self._connection.rollback()
            raise FleetError(f"Could not write Kodi's play records: {exc}") from exc
        finally:
            cursor.close()

    def close(self) -> None:
        """Close the connection."""
        self._connection.close()

    def _path_id(self, cursor: Any, path: str) -> int:
        cursor.execute(f"SELECT idPath FROM path WHERE strPath = {self._p} ORDER BY idPath LIMIT 1", (path,))
        row = cursor.fetchone()
        if row:
            return int(row[0])
        cursor.execute(f"INSERT INTO path (strPath) VALUES ({self._p})", (path,))
        return int(cursor.lastrowid)

    def _file_id(self, cursor: Any, id_path: int, filename: str, play: PluginPlay) -> int:
        # Kodi stores an unfinished item's count as NULL, not 0.
        count = play.play_count or None
        last = play.last_played or None
        cursor.execute(f"SELECT idFile FROM files WHERE idPath = {self._p} AND strFilename = {self._p} ORDER BY idFile LIMIT 1", (id_path, filename))
        row = cursor.fetchone()
        if row:
            cursor.execute(f"UPDATE files SET playCount = {self._p}, lastPlayed = {self._p} WHERE idFile = {self._p}", (count, last, int(row[0])))
            return int(row[0])
        cursor.execute(
            f"INSERT INTO files (idPath, strFilename, playCount, lastPlayed, dateAdded) VALUES ({self._p}, {self._p}, {self._p}, {self._p}, {self._p})",
            (id_path, filename, count, last, last),
        )
        return int(cursor.lastrowid)

    def _fetch(self, query: str) -> list[tuple[Any, ...]]:
        cursor = self._connection.cursor()
        try:
            cursor.execute(query)
            return list(cursor.fetchall())
        except Exception as exc:  # sqlite3 and PyMySQL share no error base class
            raise FleetError(f"Could not read Kodi's play records: {exc}") from exc
        finally:
            cursor.close()


PlayStoreOpener = Callable[[Any, str], PlayStore]


def open_sqlite_plays(path: Path) -> KodiPlayStore:
    """Open a local copy of a device's video database.

    **PARAMETERS:**
        `path` (Path): The copied `MyVideos*.db`. Must already exist: Kodi creates it, and a file made here would be one Kodi replaces.  <br>

    **RETURNS:**
        `KodiPlayStore`: An open store. The caller closes it.  <br>

    **RAISES:**
        `FleetError`: If the copy is torn or is not a Kodi video database. Raised before anything is written.  <br>
    """
    connection = sqlite3.connect(path)
    try:
        verdict = connection.execute("PRAGMA integrity_check").fetchone()
        if not verdict or verdict[0] != "ok":
            raise FleetError(f"{path.name} failed SQLite's integrity check: {verdict!r}")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        missing = {"path", "files", "bookmark"} - tables
        if missing:
            raise FleetError(f"{path.name} is not a Kodi video database: no {', '.join(sorted(missing))} table")
    except sqlite3.DatabaseError as exc:
        connection.close()
        raise FleetError(f"{path.name} is not a usable Kodi video database: {exc}") from exc
    except FleetError:
        connection.close()
        raise
    return KodiPlayStore(connection, "?")


def video_database(listing: str) -> str | None:
    """Pick Kodi's current video database out of a directory listing.

    Kodi leaves the previous version's file behind on an upgrade, so the
    highest-numbered one is the live one.

    **PARAMETERS:**
        `listing` (str): One file name per line, as `ls -1` prints them.  <br>

    **RETURNS:**
        `str | None`: The database name without `.db` (``MyVideos131``), or ``None`` if Kodi has not created one yet.  <br>
    """
    found = [(int(match.group(2)), match.group(1)) for line in listing.splitlines() if (match := _VIDEO_DB.match(line.strip()))]
    return max(found)[1] if found else None


def _number(query: dict[str, list[str]], name: str) -> int | None:
    """RETURNS: int | None: A query parameter as an int, or ``None`` when absent or not a number (Umbrella writes ``None``)."""
    values = query.get(name)
    return _int_or_none(values[0]) if values else None


def _int_or_none(value: Any) -> int | None:
    """RETURNS: int | None: `value` as an int, or ``None`` when it is not one."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None
