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

Only rows under a `plugin://` path are read or written. Library rows are the
addon's business (see `watched.py`), and their `idFile`s are referenced by
library tables this module must never have to keep consistent.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from fleetctl.core.errors import FleetError

# Kodi's databases, relative to its profile root.
VIDEO_DB_DIR = "userdata/Database"

# `bookmark.type` for a resume point. Chapter and episode bookmarks (0 and 2)
# are per-device navigation, not watched state, and are left alone.
_RESUME = 1

_VIDEO_DB = re.compile(r"^(MyVideos(\d+))\.db$")

_READ = (
    "SELECT p.strPath, f.strFilename, f.playCount, f.lastPlayed, "
    "b.timeInSeconds, b.totalTimeInSeconds, b.player, b.playerState "
    "FROM files f JOIN path p ON p.idPath = f.idPath "
    "LEFT JOIN bookmark b ON b.idFile = f.idFile AND b.type = 1 "
    "WHERE p.strPath LIKE 'plugin://%' AND (f.playCount > 0 OR b.idBookmark IS NOT NULL)"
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
