"""Moving watched history between the home database and a device that travels.

A device whose Kodi must work away from home keeps its watched history in a
local `service.watchedlist` file instead of on the home MariaDB, and so drifts
from the rest of the fleet. These two steps reconcile it on demand — before a
trip, after one, after a redeploy — without the device ever holding the home
database's address or password.

Both directions use the addon's own rule (newer `lastChange` wins, nothing is
deleted), so either can run at any time and repeating one is harmless.
"""

from __future__ import annotations

import logging
import posixpath
import shlex
from pathlib import Path
from typing import Mapping

from fleetctl.apps.kodi.spec import APP_ID, state_spec
from fleetctl.apps.kodi.watched import (
    ADDON_DB,
    MariaDbSettings,
    SqliteWatchedStore,
    StoreOpener,
    WatchedList,
    newer_in,
    open_mariadb,
)
from fleetctl.core.effects import Capability, Effect
from fleetctl.core.errors import FleetError
from fleetctl.core.registry import RegisteredStep
from fleetctl.core.workflow.step import DeviceStepContext, StepResult, StepSpec

LOGGER = logging.getLogger(__name__)

PULL = StepSpec(
    id="kodi.watched_pull",
    summary="Merge the home watched list into a device's local one. Stops Kodi on the device.",
    # Rewrites rows on the device and stops Kodi. Deletes nothing: a row the
    # device has and home lacks is kept, and a newer device row beats home's.
    effect=Effect.MUTATING,
    requires=frozenset({Capability.EXEC, Capability.FILES, Capability.STATE, Capability.APPS}),
    scope="device",
)

PUSH = StepSpec(
    id="kodi.watched_push",
    summary="Merge a device's local watched list into the home one.",
    # Writes the home database every other Kodi in the fleet reads. Deletes
    # nothing, and a row is only replaced by one with a newer lastChange.
    effect=Effect.MUTATING,
    requires=frozenset({Capability.EXEC, Capability.FILES, Capability.STATE}),
    scope="device",
)


class WatchedSync:
    """The pull and push steps, bound to a way of reaching the home database.

    The opener is injected rather than called from inside the step so a test
    can hand in a SQLite store where production connects to MariaDB. The app
    pack registers this with the real opener; nothing else constructs one.

    **PARAMETERS:**
        `opener` (StoreOpener): Opens the home store from resolved settings. Defaults to `open_mariadb`.  <br>
    """

    def __init__(self, opener: StoreOpener = open_mariadb) -> None:
        self._opener = opener

    def steps(self) -> list[RegisteredStep]:
        """RETURNS: list[RegisteredStep]: The pull and push steps."""
        return [
            RegisteredStep(spec=PULL, run=self.pull, provider=APP_ID),
            RegisteredStep(spec=PUSH, run=self.push, provider=APP_ID),
        ]

    def pull(self, context: DeviceStepContext) -> StepResult:
        """Bring the device's watched list up to date with home.

        Kodi is stopped first: the addon holds its file open while it runs and
        writes its in-memory view back, which would undo the merge. It picks
        the merged rows up — and writes them into Kodi's library — the next
        time Kodi starts.

        **PARAMETERS:**
            `context` (DeviceStepContext): The device, its transport, state and app managers, and resolved config.  <br>

        **RETURNS:**
            `StepResult`: How many movies and episodes the device received.  <br>

        **RAISES:**
            `FleetError`: If sync is unconfigured, the home database is unreachable, or the device's file exists but could not be read. Nothing is written to the device in any of those cases.  <br>
        """
        settings = _settings(context)
        context.handle.log(f"Reading the home watched list from {settings.host}...")
        home = self._read_home(settings)

        remote = _remote_path(context)
        identifier = state_spec().identifier_for(context.state.platform)
        context.handle.check_cancelled()
        context.handle.log(f"Stopping {identifier} so it cannot overwrite the merge...")
        context.apps.stop(identifier)

        local = context.workspace / "watchedlist.db"
        existed = _fetch(context, remote, local)
        device = SqliteWatchedStore(local)
        try:
            changes = newer_in(home, device.read())
            if changes:
                device.upsert(changes)
        finally:
            device.close()

        if not changes and existed:
            return _result(context, "already current with home", changes)
        context.handle.check_cancelled()
        context.transport.exec_ok(f"mkdir -p {shlex.quote(posixpath.dirname(remote))}", effect=Effect.MUTATING)
        context.transport.put(local, remote, effect=Effect.MUTATING)
        return _result(context, "received from home", changes)

    def push(self, context: DeviceStepContext) -> StepResult:
        """Bring the home watched list up to date with the device.

        Kodi is left running: this only reads the device. What it sends is
        what the addon last wrote to its file, so viewing since the addon's
        last run — at Kodi's start, then on its interval — is not included
        until that run happens.

        **PARAMETERS:**
            `context` (DeviceStepContext): The device, its transport and state manager, and resolved config.  <br>

        **RETURNS:**
            `StepResult`: How many movies and episodes home received.  <br>

        **RAISES:**
            `FleetError`: If sync is unconfigured, the home database is unreachable or refused the write, or the device's file could not be read.  <br>
        """
        settings = _settings(context)
        remote = _remote_path(context)
        local = context.workspace / "watchedlist.db"
        if not _fetch(context, remote, local):
            context.handle.log(f"{context.device.id} has no watched-list file yet; nothing to send.")
            return _result(context, "sent nothing (no file on the device)", WatchedList())

        device = SqliteWatchedStore(local)
        try:
            travelled = device.read()
        finally:
            device.close()

        context.handle.check_cancelled()
        context.handle.log(f"Merging into the home watched list at {settings.host}...")
        store = self._opener(settings)
        try:
            changes = newer_in(travelled, store.read())
            if changes:
                store.upsert(changes)
        finally:
            store.close()
        return _result(context, "sent to home", changes)

    def _read_home(self, settings: MariaDbSettings) -> WatchedList:
        """RETURNS: WatchedList: Every row of the home copy. Read before touching the device, so an unreachable server stops the step with Kodi still running."""
        store = self._opener(settings)
        try:
            return store.read()
        finally:
            store.close()


