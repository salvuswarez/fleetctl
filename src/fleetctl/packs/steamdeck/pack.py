"""The Steam Deck pack: probe, capabilities, a read-only health check, and maintenance."""

from __future__ import annotations

import logging
from functools import cached_property
from importlib import resources
from typing import Any, Mapping

import yaml

from fleetctl.core.effects import Capability, Effect
from fleetctl.core.inventory.device import Device
from fleetctl.core.registry import RegisteredStep
from fleetctl.core.state import AppStateSpec
from fleetctl.core.transport.base import CommandRunner, Transport
from fleetctl.core.workflow.step import DeviceStepContext, StepResult, StepSpec
from fleetctl.packs.posix import actions
from fleetctl.packs.posix.appmgr import FlatpakAppManager
from fleetctl.packs.posix.quirks import PosixQuirks
from fleetctl.packs.posix.state import PosixStateManager
from fleetctl.packs.posix.transport import SSH_PORT, SshSettings, SshTransport

LOGGER = logging.getLogger(__name__)

PACK_ID = "steamdeck"
PLATFORM = "linux"

# `ID` from /etc/os-release. `VARIANT_ID=steamdeck` distinguishes a Deck from
# other SteamOS installs, but is not required to claim: SteamOS's quirks come
# from the immutable image, which every variant shares.
DISTRIBUTION = "steamos"

# STATE and APPS are declared because this pack implements both — a Flatpak
# app manager and a POSIX state manager. POWER is offered by the transport but
# not declared: suspend/resume on a Deck behaves unlike a desktop Linux box
# and nothing here has tested a reboot against one.
CAPABILITIES: frozenset[Capability] = frozenset(
    {
        Capability.REACH,
        Capability.FACTS,
        Capability.EXEC,
        Capability.FILES,
        Capability.APPS,
        Capability.STATE,
        Capability.CLEANUP,
    }
)

CHECK = StepSpec(
    id="steamdeck.check",
    summary="Report a Steam Deck's identity, uptime, free space, battery, temperature and SD card.",
    effect=Effect.READ,
    requires=frozenset({Capability.EXEC, Capability.FACTS}),
    scope="device",
)

MAINTAIN = StepSpec(
    id="steamdeck.maintain",
    summary="Reclaim space on a Steam Deck: prune staging, trim the journal, drop unused runtimes.",
    effect=Effect.DESTRUCTIVE,
    requires=frozenset({Capability.EXEC, Capability.CLEANUP}),
    scope="device",
)


def _load(name: str) -> dict[str, Any]:
    """RETURNS: dict[str, Any]: A parsed data file shipped with this pack."""
    text = resources.files(f"fleetctl.packs.{PACK_ID}.data").joinpath(name).read_text(encoding="utf-8")
    loaded = yaml.safe_load(text)
    return loaded if isinstance(loaded, dict) else {}


