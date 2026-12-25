"""The CLI's composition root: the only place this adapter constructs anything."""

from __future__ import annotations

import getpass
import logging
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, Callable, Mapping

from fleetctl.core.appmgr import AppManager
from fleetctl.core.artifacts.cache import CachingArtifactStore
from fleetctl.core.artifacts.smb import SmbArtifactStore, SmbSettings
from fleetctl.core.artifacts.store import ArtifactStore, LocalArtifactStore
from fleetctl.core.config.dotenv import load_dotenv
from fleetctl.core.config.loader import load_yaml_file
from fleetctl.core.config.secrets import EnvSecretProvider, SecretResolver
from fleetctl.core.discovery.step import SCAN
from fleetctl.core.discovery.step import steps as discovery_steps
from fleetctl.core.errors import FleetError, TransportError
from fleetctl.core.inventory.device import Device
from fleetctl.core.inventory.store import DeviceStore
from fleetctl.core.observability.audit import ChainedAuditWriter, JsonlAuditSink
from fleetctl.core.operations.dispatcher import Dispatcher
from fleetctl.core.operations.registry import OperationRegistry
from fleetctl.core.policy import Policy, load_policy
from fleetctl.core.registry import Registry, discover
from fleetctl.core.state import StateManager
from fleetctl.core.transport.auditing import AuditingTransport
from fleetctl.core.transport.base import Transport
from fleetctl.core.transport.exclusion import DeviceBusyError, DeviceLocks, ExclusiveTransport
from fleetctl.core.workflow.workflow import Workflow, builtin_workflows, load_workflows

LOGGER = logging.getLogger(__name__)

DEFAULT_HOME = Path.home() / ".fleetctl"
DEFAULT_CONFIG_DIR = Path("config")
# About eight Kodi profiles. A Home Assistant box has a 28GB disk in all.
DEFAULT_CACHE_MB = 3072


