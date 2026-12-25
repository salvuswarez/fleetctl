"""Artifact store backed by an SMB share."""

from __future__ import annotations

import errno
import json
import logging
import shutil
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, TypeVar

from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.artifacts.store import UPLOADING, ArtifactInfo, parse_meta
from fleetctl.core.config.secrets import Secret
from fleetctl.core.errors import ArtifactError

LOGGER = logging.getLogger(__name__)

# How much of a local file is read at a time while uploading. It does not make the
# requests bigger: smbprotocol cuts each one to what the server negotiated, and the
# router's Samba 3.6 speaks SMB 2.0.2, which stops at 64KB.
_CHUNK = 1024 * 1024
# Reads kept outstanding during a download. One at a time, a 377MB capture took
# 6.5 minutes from the router: about 60ms a request on a link with a 0.25ms ping,
# nearly all of it waiting. Requests cannot be made larger, so they overlap.
_IN_FLIGHT = 16
# One credit's worth, and so the most a request can carry without multi-credit support.
_MAX_READ = 64 * 1024

# Without this, smbprotocol opens a file exclusively and a second reader gets
# STATUS_SHARING_VIOLATION. Listing a kind reads every sidecar, and the panel
# lists concurrently, so the same file is routinely opened more than once at a
# time. Reads declare that they tolerate other readers; writes stay exclusive.
_SHARE_READ = "r"
# Kept low deliberately: the share is served by a small router-hosted SMB
# stack that answers STATUS_INSUFFICIENT_RESOURCES when several clients retry
# at once, so an eager retry loop turns contention into exhaustion.
_RETRIES = 2
# NtStatus.STATUS_SHARING_VIOLATION. Compared numerically so smbprotocol stays
# a lazy import, as everywhere else in this module.
_SHARING_VIOLATION = 0xC0000043

# Statuses that mean "the session you are holding no longer exists" — the
# server has torn it down and every handle under it is void, so the only way
# forward is to reconnect and try once more.
#
# These arrive as `smbprotocol.exceptions.SMBOSError`, which subclasses
# OSError, NOT ConnectionError — so classifying a stale session by exception
# type misses them entirely and reports a router that merely idled out as a
# permanent failure. Observed on this fleet: `kodi.fetch_base` spends a minute
# downloading from the mirror, and the router-hosted stack has dropped the
# session by the time the upload starts.
_SESSION_GONE = frozenset(
    {
        0xC0000203,  # STATUS_USER_SESSION_DELETED
        0xC000035C,  # STATUS_NETWORK_SESSION_EXPIRED
        0xC000020C,  # STATUS_CONNECTION_DISCONNECTED
        0xC000020D,  # STATUS_CONNECTION_RESET
        0xC00000B0,  # STATUS_PIPE_DISCONNECTED
    }
)
# STATUS_OBJECT_NAME_NOT_FOUND and STATUS_OBJECT_PATH_NOT_FOUND: the only
# answers that mean the artifact is genuinely not there.
_NOT_FOUND = frozenset({0xC0000034, 0xC000003A})
# STATUS_INSUFFICIENT_RESOURCES: the server is out of memory or handles.
_OVERLOADED = 0xC000009A
_CONTENTION_BACKOFF_S = 0.15
# Payloads land under this suffix and are renamed into place once whole, so a
# transfer cut off mid-flight leaves nothing that reads as a finished artifact.
# `list` skips it; a 350MB build takes long enough that a dropped session
# during one is routine rather than exceptional.
_UPLOADING = UPLOADING
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class SmbSettings:
    """Where the share is and how to reach it.

    **PARAMETERS:**
        `host` (str): SMB server hostname or address.  <br>
        `share` (str): Share name.  <br>
        `root` (str): Directory within the share holding artifact kinds.  <br>
        `user` (Secret | str): Username, which may be a resolved `!ref`; empty means SMB is not configured.  <br>
        `password` (Secret | str): Password, normally a resolved `!ref`.  <br>
    """

    host: str = ""
    share: str = ""
    root: str = "fleetctl"
    user: Secret | str = ""
    password: Secret | str = ""

    @property
    def configured(self) -> bool:
        """RETURNS: bool: Whether enough is set to attempt a connection."""
        return bool(self.host and self.share and self.reveal_user())

    def reveal_user(self) -> str:
        """RETURNS: str: The username, unwrapped only here at the edge."""
        return _reveal(self.user)

    def reveal_password(self) -> str:
        """RETURNS: str: The password value, unwrapped only here at the edge."""
        return _reveal(self.password)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> SmbSettings:
        """RETURNS: SmbSettings: Settings read from a `fleet.yml` `artifacts.smb` block."""
        return cls(
            host=str(data.get("host", "")),
            share=str(data.get("share", "")),
            root=str(data.get("root", "fleetctl")),
            user=data.get("user", ""),
            password=data.get("password", ""),
        )


