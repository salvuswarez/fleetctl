"""Watched history as the `service.watchedlist` addon stores it, and how two copies merge.

The addon keeps its own database beside Kodi's library: one row per movie
keyed by IMDb number, one per episode keyed by show id, season and episode.
It reconciles that database with Kodi's library on every run. So moving
watched history between two Kodi installs only has to move the addon's rows —
the addon on the receiving side writes them into Kodi itself. That keeps this
module out of Kodi's `MyVideos*.db`, whose schema changes with every major
version.

Schema and conflict rule read off the addon's source (`service.watchedlist`
1.3.7, `lib/watchedlist/watchedlist.py`): timestamps are unix seconds in its
SQLite file and `DATETIME` in MySQL, and between two versions of one row the
newer `lastChange` wins. That rule is used unchanged here, so a merge made by
fleetctl and one made by the addon cannot disagree.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol

from fleetctl.apps.kodi.plays import KodiPlayStore, PlayStore
from fleetctl.core.config.secrets import Secret
from fleetctl.core.errors import FleetError

# The addon's schema on the home server, as every Fire Stick's `mysql_db` names
# it. Verified against the live server 2026-12-16: `WatchedList` is refused.
DEFAULT_DATABASE = "watchedlist"

# Where the addon keeps its file when `extdb` is off, relative to Kodi's
# profile root. `db_format: "0"` in `deck.yml` selects this file.
ADDON_DB = "userdata/addon_data/service.watchedlist/watchedlist.db"

# The addon's own SQLite DDL, verbatim. Used to create the file on a device
# that has never run the addon: it creates tables `IF NOT EXISTS`, so a file
# made here is one it adopts rather than replaces.
_SQLITE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS movie_watched (idMovieImdb INTEGER PRIMARY KEY,playCount INTEGER,lastChange INTEGER,lastPlayed INTEGER,title TEXT)",
    "CREATE TABLE IF NOT EXISTS episode_watched (idShow INTEGER, season INTEGER, episode INTEGER, playCount INTEGER,lastChange INTEGER,lastPlayed INTEGER, PRIMARY KEY (idShow, season, episode))",
    "CREATE TABLE IF NOT EXISTS tvshows (idShow INTEGER, title TEXT, PRIMARY KEY (idShow))",
)


@dataclass(frozen=True, slots=True)
class Play:
    """One movie's or episode's watched state.

    **PARAMETERS:**
        `play_count` (int): Times watched. ``0`` is a real state — an explicit "unwatched" with its own `last_change` — not an absent row.  <br>
        `last_played` (int): Unix seconds, ``0`` when never played.  <br>
        `last_change` (int): Unix seconds of the last edit to this row. The conflict rule keys off this alone.  <br>
        `title` (str): Display title. Movies only; episodes leave it empty.  <br>
    """

    play_count: int
    last_played: int
    last_change: int
    title: str = ""


MovieKey = int
EpisodeKey = tuple[int, int, int]


@dataclass(slots=True)
class WatchedList:
    """Everything one copy of the addon's database holds.

    **PARAMETERS:**
        `movies` (dict[int, Play]): IMDb number (``tt`` prefix stripped) to state.  <br>
        `episodes` (dict[tuple[int, int, int], Play]): ``(show id, season, episode)`` to state.  <br>
        `shows` (dict[int, str]): Show id to title. Lookup data the addon displays; it carries no watched state.  <br>
    """

    movies: dict[MovieKey, Play] = field(default_factory=dict)
    episodes: dict[EpisodeKey, Play] = field(default_factory=dict)
    shows: dict[int, str] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.movies) + len(self.episodes)


def newer_in(source: WatchedList, target: WatchedList) -> WatchedList:
    """Pick the rows `target` must take from `source`.

    A row moves when `target` lacks it, or holds an older `last_change`. On a
    tie the target keeps its own: re-sending identical rows is churn, and a
    tie between differing rows has no winner to pick. Nothing is ever
    removed — a row missing from `source` says nothing about `target`'s.

    **PARAMETERS:**
        `source` (WatchedList): The copy being merged from.  <br>
        `target` (WatchedList): The copy being merged into.  <br>

    **RETURNS:**
        `WatchedList`: Only the rows to upsert into `target`, plus show titles it lacks. Empty when `target` is already current.  <br>
    """
    return WatchedList(
        movies={key: play for key, play in source.movies.items() if _wins(play, target.movies.get(key))},
        episodes={key: play for key, play in source.episodes.items() if _wins(play, target.episodes.get(key))},
        shows={key: title for key, title in source.shows.items() if key not in target.shows},
    )


def _wins(candidate: Play, current: Play | None) -> bool:
    """RETURNS: bool: Whether `candidate` replaces `current` under the addon's rule."""
    return current is None or candidate.last_change > current.last_change


