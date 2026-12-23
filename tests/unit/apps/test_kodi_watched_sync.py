"""`kodi.watched_pull` and `kodi.watched_push` end to end, with no device or server.

The device is a `FakeTransport` that holds files as bytes — the addon's file
is binary SQLite, which the stock double's text responses cannot carry. Home
is a SQLite file standing in for MariaDB behind the same `WatchedStore`
protocol, handed to the steps through their opener.
"""

from __future__ import annotations

import dataclasses
import io
import posixpath
import shlex
import sqlite3
import tarfile
from pathlib import Path
from typing import Any, Callable

import pytest

from fleetctl.apps.kodi.pack import KodiApp
from fleetctl.apps.kodi.plays import PlayStore, PluginPlay, open_sqlite_plays
from fleetctl.apps.kodi.watched import ADDON_DB, MariaDbSettings, Play, SqliteWatchedStore, WatchedList, WatchedStore
from fleetctl.apps.kodi.watched_sync import PULL, PUSH, WatchedSync
from fleetctl.core.effects import Effect
from fleetctl.core.errors import CommandFailedError, FleetError
from fleetctl.core.transport.fake import FakeTransport

ROOT = "/home/deck/.var/app/tv.kodi.Kodi/data"
REMOTE = posixpath.join(ROOT, ADDON_DB)
PRESENT = f"test -f {REMOTE} && echo present"
CONFIG = {"kodi": {"watched_sync": {"host": "192.168.1.50", "user": "kodi", "password": "example-password"}}}

HOME_ROW = Play(1, 1_700_000_000, 1_700_000_000, "Example Movie")
TRIP_ROW = Play(2, 1_800_000_000, 1_800_000_000, "Example Movie")
# The addon stores no title on an episode row.
HOME_EPISODE = Play(1, 1_700_000_000, 1_700_000_000)
TRIP_EPISODE = Play(2, 1_800_000_000, 1_800_000_000)


@dataclasses.dataclass
class FileTransport(FakeTransport):
    """`FakeTransport` with a byte-level file system for `get` and `put`."""

    files: dict[str, bytes] = dataclasses.field(default_factory=dict)
    fail_get: bool = False

    def get(self, remote_path: str, local_path: Path) -> int:
        self.calls.append(_call("get", remote_path, Effect.READ))
        if self.fail_get or remote_path not in self.files:
            raise CommandFailedError("connection dropped", target=self.target, command=f"get {remote_path}")
        local_path.write_bytes(self.files[remote_path])
        return len(self.files[remote_path])

    def put(self, local_path: Path, remote_path: str, *, effect: Effect = Effect.MUTATING) -> int:
        self.calls.append(_call("put", remote_path, effect))
        self.files[remote_path] = local_path.read_bytes()
        return len(self.files[remote_path])


def _call(kind: str, argument: str, effect: Effect) -> Any:
    from fleetctl.core.transport.fake import RecordedCall

    return RecordedCall(kind, argument, effect)


class StubState:
    platform = "linux"

    def state_root(self, spec: Any) -> str:
        return ROOT


class StubApps:
    def __init__(self) -> None:
        self.stopped: list[str] = []

    def stop(self, identifier: str) -> None:
        self.stopped.append(identifier)


def _sqlite_bytes(path: Path, rows: WatchedList) -> bytes:
    store = SqliteWatchedStore(path)
    store.upsert(rows)
    store.close()
    return path.read_bytes()


def _read(path: Path, payload: bytes) -> WatchedList:
    path.write_bytes(payload)
    store = SqliteWatchedStore(path)
    try:
        return store.read()
    finally:
        store.close()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home.db"


@pytest.fixture
def opener(home: Path) -> Callable[[MariaDbSettings], WatchedStore]:
    def _open(settings: MariaDbSettings) -> WatchedStore:
        assert settings.host == "192.168.1.50"
        return SqliteWatchedStore(home)

    return _open


def _context(device_context: Any, transport: FileTransport, config: dict[str, Any] | None = None) -> Any:
    context = device_context(transport, device_type="steamdeck", config=CONFIG if config is None else config)
    return dataclasses.replace(context, state=StubState(), apps=StubApps())


