"""The watched-list model, its merge rule, and both storage adapters.

The schema and the conflict rule are `service.watchedlist`'s own, read off the
addon's source. No test here reaches a real database server: the MariaDB
adapter runs against a recording DB-API double.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from fleetctl.apps.kodi import watched
from fleetctl.apps.kodi.watched import MariaDbSettings, MariaDbWatchedStore, Play, SqliteWatchedStore, WatchedList, newer_in
from fleetctl.core.config.secrets import Secret
from fleetctl.core.errors import FleetError

WATCHED_AT_HOME = Play(play_count=1, last_played=1_700_000_000, last_change=1_700_000_000, title="Example Movie")
WATCHED_ON_TRIP = Play(play_count=2, last_played=1_800_000_000, last_change=1_800_000_000, title="Example Movie")
UNWATCHED_LATER = Play(play_count=0, last_played=1_700_000_000, last_change=1_900_000_000, title="Example Movie")


# --- merge rule -------------------------------------------------------------


def test_a_row_the_target_lacks_is_sent() -> None:
    # Act
    changes = newer_in(WatchedList(movies={1: WATCHED_AT_HOME}), WatchedList())

    # Assert
    assert changes.movies == {1: WATCHED_AT_HOME}


def test_the_newer_last_change_wins_in_either_direction() -> None:
    """Pull before a trip and push after it: both must keep the trip's view."""
    # Arrange
    home, deck = WatchedList(movies={1: WATCHED_AT_HOME}), WatchedList(movies={1: WATCHED_ON_TRIP})

    # Act / Assert
    assert newer_in(home, deck).movies == {}
    assert newer_in(deck, home).movies == {1: WATCHED_ON_TRIP}


def test_an_explicit_unwatch_is_a_change_like_any_other() -> None:
    """The addon records "unwatched" as a row with play count 0 and its own
    timestamp. Treating it as absent would resurrect the watched mark."""
    # Act
    changes = newer_in(WatchedList(movies={1: UNWATCHED_LATER}), WatchedList(movies={1: WATCHED_ON_TRIP}))

    # Assert
    assert changes.movies[1].play_count == 0


def test_a_tie_keeps_the_target_row() -> None:
    # Arrange
    same_time = Play(play_count=3, last_played=0, last_change=WATCHED_AT_HOME.last_change)

    # Act / Assert
    assert newer_in(WatchedList(movies={1: same_time}), WatchedList(movies={1: WATCHED_AT_HOME})).movies == {}


def test_nothing_is_ever_removed_from_the_target() -> None:
    # Act
    changes = newer_in(WatchedList(), WatchedList(movies={1: WATCHED_AT_HOME}, episodes={(7, 1, 2): WATCHED_AT_HOME}))

    # Assert
    assert len(changes) == 0


def test_episodes_merge_per_show_season_and_episode() -> None:
    # Arrange
    source = WatchedList(episodes={(7, 1, 1): WATCHED_ON_TRIP, (7, 1, 2): WATCHED_AT_HOME}, shows={7: "Example Show"})
    target = WatchedList(episodes={(7, 1, 1): WATCHED_AT_HOME, (7, 1, 2): WATCHED_ON_TRIP})

    # Act
    changes = newer_in(source, target)

    # Assert
    assert changes.episodes == {(7, 1, 1): WATCHED_ON_TRIP}
    assert changes.shows == {7: "Example Show"}


# --- SQLite adapter -----------------------------------------------------------