@dataclass(frozen=True)
class Container:
    """Resolved dependencies for one CLI invocation.

    **PARAMETERS:**
        `registry` (Registry): Discovered packs and their steps.  <br>
        `inventory` (DeviceStore): The known fleet.  <br>
        `artifacts` (ArtifactStore): Where artifacts live.  <br>
        `operations` (OperationRegistry): Operation tracking for this process.  <br>
        `audit` (ChainedAuditWriter): Where effects are recorded.  <br>
        `config` (Mapping[str, Any]): Fleet-level configuration, secrets resolved.  <br>
        `home` (Path): Runtime state directory.  <br>
        `actor` (str): Who is running this, recorded on every audit event.  <br>
        `config_dir` (Path): Where `fleet.yml` and `inventory/` were read from.  <br>
    """

    registry: Registry
    inventory: DeviceStore
    artifacts: ArtifactStore
    operations: OperationRegistry
    audit: ChainedAuditWriter
    config: Mapping[str, Any]
    home: Path
    actor: str
    config_dir: Path
    # Not a constructor argument: exclusion is per-process bookkeeping, not
    # configuration, and every transport in one process must consult the same
    # registry for it to mean anything.
    device_locks: DeviceLocks = field(default_factory=DeviceLocks)

    @cached_property
    def dispatcher(self) -> Dispatcher:
        """RETURNS: Dispatcher: Background pool for callers that cannot block. Built on first use, so a plain CLI run never starts threads."""
        return Dispatcher(actor=self.actor)

    def shutdown(self, *, wait: bool = False) -> None:
        """Release what the container owns.

        Only meaningful for a long-lived host such as the Home Assistant
        integration; a CLI process exits and takes the pool with it.

        **PARAMETERS:**
            `wait` (bool): Whether to block until in-flight operations finish. Defaults to ``False``.  <br>
        """
        if "dispatcher" in self.__dict__:
            self.dispatcher.shutdown(wait=wait)

    @property
    def staging_root(self) -> Path:
        """RETURNS: Path: Parent directory for per-operation workspaces."""
        return self.home / "staging"

    @property
    def failures_root(self) -> Path:
        """RETURNS: Path: Where a failed operation's workspace is preserved."""
        return self.home / "forensics"

    @property
    def policy(self) -> Policy:
        """RETURNS: Policy: The configured policy, or a permissive one when `fleet.yml` has no `policy:` block."""
        return load_policy(self.config)

    def workflows(self) -> dict[str, Workflow]:
        """Every available workflow: core, then app packs, then the user's.

        **RETURNS:**
            `dict[str, Workflow]`: By name. A user-defined workflow shadows a shipped one, so shipping a workflow never takes an option away.  <br>
        """
        available: dict[str, Workflow] = dict(builtin_workflows())
        for app in self.registry.app_packs():
            for workflow in getattr(app, "workflows", list)():
                available[workflow.name] = workflow
        available.update(load_workflows(self.config_dir / "workflows"))
        return available

    @property
    def inventory_path(self) -> Path:
        """RETURNS: Path: The inventory file, so a user can be told where to edit it."""
        return self.config_dir / "inventory" / "devices.yml"

    def transport_settings(self, device: Device | None = None) -> dict[str, Any]:
        """Assemble what a pack's `transport_for` needs to authenticate.

        ADB needs only the fleet's key directory, but SSH needs a credential
        and a scan has no device record to read one from — the host is not in
        the inventory yet, which is the point of scanning. Fleet-level defaults
        come from `fleet.yml`, where `!ref` values are already resolved; a
        device's own `vars.ssh` overrides them.

        **PARAMETERS:**
            `device` (Device | None): The target, when there is one. Defaults to ``None``, as during discovery.  <br>

        **RETURNS:**
            `dict[str, Any]`: Settings for the pack's transport factory.  <br>
        """
        defaults = self.config.get("ssh")
        settings: dict[str, Any] = {"key_dir": self.home / "keys", "tools_dir": self.home / "tools", "audit": self.audit}
        if isinstance(defaults, dict):
            settings.update(defaults)
        if device is not None:
            override = device.vars.get("ssh")
            if isinstance(override, dict):
                settings.update(override)
        return settings

    def connector(self, *, auth_timeout_s: float | None = None) -> Callable[[str, str], Transport]:
        """Build the callback discovery uses to reach a candidate host.

        **PARAMETERS:**
            `auth_timeout_s` (float | None): How long a handshake may wait for the device to approve this key. ``None`` leaves each transport's own short default — right for a sweep, which must not stall on every stranger; a re-authorization passes a window long enough for someone to reach the screen. Defaults to ``None``.  <br>

        **RETURNS:**
            `Callable[[str, str], Transport]`: Takes an address and a platform; raises `TransportError` if no transport can be opened, including `DeviceBusyError` when an operation holds the device.  <br>
        """
        settings = self.transport_settings()
        if auth_timeout_s is not None:
            settings["auth_timeout_s"] = auth_timeout_s

        def _connect(address: str, pack_platform: str) -> Transport:
            for pack in self.registry.device_packs():
                factory = getattr(pack, "transport_for", None)
                if pack.platform != pack_platform or factory is None:
                    continue
                candidate = Device(id="probe", type=pack.id, address=address)
                # Never waits: a scan that opened a second connection to a box
                # mid-capture reset the capture, and one that queued behind it
                # would stall the sweep for minutes. A busy device is skipped,
                # which leaves its stored record as it is.
                return self._exclusive(address, lambda: factory(candidate, settings), wait=False)
            raise TransportError(f"No installed pack provides a {pack_platform!r} transport", target=address)

        return _connect

    def transport_for(self, device: Device, *, wait: bool = True) -> Transport:
        """Open an audited transport to a device, exclusive for its lifetime.

        Only one transport per device exists at a time. A frequently-polled
        read must not open a second connection while an operation is streaming
        an archive off the same box — that reset real captures mid-transfer,
        and no thread or lifecycle change prevents it, only arbitration.

        **PARAMETERS:**
            `device` (Device): The target.  <br>
            `wait` (bool): Block until the device is free. Pass ``False`` from a polled read, which should skip a busy device rather than queue behind a capture. Defaults to ``True``.  <br>

        **RETURNS:**
            `Transport`: A connected, audited transport holding the device lock. Closing it releases the lock, so a caller that never closes blocks every later one.  <br>

        **RAISES:**
            `DeviceBusyError`: If `wait` is ``False`` and the device is in use.  <br>
            `FleetError`: If the device's pack is unknown or provides no transport.  <br>
        """
        pack = self.registry.device_pack(device.type)
        factory = getattr(pack, "transport_for", None)
        if factory is None:
            raise FleetError(f"Device pack {device.type!r} provides no transport")

        return self._exclusive(device.address or device.id, lambda: factory(device, self.transport_settings(device)), wait=wait)

    def _exclusive(self, target: str, connect: Callable[[], Transport], *, wait: bool) -> Transport:
        """Open an audited transport while holding `target`'s lock, released when it closes.

        **RAISES:**
            `DeviceBusyError`: If `wait` is ``False`` and the device is in use.  <br>
        """
        # Acquired before connecting: opening the connection is itself the
        # contended act, so a lock taken afterwards would guard nothing.
        lock = self.device_locks.for_target(target)
        if not lock.acquire(blocking=wait):
            raise DeviceBusyError(target)
        try:
            inner = connect()
        except BaseException:
            lock.release()
            raise
        return ExclusiveTransport(AuditingTransport(inner, self.audit), lock.release)

    def apps_for(self, device: Device, transport: Transport) -> AppManager:
        """RETURNS: AppManager: The device pack's application manager for this device.

        **RAISES:**
            `FleetError`: If the pack does not implement the `apps` verb.  <br>
        """
        pack = self.registry.device_pack(device.type)
        factory = getattr(pack, "app_manager", None)
        if factory is None:
            raise FleetError(f"Device pack {device.type!r} does not support application management")
        manager: AppManager = factory(transport)
        return manager

    def state_for(self, device: Device, transport: Transport) -> StateManager:
        """RETURNS: StateManager: The device pack's state manager for this device.

        **RAISES:**
            `FleetError`: If the pack does not implement the `state` verb.  <br>
        """
        pack = self.registry.device_pack(device.type)
        factory = getattr(pack, "state_manager", None)
        if factory is None:
            raise FleetError(f"Device pack {device.type!r} does not support state snapshot/restore")
        manager: StateManager = factory(transport)
        return manager