def test_both_steps_are_registered_by_the_kodi_app() -> None:
    # Act
    ids = {step.spec.id for step in KodiApp().steps()}

    # Assert
    assert {"kodi.watched_pull", "kodi.watched_push"} <= ids


def test_neither_step_claims_to_be_read_only() -> None:
    """Both write a database someone else reads. Labelled READ, the policy
    layer would let an agent run them without approval."""
    # Act / Assert
    assert PULL.effect is Effect.MUTATING
    assert PUSH.effect is Effect.MUTATING


def test_pull_keeps_trip_viewing_and_adds_what_home_has(device_context: Any, tmp_path: Path, home: Path, opener: Any) -> None:
    # Arrange
    _sqlite_bytes(home, WatchedList(movies={1: HOME_ROW, 2: HOME_ROW}, episodes={(7, 1, 1): HOME_EPISODE}))
    device_file = _sqlite_bytes(tmp_path / "seed.db", WatchedList(movies={1: TRIP_ROW}))
    transport = FileTransport(responses={PRESENT: "present\n"}, files={REMOTE: device_file})
    context = _context(device_context, transport)

    # Act
    result = WatchedSync(opener).pull(context)

    # Assert
    merged = _read(tmp_path / "check.db", transport.files[REMOTE])
    assert merged.movies == {1: TRIP_ROW, 2: HOME_ROW}
    assert merged.episodes == {(7, 1, 1): HOME_EPISODE}
    assert result.facts == {"movies": 1, "episodes": 1, "plays": 0, "library_files": 0}
    assert context.apps.stopped == ["tv.kodi.Kodi"]


def test_pull_creates_the_file_on_a_device_that_never_ran_the_addon(device_context: Any, tmp_path: Path, home: Path, opener: Any) -> None:
    # Arrange
    _sqlite_bytes(home, WatchedList(movies={1: HOME_ROW}))
    transport = FileTransport()
    context = _context(device_context, transport)

    # Act
    WatchedSync(opener).pull(context)

    # Assert
    assert f"mkdir -p {posixpath.dirname(REMOTE)}" in transport.commands()
    assert _read(tmp_path / "check.db", transport.files[REMOTE]).movies == {1: HOME_ROW}


def test_pull_does_not_rewrite_a_device_that_is_already_current(device_context: Any, tmp_path: Path, home: Path, opener: Any) -> None:
    # Arrange
    _sqlite_bytes(home, WatchedList(movies={1: HOME_ROW}))
    device_file = _sqlite_bytes(tmp_path / "seed.db", WatchedList(movies={1: TRIP_ROW}))
    transport = FileTransport(responses={PRESENT: "present"}, files={REMOTE: device_file})

    # Act
    WatchedSync(opener).pull(_context(device_context, transport))

    # Assert
    assert not [call for call in transport.calls if call.kind == "put"]


def test_pull_never_mistakes_a_failed_copy_for_no_file(device_context: Any, tmp_path: Path, home: Path, opener: Any) -> None:
    """Read as empty, the merge would push home's rows over the trip's."""
    # Arrange
    _sqlite_bytes(home, WatchedList(movies={1: HOME_ROW}))
    transport = FileTransport(responses={PRESENT: "present"}, fail_get=True)

    # Act / Assert
    with pytest.raises(FleetError, match="could not be copied"):
        WatchedSync(opener).pull(_context(device_context, transport))
    assert not [call for call in transport.calls if call.kind == "put"]


def test_pull_leaves_kodi_running_when_home_is_unreachable(device_context: Any) -> None:
    # Arrange
    def unreachable(settings: MariaDbSettings) -> WatchedStore:
        raise FleetError("Could not connect to the watched-list database at 192.168.1.50:3306")

    transport = FileTransport()
    context = _context(device_context, transport)

    # Act / Assert
    with pytest.raises(FleetError, match="Could not connect"):
        WatchedSync(unreachable).pull(context)
    assert context.apps.stopped == []
    assert transport.calls == []


