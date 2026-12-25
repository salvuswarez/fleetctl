"""Kodi's steps: capture, build, deploy."""

from __future__ import annotations

import logging
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Mapping, cast

from fleetctl.apps.kodi import abi
from fleetctl.apps.kodi.device_config import apply_device_config, validate_device_config
from fleetctl.apps.kodi.fingerprint import build_fingerprint
from fleetctl.apps.kodi.spec import APP_ID, DEFAULT_PROFILE, PROFILE_MEMBERS, profile_paths, state_spec
from fleetctl.core.artifacts.compression import GzipWriter, spare_cores
from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.artifacts.store import ArtifactInfo, require_kind
from fleetctl.core.effects import Capability, Effect
from fleetctl.core.errors import ArtifactError, FleetError
from fleetctl.core.state import AppStateSpec
from fleetctl.core.workflow.step import DeviceStepContext, StepResult, StepSpec, TransformStepContext

LOGGER = logging.getLogger(__name__)

CAPTURES = "captures"
BUILDS = "builds"

# gzip's fastest level. On a real profile (278MB) level 9, Python's default,
# took 3.4 times the CPU to save 3% (162MB against 167MB), and the box running
# Home Assistant has a small CPU.
_GZIP_LEVEL = 1

CAPTURE = StepSpec(
    id="kodi.capture",
    summary="Capture a device's live Kodi profile as a raw artifact.",
    # Not a read, nor merely a change: caches are deleted from the live profile
    # before it is archived.
    effect=Effect.DESTRUCTIVE,
    requires=frozenset({Capability.EXEC, Capability.FILES, Capability.STATE}),
    scope="device",
)

BUILD = StepSpec(
    id="kodi.build",
    summary="Shape a captured profile into a deployable build.",
    effect=Effect.MUTATING,
    requires=frozenset(),
    scope="transform",
)

DEPLOY = StepSpec(
    id="kodi.deploy",
    summary="Deploy a built Kodi profile to a device.",
    effect=Effect.DESTRUCTIVE,
    requires=frozenset({Capability.EXEC, Capability.FILES, Capability.STATE, Capability.APPS}),
    scope="device",
)


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def capture(context: DeviceStepContext) -> StepResult:
    """Capture a device's Kodi profile and publish it as an artifact.

    **PARAMETERS:**
        `context` (DeviceStepContext): The device, its resolved state manager, and config.  <br>

    **RETURNS:**
        `StepResult`: Carries the published capture under the ``capture`` artifact role.  <br>

    **RAISES:**
        `FleetError`: If `capture_exclude` names anything outside the profile, or the archive is unusable.  <br>
    """
    spec = state_spec_for(context.config)
    manager = context.state

    context.handle.log(f"Capturing {APP_ID} profile from {context.device.id}...")
    context.handle.check_cancelled()

    name = f"{context.device.id}_{_timestamp()}.tar.gz"
    local = context.workspace / name
    manager.snapshot(spec, local)

    context.handle.check_cancelled()
    context.handle.log("Verifying archive integrity...")
    _verify_archive(local)

    ref = ArtifactRef(kind=CAPTURES, name=name)
    info = context.artifacts.put(local, ref, meta={"app": APP_ID, "device_id": context.device.id})
    context.handle.log(f"Captured {info.size // 1024}KB to {ref.wire}")
    return StepResult(summary=f"Captured {ref.wire}", artifacts={"capture": ref})