def _settings(context: DeviceStepContext) -> MariaDbSettings:
    """RETURNS: MariaDbSettings: `kodi.watched_sync` from the resolved config — fleet-wide in `fleet.yml`, overridable in a device's `vars.kodi`."""
    kodi = context.config.get(APP_ID)
    return MariaDbSettings.from_mapping(kodi.get("watched_sync") if isinstance(kodi, Mapping) else None)


def _remote_path(context: DeviceStepContext) -> str:
    """RETURNS: str: The addon's file on this device. The device pack resolves the profile root, so this works on any platform."""
    return posixpath.join(context.state.state_root(state_spec()), ADDON_DB)


def _fetch(context: DeviceStepContext, remote: str, local: Path) -> bool:
    """Copy the device's file into the workspace, if it has one.

    Existence is asked separately rather than inferred from a failed copy. A
    copy that fails on a live connection is not "no file", and treating it as
    one would push home's rows over the device's — the travel viewing a pull
    is careful to keep.

    **RETURNS:**
        `bool`: Whether the device had a file. When ``False`` nothing is copied.  <br>

    **RAISES:**
        `FleetError`: If the file exists and could not be copied.  <br>
    """
    answer = context.transport.exec_ok(f"test -f {shlex.quote(remote)} && echo present", effect=Effect.READ).strip()
    local.parent.mkdir(parents=True, exist_ok=True)
    if answer != "present":
        return False
    try:
        context.transport.get(remote, local)
    except FleetError as exc:
        raise FleetError(f"{context.device.id} has a watched-list file that could not be copied: {exc}") from exc
    return True


def _result(context: DeviceStepContext, verb: str, changes: WatchedList) -> StepResult:
    """RETURNS: StepResult: A summary and counts, the same shape for both directions."""
    summary = f"{context.device.id}: {len(changes.movies)} movie(s), {len(changes.episodes)} episode(s) {verb}"
    context.handle.log(summary)
    return StepResult(summary=summary, facts={"movies": len(changes.movies), "episodes": len(changes.episodes)})