class WatchedStore(Protocol):
    """One copy of the addon's database, wherever it lives."""

    def read(self) -> WatchedList:
        """RETURNS: WatchedList: Every row this copy holds."""

    def upsert(self, changes: WatchedList) -> None:
        """Write `changes` in one transaction, replacing rows with the same key.

        **PARAMETERS:**
            `changes` (WatchedList): Rows to write, normally from `newer_in`.  <br>

        **RAISES:**
            `FleetError`: If the write failed. Nothing is committed.  <br>
        """

    def close(self) -> None:
        """Release the connection."""


class SqliteWatchedStore:
    """The addon's local file — the copy on a device in file mode.

    Opened on a local copy: a step pulls the file off the device, merges into
    it here, and pushes it back. The schema is created if absent so a device
    whose addon has never run can still receive history.

    **PARAMETERS:**
        `path` (Path): The local SQLite file. Created if missing.  <br>

    **RAISES:**
        `FleetError`: If the file is not a usable SQLite database. A torn copy — read while the addon was writing — fails here rather than merging garbage.  <br>
    """

    def __init__(self, path: Path) -> None:
        self._connection = sqlite3.connect(path)
        try:
            verdict = self._connection.execute("PRAGMA integrity_check").fetchone()
            if not verdict or verdict[0] != "ok":
                raise FleetError(f"{path.name} failed SQLite's integrity check: {verdict!r}")
            for statement in _SQLITE_SCHEMA:
                self._connection.execute(statement)
            self._connection.commit()
        except sqlite3.DatabaseError as exc:
            self._connection.close()
            raise FleetError(f"{path.name} is not a usable watched-list database: {exc}") from exc
        except FleetError:
            self._connection.close()
            raise

    def read(self) -> WatchedList:
        """RETURNS: WatchedList: Every row in the file."""
        rows = self._connection.execute("SELECT idMovieImdb, playCount, lastPlayed, lastChange, title FROM movie_watched").fetchall()
        episodes = self._connection.execute("SELECT idShow, season, episode, playCount, lastPlayed, lastChange FROM episode_watched").fetchall()
        shows = self._connection.execute("SELECT idShow, title FROM tvshows").fetchall()
        return _assemble(rows, episodes, shows)

    def upsert(self, changes: WatchedList) -> None:
        """Write `changes` in one transaction.

        **PARAMETERS:**
            `changes` (WatchedList): Rows to write.  <br>

        **RAISES:**
            `FleetError`: If SQLite refused the write. Nothing is committed.  <br>
        """
        try:
            with self._connection:
                self._connection.executemany(
                    "INSERT INTO movie_watched (idMovieImdb, playCount, lastChange, lastPlayed, title) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(idMovieImdb) DO UPDATE SET playCount = excluded.playCount, lastChange = excluded.lastChange, "
                    "lastPlayed = excluded.lastPlayed, title = excluded.title",
                    [(key, play.play_count, play.last_change, play.last_played, play.title) for key, play in changes.movies.items()],
                )
                self._connection.executemany(
                    "INSERT INTO episode_watched (idShow, season, episode, playCount, lastChange, lastPlayed) VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(idShow, season, episode) DO UPDATE SET playCount = excluded.playCount, "
                    "lastChange = excluded.lastChange, lastPlayed = excluded.lastPlayed",
                    [(*key, play.play_count, play.last_change, play.last_played) for key, play in changes.episodes.items()],
                )
                self._connection.executemany("INSERT OR IGNORE INTO tvshows (idShow, title) VALUES (?, ?)", list(changes.shows.items()))
        except sqlite3.DatabaseError as exc:
            raise FleetError(f"Could not write the watched-list file: {exc}") from exc

    def close(self) -> None:
        """Close the file."""
        self._connection.close()


