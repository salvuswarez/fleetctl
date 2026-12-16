"""Kodi's own play records for `plugin://` URLs: reading, merging, writing.

The `kodi_db` fixture builds the three tables as the live home `MyVideos131`
reports them. Rows are shaped like the ones seen
there: a TMDbHelper play URL, `lastPlayed` as fixed-width text, a part-played
item with a NULL `playCount` and a type-1 bookmark.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

import pytest

from fleetctl.apps.kodi.plays import PluginPlay, Resume, newer_plays, open_sqlite_plays, video_database
from fleetctl.core.errors import FleetError

ROOT = "plugin://plugin.video.themoviedb.helper/"
EPISODE = ROOT + "?info=play&tmdb_type=tv&tmdb_id=1000&season=1&episode=1"
MOVIE = ROOT + "?info=play&tmdb_type=movie&tmdb_id=2000"
OLD = PluginPlay(1, "2026-01-01 20:00:00")
NEW = PluginPlay(2, "2026-02-01 20:00:00")
PART = PluginPlay(0, "2026-03-01 20:00:00", Resume(600.0, 3000.0, "VideoPlayer", ""))


def _seed(path: Path, plays: dict[tuple[str, str], PluginPlay]) -> None:
    store = open_sqlite_plays(path)
    store.upsert(plays)
    store.close()


def _read(path: Path) -> dict[tuple[str, str], PluginPlay]:
    store = open_sqlite_plays(path)
    try:
        return store.read()
    finally:
        store.close()


def test_a_newer_play_moves_and_an_older_one_does_not() -> None:
    # Arrange
    source = {(ROOT, EPISODE): NEW, (ROOT, MOVIE): OLD}
    target = {(ROOT, EPISODE): OLD, (ROOT, MOVIE): NEW}

    # Act
    changes = newer_plays(source, target)

    # Assert
    assert changes == {(ROOT, EPISODE): NEW}


def test_a_tie_leaves_the_target_its_own_row() -> None:
    # Act / Assert
    assert newer_plays({(ROOT, MOVIE): PluginPlay(5, OLD.last_played)}, {(ROOT, MOVIE): OLD}) == {}


def test_a_play_the_target_lacks_always_moves() -> None:
    # Act / Assert
    assert newer_plays({(ROOT, MOVIE): OLD}, {}) == {(ROOT, MOVIE): OLD}


def test_rows_round_trip_through_a_kodi_database(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    db = kodi_db(tmp_path / "MyVideos131.db")

    # Act
    _seed(db, {(ROOT, EPISODE): NEW, (ROOT, MOVIE): PART})

    # Assert
    assert _read(db) == {(ROOT, EPISODE): NEW, (ROOT, MOVIE): PART}


def test_a_part_played_item_is_stored_the_way_kodi_stores_it(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    """Kodi writes NULL, not 0, for an item started and not finished."""
    # Arrange
    db = kodi_db(tmp_path / "MyVideos131.db")

    # Act
    _seed(db, {(ROOT, MOVIE): PART})

    # Assert
    connection = sqlite3.connect(db)
    assert connection.execute("SELECT playCount FROM files").fetchall() == [(None,)]
    assert connection.execute("SELECT type, timeInSeconds FROM bookmark").fetchall() == [(1, 600.0)]


def test_writing_reuses_the_existing_path_and_file_rows(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    """A second row per URL would leave Kodi reading whichever it found first."""
    # Arrange
    db = kodi_db(tmp_path / "MyVideos131.db")
    _seed(db, {(ROOT, EPISODE): OLD})

    # Act
    _seed(db, {(ROOT, EPISODE): NEW, (ROOT, MOVIE): OLD})

    # Assert
    connection = sqlite3.connect(db)
    assert connection.execute("SELECT COUNT(*) FROM path").fetchone() == (1,)
    assert connection.execute("SELECT COUNT(*) FROM files WHERE strFilename = ?", (EPISODE,)).fetchone() == (1,)
    assert _read(db)[(ROOT, EPISODE)] == NEW


def test_finishing_an_item_clears_its_resume_point(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    db = kodi_db(tmp_path / "MyVideos131.db")
    _seed(db, {(ROOT, MOVIE): PART})
    finished = PluginPlay(1, "2026-04-01 20:00:00")

    # Act
    _seed(db, {(ROOT, MOVIE): finished})

    # Assert
    assert _read(db)[(ROOT, MOVIE)] == finished


def test_library_rows_are_neither_read_nor_touched(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    """Library items are the addon's; their file rows are referenced by library tables."""
    # Arrange
    db = kodi_db(tmp_path / "MyVideos131.db")
    connection = sqlite3.connect(db)
    connection.execute("INSERT INTO path (idPath, strPath) VALUES (1, 'smb://192.168.1.50/TV/')")
    connection.execute("INSERT INTO files (idFile, idPath, strFilename, playCount, lastPlayed) VALUES (1, 1, 'Show.S01E01.mkv', 3, '2026-01-01 20:00:00')")
    connection.commit()

    # Act
    plays = _read(db)

    # Assert
    assert plays == {}


def test_a_database_that_is_not_kodis_is_refused_before_any_write(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    other = tmp_path / "other.db"
    sqlite3.connect(other).execute("CREATE TABLE unrelated (x INTEGER)")

    # Act / Assert
    with pytest.raises(FleetError, match="not a Kodi video database"):
        open_sqlite_plays(other)


def test_a_torn_copy_is_refused(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    torn = tmp_path / "MyVideos131.db"
    torn.write_bytes(b"SQLite format 3\x00" + b"\x00" * 50)

    # Act / Assert
    with pytest.raises(FleetError):
        open_sqlite_plays(torn)


@pytest.mark.parametrize(
    ("listing", "expected"),
    [
        ("MyVideos131.db\nTextures13.db\nAddons33.db\n", "MyVideos131"),
        ("MyVideos121.db\nMyVideos131.db\n", "MyVideos131"),
        ("MyVideos131.db-journal\nTextures13.db\n", None),
        ("", None),
    ],
)
def test_the_live_video_database_is_the_highest_version(listing: str, expected: str | None) -> None:
    # Act / Assert
    assert video_database(listing) == expected
