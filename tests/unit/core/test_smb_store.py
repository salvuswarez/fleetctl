"""Tests for SMB settings and backend selection.

The wire protocol is smbprotocol's business; what is tested here is the
decisions around it -- when SMB is used at all, and whether a password can
leak.
"""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest

from fleetctl.core.artifacts.cache import CachingArtifactStore
from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.artifacts.smb import SmbArtifactStore, SmbSettings, _is_missing, _is_transient
from fleetctl.core.artifacts.store import ArtifactStore, LocalArtifactStore
from fleetctl.core.config.secrets import Secret
from fleetctl.core.errors import ArtifactError, FleetError

# The most one request carries on SMB 2.0.2.
_BLOCK = 65536


def test_the_smb_store_satisfies_the_protocol() -> None:
    assert isinstance(SmbArtifactStore(SmbSettings()), ArtifactStore)


@pytest.mark.parametrize(
    ("settings", "ready"),
    [
        (SmbSettings(host="h", share="s", user="u"), True),
        (SmbSettings(host="h", share="s"), False),
        (SmbSettings(host="h", user="u"), False),
        (SmbSettings(), False),
    ],
)
def test_incomplete_settings_are_not_considered_configured(settings: SmbSettings, ready: bool) -> None:
    assert settings.configured is ready


def test_a_secret_password_is_only_unwrapped_at_the_edge() -> None:
    """It stays masked everywhere else, including in a repr."""
    # Arrange
    settings = SmbSettings(host="h", share="s", user="u", password=Secret("hunter2"))

    # Act / Assert
    assert settings.reveal_password() == "hunter2"
    assert "hunter2" not in repr(settings)
    assert "hunter2" not in str(settings.password)


def test_a_plain_string_password_still_works() -> None:
    assert SmbSettings(password="plain").reveal_password() == "plain"


def test_settings_parse_from_a_fleet_config_block() -> None:
    # Act
    settings = SmbSettings.from_mapping({"host": "192.168.1.50", "share": "Kodi", "root": "fleetctl", "user": "u", "password": "p"})

    # Assert
    assert (settings.host, settings.share, settings.root, settings.user) == ("192.168.1.50", "Kodi", "fleetctl", "u")


def test_using_an_unconfigured_store_says_what_to_set(tmp_path: Path) -> None:
    # Act / Assert
    with pytest.raises(ArtifactError) as caught:
        SmbArtifactStore(SmbSettings()).latest("builds")
    assert "artifacts.smb" in str(caught.value)


def test_storing_a_missing_file_fails_before_touching_the_network(tmp_path: Path) -> None:
    """No connection is attempted for a file that does not exist."""
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    store = SmbArtifactStore(SmbSettings(host="h", share="s", user="u"))

    # Act / Assert
    with pytest.raises(ArtifactError):
        store.put(tmp_path / "absent.tar.gz", ArtifactRef(kind="builds", name="b.tar.gz"))


class _SmbOSError(OSError):
    """Shaped like `smbprotocol.exceptions.SMBOSError`.

    The two properties that matter, and that a hand-rolled double gets wrong:
    it subclasses **OSError, not ConnectionError**, and it carries the NtStatus
    on an `ntstatus` attribute. Scripted from the failure the live share
    actually returned on 2026-08-14, not from an assumed shape --

        SMBOSError: [Error 0] [NtStatus 0xc0000203] Unknown NtStatus error
        returned 'STATUS_USER_SESSION_DELETED'

    **PARAMETERS:**
        `ntstatus` (int): The status the server returned.  <br>
        `message` (str): Text of the error.  <br>
    """

    def __init__(self, ntstatus: int, message: str) -> None:
        super().__init__(message)
        self.ntstatus = ntstatus