def cli_actor() -> str:
    """Identify who is running the CLI.

    **RETURNS:**
        `str`: ``cli:<username>``, falling back to ``cli:unknown`` where the OS will not say.  <br>
    """
    try:
        return f"cli:{getpass.getuser()}"
    except Exception:  # noqa: BLE001 - no user name is not a reason to refuse to run
        return "cli:unknown"


def _under_home(configured: Any, home: Path, default_name: str) -> Path:
    """Resolve a configured directory, treating a relative path as under `home`.

    **PARAMETERS:**
        `configured` (Any): The configured path, or None.  <br>
        `home` (Path): Runtime state directory.  <br>
        `default_name` (str): Subdirectory to use when nothing is configured.  <br>

    **RETURNS:**
        `Path`: An absolute-or-home-relative directory.  <br>
    """
    if configured is None:
        return home / default_name
    path = Path(str(configured))
    return path if path.is_absolute() else home / path


def _cache_mb(configured: Any) -> int:
    """RETURNS: int: The artifact cache's size limit in MB, 0 for no cache.

    **RAISES:**
        `FleetError`: If `artifacts.cache_mb` is not a whole number of at least 0.  <br>
    """
    if configured is None:
        return DEFAULT_CACHE_MB
    if isinstance(configured, bool) or not isinstance(configured, int) or configured < 0:
        raise FleetError(f"artifacts.cache_mb must be a whole number of megabytes, or 0 for no cache; got {configured!r}")
    return configured


def _artifact_store(config: Mapping[str, Any], home: Path) -> ArtifactStore:
    """Pick the artifact backend from config.

    Local unless an SMB block is configured and complete, so an install with
    no share still works rather than failing at startup. A share is read
    through a local cache unless `cache_mb` is 0.

    **PARAMETERS:**
        `config` (Mapping[str, Any]): The `artifacts` block.  <br>
        `home` (Path): Runtime state directory, parent of the local store.  <br>

    **RETURNS:**
        `ArtifactStore`: The configured store.  <br>
    """
    smb = config.get("smb")
    if isinstance(smb, Mapping):
        settings = SmbSettings.from_mapping(smb)
        if settings.configured:
            share = SmbArtifactStore(settings)
            cache_mb = _cache_mb(config.get("cache_mb"))
            return CachingArtifactStore(share, home / "cache", max_bytes=cache_mb * 1024 * 1024) if cache_mb else share
        LOGGER.warning("artifacts.smb is present but incomplete; falling back to the local store")
    return LocalArtifactStore(_under_home(config.get("local_root"), home, "artifacts"))


def build_container(
    *,
    config_dir: Path | None = None,
    home: Path | None = None,
    actor: str | None = None,
    registry: Registry | None = None,
) -> Container:
    """Resolve everything this invocation needs.

    **PARAMETERS:**
        `config_dir` (Path | None): Directory holding `fleet.yml` and `inventory/devices.yml`. Defaults to ``config/`` under the working directory.  <br>
        `home` (Path | None): Runtime state directory. Defaults to ``~/.fleetctl``.  <br>
        `actor` (str | None): Who is running this, recorded on every audit event. Defaults to `cli_actor()`.  <br>
        `registry` (Registry | None): Pre-populated registry. Defaults to discovering installed packs.  <br>

    **RETURNS:**
        `Container`: The resolved dependencies.  <br>
    """
    config_dir = config_dir or DEFAULT_CONFIG_DIR
    home = home or DEFAULT_HOME

    # Before resolving, so `!ref env:` sees what the file defines.
    load_dotenv(config_dir.parent / ".env")

    raw = load_yaml_file(config_dir / "fleet.yml")
    config = SecretResolver(EnvSecretProvider()).resolve_all(raw)

    observability = config.get("observability", {}) if isinstance(config.get("observability"), dict) else {}
    audit_dir = _under_home(observability.get("audit_dir"), home, "audit")

    # Parsed here so a malformed rule stops the caller at startup, rather than
    # on whichever step happens to consult the policy first.
    load_policy(config)

    artifacts_config = config.get("artifacts", {}) if isinstance(config.get("artifacts"), dict) else {}

    packs = registry if registry is not None else discover()
    # Discovery belongs to no pack: a fleet with none installed still needs to
    # be able to look for devices.
    if not packs.has_step(SCAN.id):
        packs.register_steps(discovery_steps())

    return Container(
        registry=packs,
        inventory=DeviceStore(config_dir / "inventory" / "devices.yml"),
        artifacts=_artifact_store(artifacts_config, home),
        operations=OperationRegistry(),
        audit=ChainedAuditWriter(JsonlAuditSink(audit_dir)),
        config=config,
        home=home,
        actor=actor or cli_actor(),
        config_dir=config_dir,
    )
