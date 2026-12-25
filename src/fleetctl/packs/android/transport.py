"""ADB transport: the real hardware path."""

from __future__ import annotations

import hashlib
import logging
import shlex
import socket
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable

from fleetctl.core.effects import Capability, Effect
from fleetctl.core.errors import CommandFailedError, DeviceClosedHandshakeError, DeviceHandshakeTimeoutError, DeviceUnauthorizedError, TransportError
from fleetctl.packs.android.actions import free_bytes_from_df
from fleetctl.packs.android.keys import AdbKeyStore
from fleetctl.packs.android.legacy import LegacyTools

LOGGER = logging.getLogger(__name__)

ADB_PORT = 5555
NC_PORT = 5599
_CHUNK = 262144
_CONNECT_TIMEOUT_S = 30.0
# Only covers the flush after the last byte is sent, not the transfer itself.
_SETTLE_TIMEOUT_S = 120.0
# The listener's command blocks for the whole transfer, so its timeout must
# cover a worst-case upload rather than a single round-trip.
_LISTENER_TIMEOUT_S = 3600.0
_SHELL_TIMEOUT_S = 60.0
# How long the key handshake gets. Also how long a device showing its key prompt
# waits for someone to accept it before this side gives up.
_AUTH_TIMEOUT_S = 10.0
# How long a TCP connect to the ADB port gets before the host counts as not
# listening. Short, because a powered-off device is the common case.
_REACH_TIMEOUT_S = 2.0
_TRANSFER_TIMEOUT_S = 180.0
# Floor throughput used to scale a transfer timeout by payload size, on top of
# the flat allowance above. Deliberately pessimistic — netcat measured 5-12
# MB/s, and `pull` on a busy set-top box runs well under that — because a
# timeout that expires mid-transfer is how the predecessor produced silently
# truncated archives. A Kodi profile runs to hundreds of MB, so a flat 180s
# was never enough for the largest of them.
_TRANSFER_FLOOR_BYTES_PER_S = 1_000_000.0
# How long a stream may go without moving a byte. Longer than a round trip:
# the device is packing or unpacking thousands of small files at the other end.
_STREAM_STALL_S = 120.0
# Most the stream check expands at once. It throws the output away, and one
# chunk of gzip can expand a thousandfold.
_INFLATE_STEP = 1024 * 1024
_STREAM_DONE = "__fleetctl_streamed__"

CAPABILITIES: frozenset[Capability] = frozenset(
    {
        Capability.REACH,
        Capability.FACTS,
        Capability.EXEC,
        Capability.FILES,
        Capability.APPS,
        Capability.SETTINGS,
        Capability.POWER,
        Capability.STATE,
        Capability.CLEANUP,
    }
)