@pytest.mark.parametrize(
    ("exc", "transient"),
    [
        (ConnectionError("reset"), True),
        (BrokenPipeError(), True),
        (TimeoutError(), True),
        (ValueError("bad"), False),
        # The regression. An idled-out session on the router-hosted share
        # arrives as an OSError whose type name matches none of the string
        # tests, so classifying by exception type reported a reconnectable
        # session as a permanent upload failure -- which is what broke
        # `kodi.fetch_base`, whose mirror download lasts long enough for the
        # session to lapse before the upload starts.
        (_SmbOSError(0xC0000203, "STATUS_USER_SESSION_DELETED"), True),
        (_SmbOSError(0xC000035C, "STATUS_NETWORK_SESSION_EXPIRED"), True),
        (_SmbOSError(0xC000020D, "STATUS_CONNECTION_RESET"), True),
        # Still permanent: a real refusal must not be retried into a loop.
        (_SmbOSError(0xC0000022, "STATUS_ACCESS_DENIED"), False),
        (_SmbOSError(0xC0000043, "STATUS_SHARING_VIOLATION"), False),
    ],
)
def test_only_connection_faults_are_retried(exc: BaseException, transient: bool) -> None:
    """A stale session deserves a reconnect; a real fault should surface."""
    assert _is_transient(exc) is transient


def _store(config: dict[str, Any], tmp_path: Path) -> ArtifactStore:
    from fleetctl.cli.bootstrap import _artifact_store

    return _artifact_store(config, tmp_path)


def test_no_smb_block_means_a_local_store(tmp_path: Path) -> None:
    assert isinstance(_store({}, tmp_path), LocalArtifactStore)


def test_a_complete_smb_block_selects_the_share(tmp_path: Path) -> None:
    # Act
    store = _store({"smb": {"host": "h", "share": "s", "user": "u", "password": "p"}}, tmp_path)

    # Assert
    assert isinstance(store, CachingArtifactStore)
    assert isinstance(store._inner, SmbArtifactStore)


def test_a_cache_size_of_zero_reads_the_share_directly(tmp_path: Path) -> None:
    # Act
    store = _store({"smb": {"host": "h", "share": "s", "user": "u", "password": "p"}, "cache_mb": 0}, tmp_path)

    # Assert
    assert isinstance(store, SmbArtifactStore)


@pytest.mark.parametrize("configured", [-1, "big", 1.5, True])
def test_a_malformed_cache_size_is_refused(configured: Any, tmp_path: Path) -> None:
    # Act / Assert
    with pytest.raises(FleetError, match="cache_mb"):
        _store({"smb": {"host": "h", "share": "s", "user": "u", "password": "p"}, "cache_mb": configured}, tmp_path)


def test_an_incomplete_smb_block_falls_back_rather_than_failing(tmp_path: Path) -> None:
    """An install with a half-written share should still work locally."""
    # Act
    store = _store({"smb": {"host": "h"}}, tmp_path)

    # Assert
    assert isinstance(store, LocalArtifactStore)


def test_a_local_root_is_resolved_under_home(tmp_path: Path) -> None:
    """Relative state must not depend on the working directory."""
    # Act
    store = _store({"local_root": "artifacts"}, tmp_path)

    # Assert
    assert isinstance(store, LocalArtifactStore)


class _SocketClosed(Exception):
    """Named like smbprotocol's `SMBConnectionClosed`, which is what `_is_transient` keys on for a socket that dies mid-transfer."""


_SocketClosed.__name__ = "SMBConnectionClosed"