def build(context: TransformStepContext) -> StepResult:
    """Shape a captured profile into a deployable build.

    Returns the newest build for the profile instead, when it was made from the
    same capture in the same way: applying one capture to several devices would
    otherwise repeat a minute and a half of work for each.

    **PARAMETERS:**
        `context` (TransformStepContext): The transform chain, artifact store, and resolved config. Carries no transport, so this step cannot touch a device.  <br>

    **RETURNS:**
        `StepResult`: Carries the build, new or reused, under the ``build`` artifact role.  <br>

    **RAISES:**
        `FleetError`: If no source capture was named, it does not exist, or the archive has no recognizable profile.  <br>
    """
    source = context.config.get("source")
    if not source:
        # The composition root picks the default, because only it knows which
        # device is the reference. The newest capture may be anyone's.
        raise FleetError("No source capture was named to build from")
    ref = ArtifactRef.parse(str(source))
    recipe = str(context.config.get("profile") or "")

    fingerprint = build_fingerprint(ref.wire, recipe, context.transforms, context.config)
    existing = _same_build(context, recipe, fingerprint)
    if existing is not None:
        context.handle.log(f"Reusing {existing.ref.wire}: nothing has changed since it was built from {ref.wire}. Delete it to force a new build.")
        return _built(existing.ref, ref, recipe, str(existing.meta.get("machines") or ""), summary=f"Reused {existing.ref.wire}")

    context.handle.log(f"Building from {ref.wire}" + (f" with the {recipe} profile..." if recipe else "..."))
    local = context.artifacts.get(ref, context.workspace / ref.name)

    extracted = context.workspace / "profile"
    with tarfile.open(local, "r:gz") as archive:
        archive.extractall(extracted, filter="data")
    profile = _find_profile(extracted)

    for transform in context.transforms:
        context.handle.check_cancelled()
        context.handle.log(f"Applying {transform.name}...")
        for change in transform.apply(profile, dict(context.config.get(transform.name, {}))):
            context.handle.log(f"  {change}")

    context.handle.check_cancelled()
    # Scanned here because the profile is already extracted, so it costs a
    # walk rather than a second download at deploy time.
    machines = abi.profile_machines(profile)
    context.handle.log(f"Binary addons target: {', '.join(machines) or 'no compiled addons'}")

    name = f"build_{_timestamp()}.tar.gz"
    output = context.workspace / name
    members = _pack_flat(profile, output)
    context.handle.log(f"Packed {', '.join(members)}")

    build_ref = ArtifactRef(kind=BUILDS, name=name)
    # The profile is recorded so `deploy` can refuse to send this build to
    # hardware it was not shaped for; the composition root resolved it. The
    # machines are recorded because the profile name alone cannot catch two
    # device types sharing one recipe.
    meta = {"app": APP_ID, "source": ref.wire, "profile": recipe, "machines": ",".join(machines), "fingerprint": fingerprint}
    info = context.artifacts.put(output, build_ref, meta=meta)
    context.handle.log(f"Build ready: {build_ref.wire} ({info.size // 1024}KB)")
    return _built(build_ref, ref, recipe, ",".join(machines), summary=f"Built {build_ref.wire}")


def _built(build_ref: ArtifactRef, source: ArtifactRef, recipe: str, machines: str, *, summary: str) -> StepResult:
    """RETURNS: StepResult: What `build` reports.

    `build` is in the facts as well as the artifacts because facts are what an
    operation snapshot carries: a caller chaining a deploy must send exactly
    this build, and "the newest one" is not always it.
    """
    return StepResult(
        summary=summary,
        artifacts={"build": build_ref},
        facts={"build": build_ref.wire, "source": source.wire, "profile": recipe, "machines": machines},
    )


def _same_build(context: TransformStepContext, recipe: str, fingerprint: str) -> ArtifactInfo | None:
    """Find an existing build identical to the one about to be made.

    Only the newest build for the profile qualifies. A deploy that names no
    build takes the newest, so after reusing an older one it would send a device
    something other than what this step just reported.

    **PARAMETERS:**
        `context` (TransformStepContext): Holds the artifact store.  <br>
        `recipe` (str): The profile being built, empty for the default.  <br>
        `fingerprint` (str): What the new build would be made from, empty when that is unknown.  <br>

    **RETURNS:**
        `ArtifactInfo | None`: The build to reuse, or `None` to make a new one.  <br>
    """
    if not fingerprint:
        return None
    try:
        found = context.artifacts.list(BUILDS)
    except ArtifactError as exc:
        # Reuse only saves time, so not knowing costs a rebuild and nothing else.
        LOGGER.warning("Could not look for a build to reuse: %s", exc)
        return None
    for info in found:
        if info.meta_error:
            return None
        if _profile_of(info) == (recipe or DEFAULT_PROFILE):
            return info if info.meta.get("fingerprint") == fingerprint else None
    return None