class AdbTransport:
    """One ADB connection to a device, held open for a whole operation.

    **PARAMETERS:**
        `address` (str): Device IPv4 address.  <br>
        `keys` (AdbKeyStore): Shared signer cache.  <br>
        `port` (int): ADB port. Defaults to 5555.  <br>
        `use_netcat` (bool): Stream uploads through an on-device listener rather than the ADB push protocol. Defaults to ``True``; set from a pack's quirks.  <br>
        `shell_timeout_s` (float): Default per-command timeout.  <br>
        `transfer_timeout_s` (float): Default timeout for transfers, which must cover a whole archive rather than one round-trip.  <br>
        `auth_timeout_s` (float | None): How long the key handshake may wait, which is also how long someone has to accept the device's key prompt. ``None`` keeps the 10s default: routine connections should fail fast, and only a deliberate re-authorization should hold the line open long enough to walk to the screen.  <br>
        `legacy_tools` (LegacyTools | None): Toolset to install on a box that has no toybox. ``None`` leaves such a box unable to transfer or unpack.  <br>
    """

    def __init__(
        self,
        address: str,
        keys: AdbKeyStore,
        *,
        port: int = ADB_PORT,
        use_netcat: bool = True,
        shell_timeout_s: float = _SHELL_TIMEOUT_S,
        transfer_timeout_s: float = _TRANSFER_TIMEOUT_S,
        auth_timeout_s: float | None = None,
        legacy_tools: LegacyTools | None = None,
    ) -> None:
        self._address = address
        self._keys = keys
        self._port = port
        self._use_netcat = use_netcat
        self._shell_timeout_s = shell_timeout_s
        self._transfer_timeout_s = transfer_timeout_s
        self._auth_timeout_s = _AUTH_TIMEOUT_S if auth_timeout_s is None else auth_timeout_s
        self._legacy_tools = legacy_tools
        # Set once the box is known to need the legacy toolset and has it:
        # every command then runs with its directory first on PATH.
        self._toolset_dir = ""
        self._device: Any = None

    @property
    def target(self) -> str:
        """RETURNS: str: The device address."""
        return self._address

    def capabilities(self) -> frozenset[Capability]:
        """RETURNS: frozenset[Capability]: Everything ADB can do."""
        return CAPABILITIES

    def __enter__(self) -> AdbTransport:
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def connect(self) -> None:
        """Open the connection and complete the auth handshake.

        **RAISES:**
            `TransportError`: If the host is not listening or auth failed. Raised rather than allowed to escape as a socket error, because a subnet sweep hits mostly non-devices and one of them must not abort the scan.  <br>
        """
        from adb_shell.adb_device import AdbDeviceTcp

        # No separate reachability probe before the handshake. A Fire TV (AFTS)
        # whose ADB daemon serves one connection at a time was still tearing
        # the probe down when the handshake arrived, and hung up on it -- two
        # connects in three failed with the probe, three in three without.
        # Whether the port was listening is read off the handshake's own
        # socket instead, which opens with the probe's short timeout so a host
        # with nothing listening still fails in seconds rather than holding a
        # queued operation RUNNING for the transport timeout.

        # Set by adb_shell at the one moment the device can show a key prompt:
        # it has refused our signature and is being sent the public key. A
        # failure before that is not about the key at all, and a failure after
        # it is the prompt going unanswered.
        prompted = False

        def _prompting(_manager: Any) -> None:
            nonlocal prompted
            prompted = True

        handshake: _Handshake | None = None
        try:
            device = AdbDeviceTcp(self._address, self._port, default_transport_timeout_s=self._shell_timeout_s)
            handshake = _instrument(device, self._address)
            # The opening exchange is a few small packets and gets the short
            # timeout; only the wait at the prompt gets `auth_timeout_s`.
            # `read_timeout_s` is raised with it because adb_shell also gives up
            # once it has passed between unexpected packets, so a longer window
            # has to raise both or it is not one.
            device.connect(
                rsa_keys=[self._keys.signer(target=self._address)],
                transport_timeout_s=_AUTH_TIMEOUT_S,
                auth_timeout_s=self._auth_timeout_s,
                read_timeout_s=max(self._auth_timeout_s, _AUTH_TIMEOUT_S),
                auth_callback=_prompting,
            )
        except Exception as exc:
            # A device object without adb_shell's internals (a test double)
            # cannot report whether its socket opened, so it is asked directly.
            listening = handshake.opened if handshake is not None else self.is_online(timeout_s=_REACH_TIMEOUT_S)
            if not listening:
                raise TransportError(f"{self._address} is not reachable on port {self._port}", target=self._address) from exc
            raise _handshake_error(self._address, exc, prompted=prompted, timeout_s=self._auth_timeout_s if prompted else _AUTH_TIMEOUT_S) from exc
        self._device = device
        if self._legacy_tools is not None:
            try:
                self._prepare_toolset(self._legacy_tools)
            except Exception:
                # The caller never receives this transport, so nobody else can
                # close it, and the box that gets here serves one session.
                self.close()
                raise

    def _prepare_toolset(self, tools: LegacyTools) -> None:
        """Make sure a box without toybox has the pinned busybox, and route commands through it.

        One command answers both questions, so a box that needs nothing pays a
        single round-trip per connection. The installed copy is recognized by
        its md5, which the box's own toolbox can compute; anything else there
        is replaced.

        **RAISES:**
            `TransportError`: If the binary could not be installed intact.  <br>
        """
        binary = shlex.quote(tools.remote_binary)
        answer = self.exec_ok(f"[ -x /system/bin/toybox ] && echo toybox || md5 {binary} 2>/dev/null", effect=Effect.READ)
        if answer == "toybox":
            return
        if not answer.startswith(tools.md5):
            local = tools.fetch()
            LOGGER.info("Installing busybox on %s: it has no toybox", self._address)
            self.exec_ok(f"mkdir -p {shlex.quote(tools.remote_dir)}", effect=Effect.MUTATING)
            # Native push, which moved this 1.1MB binary intact on the AFTS
            # that needs it; it is the payloads past a few MB that it stalls on.
            self._push_native(local, tools.remote_binary)
            self.exec_ok(f"chmod 755 {binary}", effect=Effect.MUTATING)
            if not self.exec_ok(f"md5 {binary}", effect=Effect.READ).startswith(tools.md5):
                raise TransportError(f"busybox did not install intact on {self._address}", target=self._address)
            self.exec_ok(f"{binary} --install -s {shlex.quote(tools.remote_dir)}", effect=Effect.MUTATING)
        self._toolset_dir = tools.remote_dir

    def close(self) -> None:
        """Close the connection. Idempotent."""
        if self._device is None:
            return
        try:
            self._device.close()
        except Exception:
            LOGGER.debug("Error closing ADB connection to %s", self._address, exc_info=True)
        self._device = None

    def is_online(self, timeout_s: float = 3.0) -> bool:
        """RETURNS: bool: Whether the device accepts a TCP connection on the ADB port."""
        try:
            with socket.create_connection((self._address, self._port), timeout=timeout_s):
                return True
        except OSError:
            return False

    def exec(self, command: str, *, effect: Effect = Effect.MUTATING, timeout_s: float | None = None) -> str:
        """Run a command, raising if it could not be executed.

        **RAISES:**
            `CommandFailedError`: If the command could not be run. Never returned as an empty string — a dropped connection during a destructive command must not look like success.  <br>
        """
        timeout = timeout_s if timeout_s is not None else self._shell_timeout_s
        if self._toolset_dir:
            command = f"export PATH={shlex.quote(self._toolset_dir)}:$PATH; {command}"
        try:
            output = self._require_device().shell(command, transport_timeout_s=timeout, read_timeout_s=timeout)
        except Exception as exc:
            raise CommandFailedError(f"ADB command failed on {self._address}: {exc}", target=self._address, command=command) from exc
        return output.strip() if output else ""

    def exec_ok(self, command: str, *, effect: Effect = Effect.MUTATING, timeout_s: float | None = None) -> str:
        """RETURNS: str: Command output, or ``""`` if it failed."""
        try:
            return self.exec(command, effect=effect, timeout_s=timeout_s)
        except CommandFailedError as exc:
            LOGGER.debug("Command failed on %s, continuing: %s", self._address, exc)
            return ""

    def get(self, remote_path: str, local_path: Path) -> int:
        """Pull a file from the device.

        The timeout is scaled to the file's size, read from the device first.
        A flat allowance is what truncated archives in the predecessor, and a
        Kodi profile is routinely large enough to exceed one.

        **PARAMETERS:**
            `remote_path` (str): Path on the device.  <br>
            `local_path` (Path): Where the bytes land. Parent directories are created.  <br>

        **RETURNS:**
            `int`: Bytes read.  <br>

        **RAISES:**
            `TransportError`: If the pull failed twice, failed in a way reconnecting cannot fix, or landed a different size than the device reported.  <br>
        """
        local_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            return self._pull_once(remote_path, local_path)
        except TransportError as exc:
            if not _is_dropped(exc.__cause__):
                raise
            # The file is still on the device, so one reconnect costs a pull
            # rather than the work that made it. A Shield capture spent 70s
            # building its archive, then the pull hit "Broken pipe" at byte 0:
            # the connection had been cut while `gzip` ran.
            LOGGER.warning("ADB connection to %s dropped before %s was pulled; reconnecting once", self._address, remote_path)
            self.close()
            self.connect()
            return self._pull_once(remote_path, local_path)

    def _pull_once(self, remote_path: str, local_path: Path) -> int:
        """Pull `remote_path` once, checking what landed against the size the device reports.

        **RETURNS:**
            `int`: Bytes read.  <br>

        **RAISES:**
            `TransportError`: If the pull failed, or landed short.  <br>
        """
        expected = self._remote_size(remote_path)
        if self._use_netcat and expected > 0:
            self._pull_via_netcat(remote_path, local_path, expected)
        else:
            self._pull_native(remote_path, local_path, expected)
        landed = local_path.stat().st_size
        # -1 means `stat` could not say, which is no reason to reject a pull.
        if expected >= 0 and landed != expected:
            raise TransportError(f"ADB pull of {remote_path} from {self._address} landed {landed} of {expected} bytes", target=self._address)
        return landed

    def _pull_via_netcat(self, remote_path: str, local_path: Path, expected: int) -> None:
        """Stream a file off the device through `nc`, as uploads already are.

        The ADB protocol's own pull kept dying on a Shield over Wi-Fi: four
        captures in a row lost the connection 0-17MB into a 363MB archive,
        while the stock `adb` client pulled the same file over the same link
        in 133s, and netcat uploads to the same device succeeded all day.
        Reads exactly `expected` bytes rather than waiting for EOF, so the
        transfer ends the same way whether or not this toybox's `nc` closes
        after its input. Verified on a Shield and a Fire Stick: the
        device-side `nc` exits by itself once the reader hangs up.

        **RAISES:**
            `TransportError`: If the stream failed. The partial file is kept, and the error says how much landed.  <br>
        """
        listener = self._listener(lambda nc: f"{nc} < {shlex.quote(remote_path)}")
        listener.start()
        received = 0
        try:
            sock = self._connect_to_listener()
            try:
                sock.settimeout(_SHELL_TIMEOUT_S)
                with open(local_path, "wb") as handle:
                    while received < expected:
                        chunk = sock.recv(min(_CHUNK, expected - received))
                        if not chunk:
                            break
                        handle.write(chunk)
                        received += len(chunk)
            finally:
                sock.close()
        except OSError as exc:
            raise TransportError(f"ADB pull failed for {remote_path} on {self._address} after {received} bytes: {exc}", target=self._address) from exc
        finally:
            listener.stop()

    def _pull_native(self, remote_path: str, local_path: Path, expected: int) -> None:
        """Pull through the ADB protocol, for devices without netcat or files of unknown size."""
        timeout = self._transfer_timeout_for(expected)
        # Streamed to disk rather than accumulated in a BytesIO. A profile
        # archive runs past 300MB, and buffering meant growing that in memory
        # by repeated reallocation and then `getvalue()` copying the whole
        # thing again — roughly double the archive, resident, on a box with far
        # less headroom than that. Reallocation stalls also back up the read,
        # and a reader that stalls long enough gets its connection reset by the
        # device. Writing straight through also leaves the partial file behind
        # when a pull fails, which is the only way to see how far it got.
        # The destination is passed as a *path*, not an open handle: `pull`
        # picks its opener with `_open_bytesio if isinstance(local_path,
        # BytesIO) else open`, so a handle is fed to `open()` and raises
        # TypeError before a byte moves.
        try:
            self._require_device().pull(remote_path, str(local_path), transport_timeout_s=timeout, read_timeout_s=timeout)
        except Exception as exc:
            landed = local_path.stat().st_size if local_path.exists() else 0
            raise TransportError(
                f"ADB pull failed for {remote_path} on {self._address} after {landed} bytes: {exc}",
                target=self._address,
            ) from exc

    def free_bytes(self, remote_path: str) -> int:
        """RETURNS: int: Free bytes on the filesystem holding `remote_path`, or 0 if `df` output could not be parsed."""
        return free_bytes_from_df(self.exec_ok(f"df -k {shlex.quote(remote_path)}", effect=Effect.READ))

    def put(self, local_path: Path, remote_path: str, *, effect: Effect = Effect.MUTATING) -> int:
        """Upload a file and verify it landed intact.

        **RETURNS:**
            `int`: Bytes uploaded.  <br>

        **RAISES:**
            `TransportError`: If the listener never started, the stream failed, or the digest did not match.  <br>
        """
        size = local_path.stat().st_size
        expected = _file_md5(local_path)
        quoted = shlex.quote(remote_path)
        self.exec_ok(f"rm -f {quoted}", effect=Effect.DESTRUCTIVE)

        if self._use_netcat:
            self._stream_via_netcat(local_path, remote_path, size)
        else:
            self._push_native(local_path, remote_path)

        actual = self.exec_ok(f"md5sum {quoted}", effect=Effect.READ)[:32]
        if actual != expected:
            landed = self._remote_size(remote_path)
            raise TransportError(
                f"Upload to {self._address}:{remote_path} corrupted: expected md5 {expected} of {size} bytes, got {actual or 'none'} of {landed} bytes",
                target=self._address,
            )
        return size

    def _push_native(self, local_path: Path, remote_path: str) -> None:
        # Both timeouts, deliberately. `read_timeout_s` governs the wait for the
        # device's `OKAY`, defaults to 10s in the library, and does not inherit
        # from `transport_timeout_s` — so a push that passes only the latter
        # still gives a device 10s to acknowledge a multi-hundred-MB write.
        # That is what failed a Shield deploy while native push itself was fine.
        timeout = self._transfer_timeout_for(local_path.stat().st_size)
        try:
            self._require_device().push(str(local_path), remote_path, transport_timeout_s=timeout, read_timeout_s=timeout)
        except Exception as exc:
            raise TransportError(f"ADB push failed for {remote_path} on {self._address}: {exc}", target=self._address) from exc

    def _transfer_timeout_for(self, size: int) -> float:
        """RETURNS: float: The flat allowance plus time for `size` at the floor rate, or the flat allowance alone when the size is unknown (`_remote_size` reports -1)."""
        if size <= 0:
            return self._transfer_timeout_s
        return self._transfer_timeout_s + size / _TRANSFER_FLOOR_BYTES_PER_S

    def _stream_via_netcat(self, local_path: Path, remote_path: str, size: int) -> None:
        # busybox `nc` keeps running after the sender hangs up while its own
        # stdin -- the ADB shell's, which never closes -- is still open.
        # Pointing that at /dev/null is what lets it flush and exit.
        stdin = "< /dev/null " if self._toolset_dir else ""
        listener = self._listener(lambda nc: f"{nc} {stdin}> {shlex.quote(remote_path)}")
        listener.start()
        try:
            sock = self._connect_to_listener()
            try:
                with open(local_path, "rb") as handle:
                    while chunk := handle.read(_CHUNK):
                        sock.sendall(chunk)
                if self._toolset_dir:
                    # A shared listener holds adb_shell's connection-wide lock
                    # while it waits for output nc never prints, so any command
                    # sent now blocks until nc exits -- a size poll here hung
                    # the AFTS forever. Half-close instead: busybox nc flushes
                    # and exits on it, and the digest check catches a short write.
                    sock.shutdown(socket.SHUT_WR)
                    listener.stop()
                else:
                    # Wait for the device-side file to reach full size before
                    # closing: closing early is exactly what makes toybox nc drop its tail.
                    self._await_size(remote_path, size)
                    sock.shutdown(socket.SHUT_WR)
            finally:
                sock.close()
        except OSError as exc:
            raise TransportError(f"Netcat upload to {self._address}:{remote_path} failed: {exc}", target=self._address) from exc
        finally:
            listener.stop()

    def read_archive(self, command: str, local_path: Path, *, effect: Effect = Effect.READ) -> int:
        """Stream the gzip `command` writes on the device straight to `local_path`.

        Nothing is staged on the device, so packing, compressing and sending
        overlap. Measured on an `AFTKA`: a 278MB profile landed complete in
        22s, against minutes for tar, then gzip, then a pull.

        The size is not known in advance, so the end is where the gzip stream
        itself ends. That also checks its CRC, which covers every byte.

        **RETURNS:**
            `int`: Bytes written to `local_path`.  <br>

        **RAISES:**
            `TransportError`: If the stream was incomplete or corrupt, or any stage of `command` failed.  <br>
        """
        local_path.parent.mkdir(parents=True, exist_ok=True)
        # `nc` may report the reader hanging up as a failure. Whether the bytes
        # arrived is settled here, so only the command's own status counts.
        listener = self._listener(lambda nc: f"set -o pipefail; {command} | {{ {nc} || true; }} && echo {_STREAM_DONE}")
        listener.start()
        received = 0
        inflate = zlib.decompressobj(wbits=31)
        try:
            sock = self._connect_to_listener()
            try:
                sock.settimeout(_STREAM_STALL_S)
                with open(local_path, "wb") as handle:
                    while not inflate.eof:
                        chunk = sock.recv(_CHUNK)
                        if not chunk:
                            raise TransportError(f"Archive stream from {self._address} ended early, after {received} bytes", target=self._address)
                        handle.write(chunk)
                        received += len(chunk)
                        _inflate(inflate, chunk)
            finally:
                sock.close()
        except (OSError, zlib.error) as exc:
            raise TransportError(f"Archive stream from {self._address} failed after {received} bytes: {exc}", target=self._address) from exc
        finally:
            listener.stop()
        self._require_streamed(listener, command)
        return received

    def write_archive(self, local_path: Path, command: str, *, effect: Effect = Effect.MUTATING) -> int:
        """Stream `local_path` into `command` on the device.

        Half-closes when the last byte is sent and waits for the device to
        finish. toybox `nc` drops what it has not yet read once *both* ends are
        closed, which is what cost uploads their last 8-24KB.

        **RETURNS:**
            `int`: Bytes sent.  <br>

        **RAISES:**
            `TransportError`: If the stream broke, or any stage of `command` failed.  <br>
        """
        # As in `_stream_via_netcat`: busybox `nc` needs its stdin closed to
        # exit, and toybox `nc` needs it open or it closes its own end early.
        stdin = " < /dev/null" if self._toolset_dir else ""
        listener = self._listener(lambda nc: f"set -o pipefail; {{ {nc}{stdin} || true; }} | {command} && echo {_STREAM_DONE}")
        listener.start()
        sent = 0
        try:
            sock = self._connect_to_listener()
            try:
                sock.settimeout(_STREAM_STALL_S)
                with open(local_path, "rb") as handle:
                    while chunk := handle.read(_CHUNK):
                        sock.sendall(chunk)
                        sent += len(chunk)
                sock.shutdown(socket.SHUT_WR)
                listener.stop()
            finally:
                sock.close()
        except OSError as exc:
            raise TransportError(f"Archive stream to {self._address} failed after {sent} bytes: {exc}", target=self._address) from exc
        finally:
            listener.stop()
        self._require_streamed(listener, command)
        return sent

    def _require_streamed(self, listener: _NetcatListener, command: str) -> None:
        """Raise unless every stage of a streamed command exited 0. ADB's shell reports no status, so the marker is the only sign."""
        if not listener.output.endswith(_STREAM_DONE):
            said = listener.output or str(listener.error or "no output")
            raise CommandFailedError(f"Archive command failed on {self._address}: {said}", target=self._address, command=command)

    def _listener(self, command: Callable[[str], str]) -> _NetcatListener:
        """RETURNS: _NetcatListener: `command`, given an `nc -l` in the form this box can run.

        A box on the legacy toolset is also one that serves a single ADB
        session (the Fire OS 5.1.1 AFTS), and closes a second connection on
        sight. Its listener runs as a second stream on this connection instead
        -- ADB multiplexes streams, and the size and digest checks that run
        while it holds the stream were verified on that box. Every other box
        keeps the separate connection its transfers were verified with.
        """
        if self._toolset_dir:
            return _NetcatListener(self._address, self._keys, self._port, command(f"nc -l -p {NC_PORT}"), share=self)
        return _NetcatListener(self._address, self._keys, self._port, command(f"toybox nc -l -p {NC_PORT}"))

    def _connect_to_listener(self) -> socket.socket:
        """Connect to the device's listener, retrying while it binds."""
        deadline = time.monotonic() + _CONNECT_TIMEOUT_S
        last: OSError | None = None
        while time.monotonic() < deadline:
            try:
                return socket.create_connection((self._address, NC_PORT), timeout=_CONNECT_TIMEOUT_S)
            except OSError as exc:
                last = exc
                time.sleep(0.25)
        raise last or OSError(f"netcat listener never came up on {self._address}:{NC_PORT}")

    def _await_size(self, remote_path: str, size: int) -> None:
        """Block until the device-side file reaches `size`, or time out."""
        deadline = time.monotonic() + _SETTLE_TIMEOUT_S
        landed = -1
        while time.monotonic() < deadline:
            landed = self._remote_size(remote_path)
            if landed >= size:
                return
            time.sleep(0.5)
        LOGGER.warning("Device %s stopped at %d/%d bytes for %s", self._address, landed, size, remote_path)

    def _remote_size(self, remote_path: str) -> int:
        output = self.exec_ok(f"stat -c %s {shlex.quote(remote_path)}", effect=Effect.READ).strip()
        return int(output) if output.isdigit() else -1

    def _require_device(self) -> Any:
        if self._device is None:
            raise TransportError(f"Not connected to {self._address}", target=self._address)
        return self._device