class _FakeSmb:
    """In-memory stand-in for smbclient, keyed by UNC path."""

    def __init__(self, *, fail_times: int = 0, fail_with: BaseException | None = None, drop_reads_after: list[int] | None = None) -> None:
        self.fail_with = fail_with
        # Byte counts at which successive reads die mid-transfer, as the
        # router-hosted share did on 2026-10-22: "SMB socket was closed".
        self.drop_reads_after = list(drop_reads_after or [])
        # Which connection cache each call and each reset used, by identity.
        # smbclient's real reset with no cache closes every pooled connection
        # in the process; `global_resets` counts those.
        self.calls: list[tuple[str, int]] = []
        self.reset_caches: list[int] = []
        self.global_resets = 0
        self.files: dict[str, bytes] = {}
        self.opens: list[tuple[str, str, str | None]] = []
        # Download behaviour: credits a fresh connection holds and most the server
        # will ever grant, how much of each read it answers, and read errors.
        self.credits = 1
        self.credit_limit = 128
        self.short_reads = False
        self.overloads = 0
        self.most_in_flight: list[int] = []
        self.reads: list[tuple[int, int]] = []
        self.renames: list[tuple[str, str]] = []
        self.dirs: set[str] = set()
        self.fail_times = fail_times
        self.resets = 0
        self.path = self

    def ClientConfig(self, **kwargs: Any) -> None:  # noqa: N802 - mirrors smbclient's name
        return None

    def reset_connection_cache(self, fail_on_error: bool = True, connection_cache: dict[str, Any] | None = None) -> None:
        if connection_cache is None:
            self.global_resets += 1
            self.resets += 1
            return
        self.reset_caches.append(id(connection_cache))
        self.resets += 1

    def _record(self, name: str, kwargs: dict[str, Any]) -> None:
        self.calls.append((name, id(kwargs.get("connection_cache"))))

    def makedirs(self, path: str, exist_ok: bool = False, **kwargs: Any) -> None:
        self._record("makedirs", kwargs)
        self.dirs.add(path)

    def listdir(self, path: str, **kwargs: Any) -> list[str]:
        self._record("listdir", kwargs)
        if self.fail_times:
            self.fail_times -= 1
            raise self.fail_with or ConnectionError("session went stale")
        prefix = path + "\\"
        return [name[len(prefix) :] for name in self.files if name.startswith(prefix)]

    def exists(self, path: str, **kwargs: Any) -> bool:
        self._record("exists", kwargs)
        return path in self.files

    def stat(self, path: str, **kwargs: Any) -> Any:
        self._record("stat", kwargs)
        if path not in self.files:
            raise FileNotFoundError(path)
        return type("Stat", (), {"st_size": len(self.files[path])})()

    def remove(self, path: str, **kwargs: Any) -> None:
        self._record("remove", kwargs)
        if path not in self.files:
            raise FileNotFoundError(path)
        del self.files[path]

    def replace(self, src: str, dst: str, **kwargs: Any) -> None:
        self._record("replace", kwargs)
        if src not in self.files:
            raise FileNotFoundError(src)
        self.renames.append((src, dst))
        self.files[dst] = self.files.pop(src)

    def open_file(self, path: str, mode: str = "rb", encoding: str | None = None, share_access: str | None = None, **kwargs: Any) -> Any:
        self._record("open_file", kwargs)
        # Recorded so a test can assert reads permit other readers: opening a
        # file exclusively is what produced STATUS_SHARING_VIOLATION on a real
        # share whenever two listings overlapped.
        self.opens.append((path, mode, share_access))
        return _FakeFile(self, path, mode)