class SmbArtifactStore:
    """Artifacts on a network share, so a fleet shares one set.

    Retries once on a dropped connection: SMB sessions go stale between runs
    far more often than they fail outright, and a stale handle is not a
    reason to fail a deploy.

    Uploads publish by rename, never by writing to the final name. Nothing
    else keeps a session dropped 200MB into a 350MB build from leaving a file
    that lists, sizes and deploys exactly like a whole one.

    Each transfer runs on a connection of its own, and nothing here touches
    `smbclient`'s process-wide connection pool. `reset_connection_cache()`
    with no cache closes **every** pooled connection in the process, and every
    caller shares one connection per server. In Home Assistant that is one
    process serving builds, deploys and the panel's listing at once, so a
    hiccup in a listing (which the panel re-runs whenever any operation
    finishes) reset the connection a 350MB transfer was using, and that
    transfer's own retry reset everyone else's. Transfers failed there with
    "SMB socket was closed" within a minute or two, while the same transfers
    from a workstation, one job per process, ran clean.

    **PARAMETERS:**
        `settings` (SmbSettings): Where the share is and how to reach it.  <br>
    """

    def __init__(self, settings: SmbSettings) -> None:
        self._settings = settings
        self._configured = False
        # Listings, existence checks and deletes: short calls that may share.
        self._cache: dict[str, Any] = {}

    def _connect(self) -> None:
        if self._configured:
            return
        if not self._settings.configured:
            raise ArtifactError("SMB is not configured; set artifacts.smb host/share/user in fleet.yml")
        import smbclient

        smbclient.ClientConfig(username=self._settings.reveal_user(), password=self._settings.reveal_password())
        self._configured = True

    def _retry(self, call: Callable[[], _T], cache: dict[str, Any]) -> _T:
        """Run `call`, resetting `cache`'s connection once if it was stale. Never another caller's."""
        self._connect()
        import smbclient

        for attempt in range(_RETRIES):
            try:
                return call()
            except Exception as exc:
                if attempt == _RETRIES - 1:
                    raise
                if _is_contended(exc) or _status(exc) == _OVERLOADED:
                    # Resetting the session would not help and costs a
                    # reconnect; the competing handle closes on its own.
                    LOGGER.debug("SMB path contended or server busy, retrying: %s", exc)
                    time.sleep(_CONTENTION_BACKOFF_S * (attempt + 1))
                    continue
                if not _is_transient(exc):
                    raise
                LOGGER.info("SMB session stale, reconnecting: %s", exc)
                smbclient.reset_connection_cache(fail_on_error=False, connection_cache=cache)
        raise ArtifactError("SMB retry loop exhausted")

    def _path(self, *parts: str) -> str:
        return "\\\\" + "\\".join([self._settings.host, self._settings.share, self._settings.root, *parts])

    def _remove_quietly(self, path: str, cache: dict[str, Any]) -> None:
        """Delete `path`, treating any failure as "it is not in the way"."""
        import smbclient

        try:
            smbclient.remove(path, connection_cache=cache)
        except Exception as exc:  # noqa: BLE001 - absent is the normal case, and a real problem resurfaces on the write
            LOGGER.debug("Nothing to clear at %s: %s", path, exc)

    def put(self, local_path: Path, ref: ArtifactRef, *, meta: Mapping[str, Any] | None = None) -> ArtifactInfo:
        """Upload `local_path` to the share under `ref`.

        **RETURNS:**
            `ArtifactInfo`: Description of what was stored.  <br>

        **RAISES:**
            `ArtifactError`: If `local_path` is missing or the upload failed.  <br>
        """
        if not local_path.is_file():
            raise ArtifactError(f"No such file to store: {local_path}", ref=ref.wire)
        import smbclient

        created_at = datetime.now(timezone.utc).isoformat()
        record = {"created_at": created_at, "size": local_path.stat().st_size, **(meta or {})}
        cache: dict[str, Any] = {}

        def _upload() -> None:
            smbclient.makedirs(self._path(ref.kind), exist_ok=True, connection_cache=cache)
            staged = self._path(ref.kind, ref.name + _UPLOADING)
            # A retry inherits whatever the dead session left behind, and the
            # server can still hold a handle on it — reopening that path for
            # write is refused outright. Clearing it first is what makes the
            # second attempt possible at all.
            self._remove_quietly(staged, cache)
            with open(local_path, "rb") as source, smbclient.open_file(staged, mode="wb", buffering=_CHUNK, connection_cache=cache) as target:
                shutil.copyfileobj(source, target, _CHUNK)
            with smbclient.open_file(self._path(ref.kind, ref.meta_name), mode="w", encoding="utf-8", connection_cache=cache) as sidecar:
                sidecar.write(json.dumps(record, indent=2, default=str))
            # Last, and the only step that publishes anything: the payload
            # appearing under its real name means it is whole and its sidecar
            # is already beside it.
            smbclient.replace(staged, self._path(ref.kind, ref.name), connection_cache=cache)

        try:
            self._retry(_upload, cache)
        except ArtifactError:
            raise
        except Exception as exc:
            raise ArtifactError(f"SMB upload failed for {ref.wire}: {exc}", ref=ref.wire) from exc
        finally:
            smbclient.reset_connection_cache(fail_on_error=False, connection_cache=cache)
        return ArtifactInfo(ref=ref, size=int(record["size"]), created_at=created_at, meta=record)

    def get(self, ref: ArtifactRef, local_path: Path) -> Path:
        """Download `ref` to `local_path`, resuming rather than restarting after a dropped session.

        The share drops sessions mid-transfer: two deploys in fifteen minutes
        lost theirs 70 and 100 seconds into a 250MB build, while the router's
        Wi-Fi was struggling. The retry already reconnected, but began again
        from byte zero, and then lost that attempt too. It now continues from
        what already landed, so each attempt only has to carry the remainder.

        **RETURNS:**
            `Path`: `local_path`.  <br>

        **RAISES:**
            `ArtifactError`: If `ref` is absent, the download failed, or what landed is not the size the share reports.  <br>
        """
        import smbclient

        remote = self._path(ref.kind, ref.name)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        # Anything already here is from some earlier run, not this one: only a
        # retry inside this call may resume.
        local_path.unlink(missing_ok=True)
        cache: dict[str, Any] = {}
        in_flight = _IN_FLIGHT

        def _download() -> None:
            nonlocal in_flight
            expected = int(smbclient.stat(remote, connection_cache=cache).st_size)
            offset = local_path.stat().st_size if local_path.exists() else 0
            if offset:
                LOGGER.info("Resuming %s at %d of %d bytes", ref.wire, offset, expected)
            with (
                smbclient.open_file(remote, mode="rb", share_access=_SHARE_READ, buffering=0, connection_cache=cache) as source,
                open(local_path, "ab") as target,
            ):
                try:
                    for block in _overlapped(source.fd, offset, expected, in_flight):
                        target.write(block)
                except Exception as exc:
                    if _status(exc) == _OVERLOADED:
                        # Slow beats failed: the retry asks for one at a time.
                        in_flight = 1
                    raise
            landed = local_path.stat().st_size
            if landed != expected:
                raise ArtifactError(f"SMB download of {ref.wire} landed {landed} of {expected} bytes", ref=ref.wire)

        try:
            self._retry(_download, cache)
        except ArtifactError:
            raise
        except Exception as exc:
            if _is_missing(exc):
                raise ArtifactError(f"No such artifact on SMB: {ref.wire}", ref=ref.wire) from exc
            landed = local_path.stat().st_size if local_path.exists() else 0
            raise ArtifactError(f"SMB download of {ref.wire} failed after {landed} bytes: {exc}", ref=ref.wire) from exc
        finally:
            smbclient.reset_connection_cache(fail_on_error=False, connection_cache=cache)
        return local_path

    def list(self, kind: str) -> list[ArtifactInfo]:
        """List everything under `kind`, newest first.

        **RETURNS:**
            `list[ArtifactInfo]`: Descriptions. A missing directory yields an empty list; an unreadable sidecar is reported on its own entry's `meta_error`.  <br>

        **RAISES:**
            `ArtifactError`: If the share could not be read. Never reported as empty: a deploy guard reading "no such build" from a dropped session let the wrong build through.  <br>
        """
        import smbclient

        try:
            names = self._retry(lambda: list(smbclient.listdir(self._path(kind), connection_cache=self._cache)), self._cache)
        except Exception as exc:
            if _is_missing(exc):
                LOGGER.debug("No %s directory on the share yet", kind)
                return []
            raise ArtifactError(f"SMB listing failed for {kind}: {exc}", ref=kind) from exc

        found: list[ArtifactInfo] = []
        for name in names:
            if name.endswith(".meta.json") or name.endswith(_UPLOADING):
                continue
            ref = ArtifactRef(kind=kind, name=name)
            meta, error = self._meta(ref)
            found.append(ArtifactInfo(ref=ref, size=int(meta.get("size", 0) or 0), created_at=str(meta.get("created_at", "")), meta=meta, meta_error=error))
        return sorted(found, key=lambda info: (info.created_at, info.ref.name), reverse=True)

    def exists(self, ref: ArtifactRef) -> bool:
        """RETURNS: bool: Whether `ref` is present on the share."""
        import smbclient

        try:
            return bool(self._retry(lambda: smbclient.path.exists(self._path(ref.kind, ref.name), connection_cache=self._cache), self._cache))
        except Exception:
            return False

    def delete(self, ref: ArtifactRef) -> None:
        """Remove `ref` and its sidecar. Absent artifacts are not an error.

        The artifact goes first: listings are built from artifacts, so a
        sidecar left behind is invisible, while an artifact left without one
        would list with no size, date or origin.

        **RAISES:**
            `ArtifactError`: If the artifact could not be removed, or the share still has it afterwards.  <br>
        """
        import smbclient

        path = self._path(ref.kind, ref.name)
        try:
            self._remove(path)
            # A server only marks a file for deletion while another handle has
            # it open, and answers success.
            remains = bool(self._retry(lambda: smbclient.path.exists(path, connection_cache=self._cache), self._cache))
        except Exception as exc:
            raise ArtifactError(f"SMB delete failed for {ref.wire}: {exc}", ref=ref.wire) from exc
        if remains:
            raise ArtifactError(f"{ref.wire} is still on the share after deleting it; something may have it open", ref=ref.wire)
        try:
            self._remove(self._path(ref.kind, ref.meta_name))
        except Exception as exc:  # noqa: BLE001 - the artifact is gone; its sidecar alone lists as nothing
            LOGGER.warning("Deleted %s but not its sidecar: %s", ref.wire, exc)

    def _remove(self, path: str) -> None:
        """Delete `path`, treating only "it is not there" as success."""
        import smbclient

        try:
            self._retry(lambda: smbclient.remove(path, connection_cache=self._cache), self._cache)
        except Exception as exc:
            if not _is_missing(exc):
                raise

    def latest(self, kind: str) -> ArtifactRef:
        """RETURNS: ArtifactRef: The newest artifact under `kind`.

        **RAISES:**
            `ArtifactError`: If `kind` holds nothing, or could not be listed.  <br>
        """
        found = self.list(kind)
        if not found:
            raise ArtifactError(f"No artifacts of kind {kind!r} on the share", ref=kind)
        return found[0].ref

    def _meta(self, ref: ArtifactRef) -> tuple[dict[str, Any], str]:
        """Read one sidecar.

        **RETURNS:**
            `tuple[dict[str, Any], str]`: Its contents, and why it could not be read when it exists and could not be. An absent sidecar is not an error.  <br>

        **RAISES:**
            `ArtifactError`: If the session is gone even after reconnecting, since every sidecar after this one would fail the same slow way.  <br>
        """
        import smbclient

        def _read() -> str:
            with smbclient.open_file(
                self._path(ref.kind, ref.meta_name), mode="r", encoding="utf-8", share_access=_SHARE_READ, connection_cache=self._cache
            ) as handle:
                return str(handle.read())

        try:
            return parse_meta(self._retry(_read, self._cache)), ""
        except Exception as exc:
            if _is_missing(exc):
                LOGGER.debug("No sidecar for %s", ref.wire)
                return {}, ""
            if _is_transient(exc):
                raise ArtifactError(f"SMB session lost while listing {ref.kind}: {exc}", ref=ref.wire) from exc
            LOGGER.warning("Unreadable sidecar for %s: %s", ref.wire, exc)
            return {}, str(exc) or type(exc).__name__