class _NetcatListener:
    """Holds `nc -l` running on the device for the lifetime of one transfer.

    **PARAMETERS:**
        `address` (str): Device address, dialled again on its own connection — the listener's command blocks for the whole transfer, so it cannot share the caller's.  <br>
        `keys` (AdbKeyStore): Shared signer cache, so the second connection presents the same authorized identity.  <br>
        `port` (int): ADB port.  <br>
        `command` (str): The device-side `nc` command: one writing what it receives to a file (upload), or one reading a file out to the reader (download).  <br>
        `share` (AdbTransport | None): Run the command as a second stream on this connection rather than dialling a new one, for a box that serves only one ADB session.  <br>
    """

    def __init__(self, address: str, keys: AdbKeyStore, port: int, command: str, *, share: AdbTransport | None = None) -> None:
        self._address = address
        self._keys = keys
        self._port = port
        self._command = command
        self._share = share
        self.output = ""
        self.error: Exception | None = None
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"nc-listener-{address}")

    def start(self) -> None:
        """Open the listener's own connection and wait for the transfer."""
        self._thread.start()

    def stop(self) -> None:
        """Wait for the listener to exit now the transfer socket is closed.

        **RAISES:**
            `TransportError`: If a listener sharing the caller's connection is still running. It holds that connection's lock, so every later command would block behind it; failing now is the only alternative to hanging.  <br>
        """
        self._thread.join(timeout=_SETTLE_TIMEOUT_S)
        if self.error is not None:
            LOGGER.debug("Netcat listener on %s ended with: %s", self._address, self.error)
        if self._share is not None and self._thread.is_alive():
            raise TransportError(f"nc on {self._address} did not exit after the transfer; its ADB connection is unusable", target=self._address)

    def _run(self) -> None:
        command = self._command
        if self._share is not None:
            try:
                self.output = self._share.exec(command, timeout_s=_LISTENER_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - surfaced through put()'s digest check
                self.error = exc
            return
        try:
            transport = AdbTransport(self._address, self._keys, port=self._port, use_netcat=False)
            transport.connect()
            try:
                # Blocks for the whole transfer, not one round-trip.
                self.output = transport.exec(command, timeout_s=_LISTENER_TIMEOUT_S)
            finally:
                transport.close()
        except Exception as exc:  # noqa: BLE001 - surfaced through put()'s digest check
            self.error = exc


def _inflate(stream: Any, data: bytes) -> None:
    """Advance a decompressor through `data`, discarding the output in bounded steps.

    Runs until it has nothing left to give, not merely until the input is
    used up: the end of the stream is only noticed once its last output is out.
    """
    while True:
        expanded = stream.decompress(data, _INFLATE_STEP)
        data = stream.unconsumed_tail
        if stream.eof or (not data and len(expanded) < _INFLATE_STEP):
            return


def _file_md5(path: Path) -> str:
    """RETURNS: str: Hex md5 of `path`, read in chunks so a large archive never lands in memory whole."""
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


class _Handshake:
    """What `_instrument` learned about one connection attempt."""

    def __init__(self) -> None:
        self.opened = False


def _instrument(device: Any, address: str) -> _Handshake | None:
    """Watch the handshake's own socket: whether it opened, and a closed socket failing at once.

    Whether it opened stands in for a separate reachability probe, which a
    one-connection-at-a-time daemon hung up the handshake over. The TCP open
    is capped at `_REACH_TIMEOUT_S`; adb_shell uses that timeout only to
    establish the socket, then reads with its own per-call timeouts.

    The rest makes a closed socket fail the read at once instead of spinning out the timeout.

    adb_shell treats an empty `recv` as "no data yet" and keeps reading until
    `read_timeout_s` expires. On Linux a device that closes the connection
    produces exactly that: endless empty reads. A Fire TV whose ADB daemon
    accepted TCP and closed it straight after the opening packet was reported,
    from Home Assistant, as a handshake timeout and then as a key prompt
    nobody accepted, when no prompt had ever been shown. On Windows the same
    close surfaces immediately as a connection abort. An empty read from a
    socket `select` called readable is end-of-stream, and is now said so.

    Reaches into adb_shell's private transport (pinned below 0.5); a device
    object without one, such as a test double, is left alone.
    """
    transport: Any = getattr(getattr(device, "_io_manager", None), "_transport", None)
    read = getattr(transport, "bulk_read", None)
    open_socket = getattr(transport, "connect", None)
    if transport is None or read is None or open_socket is None:
        return None
    state = _Handshake()

    def connect(transport_timeout_s: float | None) -> None:
        open_socket(_REACH_TIMEOUT_S)
        state.opened = True

    def bulk_read(numbytes: int, transport_timeout_s: float | None) -> bytes:
        data: bytes = read(numbytes, transport_timeout_s)
        if numbytes and not data:
            raise ConnectionResetError(f"{address} closed the connection")
        return data

    transport.connect = connect
    transport.bulk_read = bulk_read
    return state


_SESSION_HELD = (
    "Most likely another ADB client already holds its only session -- a Fire TV serves one at a time, and Home Assistant's "
    "Android TV (ADB) integration held it here. Disable that client's connection to this device, then retry. If nothing else "
    "connects to it, turn ADB debugging off and on in its Developer Options, or restart it"
)
"""What a device that hangs up before asking for a key most often means, from the case that was diagnosed on hardware."""


def _handshake_error(address: str, exc: BaseException, *, prompted: bool, timeout_s: float) -> TransportError:
    """Classify a handshake that failed against a port that was listening.

    **PARAMETERS:**
        `address` (str): The device.  <br>
        `exc` (BaseException): What adb_shell raised.  <br>
        `prompted` (bool): Whether the handshake reached the point where the device can show its key prompt.  <br>
        `timeout_s` (float): The timeout in force at the stage that failed.  <br>

    **RETURNS:**
        `TransportError`: Every outcome is a `DeviceUnauthorizedError`, so discovery still records the host as something that answered and needs attention — but the message says which stage failed, because each sends the reader somewhere different.  <br>
    """
    if prompted:
        if _is_timeout(exc):
            return DeviceHandshakeTimeoutError(address, timeout_s, str(exc), prompted=True)
        return DeviceUnauthorizedError(address, str(exc))
    if _is_timeout(exc):
        return DeviceHandshakeTimeoutError(address, timeout_s, str(exc), prompted=False)
    if isinstance(exc, (ConnectionError, OSError)):
        return DeviceClosedHandshakeError(address, str(exc), likely_cause=_SESSION_HELD)
    return DeviceUnauthorizedError(address, str(exc))


def _is_timeout(exc: BaseException) -> bool:
    """RETURNS: bool: Whether a failed handshake ran out of time, rather than being refused. `adb_shell` raises its own `TcpTimeoutException`, which is not a `TimeoutError`."""
    return isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__


def _is_dropped(exc: BaseException | None) -> bool:
    """RETURNS: bool: Whether a failed transfer lost its connection, which a reconnect can fix, rather than failing on its own terms. `adb_shell` timeouts are not `TimeoutError`s."""
    return isinstance(exc, (ConnectionError, TimeoutError)) or (exc is not None and "Timeout" in type(exc).__name__)