def test_push_sends_trip_viewing_home_and_keeps_newer_home_rows(device_context: Any, tmp_path: Path, home: Path, opener: Any) -> None:
    # Arrange
    newer_at_home = Play(3, 1_900_000_000, 1_900_000_000, "Other Movie")
    _sqlite_bytes(home, WatchedList(movies={1: HOME_ROW, 9: newer_at_home}))
    device_file = _sqlite_bytes(tmp_path / "seed.db", WatchedList(movies={1: TRIP_ROW, 9: HOME_ROW}, episodes={(7, 1, 1): TRIP_EPISODE}))
    transport = FileTransport(responses={PRESENT: "present"}, files={REMOTE: device_file})
    context = _context(device_context, transport)

    # Act
    result = WatchedSync(opener).push(context)

    # Assert
    merged = _read(home, home.read_bytes())
    assert merged.movies == {1: TRIP_ROW, 9: newer_at_home}
    assert merged.episodes == {(7, 1, 1): TRIP_EPISODE}
    assert result.facts == {"movies": 1, "episodes": 1, "plays": 0, "library_files": 0}
    assert context.apps.stopped == []
    assert not [call for call in transport.calls if call.kind == "put"]


def test_push_from_a_device_without_a_file_sends_nothing(device_context: Any, opener: Any) -> None:
    # Arrange
    transport = FileTransport()

    # Act
    result = WatchedSync(opener).push(_context(device_context, transport))

    # Assert
    assert result.facts == {"movies": 0, "episodes": 0, "plays": 0, "library_files": 0}


def test_an_unconfigured_fleet_is_told_what_to_set(device_context: Any, opener: Any) -> None:
    # Act / Assert
    with pytest.raises(FleetError, match="kodi.watched_sync.host"):
        WatchedSync(opener).pull(_context(device_context, FileTransport(), config={}))


# --- Plugin plays: Kodi's own records for provider playback ------------------

VIDEO = posixpath.join(ROOT, "userdata/Database/MyVideos131.db")
VIDEO_SCRIPT = {
    f"ls -1 {ROOT}/userdata/Database": "Addons33.db\nMyVideos131.db\nTextures13.db\n",
    f"test -f {VIDEO} && echo present": "present\n",
}
PLAY_ROOT = "plugin://plugin.video.themoviedb.helper/"
EPISODE_URL = PLAY_ROOT + "?info=play&tmdb_type=tv&tmdb_id=1000&season=1&episode=1"
MOVIE_URL = PLAY_ROOT + "?info=play&tmdb_type=movie&tmdb_id=2000"
HOME_PLAY = PluginPlay(1, "2026-11-19 18:31:04")
TRIP_PLAY = PluginPlay(2, "2026-12-01 21:00:00")


@pytest.fixture
def home_videos(tmp_path: Path, kodi_db: Callable[[Path], Path]) -> Path:
    return kodi_db(tmp_path / "home-MyVideos131.db")


@pytest.fixture
def video_bytes(kodi_db: Callable[[Path], Path]) -> Callable[[Path, dict[tuple[str, str], PluginPlay]], bytes]:
    def _make(path: Path, plays: dict[tuple[str, str], PluginPlay]) -> bytes:
        kodi_db(path)
        store = open_sqlite_plays(path)
        store.upsert(plays)
        store.close()
        return path.read_bytes()

    return _make


@pytest.fixture
def plays_opener(home_videos: Path) -> Callable[[MariaDbSettings, str], PlayStore]:
    def _open(settings: MariaDbSettings, database: str) -> PlayStore:
        assert database == "MyVideos131"
        return open_sqlite_plays(home_videos)

    return _open


def _plays(path: Path, payload: bytes | None = None, prefixes: tuple[str, ...] = ("plugin://",)) -> dict[tuple[str, str], PluginPlay]:
    if payload is not None:
        path.write_bytes(payload)
    store = open_sqlite_plays(path)
    try:
        return store.read(prefixes)
    finally:
        store.close()