def _reveal(value: Secret | str) -> str:
    """RETURNS: str: The underlying value. `str()` on a Secret yields its mask, never its content."""
    return value.reveal() if isinstance(value, Secret) else str(value)


def _overlapped(handle: Any, offset: int, end: int, in_flight: int) -> Iterator[bytes]:
    """Read a file in order while keeping several requests outstanding.

    Blocks are yielded in file order whatever order the server answers in, so
    what has been written so far is always a prefix and a retry can resume.

    **PARAMETERS:**
        `handle` (Any): An open `smbprotocol.open.Open`, on a connection nothing else is using.  <br>
        `offset` (int): First byte to read.  <br>
        `end` (int): Offset to stop at.  <br>
        `in_flight` (int): Most requests to have outstanding.  <br>

    **RETURNS:**
        `Iterator[bytes]`: Consecutive blocks from `offset`. Ends early if the file does.  <br>
    """
    connection, tree = handle.connection, handle.tree_connect
    block = min(connection.max_read_size, _MAX_READ)
    waiting: deque[tuple[int, int, Any, Callable[[Any], bytes]]] = deque()
    while offset < end or waiting:
        # Each request spends a credit and its answer grants more. Sending without
        # one is a protocol error, and a server may grant fewer than were asked for.
        spare = connection.sequence_window["high"] - connection.sequence_window["low"]
        if offset < end and len(waiting) < in_flight and (spare > 0 or not waiting):
            length = min(block, end - offset)
            message, receive = handle.read(offset, length, send=False)
            wanted = max(1, in_flight - len(waiting) - spare + 1)
            sent = connection.send(message, sid=tree.session.session_id, tid=tree.tree_connect_id, credit_request=wanted)
            waiting.append((offset, length, sent, receive))
            offset += length
            continue
        start, length, sent, receive = waiting.popleft()
        data = receive(sent)
        yield data
        while len(data) < length:
            # Allowed to answer short, and the blocks after this one are already on their way.
            start, length = start + len(data), length - len(data)
            data = handle.read(start, length)
            if not data:
                return
            yield data