def test_a_new_file_gets_the_addons_own_schema(tmp_path: Path) -> None:
    # Arrange
    path = tmp_path / "watchedlist.db"

    # Act
    SqliteWatchedStore(path).close()

    # Assert
    with closing(sqlite3.connect(path)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {"movie_watched", "episode_watched", "tvshows"}


def test_sqlite_round_trips_and_upserts_in_place(tmp_path: Path) -> None:
    # Arrange
    store = SqliteWatchedStore(tmp_path / "watchedlist.db")
    store.upsert(WatchedList(movies={1: WATCHED_AT_HOME}, episodes={(7, 1, 2): WATCHED_AT_HOME}, shows={7: "Example Show"}))

    # Act
    store.upsert(WatchedList(movies={1: WATCHED_ON_TRIP}, shows={7: "Renamed"}))
    read = store.read()
    store.close()

    # Assert
    assert read.movies == {1: WATCHED_ON_TRIP}
    assert read.episodes == {(7, 1, 2): Play(1, 1_700_000_000, 1_700_000_000)}
    assert read.shows == {7: "Example Show"}


def test_sqlite_reads_nulls_as_zero_like_the_addon(tmp_path: Path) -> None:
    # Arrange
    path = tmp_path / "watchedlist.db"
    SqliteWatchedStore(path).close()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO movie_watched VALUES (5, 1, NULL, NULL, NULL)")

    # Act
    store = SqliteWatchedStore(path)
    read = store.read()
    store.close()

    # Assert
    assert read.movies[5] == Play(1, 0, 0, "")


def test_a_file_that_is_not_a_database_is_refused(tmp_path: Path) -> None:
    """A copy torn mid-write must stop the step, not merge as empty."""
    # Arrange
    path = tmp_path / "watchedlist.db"
    path.write_bytes(b"this is not sqlite" * 100)

    # Act / Assert
    with pytest.raises(FleetError, match="not a usable"):
        SqliteWatchedStore(path)


# --- MariaDB adapter ----------------------------------------------------------


class RecordingCursor:
    def __init__(self, connection: RecordingConnection) -> None:
        self._connection = connection
        self._rows: list[tuple[Any, ...]] = []

    def execute(self, query: str) -> None:
        self._connection.queries.append(query)
        self._rows = next((rows for marker, rows in self._connection.tables.items() if f"FROM {marker}" in query), [])

    def executemany(self, query: str, rows: list[tuple[Any, ...]]) -> None:
        if self._connection.fail_on and self._connection.fail_on in query:
            raise RuntimeError("server went away")
        self._connection.written.append((query, rows))

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def close(self) -> None:
        pass


class RecordingConnection:
    def __init__(self, tables: dict[str, list[tuple[Any, ...]]] | None = None, fail_on: str = "") -> None:
        self.tables = tables or {}
        self.fail_on = fail_on
        self.queries: list[str] = []
        self.written: list[tuple[str, list[tuple[Any, ...]]]] = []
        self.committed = self.rolled_back = self.closed = False

    def cursor(self) -> RecordingCursor:
        return RecordingCursor(self)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


def test_mariadb_reads_timestamps_through_unix_timestamp() -> None:
    """The MySQL schema stores DATETIME; the addon converts at the SQL
    boundary, so this must too, or the two disagree by the server's offset."""
    # Arrange
    connection = RecordingConnection(
        {
            "movie_watched": [(1, 1, 1_700_000_000, 1_700_000_000.0, "Example Movie")],
            "episode_watched": [(7, 1, 2, 1, None, 1_700_000_000)],
            "tvshows": [(7, "Example Show")],
        }
    )

    # Act
    read = MariaDbWatchedStore(connection).read()

    # Assert
    assert all("UNIX_TIMESTAMP(lastChange)" in query for query in connection.queries if "watched" in query)
    assert read.movies == {1: WATCHED_AT_HOME}
    assert read.episodes == {(7, 1, 2): Play(1, 0, 1_700_000_000)}
    assert read.shows == {7: "Example Show"}


def test_mariadb_upsert_commits_once_and_maps_zero_to_null() -> None:
    # Arrange
    connection = RecordingConnection()

    # Act
    MariaDbWatchedStore(connection).upsert(WatchedList(movies={1: WATCHED_ON_TRIP}))

    # Assert
    movie_query, movie_rows = connection.written[0]
    assert "FROM_UNIXTIME(NULLIF(%s, 0))" in movie_query
    assert "ON DUPLICATE KEY UPDATE" in movie_query
    assert movie_rows == [(1, 2, 1_800_000_000, 1_800_000_000, "Example Movie")]
    assert connection.committed and not connection.rolled_back


def test_a_failed_mariadb_write_rolls_back_everything() -> None:
    # Arrange
    connection = RecordingConnection(fail_on="episode_watched")

    # Act / Assert
    with pytest.raises(FleetError, match="Could not write the home watched list"):
        MariaDbWatchedStore(connection).upsert(WatchedList(movies={1: WATCHED_ON_TRIP}))
    assert connection.rolled_back and not connection.committed


# --- settings -----------------------------------------------------------------


def test_settings_refuse_a_missing_block() -> None:
    # Act / Assert
    with pytest.raises(FleetError, match="kodi.watched_sync.host"):
        MariaDbSettings.from_mapping(None)


def test_settings_keep_a_resolved_ref_wrapped_until_connect() -> None:
    """`str()` on a Secret yields its mask, which is truthy — a check would
    pass and the server would get the mask as the password."""
    # Act
    settings = MariaDbSettings.from_mapping({"host": "192.168.1.50", "user": "kodi", "password": Secret("example-password")})

    # Assert
    assert isinstance(settings.password, Secret)
    assert "example-password" not in repr(settings)
    assert settings.reveal_password() == "example-password"
    assert (settings.port, settings.database) == (3306, "WatchedList")


def test_a_refused_connection_is_a_fleet_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange
    import pymysql

    def refuse(**_: Any) -> None:
        raise pymysql.err.OperationalError(2003, "Can't connect")

    monkeypatch.setattr(pymysql, "connect", refuse)

    # Act / Assert
    with pytest.raises(FleetError, match="192.168.1.50:3306"):
        watched.open_mariadb(MariaDbSettings(host="192.168.1.50"))