def test_pull_gives_the_device_home_plugin_plays_and_keeps_its_own_newer_ones(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    # Arrange
    _sqlite_bytes(home, WatchedList())
    video_bytes(home_videos, {(PLAY_ROOT, EPISODE_URL): HOME_PLAY, (PLAY_ROOT, MOVIE_URL): HOME_PLAY})
    device_videos = video_bytes(tmp_path / "seed-videos.db", {(PLAY_ROOT, MOVIE_URL): TRIP_PLAY})
    transport = FileTransport(responses=VIDEO_SCRIPT, files={VIDEO: device_videos})
    context = _context(device_context, transport)

    # Act
    result = WatchedSync(opener, plays_opener).pull(context)

    # Assert
    assert _plays(tmp_path / "check.db", transport.files[VIDEO]) == {(PLAY_ROOT, EPISODE_URL): HOME_PLAY, (PLAY_ROOT, MOVIE_URL): TRIP_PLAY}
    assert result.facts["plays"] == 1


def test_pull_does_not_rewrite_a_video_database_that_is_already_current(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    # Arrange
    _sqlite_bytes(home, WatchedList())
    video_bytes(home_videos, {(PLAY_ROOT, MOVIE_URL): HOME_PLAY})
    device_videos = video_bytes(tmp_path / "seed-videos.db", {(PLAY_ROOT, MOVIE_URL): TRIP_PLAY})
    transport = FileTransport(responses=VIDEO_SCRIPT, files={VIDEO: device_videos})

    # Act
    WatchedSync(opener, plays_opener).pull(_context(device_context, transport))

    # Assert
    assert VIDEO not in [call.argument for call in transport.calls if call.kind == "put"]


def test_pull_refuses_to_write_beside_a_leftover_journal(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    """SQLite would replay the journal over the merged file at Kodi's next start."""
    # Arrange
    _sqlite_bytes(home, WatchedList(movies={1: HOME_ROW}))
    video_bytes(home_videos, {(PLAY_ROOT, MOVIE_URL): HOME_PLAY})
    journal_check = f"ls -1 {VIDEO}-journal {VIDEO}-wal 2>/dev/null"
    transport = FileTransport(responses={**VIDEO_SCRIPT, journal_check: f"{VIDEO}-journal\n"}, files={VIDEO: video_bytes(tmp_path / "seed.db", {})})

    # Act / Assert
    with pytest.raises(FleetError, match="unfinished write"):
        WatchedSync(opener, plays_opener).pull(_context(device_context, transport))
    assert not [call for call in transport.calls if call.kind == "put"]


def test_pull_leaves_kodi_running_when_home_has_no_matching_video_schema(device_context: Any, home: Path, opener: Any) -> None:
    """A different Kodi major version at home: stop before touching the device."""
    # Arrange
    _sqlite_bytes(home, WatchedList())

    def wrong_version(settings: MariaDbSettings, database: str) -> PlayStore:
        raise FleetError(f"Could not connect to {database} at 192.168.1.50:3306: Unknown database")

    transport = FileTransport(responses=VIDEO_SCRIPT)
    context = _context(device_context, transport)

    # Act / Assert
    with pytest.raises(FleetError, match="Unknown database"):
        WatchedSync(opener, wrong_version).pull(context)
    assert context.apps.stopped == []


def test_push_sends_the_devices_plugin_plays_home(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    # Arrange
    video_bytes(home_videos, {(PLAY_ROOT, MOVIE_URL): HOME_PLAY})
    device_videos = video_bytes(tmp_path / "seed-videos.db", {(PLAY_ROOT, MOVIE_URL): TRIP_PLAY, (PLAY_ROOT, EPISODE_URL): TRIP_PLAY})
    transport = FileTransport(responses=VIDEO_SCRIPT, files={VIDEO: device_videos})
    context = _context(device_context, transport)

    # Act
    result = WatchedSync(opener, plays_opener).push(context)

    # Assert
    assert _plays(home_videos) == {(PLAY_ROOT, MOVIE_URL): TRIP_PLAY, (PLAY_ROOT, EPISODE_URL): TRIP_PLAY}
    assert result.facts == {"movies": 0, "episodes": 0, "plays": 2, "library_files": 0}
    assert context.apps.stopped == []


def test_pull_offers_a_home_library_episode_under_the_url_the_device_menus_use(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    """Watched from the library at home, the episode must still tick on a device with no library."""
    # Arrange
    _sqlite_bytes(home, WatchedList())
    connection = sqlite3.connect(home_videos)
    connection.execute("INSERT INTO path (idPath, strPath) VALUES (1, 'smb://192.168.1.50/TV/')")
    connection.execute("INSERT INTO files (idFile, idPath, strFilename, playCount, lastPlayed) VALUES (1, 1, 'S02E01.strm', 1, '2026-12-14 15:52:30')")
    connection.execute("INSERT INTO episode (idFile, c12, c13, idShow) VALUES (1, '2', '1', 56)")
    connection.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (56, 'tvshow', '1000', 'tmdb')")
    connection.commit()
    connection.close()
    transport = FileTransport(responses=VIDEO_SCRIPT, files={VIDEO: video_bytes(tmp_path / "seed-videos.db", {})})

    # Act
    WatchedSync(opener, plays_opener).pull(_context(device_context, transport))

    # Assert
    received = _plays(tmp_path / "check.db", transport.files[VIDEO])
    assert received == {(PLAY_ROOT, PLAY_ROOT + "?info=play&tmdb_type=tv&tmdb_id=1000&season=2&episode=1"): PluginPlay(1, "2026-12-14 15:52:30")}


# --- The library mirror: home's .strm library rebuilt in the device's folders --

SD_TV = "/run/media/deck/SC400/kodi/Library/TVShows/"
HOME_TV = "smb://192.168.1.50/Kodi/TVShows/"
SEASON = "Example Show (2024)/Season 2/"
TMDBHELPER_SETTINGS = posixpath.join(ROOT, "userdata/addon_data/plugin.video.themoviedb.helper/settings.xml")
UNPACK_LIBRARY = f"tar --skip-old-files -xf {shlex.quote(SD_TV + '.fleetctl-library.tar')} -C {shlex.quote(SD_TV)}"
LIBRARY_SCRIPT = {
    **VIDEO_SCRIPT,
    f"test -f {TMDBHELPER_SETTINGS} && echo present": "present\n",
    f"mkdir -p {shlex.quote(SD_TV)}": "",
    UNPACK_LIBRARY: "",
}
SETTINGS_XML = f'<settings version="2"><setting id="tvshows_library">{SD_TV}</setting><setting id="movies_library" default="true"></setting></settings>'
LIBRARY_PLAY = PluginPlay(1, "2026-12-14 15:52:30")


def _home_library(path: Path) -> None:
    """Home's TV source and two episodes of one show, the first watched."""
    connection = sqlite3.connect(path)
    connection.execute(
        "INSERT INTO path (idPath, strPath, strContent, strScraper, strSettings, scanRecursive, useFolderNames) "
        "VALUES (1, ?, 'tvshows', 'metadata.tvshows.themoviedb.org.python', '<settings version=\"2\"/>', 0, 0)",
        (HOME_TV,),
    )
    connection.execute("INSERT INTO path (idPath, strPath) VALUES (2, ?)", (HOME_TV + SEASON,))
    connection.execute("INSERT INTO files (idFile, idPath, strFilename, playCount, lastPlayed) VALUES (1, 2, 'S02E01 - Pilot.strm', 1, '2026-12-14 15:52:30')")
    connection.execute("INSERT INTO files (idFile, idPath, strFilename) VALUES (2, 2, 'S02E02 - Next.strm')")
    connection.execute("INSERT INTO episode (idFile, c12, c13, idShow) VALUES (1, '2', '1', 56)")
    connection.execute("INSERT INTO episode (idFile, c12, c13, idShow) VALUES (2, '2', '2', 56)")
    connection.execute("INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (56, 'tvshow', '1000', 'tmdb')")
    connection.commit()
    connection.close()


def test_pull_writes_homes_library_into_the_devices_library_folder(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    # Arrange
    _sqlite_bytes(home, WatchedList())
    _home_library(home_videos)
    files = {VIDEO: video_bytes(tmp_path / "seed-videos.db", {}), TMDBHELPER_SETTINGS: SETTINGS_XML.encode()}
    transport = FileTransport(responses=LIBRARY_SCRIPT, files=files)

    # Act
    result = WatchedSync(opener, plays_opener).pull(_context(device_context, transport))

    # Assert
    archive = tarfile.open(fileobj=io.BytesIO(transport.files[SD_TV + ".fleetctl-library.tar"]))
    assert set(archive.getnames()) == {"Example Show (2024)/tvshow.nfo", SEASON + "S02E01 - Pilot.strm", SEASON + "S02E02 - Next.strm"}
    strm = archive.extractfile(SEASON + "S02E01 - Pilot.strm")
    assert strm is not None and strm.read().decode() == PLAY_ROOT + "?info=play&tmdb_type=tv&islocal=True&tmdb_id=1000&season=2&episode=1"
    assert UNPACK_LIBRARY in transport.commands()
    assert result.facts["library_files"] == 3


def test_pull_registers_the_folder_and_marks_its_files_watched_before_any_scan(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    """Kodi's scanner reuses an existing `files` row, so the episode arrives in the library already ticked."""
    # Arrange
    _sqlite_bytes(home, WatchedList())
    _home_library(home_videos)
    files = {VIDEO: video_bytes(tmp_path / "seed-videos.db", {}), TMDBHELPER_SETTINGS: SETTINGS_XML.encode()}
    transport = FileTransport(responses=LIBRARY_SCRIPT, files=files)

    # Act
    WatchedSync(opener, plays_opener).pull(_context(device_context, transport))

    # Assert
    check = tmp_path / "check.db"
    check.write_bytes(transport.files[VIDEO])
    connection = sqlite3.connect(check)
    assert connection.execute("SELECT strContent, strScraper FROM path WHERE strPath = ?", (SD_TV,)).fetchone() == (
        "tvshows",
        "metadata.tvshows.themoviedb.org.python",
    )
    connection.close()
    assert _plays(check, prefixes=(SD_TV,)) == {(SD_TV + SEASON, "S02E01 - Pilot.strm"): LIBRARY_PLAY}


def test_pull_writes_no_library_to_a_device_whose_tmdbhelper_writes_to_a_share(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    # Arrange
    _sqlite_bytes(home, WatchedList())
    _home_library(home_videos)
    share = SETTINGS_XML.replace(SD_TV, HOME_TV).encode()
    transport = FileTransport(responses=LIBRARY_SCRIPT, files={VIDEO: video_bytes(tmp_path / "seed-videos.db", {}), TMDBHELPER_SETTINGS: share})

    # Act
    result = WatchedSync(opener, plays_opener).pull(_context(device_context, transport))

    # Assert
    assert not [call for call in transport.calls if call.kind == "put" and call.argument.endswith(".tar")]
    assert result.facts["library_files"] == 0


def test_push_carries_library_viewing_onto_the_same_file_at_home_and_nothing_else(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    """A row for a file home lacks would be a `files` row no library item points at."""
    # Arrange
    _home_library(home_videos)
    trip = PluginPlay(1, "2026-12-20 20:00:00")
    device_videos = video_bytes(tmp_path / "seed-videos.db", {(SD_TV + SEASON, "S02E02 - Next.strm"): trip, (SD_TV + SEASON, "S02E09 - Unknown.strm"): trip})
    transport = FileTransport(responses=LIBRARY_SCRIPT, files={VIDEO: device_videos, TMDBHELPER_SETTINGS: SETTINGS_XML.encode()})

    # Act
    WatchedSync(opener, plays_opener).push(_context(device_context, transport))

    # Assert
    at_home = _plays(home_videos, prefixes=(HOME_TV,))
    assert at_home[(HOME_TV + SEASON, "S02E02 - Next.strm")] == trip
    assert (HOME_TV + SEASON, "S02E09 - Unknown.strm") not in at_home
    assert sqlite3.connect(home_videos).execute("SELECT COUNT(*) FROM files").fetchone() == (2,)


def test_a_library_that_does_not_unpack_marks_nothing_watched(
    device_context: Any, tmp_path: Path, home: Path, opener: Any, home_videos: Path, plays_opener: Any, video_bytes: Any
) -> None:
    """Watched rows for files that never arrived are rows Kodi's next clean
    deletes. The failure used to be swallowed and the step reported success."""
    # Arrange
    _sqlite_bytes(home, WatchedList())
    _home_library(home_videos)
    seed = video_bytes(tmp_path / "seed-videos.db", {})
    transport = FileTransport(
        responses=LIBRARY_SCRIPT, failures={UNPACK_LIBRARY: "No space left on device"}, files={VIDEO: seed, TMDBHELPER_SETTINGS: SETTINGS_XML.encode()}
    )

    # Act
    with pytest.raises(CommandFailedError):
        WatchedSync(opener, plays_opener).pull(_context(device_context, transport))

    # Assert
    assert transport.files[VIDEO] == seed
    assert f"rm -f {shlex.quote(SD_TV + '.fleetctl-library.tar')}" in transport.commands()