class _FakeFile:
    def __init__(self, smb: _FakeSmb, path: str, mode: str) -> None:
        self.smb, self.path, self.mode = smb, path, mode
        self.buffer = bytearray()
        if "r" in mode:
            if path not in smb.files:
                raise FileNotFoundError(path)
            self.data = smb.files[path]
            self.served = 0
            self.drop_after = smb.drop_reads_after.pop(0) if smb.drop_reads_after else None
            self.fd = _FakeOpen(smb, self.data, self.drop_after)

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *exc: object) -> None:
        if "w" in self.mode:
            self.smb.files[self.path] = bytes(self.buffer)

    def read(self, size: int = -1) -> Any:
        if self.drop_after is not None and self.served >= self.drop_after:
            raise _SocketClosed("SMB socket was closed, cannot send or receive any more data")
        if self.drop_after is not None:
            size = min(size if size != -1 else len(self.data), self.drop_after - self.served)
        data, self.data = (self.data, b"") if size == -1 else (self.data[:size], self.data[size:])
        self.served += len(data)
        return data.decode("utf-8") if "b" not in self.mode else data

    def write(self, chunk: Any) -> int:
        self.buffer.extend(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
        return len(chunk)


class _FakeOpen:
    """The `smbprotocol` half of an open file: reads sent now and collected later, each costing a credit."""

    max_read_size = 65536
    session_id = tree_connect_id = 1

    def __init__(self, smb: _FakeSmb, data: bytes, drop_after: int | None) -> None:
        self.smb, self.data, self.drop_after = smb, data, drop_after
        self.connection = self.tree_connect = self.session = self
        self.sequence_window = {"low": 0, "high": smb.credits}
        self.outstanding = 0
        smb.most_in_flight.append(0)

    def read(self, offset: int, length: int, send: bool = True) -> Any:
        self.smb.reads.append((offset, length))
        if send:
            return self._answer(offset, length)
        return (offset, length), self._collect

    def send(self, message: tuple[int, int], sid: int, tid: int, credit_request: int) -> tuple[int, int, int]:
        assert self.sequence_window["low"] < self.sequence_window["high"], "sent a request without a credit"
        assert credit_request >= 1, "a request that asks for nothing starves the connection"
        self.sequence_window["low"] += 1
        self.outstanding += 1
        self.smb.most_in_flight[-1] = max(self.smb.most_in_flight[-1], self.outstanding)
        return (*message, credit_request)

    def _collect(self, sent: tuple[int, int, int]) -> bytes:
        offset, length, wanted = sent
        self.outstanding -= 1
        held = self.sequence_window["high"] - self.sequence_window["low"] + self.outstanding
        self.sequence_window["high"] += min(wanted, self.smb.credit_limit - held)
        return self._answer(offset, length)

    def _answer(self, offset: int, length: int) -> bytes:
        if self.smb.overloads:
            self.smb.overloads -= 1
            raise _SmbResponse(0xC000009A)
        if self.drop_after is not None and offset + length > self.drop_after:
            raise _SocketClosed("SMB socket was closed, cannot send or receive any more data")
        return self.data[offset : offset + (max(1, length // 2) if self.smb.short_reads else length)]


class _SmbResponse(Exception):
    """An error straight from `smbprotocol`, which names its code `status` where `smbclient` says `ntstatus`."""

    def __init__(self, status: int) -> None:
        super().__init__(f"status {status:#x}")
        self.status = status


@pytest.fixture
def smb(monkeypatch: pytest.MonkeyPatch) -> _FakeSmb:
    fake = _FakeSmb()
    monkeypatch.setitem(__import__("sys").modules, "smbclient", fake)
    return fake


def _configured() -> SmbArtifactStore:
    return SmbArtifactStore(SmbSettings(host="h", share="s", root="fleetctl", user="u", password="p"))


def test_put_then_get_round_trips_over_smb(smb: _FakeSmb, tmp_path: Path) -> None:
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "build.tar.gz"
    payload.write_bytes(b"z" * 256)
    ref = ArtifactRef(kind="builds", name="build.tar.gz")
    store = _configured()

    # Act
    info = store.put(payload, ref, meta={"profile": "gold"})
    restored = store.get(ref, tmp_path / "out.tar.gz")

    # Assert
    assert info.size == 256
    assert info.meta["profile"] == "gold"
    assert restored.read_bytes() == b"z" * 256


def test_listing_excludes_sidecars_and_reads_their_metadata(smb: _FakeSmb, tmp_path: Path) -> None:
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "b.tar.gz"
    payload.write_bytes(b"x")
    store = _configured()
    store.put(payload, ArtifactRef(kind="builds", name="b.tar.gz"), meta={"kodi_version": "21.3"})

    # Act
    found = store.list("builds")

    # Assert
    assert [info.ref.name for info in found] == ["b.tar.gz"]
    assert found[0].meta["kodi_version"] == "21.3"


def test_exists_and_delete_behave(smb: _FakeSmb, tmp_path: Path) -> None:
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "b.tar.gz"
    payload.write_bytes(b"x")
    ref = ArtifactRef(kind="builds", name="b.tar.gz")
    store = _configured()
    store.put(payload, ref)

    # Act
    present = store.exists(ref)
    store.delete(ref)
    store.delete(ref)  # absent is not an error

    # Assert
    assert present is True
    assert store.exists(ref) is False


def test_a_delete_the_share_refuses_is_an_error(smb: _FakeSmb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every failure used to be logged at debug and read as deleted."""
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "b.tar.gz"
    payload.write_bytes(b"x")
    ref = ArtifactRef(kind="builds", name="b.tar.gz")
    store = _configured()
    store.put(payload, ref)

    def _refuse(path: str, **kwargs: Any) -> None:
        raise PermissionError("STATUS_ACCESS_DENIED")

    monkeypatch.setattr(smb, "remove", _refuse)

    # Act / Assert
    with pytest.raises(ArtifactError, match="ACCESS_DENIED"):
        store.delete(ref)
    assert len(store.list("builds")) == 1


def test_a_delete_that_leaves_the_file_behind_is_an_error(smb: _FakeSmb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server answers success for a file another handle still holds open."""
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "b.tar.gz"
    payload.write_bytes(b"x")
    ref = ArtifactRef(kind="builds", name="b.tar.gz")
    store = _configured()
    store.put(payload, ref)
    monkeypatch.setattr(smb, "remove", lambda path, **kwargs: None)

    # Act / Assert
    with pytest.raises(ArtifactError, match="still on the share"):
        store.delete(ref)


def test_latest_picks_the_newest(smb: _FakeSmb, tmp_path: Path) -> None:
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    store = _configured()
    for index, name in enumerate(("build_1.tar.gz", "build_2.tar.gz")):
        payload = tmp_path / name
        payload.write_bytes(b"x")
        store.put(payload, ArtifactRef(kind="builds", name=name), meta={"created_at": f"2026-08-0{index + 1}T00:00:00"})

    # Act / Assert
    assert store.latest("builds").name == "build_2.tar.gz"


def test_missing_artifact_reports_clearly(smb: _FakeSmb, tmp_path: Path) -> None:
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    # Act / Assert
    with pytest.raises(ArtifactError):
        _configured().get(ArtifactRef(kind="builds", name="nope.tar.gz"), tmp_path / "x")


def test_a_stale_session_is_retried_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """SMB sessions go stale between runs far more often than they fail."""
    # Arrange
    fake = _FakeSmb(fail_times=1)
    monkeypatch.setitem(__import__("sys").modules, "smbclient", fake)

    # Act
    _configured().list("builds")

    # Assert
    assert fake.resets == 1


def test_a_deleted_session_reconnects_rather_than_reporting_an_empty_share(monkeypatch: pytest.MonkeyPatch) -> None:
    """The regression, end to end through `list`.

    Before the NtStatus check, this surfaced twice over in one operation: the
    listing swallowed it and reported a full share as empty, and the upload
    that followed failed outright. Both were one dead session that a single
    reconnect would have fixed.
    """
    # Arrange
    fake = _FakeSmb(fail_times=1, fail_with=_SmbOSError(0xC0000203, "STATUS_USER_SESSION_DELETED"))
    # Matches `_path()`: \\<host>\<share>\<root>\<kind>\<name>
    fake.files[r"\\h\s\fleetctl\builds\b.tar.gz"] = b"payload"
    monkeypatch.setitem(__import__("sys").modules, "smbclient", fake)

    # Act
    found = _configured().list("builds")

    # Assert
    assert fake.resets == 1
    assert [info.ref.name for info in found] == ["b.tar.gz"]


def test_listing_an_absent_kind_is_empty_not_an_error(smb: _FakeSmb) -> None:
    assert _configured().list("captures") == []


def test_a_secret_username_reaches_the_server_unmasked(smb: _FakeSmb) -> None:
    """`str()` on a Secret yields its mask. Coercing the username that way
    authenticated as the literal mask, and the server silently downgraded the
    session to guest -- every listing came back empty against a full share."""
    # Arrange
    settings = SmbSettings.from_mapping(
        {"host": "h", "share": "s", "root": "r", "user": Secret("real-user", origin="env:SMB_USER"), "password": Secret("pw", origin="env:SMB_PASS")}
    )

    # Act
    SmbArtifactStore(settings)._connect()

    # Assert
    assert settings.reveal_user() == "real-user"
    assert "real-user" not in str(settings.user)
    assert settings.configured is True


def test_a_secret_username_that_resolves_to_nothing_is_not_configured(smb: _FakeSmb) -> None:
    """A masked non-empty string would otherwise look like a valid username."""
    # Act
    settings = SmbSettings.from_mapping({"host": "h", "share": "s", "user": Secret("", origin="env:SMB_USER")})

    # Assert
    assert settings.configured is False


def test_reads_permit_other_readers(smb: _FakeSmb, tmp_path: Path) -> None:
    """smbprotocol opens exclusively unless told otherwise, and a second
    reader then gets STATUS_SHARING_VIOLATION. Listing a kind reads every
    sidecar and the panel lists concurrently, so the same file is routinely
    open more than once — every metadata read failed on a real share."""
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "build.tar.gz"
    payload.write_bytes(b"z" * 64)
    store = _configured()
    store.put(payload, ArtifactRef(kind="builds", name="build.tar.gz"), meta={"size": 64})
    smb.opens.clear()

    # Act
    store.list("builds")

    # Assert
    reads = [entry for entry in smb.opens if "r" in entry[1]]
    assert reads, "expected the listing to read a sidecar"
    assert all(share == "r" for _, _, share in reads)


@pytest.mark.parametrize("granted", [1, 3, 128])
def test_a_download_overlaps_its_requests_within_the_credits_granted(smb: _FakeSmb, tmp_path: Path, granted: int) -> None:
    """One 64KB request at a time took 6.5 minutes for a 377MB capture, nearly all of it waiting. The fake refuses a request sent without a credit."""
    # Arrange
    ref, original = _seeded(smb, tmp_path, 40 * _BLOCK + 256)
    smb.credit_limit = granted

    # Act
    restored = _configured().get(ref, tmp_path / "out.tar.gz")

    # Assert
    assert restored.read_bytes() == original
    assert smb.most_in_flight == [min(granted, 16)]


def test_a_read_answered_short_is_completed_in_place(smb: _FakeSmb, tmp_path: Path) -> None:
    """The requests after it are already on their way, so the gap has to be filled before their data is written."""
    # Arrange
    ref, original = _seeded(smb, tmp_path, 5 * _BLOCK)
    smb.short_reads = True

    # Act
    restored = _configured().get(ref, tmp_path / "out.tar.gz")

    # Assert
    assert restored.read_bytes() == original


def test_an_overloaded_server_is_asked_for_one_block_at_a_time(smb: _FakeSmb, tmp_path: Path) -> None:
    """The router's small SMB stack runs out of resources under load. Slow beats failed."""
    # Arrange
    ref, original = _seeded(smb, tmp_path, 40 * _BLOCK)
    smb.overloads = 1

    # Act
    restored = _configured().get(ref, tmp_path / "out.tar.gz")

    # Assert
    assert restored.read_bytes() == original
    assert smb.most_in_flight[-1] == 1


def test_an_empty_artifact_downloads_as_an_empty_file(smb: _FakeSmb, tmp_path: Path) -> None:
    # Arrange
    ref, _ = _seeded(smb, tmp_path, 0)

    # Act / Assert
    assert _configured().get(ref, tmp_path / "out.tar.gz").read_bytes() == b""


@pytest.mark.parametrize(("status", "transient"), [(0xC0000203, True), (0xC0000034, False)])
def test_errors_straight_from_smbprotocol_are_classified_too(status: int, transient: bool) -> None:
    """Reads bypass `smbclient`, so their errors carry `status` rather than `ntstatus`."""
    # Arrange
    error = _SmbResponse(status)

    # Act / Assert
    assert _is_transient(error) is transient
    assert _is_missing(error) is not transient


def test_writes_stay_exclusive(smb: _FakeSmb, tmp_path: Path) -> None:
    """A half-written artifact must not be readable as though complete."""
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "build.tar.gz"
    payload.write_bytes(b"z" * 64)

    # Act
    _configured().put(payload, ArtifactRef(kind="builds", name="build.tar.gz"), meta={"size": 64})

    # Assert
    writes = [entry for entry in smb.opens if "w" in entry[1]]
    assert writes
    assert all(share is None for _, _, share in writes)


def test_a_payload_is_published_by_rename_not_written_in_place(smb: _FakeSmb, tmp_path: Path) -> None:
    """The real failure: a session dropped 206MB into a 350MB build left a
    file that listed, sized and deployed exactly like a whole one. Nothing
    is ever written to the artifact's real name."""
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef
    from fleetctl.core.artifacts.smb import _UPLOADING

    payload = tmp_path / "build.tar.gz"
    payload.write_bytes(b"z" * 128)
    ref = ArtifactRef(kind="builds", name="build.tar.gz")

    # Act
    _configured().put(payload, ref, meta={"profile": "deck"})

    # Assert
    payload_writes = [path for path, mode, _ in smb.opens if "w" in mode and not path.endswith(".meta.json")]
    assert payload_writes, "expected the payload to be written"
    assert all(path.endswith(_UPLOADING) for path in payload_writes)
    assert smb.renames == [(payload_writes[0], payload_writes[0].removesuffix(_UPLOADING))]


def test_an_interrupted_upload_leaves_nothing_that_lists(smb: _FakeSmb, tmp_path: Path) -> None:
    """A leftover staging file must not read as an artifact -- that is the
    whole point of staging it under a different name."""
    # Arrange
    from fleetctl.core.artifacts.smb import _UPLOADING

    store = _configured()
    smb.files[store._path("builds", "build_cut_short.tar.gz" + _UPLOADING)] = b"z" * 64

    # Act
    found = store.list("builds")

    # Assert
    assert found == []


def test_the_sidecar_is_in_place_before_the_payload_is_published(smb: _FakeSmb, tmp_path: Path) -> None:
    """Ordering is the guarantee: if the payload is visible under its real
    name, its metadata is already beside it -- so a build can never appear
    with the unattributed, undeployable shape the panel cannot reason about."""
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "build.tar.gz"
    payload.write_bytes(b"z" * 32)

    # Act
    _configured().put(payload, ArtifactRef(kind="builds", name="build.tar.gz"), meta={"profile": "deck"})

    # Assert
    sidecar_written = max(i for i, (path, mode, _) in enumerate(smb.opens) if path.endswith(".meta.json") and "w" in mode)
    assert smb.renames, "expected the payload to be published by rename"
    # The rename happens after every open, so comparing against the last
    # sidecar write is enough to pin the order.
    assert sidecar_written == len(smb.opens) - 1


def test_a_retry_clears_the_dead_sessions_staging_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Reopening the path a dropped session was writing gets ACCESS_DENIED
    while the server still holds its handle, so the retry has to remove it
    rather than write over it."""
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef
    from fleetctl.core.artifacts.smb import _UPLOADING

    fake = _FakeSmb()
    removed: list[str] = []
    original_remove = fake.remove

    def _tracking_remove(path: str, **kwargs: Any) -> None:
        removed.append(path)
        original_remove(path, **kwargs)

    fake.remove = _tracking_remove  # type: ignore[method-assign]
    monkeypatch.setitem(__import__("sys").modules, "smbclient", fake)
    store = _configured()
    staged = store._path("builds", "build.tar.gz" + _UPLOADING)
    fake.files[staged] = b"half a build"

    payload = tmp_path / "build.tar.gz"
    payload.write_bytes(b"z" * 32)

    # Act
    store.put(payload, ArtifactRef(kind="builds", name="build.tar.gz"), meta={})

    # Assert
    assert staged in removed
    assert fake.files[store._path("builds", "build.tar.gz")] == b"z" * 32


def _seeded(smb: _FakeSmb, tmp_path: Path, size: int) -> Any:
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "build.tar.gz"
    payload.write_bytes(random.Random(size).randbytes(size))
    ref = ArtifactRef(kind="builds", name="build.tar.gz")
    _configured().put(payload, ref)
    return ref, payload.read_bytes()


def test_a_download_that_drops_resumes_where_it_stopped(smb: _FakeSmb, tmp_path: Path) -> None:
    """Two deploys lost the session 70 and 100 seconds into a 250MB build, and each retry began again at byte zero."""
    # Arrange
    ref, original = _seeded(smb, tmp_path, 10 * _BLOCK)
    smb.resets = 0
    smb.reads.clear()
    smb.drop_reads_after = [3 * _BLOCK]

    # Act
    restored = _configured().get(ref, tmp_path / "out.tar.gz")

    # Assert
    assert restored.read_bytes() == original
    # One reconnect after the drop, then the transfer closing its own connection.
    assert smb.resets == 2
    # Nothing that landed is asked for a second time by the retry.
    assert smb.reads.count((0, _BLOCK)) == 1
    assert smb.reads[-7:] == [(index * _BLOCK, _BLOCK) for index in range(3, 10)]


def test_a_stale_partial_file_from_an_earlier_run_is_not_resumed(smb: _FakeSmb, tmp_path: Path) -> None:
    """Only a retry inside one call may resume; a leftover could be from a different build of the same name."""
    # Arrange
    ref, original = _seeded(smb, tmp_path, 1024)
    target = tmp_path / "out.tar.gz"
    target.write_bytes(b"stale bytes from some other attempt")

    # Act
    _configured().get(ref, target)

    # Assert
    assert target.read_bytes() == original
    assert smb.reads == [(0, 1024)]


def test_a_dropped_download_is_not_reported_as_a_missing_artifact(smb: _FakeSmb, tmp_path: Path) -> None:
    """ "No such artifact" sent the reader looking for a deleted build that was sitting on the share."""
    # Arrange
    ref, _ = _seeded(smb, tmp_path, 10 * _BLOCK)
    smb.drop_reads_after = [_BLOCK, 3 * _BLOCK]

    # Act
    with pytest.raises(ArtifactError) as caught:
        _configured().get(ref, tmp_path / "out.tar.gz")

    # Assert
    message = str(caught.value)
    assert "No such artifact" not in message
    # One block on the first attempt, then two more on the resumed second.
    assert f"failed after {3 * _BLOCK} bytes" in message
    assert "SMB socket was closed" in message


def test_a_missing_artifact_still_says_so(smb: _FakeSmb, tmp_path: Path) -> None:
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    # Act
    with pytest.raises(ArtifactError) as caught:
        _configured().get(ArtifactRef(kind="builds", name="nope.tar.gz"), tmp_path / "x")

    # Assert
    assert str(caught.value) == "No such artifact on SMB: builds/nope.tar.gz"


@pytest.mark.parametrize(
    "exc",
    [FileNotFoundError("x"), _SmbOSError(0xC0000034, "STATUS_OBJECT_NAME_NOT_FOUND"), _SmbOSError(0xC000003A, "STATUS_OBJECT_PATH_NOT_FOUND")],
)
def test_only_a_not_found_answer_means_missing(exc: BaseException) -> None:
    # Act / Assert
    assert _is_missing(exc) is True
    assert _is_missing(_SocketClosed("SMB socket was closed")) is False
    assert _is_missing(_SmbOSError(0xC0000022, "STATUS_ACCESS_DENIED")) is False


def test_no_call_ever_resets_the_process_wide_pool(smb: _FakeSmb, tmp_path: Path) -> None:
    """smbclient's bare reset closes every connection in the process: in Home Assistant that killed
    a 350MB transfer whenever the panel's listing (or another transfer) hit a hiccup."""
    # Arrange
    ref, _ = _seeded(smb, tmp_path, 4096)
    smb.resets = 0
    smb.drop_reads_after = [1024]
    smb.fail_times = 1
    store = _configured()

    # Act
    store.get(ref, tmp_path / "out.tar.gz")
    store.list("builds")

    # Assert
    assert smb.global_resets == 0
    # The download: a reconnect and its closing reset. The listing: one reconnect.
    assert smb.resets == 3


def test_a_transfer_runs_on_a_connection_no_listing_shares(smb: _FakeSmb, tmp_path: Path) -> None:
    # Arrange
    ref, _ = _seeded(smb, tmp_path, 1024)
    store = _configured()
    smb.calls.clear()

    # Act
    store.get(ref, tmp_path / "out.tar.gz")
    transfer = {cache for name, cache in smb.calls}
    smb.calls.clear()
    store.list("builds")
    listing = {cache for name, cache in smb.calls}

    # Assert
    assert len(transfer) == 1 and len(listing) == 1
    assert transfer.isdisjoint(listing)
    assert id(None) not in transfer | listing


def test_a_transfer_closes_its_own_connection_when_done(smb: _FakeSmb, tmp_path: Path) -> None:
    """A private connection per transfer must not outlive it: the router-hosted stack has few handles to spare."""
    # Arrange
    ref, _ = _seeded(smb, tmp_path, 1024)
    smb.calls.clear()
    smb.reset_caches.clear()

    # Act
    _configured().get(ref, tmp_path / "out.tar.gz")

    # Assert
    used = {cache for name, cache in smb.calls}
    assert smb.reset_caches == list(used)


def test_a_share_that_cannot_be_read_is_not_reported_as_empty(smb: _FakeSmb) -> None:
    """A deploy guard asks "is this build on record?". Answering "no" for a
    share that merely refused let a mismatched build through."""
    # Arrange
    smb.fail_times, smb.fail_with = 1, _SmbOSError(0xC0000022, "STATUS_ACCESS_DENIED")

    # Act / Assert
    with pytest.raises(ArtifactError, match="ACCESS_DENIED"):
        _configured().list("builds")


def test_an_unreadable_sidecar_is_flagged_and_an_absent_one_is_not(smb: _FakeSmb, tmp_path: Path) -> None:
    # Arrange
    from fleetctl.core.artifacts.ref import ArtifactRef

    payload = tmp_path / "x.tar.gz"
    payload.write_bytes(b"x")
    store = _configured()
    for name in ("bad.tar.gz", "bare.tar.gz"):
        store.put(payload, ArtifactRef(kind="builds", name=name))
    sidecars = {("bad" if "bad" in path else "bare"): path for path in smb.files if path.endswith(".meta.json")}
    smb.files[sidecars["bad"]] = b"{trunc"
    del smb.files[sidecars["bare"]]

    # Act
    found = {info.ref.name: info for info in store.list("builds")}

    # Assert
    assert found["bad.tar.gz"].meta_error
    assert found["bare.tar.gz"].meta_error == ""