def deploy(context: DeviceStepContext) -> StepResult:
    """Deploy a built profile to a device, then reapply that device's own settings.

    One build serves the whole fleet, so restoring it overwrites whatever is
    particular to this device. Reapplying belongs to the deploy itself: left to
    a workflow's next step, a deploy started on its own silently lost it.

    **PARAMETERS:**
        `context` (DeviceStepContext): The device, its resolved state manager, and config.  <br>

    **RETURNS:**
        `StepResult`: Names the build that was deployed, and counts the device's own settings put back.  <br>

    **RAISES:**
        `FleetError`: If the named artifact is not a build, the build was shaped for different hardware, no build for this device's profile exists, or the device's stored `vars.kodi` is malformed.  <br>
    """
    wanted = str(context.config.get("profile") or DEFAULT_PROFILE)
    named = context.config.get("build")
    if named:
        ref = require_kind(ArtifactRef.parse(named), BUILDS)
        _require_matching_profile(context, ref, wanted)
    else:
        ref = _latest_for_profile(context, wanted)
    _require_runnable(context, ref)
    validate_device_config(context.device)

    context.handle.log(f"Deploying {ref.wire} to {context.device.id}...")
    local = context.artifacts.get(ref, context.workspace / ref.name)

    context.handle.check_cancelled()
    manager = context.state
    # Kodi writes its in-memory settings back when it exits, and holds the old
    # databases open: left running, it undoes the deploy.
    context.apps.stop(state_spec().identifier_for(manager.platform))
    manager.restore(state_spec(), local)

    context.handle.log("Profile restored")

    reapplied = apply_device_config(context)
    return StepResult(summary=f"Deployed {ref.wire} to {context.device.id}", facts={"build": ref.wire, "device_changes": reapplied.facts["changes"]})


def _profile_of(info: Any) -> str:
    """RETURNS: str: The recipe a build was shaped with.

    A build carrying no recorded profile predates per-device profiles, and
    could only have been made with the default: until the profile reached the
    build step, the registered app was constructed with no arguments and no
    caller could name another recipe. Treating it as the default is a fact
    about how it was produced, not a guess.
    """
    return str(info.meta.get("profile") or DEFAULT_PROFILE)


def _require_matching_profile(context: DeviceStepContext, ref: ArtifactRef, wanted: str) -> None:
    """Refuse a build shaped for hardware other than this device's.

    A build is one artifact for the whole fleet, but not every device can run
    every recipe: a `gold` build carries ARM addon binaries an x86 Steam Deck
    cannot execute, and a `deck` build carries that Deck's keymap and SD-card
    sources onto a Fire Stick. Every device resolves to a definite profile and
    every build to one, so this is symmetric — naming a build explicitly does
    not waive it.

    **PARAMETERS:**
        `context` (DeviceStepContext): The device being deployed to.  <br>
        `ref` (ArtifactRef): The build about to be deployed.  <br>
        `wanted` (str): The profile this device needs.  <br>

    **RAISES:**
        `FleetError`: If the build was shaped with a different recipe, or its metadata could not be read. Unknown builds pass: `get` reports a missing artifact better than this can.  <br>
    """
    info = next((item for item in context.artifacts.list(BUILDS) if item.ref.name == ref.name), None)
    if info is None:
        return
    if info.meta_error:
        raise FleetError(f"Could not read what {ref.wire} was built for, so it may not fit {context.device.id}: {info.meta_error}")
    built = _profile_of(info)
    if built != wanted:
        raise FleetError(f"{ref.wire} was built with the {built!r} profile but {context.device.id} needs {wanted!r}; build from a capture of this device first")