@dataclass(frozen=True, slots=True)
class MariaDbSettings:
    """Where the home copy of the addon's database lives.

    **PARAMETERS:**
        `host` (str): Server address.  <br>
        `port` (int): Server port. Defaults to ``3306``.  <br>
        `database` (str): The addon's schema name. Defaults to ``watchedlist``: what this fleet's addons are set to, and not the addon's own ``WatchedList`` default — MariaDB on Linux compares schema names case-sensitively, so the wrong case is "Unknown database".  <br>
        `user` (Secret | str): Login, normally a resolved `!ref`.  <br>
        `password` (Secret | str): Password, normally a resolved `!ref`. Never logged: unwrapped only when the connection is opened.  <br>
        `connect_timeout_s` (int): Seconds to wait for the server before giving up. Defaults to ``10``.  <br>
    """

    host: str
    port: int = 3306
    database: str = DEFAULT_DATABASE
    user: Secret | str = ""
    password: Secret | str = ""
    connect_timeout_s: int = 10

    @classmethod
    def from_mapping(cls, data: Any) -> MariaDbSettings:
        """Read settings from the resolved `kodi.watched_sync` config block.

        **PARAMETERS:**
            `data` (Any): The block, normally a mapping.  <br>

        **RETURNS:**
            `MariaDbSettings`: Settings with defaults for anything unset.  <br>

        **RAISES:**
            `FleetError`: If the block is absent or names no host — the step cannot guess where the home database is.  <br>
        """
        if not isinstance(data, Mapping) or not data.get("host"):
            raise FleetError("Watched-list sync is not configured: set kodi.watched_sync.host (and user/password as !ref) in fleet.yml")
        return cls(
            host=str(data["host"]),
            port=int(data.get("port", 3306)),
            database=str(data.get("database") or DEFAULT_DATABASE),
            user=_secret_or_str(data.get("user", "")),
            password=_secret_or_str(data.get("password", "")),
            connect_timeout_s=int(data.get("connect_timeout_s", 10)),
        )

    def reveal_user(self) -> str:
        """RETURNS: str: The login in clear, for the connection call only."""
        return _reveal(self.user)

    def reveal_password(self) -> str:
        """RETURNS: str: The password in clear, for the connection call only."""
        return _reveal(self.password)


class MariaDbWatchedStore:
    """The home copy, in the MySQL-mode schema the addon creates on MariaDB.

    Timestamps are converted at the SQL boundary with the addon's own
    functions — `UNIX_TIMESTAMP` out, `FROM_UNIXTIME` in — so the server's
    session time zone treats them exactly as the addon's writes do. A zero
    goes in as `NULL`, which is what the addon reads back as zero.

    **PARAMETERS:**
        `connection` (Any): An open DB-API 2.0 connection with `%s` placeholders and autocommit off. The default opener passes a PyMySQL one; tests pass a double.  <br>
    """

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def read(self) -> WatchedList:
        """RETURNS: WatchedList: Every row in the home database."""
        movies = self._fetch("SELECT idMovieImdb, playCount, UNIX_TIMESTAMP(lastPlayed), UNIX_TIMESTAMP(lastChange), title FROM movie_watched")
        episodes = self._fetch("SELECT idShow, season, episode, playCount, UNIX_TIMESTAMP(lastPlayed), UNIX_TIMESTAMP(lastChange) FROM episode_watched")
        shows = self._fetch("SELECT idShow, title FROM tvshows")
        return _assemble(movies, episodes, shows)

    def upsert(self, changes: WatchedList) -> None:
        """Write `changes` in one transaction, rolled back whole on failure.

        **PARAMETERS:**
            `changes` (WatchedList): Rows to write.  <br>

        **RAISES:**
            `FleetError`: If the server refused the write. Nothing is committed.  <br>
        """
        cursor = self._connection.cursor()
        try:
            cursor.executemany(
                "INSERT INTO movie_watched (idMovieImdb, playCount, lastChange, lastPlayed, title) "
                "VALUES (%s, %s, FROM_UNIXTIME(NULLIF(%s, 0)), FROM_UNIXTIME(NULLIF(%s, 0)), %s) "
                "ON DUPLICATE KEY UPDATE playCount = VALUES(playCount), lastChange = VALUES(lastChange), "
                "lastPlayed = VALUES(lastPlayed), title = VALUES(title)",
                [(key, play.play_count, play.last_change, play.last_played, play.title) for key, play in changes.movies.items()],
            )
            cursor.executemany(
                "INSERT INTO episode_watched (idShow, season, episode, playCount, lastChange, lastPlayed) "
                "VALUES (%s, %s, %s, %s, FROM_UNIXTIME(NULLIF(%s, 0)), FROM_UNIXTIME(NULLIF(%s, 0))) "
                "ON DUPLICATE KEY UPDATE playCount = VALUES(playCount), lastChange = VALUES(lastChange), lastPlayed = VALUES(lastPlayed)",
                [(*key, play.play_count, play.last_change, play.last_played) for key, play in changes.episodes.items()],
            )
            cursor.executemany("INSERT IGNORE INTO tvshows (idShow, title) VALUES (%s, %s)", list(changes.shows.items()))
            self._connection.commit()
        except Exception as exc:  # the driver's own error hierarchy is not importable here
            self._connection.rollback()
            raise FleetError(f"Could not write the home watched list: {exc}") from exc
        finally:
            cursor.close()

    def close(self) -> None:
        """Close the connection."""
        self._connection.close()

    def _fetch(self, query: str) -> list[tuple[Any, ...]]:
        cursor = self._connection.cursor()
        try:
            cursor.execute(query)
            return list(cursor.fetchall())
        except Exception as exc:  # the driver's own error hierarchy is not importable here
            raise FleetError(f"Could not read the home watched list: {exc}") from exc
        finally:
            cursor.close()


