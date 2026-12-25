"""Android implementation of the `state` verb."""

from __future__ import annotations

import logging
import posixpath
import shlex
import tarfile
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from fleetctl.core.effects import Effect
from fleetctl.core.errors import CommandFailedError, FleetError, TransportError
from fleetctl.core.state import AppStateSpec
from fleetctl.core.transport.base import ArchiveStreaming, Transport
from fleetctl.packs.android.quirks import AndroidQuirks

LOGGER = logging.getLogger(__name__)

PLATFORM = "android"
_DONE = "__fleetctl_done__"
# Owned outright by fleetctl, so everything in it is disposable. See `_clear_staging`.
_STAGING_DIR = "fleetctl"
# Beside the state root, so moving a member between them is a rename.
_INCOMING_SUFFIX = ".fleetctl-new"
_OUTGOING_SUFFIX = ".fleetctl-old"
# Room an unpacked tree needs over its archive's own size: small files round
# up to whole blocks.
_UNPACKED_OVERHEAD = 1.25


class AndroidStateManager:
    """Snapshots and restores an app's state on an Android device.

    **PARAMETERS:**
        `transport` (Transport): Connection to the device.  <br>
        `quirks` (AndroidQuirks): Vendor deviations that apply to this device.  <br>
    """

    def __init__(self, transport: Transport, quirks: AndroidQuirks | None = None) -> None:
        self._transport = transport
        self._quirks = quirks or AndroidQuirks()

    @property
    def platform(self) -> str:
        """RETURNS: str: Always ``android``."""
        return PLATFORM

    def state_root(self, spec: AppStateSpec) -> str:
        """Resolve where an app's state lives on this device.

        **PARAMETERS:**
            `spec` (AppStateSpec): The app, which supplies its own package identifier.  <br>

        **RETURNS:**
            `str`: Absolute on-device path.  <br>
        """
        package = spec.identifier_for(PLATFORM)
        app_root = spec.root_for(PLATFORM)
        return posixpath.join(self._quirks.app_data_root, package, "files", *([app_root] if app_root else []))

    def snapshot(self, spec: AppStateSpec, destination: Path) -> Path:
        """Trim, archive, and retrieve the app's state.

        The staging archive is removed however this exits. Failed captures that
        left theirs behind filled a SHIELD's 12GB of external storage with
        fourteen of them, and a full disk is what made the next one fail.

        **RETURNS:**
            `Path`: `destination`.  <br>

        **RAISES:**
            `FleetError`: If the device lacks free space to build the archive.  <br>
            `TransportError`: If the archive could not be built or retrieved.  <br>
        """
        root = self.state_root(spec)
        staging = self._clear_staging()
        for relative in spec.exclude:
            self._transport.exec_ok(f"rm -rf {shlex.quote(posixpath.join(root, relative))}", effect=Effect.DESTRUCTIVE)

        if self._streamed("capture", lambda streaming: self._stream_out(streaming, root, destination)):
            return destination

        staged = posixpath.join(staging, destination.name)
        plain = _plain(staged)
        parent, leaf = posixpath.split(root.rstrip("/"))
        timeout = self._transfer_timeout()
        # Split gzip holds the plain tar and its compressed copy at once.
        self._require_free(self._footprint(root) * (2 if self._quirks.split_gzip else 1))

        try:
            if self._quirks.split_gzip:
                self._run_checked(f"tar cf {shlex.quote(plain)} -C {shlex.quote(parent)} {shlex.quote(leaf)}", timeout)
                self._run_checked(f"gzip {shlex.quote(plain)}", timeout)
            else:
                self._run_checked(f"tar czf {shlex.quote(staged)} -C {shlex.quote(parent)} {shlex.quote(leaf)}", timeout)
            self._transport.get(staged, destination)
        finally:
            self._discard(staged, plain)
        return destination

    def restore(self, spec: AppStateSpec, archive: Path) -> None:
        """Push `archive` and replace the app's state with its contents.

        **RAISES:**
            `FleetError`: If the device lacks free space to unpack it.  <br>
            `TransportError`: If the transfer or extraction failed.  <br>
        """
        root = self.state_root(spec)
        size = archive.stat().st_size
        staging = self._clear_staging()
        if self._streamed("restore", lambda streaming: self._stream_in(streaming, spec, root, archive)):
            return

        staged = posixpath.join(staging, archive.name)
        plain = _plain(staged)
        timeout = self._unpack_timeout(size)

        self._require_free(int(size * self._quirks.disk_headroom))
        try:
            self._transport.put(archive, staged, effect=Effect.DESTRUCTIVE)

            if self._quirks.split_gzip:
                # Checked, and before the old members are removed: storage that
                # fills here would otherwise cost the device its only profile.
                self._run_checked(f"gzip -d {shlex.quote(staged)}", timeout)
                unpack_from = plain
            else:
                unpack_from = staged

            for member in spec.members:
                self._transport.exec_ok(f"rm -rf {shlex.quote(posixpath.join(root, member))}", effect=Effect.DESTRUCTIVE)
            self._transport.exec(f"mkdir -p {shlex.quote(root)}")

            extract = "tar xf" if self._quirks.split_gzip else "tar xzf"
            self._run_checked(f"{extract} {shlex.quote(unpack_from)} -C {shlex.quote(root)}", timeout)
        finally:
            self._discard(staged, plain)

        self._verify(root, spec)

    def _streamed(self, what: str, attempt: Callable[[ArchiveStreaming], None]) -> bool:
        """Try the streaming path where this device has one.

        A failure is not final: streaming leaves the app's state as it found
        it, or in a condition the staged path replaces outright.

        **RETURNS:**
            `bool`: Whether it worked. ``False`` means take the staged path.  <br>
        """
        if not self._quirks.stream_archives or not isinstance(self._transport, ArchiveStreaming):
            return False
        started = time.monotonic()
        try:
            attempt(self._transport)
        except TransportError as exc:
            LOGGER.warning("Streamed %s failed on %s, staging it instead: %s", what, self._transport.target, exc)
            return False
        LOGGER.info("Streamed %s on %s took %.0fs", what, self._transport.target, time.monotonic() - started)
        return True

    def _stream_out(self, streaming: ArchiveStreaming, root: str, destination: Path) -> None:
        """Archive `root` straight to `destination`, using no space on the device."""
        parent, leaf = posixpath.split(root.rstrip("/"))
        # `gzip` as its own process: it is `tar -z` that truncates. Level 1
        # because the device's CPU, not the network, is the slow part.
        streaming.read_archive(f"tar cf - -C {shlex.quote(parent)} {shlex.quote(leaf)} | gzip -1", destination, effect=Effect.READ)

    def _stream_in(self, streaming: ArchiveStreaming, spec: AppStateSpec, root: str, archive: Path) -> None:
        """Unpack `archive` beside the live state as it arrives, check it, then swap it in.

        The live state is untouched until the new tree is known to be whole.
        """
        incoming, outgoing = root + _INCOMING_SUFFIX, root + _OUTGOING_SUFFIX
        clear = f"rm -rf {shlex.quote(incoming)} {shlex.quote(outgoing)}"
        timeout = self._unpack_timeout(archive.stat().st_size)
        self._transport.exec(
            f"{clear} && mkdir -p {shlex.quote(incoming)} {shlex.quote(outgoing)} {shlex.quote(root)}", effect=Effect.DESTRUCTIVE, timeout_s=timeout
        )
        try:
            needed = int(_unpacked_size(archive) * _UNPACKED_OVERHEAD)
            free = self._transport.free_bytes(self._quirks.external_storage)
            if free and free < needed:
                raise TransportError(f"no room to unpack beside the live state: need ~{needed // (1024 * 1024)}MB", target=self._transport.target)
            with ThreadPoolExecutor(max_workers=1) as pool:
                # Read while the network is the bottleneck, so it costs no time.
                expected = pool.submit(_contents_of, archive)
                streaming.write_archive(archive, f"gzip -dc | tar xf - -C {shlex.quote(incoming)}", effect=Effect.MUTATING)
                self._verify_arrived(incoming, expected.result())
            self._verify(incoming, spec)
            for member in spec.members:
                self._swap(member, incoming=incoming, live=root, outgoing=outgoing)
        finally:
            self._transport.exec_ok(clear, effect=Effect.DESTRUCTIVE, timeout_s=timeout)

    def _verify_arrived(self, root: str, expected: _Contents) -> None:
        """Check an unpacked tree holds everything its archive did.

        Stands in for the digest a staged upload gets. A stream can only lose
        its tail, which takes the last files with it or cuts the last one short.
        """
        counted = self._transport.exec_ok(f"find {shlex.quote(root)} -type f | wc -l", effect=Effect.READ, timeout_s=self._transfer_timeout()).strip()
        if counted != str(expected.files):
            raise TransportError(f"{counted or 'no'} of {expected.files} files arrived", target=self._transport.target)
        last = shlex.quote(posixpath.join(root, expected.last))
        size = self._transport.exec_ok(f"stat -c %s {last}", effect=Effect.READ).strip()
        if size != str(expected.last_size):
            raise TransportError(f"The last file arrived as {size or 'no'} of {expected.last_size} bytes", target=self._transport.target)

    def _swap(self, member: str, *, incoming: str, live: str, outgoing: str) -> None:
        """Replace one live member with its new copy, putting the old one back if that fails."""
        new, current, old = (shlex.quote(posixpath.join(base, member)) for base in (incoming, live, outgoing))
        self._run_checked(
            f"if [ -e {current} ]; then mv {current} {old}; fi && {{ mv {new} {current} || {{ mv {old} {current}; false; }}; }}",
            self._transfer_timeout(),
        )

    def _verify(self, root: str, spec: AppStateSpec) -> None:
        """Fail loudly if extraction left the state unusable.

        Counts entries rather than reading `ls` output directly: a failed `ls`
        writes "No such file or directory" to the merged stream, which is
        *non-empty*, so testing for empty output treats a missing directory as
        proof it exists. Stderr is discarded and the count is parsed, so the
        only thing that can satisfy this is a directory with contents.
        """
        for member in spec.members:
            path = shlex.quote(posixpath.join(root, member))
            counted = self._transport.exec_ok(f"ls -1 {path} 2>/dev/null | wc -l", effect=Effect.READ).strip()
            entries = int(counted) if counted.isdigit() else 0
            if not entries:
                raise TransportError(f"Restore verification failed: {root}/{member} is missing or empty", target=self._transport.target)

    def _require_free(self, needed: int) -> None:
        free = self._transport.free_bytes(self._quirks.external_storage)
        if free and free < needed:
            raise FleetError(f"Not enough free space on {self._transport.target}: need ~{needed // (1024 * 1024)}MB, {free // (1024 * 1024)}MB available")

    def _footprint(self, root: str) -> int:
        """RETURNS: int: Bytes the tree at `root` occupies, or 0 when `du` cannot say — which skips the check rather than refusing."""
        fields = self._transport.exec_ok(f"du -sk {shlex.quote(root)}", effect=Effect.READ, timeout_s=self._transfer_timeout()).split()
        return int(fields[0]) * 1024 if fields and fields[0].isdigit() else 0

    def _run_checked(self, command: str, timeout: float) -> None:
        """Run an archive command and raise unless it exited 0.

        ADB's shell reports no exit status, so a `tar` that ran out of space
        returns its complaint as ordinary output. That left a truncated 1.45GB
        `.tar` on a full SHIELD and surfaced only at the pull, as "No such file
        or directory". A marker chained on `&&` makes the exit status visible.
        """
        output = self._transport.exec(f"{command} && echo {_DONE}", timeout_s=timeout)
        if not output.endswith(_DONE):
            raise CommandFailedError(
                f"{command.split()[0]} failed on {self._transport.target}: {output or 'no output'}", target=self._transport.target, command=command
            )

    def _clear_staging(self) -> str:
        """Empty the staging directory, creating it if absent, before any space is measured.

        The `finally` in `snapshot` and `restore` cannot run when the process
        itself dies. A capture interrupted by a Home Assistant restart left a
        1.2GB `.tar` in a Fire Stick's `/sdcard`, and every deploy after it
        failed the free-space check by 30MB. Staging in a directory nothing
        else writes to makes whatever is in it safe to discard, so each run
        reclaims what the last one could not.

        **RETURNS:**
            `str`: The staging directory.  <br>
        """
        staging = posixpath.join(self._quirks.external_storage, _STAGING_DIR)
        quoted = shlex.quote(staging)
        self._transport.exec(f"rm -rf {quoted} && mkdir -p {quoted}", effect=Effect.DESTRUCTIVE)
        return staging

    def _discard(self, *paths: str) -> None:
        """Remove staging files, best effort. Runs from `finally`, so a failure here
        is logged and must never replace the exception that got it there."""
        command = "rm -f " + " ".join(shlex.quote(path) for path in paths)
        try:
            self._transport.exec(command, effect=Effect.DESTRUCTIVE)
        except FleetError as exc:
            LOGGER.warning("Could not remove staging files on %s: %s", self._transport.target, exc)

    def _unpack_timeout(self, archive_size: int) -> float:
        """Scale the timeout by payload size. A flat timeout is how the
        predecessor silently truncated archives on slower devices."""
        return max(self._transfer_timeout(), archive_size / self._quirks.min_unpack_bytes_per_s)

    def _transfer_timeout(self) -> float:
        return 180.0