def _runtime_abis(context: DeviceStepContext) -> str:
    """Resolve what architecture Kodi will actually run as on this device.

    Three sources, most authoritative first:

    1. An explicit `runtime_abis` config value, so an operator can always
       override a wrong or missing answer.
    2. The installed application's own architecture. This is the real
       constraint — a process loads only libraries matching itself.
    3. The device's `abilist`, used when Kodi is not installed yet and the
       package about to be installed is what will settle it. Wider than the
       truth, so it is the last resort rather than the default.

    **RETURNS:**
        `str`: Comma-separated architectures, or ``""`` when nothing answered.  <br>
    """
    explicit = str(context.config.get("runtime_abis") or "")
    if explicit:
        return explicit

    installed = context.apps.installed_abi(state_spec().identifier_for(context.state.platform))
    if installed:
        return installed

    return str(getattr(context.device, "abilist", "") or getattr(context.device, "abi", "") or "")


def _require_runnable(context: DeviceStepContext, ref: ArtifactRef) -> None:
    """Refuse a build whose binary addons this device cannot execute.

    The profile guard catches a build shaped by the wrong *recipe*. This
    catches the case it cannot see: two device types resolving to the same
    recipe with different architectures behind them. Both are needed — a
    matching recipe name is not evidence of a runnable binary.

    Stays silent unless both sides are known. A build predating machine
    recording, or a device whose pack reports no ABI, yields no verdict, and
    an unverifiable claim must not read as a confirmed failure.

    `runtime_abis` is the ABI of the **Kodi process**, not of the hardware.
    The two differ in a way that matters: a 64-bit device usually reports the
    32-bit ABIs too, and runs 32-bit programs happily — but a 64-bit Kodi on
    that same device cannot `dlopen` a 32-bit addon, because a process loads
    only libraries matching its own architecture. Reading the hardware's list
    here would pass a build that Kodi then fails on. Prefer the installed
    package's own ABI; fall back to the hardware list only when Kodi is absent
    and the package about to be installed is what settles it.

    **PARAMETERS:**
        `context` (DeviceStepContext): The device being deployed to.  <br>
        `ref` (ArtifactRef): The build about to be deployed.  <br>

    **RAISES:**
        `FleetError`: If the build needs an architecture the Kodi process cannot load.  <br>
    """
    reported = _runtime_abis(context)
    if not reported:
        return

    info = next((item for item in context.artifacts.list(BUILDS) if item.ref.name == ref.name), None)
    if info is None:
        return
    recorded = str(info.meta.get("machines") or "")
    if not recorded:
        return

    missing = abi.unsupported(tuple(recorded.split(",")), abi.machines_for(reported))
    if missing:
        raise FleetError(
            f"{ref.wire} carries {'/'.join(missing)} binary addons that Kodi on {context.device.id} cannot load (it runs {reported}); install a matching Kodi or build from a capture of this device"
        )


_SKIPPED_SHOWN = 3