StoreOpener = Callable[[MariaDbSettings], WatchedStore]


def open_mariadb(settings: MariaDbSettings) -> WatchedStore:
    """Connect to the home copy of the addon's database.

    **PARAMETERS:**
        `settings` (MariaDbSettings): Where to connect.  <br>

    **RETURNS:**
        `WatchedStore`: An open store. The caller closes it.  <br>

    **RAISES:**
        `FleetError`: If PyMySQL is missing or the server refused the connection.  <br>
    """
    return MariaDbWatchedStore(_connect(settings, settings.database))


def open_mariadb_plays(settings: MariaDbSettings, database: str) -> PlayStore:
    """Connect to the home fleet's shared Kodi video database, as the same login.

    **PARAMETERS:**
        `settings` (MariaDbSettings): Where to connect. Its `database` is ignored: that names the addon's schema.  <br>
        `database` (str): The video schema, matched to the device's own Kodi version (``MyVideos131``).  <br>

    **RETURNS:**
        `PlayStore`: An open store. The caller closes it.  <br>

    **RAISES:**
        `FleetError`: If PyMySQL is missing, or the server refused the connection — including when home has no schema of that name, which means the two Kodis are different major versions.  <br>
    """
    return KodiPlayStore(_connect(settings, database), "%s")


def _connect(settings: MariaDbSettings, database: str) -> Any:
    """Open a PyMySQL connection to one schema.

    PyMySQL rather than a C client: it is pure Python, so it installs inside
    Home Assistant's container without a compiler or `libmariadb`. It is an
    optional extra, imported here and nowhere else, so a fleet without a home
    database never needs it.

    **RETURNS:**
        `Any`: An open connection with autocommit off.  <br>

    **RAISES:**
        `FleetError`: If PyMySQL is missing or the server refused the connection.  <br>
    """
    try:
        import pymysql
    except ImportError as exc:
        raise FleetError("Watched-list sync needs the optional dependency: pip install 'fleetctl[watched]'") from exc
    try:
        return pymysql.connect(
            host=settings.host,
            port=settings.port,
            user=settings.reveal_user(),
            password=settings.reveal_password(),
            database=database,
            connect_timeout=settings.connect_timeout_s,
            autocommit=False,
            charset="utf8mb4",
        )
    except Exception as exc:  # pymysql.err.* — message names host and user, never the password
        raise FleetError(f"Could not connect to {database} at {settings.host}:{settings.port}: {exc}") from exc


def _assemble(movies: Iterable[tuple[Any, ...]], episodes: Iterable[tuple[Any, ...]], shows: Iterable[tuple[Any, ...]]) -> WatchedList:
    """RETURNS: WatchedList: Rows from either backend, with `NULL`s read as zero the way the addon reads them."""
    return WatchedList(
        movies={int(row[0]): Play(_int(row[1]), _int(row[2]), _int(row[3]), str(row[4] or "")) for row in movies},
        episodes={(int(row[0]), int(row[1]), int(row[2])): Play(_int(row[3]), _int(row[4]), _int(row[5])) for row in episodes},
        shows={int(row[0]): str(row[1] or "") for row in shows},
    )


def _int(value: Any) -> int:
    """RETURNS: int: `value` as an int; `NULL` and MySQL's fractional `UNIX_TIMESTAMP` results included."""
    return int(value) if value is not None else 0


def _secret_or_str(value: Any) -> Secret | str:
    """RETURNS: Secret | str: A resolved `!ref` kept wrapped, anything else as text. Never `str()` a `Secret`: that yields its mask."""
    return value if isinstance(value, Secret) else str(value or "")


def _reveal(value: Secret | str) -> str:
    """RETURNS: str: The clear value of a `Secret`, or the string itself."""
    return value.reveal() if isinstance(value, Secret) else value
