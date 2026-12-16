"""`kodi.watched_pull` and `kodi.watched_push` end to end, with no device or server.

The device is a `FakeTransport` that holds files as bytes — the addon's file
is binary SQLite, which the stock double's text responses cannot carry. Home
is a SQLite file standing in for MariaDB behind the same `WatchedStore`
protocol, handed to the steps through their opener.
"""

from __future__ import annotations

import dataclasses
import posixpath
from pathlib import Path
from typing import Any, Callable

import pytest

from fleetctl.apps.kodi.pack import KodiApp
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
    assert result.facts == {"movies": 1, "episodes": 1}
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
    assert result.facts == {"movies": 1, "episodes": 1}
    assert context.apps.stopped == []
    assert not [call for call in transport.calls if call.kind == "put"]


def test_push_from_a_device_without_a_file_sends_nothing(device_context: Any, opener: Any) -> None:
    # Arrange
    transport = FileTransport()

    # Act
    result = WatchedSync(opener).push(_context(device_context, transport))

    # Assert
    assert result.facts == {"movies": 0, "episodes": 0}


def test_an_unconfigured_fleet_is_told_what_to_set(device_context: Any, opener: Any) -> None:
    # Act / Assert
    with pytest.raises(FleetError, match="kodi.watched_sync.host"):
        WatchedSync(opener).pull(_context(device_context, FileTransport(), config={}))