def _latest_for_profile(context: DeviceStepContext, wanted: str) -> ArtifactRef:
    """Pick the newest build shaped for this device, and say so in the log.

    A workflow that names no build deploys to a mixed fleet, so "newest
    overall" is the wrong answer: one Steam Deck build published after a gold
    one would otherwise be sent to every Fire Stick.

    The choice is logged, with any newer build it passed over, because passing
    over is silent otherwise. A device once received its own day-old build
    nine minutes after a newer build shaped for different hardware was
    published for it, and the operation read as a plain success.

    **RETURNS:**
        `ArtifactRef`: The newest build whose profile matches.  <br>

    **RAISES:**
        `FleetError`: If no build for this profile exists, or a build's metadata could not be read and so might be the one wanted.  <br>
    """
    skipped: list[str] = []
    # `list` is already newest-first.
    found = context.artifacts.list(BUILDS)
    unreadable = next((info for info in found if info.meta_error), None)
    if unreadable is not None:
        raise FleetError(f"Could not read what {unreadable.ref.wire} was built for ({unreadable.meta_error}); try again, or name the build to deploy")
    for info in found:
        built = _profile_of(info)
        if built != wanted:
            skipped.append(f"{info.ref.wire} ({built})")
            continue
        source = str(info.meta.get("source") or "")
        context.handle.log(f"No build named; using {info.ref.wire}, the newest {wanted!r} build" + (f", made from {source}" if source else ""))
        if skipped:
            more = len(skipped) - _SKIPPED_SHOWN
            shown = ", ".join(skipped[:_SKIPPED_SHOWN]) + (f" and {more} more" if more > 0 else "")
            context.handle.log(f"Passed over newer builds shaped for other hardware: {shown}")
        return info.ref
    raise FleetError(f"No build with the {wanted!r} profile that {context.device.id} needs; build one from a capture of this device")


def _find_profile(extracted: Path) -> Path:
    """Locate the profile root inside an extracted archive.

    **RAISES:**
        `FleetError`: If no directory containing profile members is found.  <br>
    """
    if _looks_like_profile(extracted):
        return extracted
    candidates = [entry for entry in extracted.iterdir() if entry.is_dir() and _looks_like_profile(entry)]
    if not candidates:
        raise FleetError(f"No Kodi profile found in {extracted.name}")
    return candidates[0]


def _looks_like_profile(path: Path) -> bool:
    return any((path / member).is_dir() for member in PROFILE_MEMBERS)


def _pack_flat(profile: Path, destination: Path) -> list[str]:
    """Write the profile's members to a flat gzipped tar.

    Written as GNU rather than Python's default PAX. A Kodi profile routinely
    exceeds tar's 100-character name field — addon `__pycache__` trees reach
    130+ — and the two formats encode that overflow differently. The busybox
    and toybox `tar` builds shipped on set-top devices read GNU long-name
    entries but not PAX extended headers: given PAX they truncate the name
    mid-path, report `bad header`, and abort partway through the first member.
    Verified on hardware: an identical 133-character path extracts under GNU
    and fails under PAX.

    **RETURNS:**
        `list[str]`: Member names actually included.  <br>
    """
    included: list[str] = []
    with (
        destination.open("wb") as target,
        GzipWriter(target, level=_GZIP_LEVEL, workers=spare_cores()) as packed,
        # Cast: tarfile only writes and tells here, but is typed to want a whole file.
        tarfile.open(fileobj=cast(IO[bytes], packed), mode="w:", format=tarfile.GNU_FORMAT) as archive,
    ):
        for member in PROFILE_MEMBERS:
            path = profile / member
            if path.is_dir():
                archive.add(path, arcname=member)
                included.append(member)
    return included


def _verify_archive(path: Path) -> None:
    """Fail loudly if an archive is truncated or corrupt.

    **RAISES:**
        `FleetError`: If the archive cannot be fully read.  <br>
    """
    try:
        with tarfile.open(path, "r:gz") as archive:
            while archive.next() is not None:
                pass
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise FleetError(f"Captured archive is truncated or corrupt: {exc}") from exc


def state_spec_for(config: Mapping[str, Any]) -> AppStateSpec:
    """Kodi's state spec, honouring any configured exclusions.

    Every exclusion is deleted from the live device; see `profile_paths`.

    **PARAMETERS:**
        `config` (Mapping[str, Any]): Resolved step config. May supply `capture_exclude`.  <br>

    **RETURNS:**
        `AppStateSpec`: The spec to capture with.  <br>

    **RAISES:**
        `FleetError`: If `capture_exclude` is not a list of relative paths below the profile root.  <br>
    """
    configured = config.get("capture_exclude")
    if configured is None:
        return state_spec()
    return state_spec(exclude=profile_paths("capture_exclude", configured))