def _status(exc: BaseException) -> int | None:
    """RETURNS: int | None: The NtStatus behind an error. `smbclient` calls it `ntstatus`; errors straight from `smbprotocol` call it `status`."""
    found = getattr(exc, "ntstatus", None) or getattr(exc, "status", None)
    return found if isinstance(found, int) else None


def _is_contended(exc: BaseException) -> bool:
    """RETURNS: bool: Whether another handle held the file.

    Distinct from a stale session: nothing needs reconnecting, the other
    handle simply has to close. Listing a kind opens its directory and every
    sidecar, and the panel lists concurrently, so this happens routinely.
    """
    return _status(exc) == _SHARING_VIOLATION


def _is_missing(exc: BaseException) -> bool:
    """Decide whether a failed read means the artifact does not exist.

    Every download failure used to read "No such artifact", including a
    session the router dropped mid-transfer ("SMB socket was closed"). That
    sends the reader looking for a deleted build that is sitting right there.

    **PARAMETERS:**
        `exc` (BaseException): The failure to classify.  <br>

    **RETURNS:**
        `bool`: Whether the share said the path is not there.  <br>
    """
    return isinstance(exc, FileNotFoundError) or _status(exc) in _NOT_FOUND or getattr(exc, "errno", None) == errno.ENOENT


def _is_transient(exc: BaseException) -> bool:
    """Decide whether an SMB error is a dead session rather than a real fault.

    The NtStatus check is first and is the load-bearing one. An expired
    session surfaces as `SMBOSError`, which subclasses **OSError, not
    ConnectionError**, and whose type name contains neither "ConnectionClosed"
    nor "Disconnect" — so the type-based tests below never saw it, and a
    router that had simply idled the session out was reported as a permanent
    failure with no reconnect attempted. That is what broke `kodi.fetch_base`:
    the mirror download takes long enough that the session is routinely gone
    before the upload begins, and the listing before it reported a full share
    as empty for the same reason.

    The type-based tests are kept underneath because a socket that dies
    mid-transfer raises before any NtStatus is parsed.

    **PARAMETERS:**
        `exc` (BaseException): The failure to classify.  <br>

    **RETURNS:**
        `bool`: Whether reconnecting and retrying is worth a try.  <br>
    """
    if _status(exc) in _SESSION_GONE:
        return True
    name = type(exc).__name__
    return isinstance(exc, (ConnectionError, BrokenPipeError, TimeoutError)) or "ConnectionClosed" in name or "Disconnect" in name
