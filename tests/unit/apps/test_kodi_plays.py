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

from fleetctl.apps.kodi.plays import PluginPlay, Resume, newer_plays, newest, open_sqlite_plays, tmdbhelper_key, umbrella_as_tmdbhelper, video_database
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


# --- Re-keying onto TMDbHelper's play URL ------------------------------------

UMBRELLA = "plugin://plugin.video.umbrella/"


def _umbrella_url(tmdb: str, season: str | None = None, episode: str | None = None, blob: str = "a") -> str:
    tail = f"&season={season}&episode={episode}" if season is not None else ""
    return f"{UMBRELLA}?action=play_Item&title=Example&year=2024&imdb=tt0000001&tmdb={tmdb}{tail}&meta=%7B%22votes%22%3A+{blob}%7D"


def _library(db: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db)
    connection.execute("INSERT INTO path (idPath, strPath) VALUES (1, 'smb://192.168.1.50/TV/')")
    connection.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (56, 'tvshow', '1000', 'tmdb')")
    connection.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (56, 'tvshow', '400000', 'tvdb')")
    return connection


def test_a_watched_library_episode_becomes_the_tmdbhelper_play_of_its_show(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    db = kodi_db(tmp_path / "MyVideos131.db")
    connection = _library(db)
    connection.execute("INSERT INTO files (idFile, idPath, strFilename, playCount, lastPlayed) VALUES (1, 1, 'S02E01.strm', 1, '2026-12-14 15:52:30')")
    connection.execute("INSERT INTO episode (idFile, c12, c13, idShow) VALUES (1, '2', '1', 56)")
    connection.execute("INSERT INTO files (idFile, idPath, strFilename, playCount, lastPlayed) VALUES (2, 1, 'S02E03.strm', NULL, NULL)")
    connection.execute("INSERT INTO episode (idFile, c12, c13, idShow) VALUES (2, '2', '3', 56)")
    connection.commit()

    # Act
    store = open_sqlite_plays(db)
    plays = store.read_library_as_tmdbhelper()
    store.close()

    # Assert
    assert plays == {tmdbhelper_key(1000, 2, 1): PluginPlay(1, "2026-12-14 15:52:30")}
    assert plays.popitem()[0][1] == ROOT + "?info=play&tmdb_type=tv&tmdb_id=1000&season=2&episode=1"


def test_a_watched_library_movie_becomes_its_tmdbhelper_play(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    db = kodi_db(tmp_path / "MyVideos131.db")
    connection = _library(db)
    connection.execute("INSERT INTO files (idFile, idPath, strFilename, playCount, lastPlayed) VALUES (1, 1, 'Movie.strm', 1, '2026-12-14 15:52:30')")
    connection.execute("INSERT INTO movie (idMovie, idFile) VALUES (7, 1)")
    connection.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (7, 'movie', '2000', 'tmdb')")
    connection.commit()

    # Act
    store = open_sqlite_plays(db)
    plays = store.read_library_as_tmdbhelper()
    store.close()

    # Assert
    assert plays == {(ROOT, MOVIE): PluginPlay(1, "2026-12-14 15:52:30")}


def test_a_library_item_without_a_tmdb_id_is_skipped(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> None:
    # Arrange
    db = kodi_db(tmp_path / "MyVideos131.db")
    connection = _library(db)
    connection.execute("INSERT INTO files (idFile, idPath, strFilename, playCount, lastPlayed) VALUES (1, 1, 'S01E01.strm', 1, '2026-12-14 15:52:30')")
    connection.execute("INSERT INTO episode (idFile, c12, c13, idShow) VALUES (1, '1', '1', 99)")
    connection.commit()

    # Act
    store = open_sqlite_plays(db)
    plays = store.read_library_as_tmdbhelper()
    store.close()

    # Assert
    assert plays == {}


def test_umbrella_plays_of_one_episode_collapse_onto_its_tmdbhelper_play() -> None:
    """Umbrella's URL embeds metadata that drifts, so one episode collects several rows."""
    # Arrange
    plays = {
        (UMBRELLA, _umbrella_url("1000", "2", "2", blob="12")): PluginPlay(1, "2026-12-08 20:53:51"),
        (UMBRELLA, _umbrella_url("1000", "2", "2", blob="13")): PluginPlay(1, "2026-12-12 16:43:23"),
        (UMBRELLA, _umbrella_url("2000")): OLD,
    }

    # Act
    translated = umbrella_as_tmdbhelper(plays)

    # Assert
    assert translated == {tmdbhelper_key(1000, 2, 2): PluginPlay(1, "2026-12-12 16:43:23"), (ROOT, MOVIE): OLD}


def test_an_umbrella_url_without_a_tmdb_id_is_skipped() -> None:
    # Act / Assert
    assert umbrella_as_tmdbhelper({(UMBRELLA, f"{UMBRELLA}?action=play_Item&tmdb=None&season=1&episode=1"): OLD}) == {}


def test_newest_keeps_the_row_last_played_across_sources() -> None:
    # Act
    merged = newest({(ROOT, MOVIE): OLD, (ROOT, EPISODE): NEW}, {(ROOT, MOVIE): NEW, (ROOT, EPISODE): OLD})

    # Assert
    assert merged == {(ROOT, MOVIE): NEW, (ROOT, EPISODE): NEW}