class SteamDeckPack:
    """Valve Steam Deck support over SSH.

    Composes `packs/posix`. It is a separate pack rather than a `linux_host`
    variant because SteamOS mounts `/` read-only and keeps applications in
    Flatpak sandboxes — a generic Linux host assumes neither.

    **PARAMETERS:**
        `data` (Mapping[str, Any] | None): Overrides for the shipped data files, keyed by file stem. Defaults to ``None``, meaning use what ships.  <br>
    """

    id = PACK_ID
    platform = PLATFORM
    capabilities = CAPABILITIES
    # Ahead of `linux_host` (50): a Deck answers every generic Linux probe, so
    # whichever pack knows its quirks must get first refusal.
    probe_priority = 20
    # Where a scan knocks when a host ignores ping.
    discovery_ports: tuple[int, ...] = (SSH_PORT,)
    # x86_64 under Flatpak: the gold recipe's addons carry ARM binaries this
    # hardware cannot execute, and its display settings assume a TV rather than
    # a fixed-90Hz panel. Building a Deck capture with `gold` produces an image
    # that installs cleanly and then crashes on playback.
    app_profiles = {"kodi": "deck"}

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        self._overrides = dict(data or {})

    @cached_property
    def quirks(self) -> PosixQuirks:
        """RETURNS: PosixQuirks: SteamOS deviations, from `data/quirks.yml`."""
        return PosixQuirks.from_mapping(self._data("quirks"))

    def _data(self, name: str) -> dict[str, Any]:
        override = self._overrides.get(name)
        if isinstance(override, dict):
            return override
        return _load(f"{name}.yml")

    def steps(self) -> list[RegisteredStep]:
        """RETURNS: list[RegisteredStep]: The steps this pack provides."""
        return [
            RegisteredStep(spec=CHECK, run=self.check, provider=PACK_ID),
            RegisteredStep(spec=MAINTAIN, run=self.maintain, provider=PACK_ID),
        ]

    def probe(self, runner: CommandRunner) -> dict[str, str] | None:
        """Claim a host if it reports itself as SteamOS.

        **PARAMETERS:**
            `runner` (CommandRunner): Connection to the candidate host.  <br>

        **RETURNS:**
            `dict[str, str] | None`: Device facts if this pack claims the host, otherwise ``None``.  <br>
        """
        facts = actions.read_facts(runner)
        if facts.get("model", "").lower() != DISTRIBUTION:
            return None
        return {**facts, "type": PACK_ID}

    def transport_for(self, device: Device, settings: Mapping[str, Any]) -> SshTransport:
        """Open a connected transport to `device`.

        **PARAMETERS:**
            `device` (Device): The target.  <br>
            `settings` (Mapping[str, Any]): The device's resolved `vars.ssh` block. Secrets arrive already resolved.  <br>

        **RETURNS:**
            `SshTransport`: A connected transport. The caller closes it.  <br>
        """
        transport = SshTransport(device.address, SshSettings.from_mapping(settings), use_sudo=self.quirks.use_sudo)
        transport.connect()
        return transport

    def app_manager(self, transport: Transport) -> FlatpakAppManager:
        """RETURNS: FlatpakAppManager: An application manager for this host's Flatpak apps."""
        return FlatpakAppManager(transport)

    def state_manager(self, transport: Transport) -> PosixStateManager:
        """RETURNS: PosixStateManager: A state manager carrying this pack's quirks."""
        return PosixStateManager(transport, self.quirks)

    def state_root(self, transport: Transport, spec: AppStateSpec) -> str:
        """RETURNS: str: Where `spec`'s app keeps its state on this device."""
        return self.state_manager(transport).state_root(spec)

    def check(self, context: DeviceStepContext) -> StepResult:
        """Report what the device says about itself.

        **RETURNS:**
            `StepResult`: Facts gathered, with anything the device declined to answer simply absent.  <br>
        """
        # `/home`, not the staging dir: the latter is `~`-relative and would be
        # passed to `df` quoted, so the shell would not expand it. `/home` is
        # the writable partition a profile actually lands on.
        facts = actions.health(context.transport, storage_path="/home")
        facts.update(self._handheld_health(context))
        detail = ", ".join(f"{key}={value}" for key, value in sorted(facts.items()))
        context.handle.log(detail or "device answered nothing")
        return StepResult(summary=f"{context.device.id}: {detail or 'no response'}", facts=dict(facts))

    def _handheld_health(self, context: DeviceStepContext) -> dict[str, str]:
        """RETURNS: dict[str, str]: Battery, temperature and SD card facts, as enabled in `data/health.yml` or the device's `health` config. These are what a desktop health check has no reason to ask and a handheld does."""
        return self._read_vitals(context.transport, context.config.get("health") or self._data("health"))

    def vitals(self, transport: CommandRunner) -> dict[str, str]:
        """Read battery, temperature and SD card state, for something that polls.

        The same reads as `steamdeck.check`, without the identity and uptime
        round trips and without being a step: a polled read routed through a
        step records an operation per poll. Optional on the pack protocol,
        like `power_state` on the Android packs.

        **PARAMETERS:**
            `transport` (CommandRunner): A connected transport to the Deck.  <br>

        **RETURNS:**
            `dict[str, str]`: Whatever of the handheld facts the Deck answered. Empty when it answered none.  <br>
        """
        return self._read_vitals(transport, self._data("health"))

    def _read_vitals(self, runner: CommandRunner, recipe: Mapping[str, Any]) -> dict[str, str]:
        """RETURNS: dict[str, str]: The handheld facts `recipe` enables, read with READ-only commands."""
        facts: dict[str, str] = {}
        if recipe.get("battery"):
            facts.update(actions.battery(runner))
        if recipe.get("temperature"):
            temperature = actions.max_temperature_c(runner)
            if temperature:
                facts["max_temp_c"] = temperature
        if recipe.get("removable_storage"):
            facts.update(actions.removable_storage(runner, str(recipe.get("removable_media_root") or "/run/media")))
        return facts

    def maintain(self, context: DeviceStepContext) -> StepResult:
        """Reclaim space on the writable partition.

        Device-level only — this pack does not know which applications are
        installed or what their data means.

        **PARAMETERS:**
            `context` (DeviceStepContext): The device, its transport, and resolved config.  <br>

        **RETURNS:**
            `StepResult`: Free space before and after, and what was pruned.  <br>
        """
        runner = context.transport
        recipe = context.config.get("maintenance") or self._data("maintenance")
        before = context.transport.free_bytes("/home")

        paths = [str(path) for path in recipe.get("prune_paths") or []]
        context.handle.log(f"Pruning {len(paths)} path(s)...")
        removed = actions.remove_paths(runner, paths)

        retention = str(recipe.get("journal_retention") or "")
        if retention:
            context.handle.check_cancelled()
            context.handle.log(f"Trimming the journal to {retention}...")
            actions.trim_journal(runner, retention)

        dropped_runtimes = False
        if recipe.get("remove_unused_runtimes"):
            context.handle.check_cancelled()
            context.handle.log("Removing unused Flatpak runtimes...")
            actions.remove_unused_flatpaks(runner)
            dropped_runtimes = True

        after = context.transport.free_bytes("/home")
        reclaimed = max(after - before, 0)
        context.handle.log(f"Reclaimed {reclaimed // (1024 * 1024)}MB")
        return StepResult(
            summary=f"Maintained {context.device.id}: reclaimed {reclaimed // (1024 * 1024)}MB",
            facts={"pruned": removed, "reclaimed_bytes": reclaimed, "free_bytes": after, "runtimes_removed": dropped_runtimes},
        )