@dataclass(frozen=True, slots=True)
class _Contents:
    """What an archive should leave on disk.

    **PARAMETERS:**
        `files` (int): Distinct regular files. Case-insensitively, as ``/sdcard`` is.  <br>
        `last` (str): The last regular file's path.  <br>
        `last_size` (int): Its size.  <br>
    """

    files: int
    last: str
    last_size: int


def _contents_of(archive: Path) -> _Contents:
    """Read what `archive` holds.

    **RAISES:**
        `FleetError`: If it is unreadable or holds no files. Not a `TransportError`: sending it another way would not help.  <br>
    """
    names: set[str] = set()
    last, last_size = "", 0
    try:
        with tarfile.open(archive, "r:gz") as members:
            for member in members:
                if member.isreg():
                    last, last_size = posixpath.normpath(member.name), member.size
                    names.add(last.casefold())
    except (OSError, EOFError, tarfile.TarError, zlib.error) as exc:
        raise FleetError(f"{archive.name} is truncated or corrupt: {exc}") from exc
    if not names:
        raise FleetError(f"{archive.name} holds no files")
    return _Contents(files=len(names), last=last, last_size=last_size)


def _unpacked_size(archive: Path) -> int:
    """RETURNS: int: The size a gzip file records for its contents, in its last four bytes. Wraps at 4GB."""
    with open(archive, "rb") as handle:
        handle.seek(-4, 2)
        return int.from_bytes(handle.read(4), "little")


def _plain(archive_path: str) -> str:
    """RETURNS: str: The path with a trailing ``.gz`` removed."""
    return archive_path.removesuffix(".gz")
