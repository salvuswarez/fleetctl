"""The `fleetctl` command group."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any, Callable

import click
import yaml

from fleetctl._version import get_version
from fleetctl.agent.toolkit import Toolkit
from fleetctl.cli.bootstrap import Container, build_container
from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.artifacts.store import ArtifactInfo
from fleetctl.core.config.layering import for_device
from fleetctl.core.discovery.scan import APPROVAL_WINDOW_S, Scanner, ScanOutcome
from fleetctl.core.discovery.sweep import Sweeper
from fleetctl.core.errors import FleetError
from fleetctl.core.inventory.device import Device
from fleetctl.core.observability.audit import AuditEvent, AuditKind, Outcome, verify_chain
from fleetctl.core.observability.correlation import CorrelationFilter, correlate
from fleetctl.core.operations.registry import OperationStatus
from fleetctl.core.policy import Verdict
from fleetctl.core.registry import RegisteredStep
from fleetctl.core.transport.base import Transport
from fleetctl.core.workflow.engine import WorkflowEngine
from fleetctl.core.workflow.plan import build_plan
from fleetctl.core.workflow.runner import check_capabilities, run_step
from fleetctl.core.workflow.step import DeviceStepContext, DiscoveryStepContext, FleetStepContext, StepResult, TransformStepContext

LOGGER = logging.getLogger(__name__)

# The device whose captures the fleet is built from.
REFERENCE_TAG = "gold"

_LOG_FORMAT = "%(asctime)s %(levelname)-8s [%(op_id)s] %(name)s: %(message)s"


def configure_logging(verbose: int) -> None:
    """Send diagnostic logging to stderr, annotated with correlation ids.

    **PARAMETERS:**
        `verbose` (int): Count of ``-v`` flags. ``0`` shows warnings and worse, ``1`` adds info, ``2`` or more adds debug.  <br>
    """
    level = {0: logging.WARNING, 1: logging.INFO}.get(verbose, logging.DEBUG)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    # On the handler, not a logger, so records from libraries are annotated too.
    handler.addFilter(CorrelationFilter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(get_version(), "-V", "--version", prog_name="fleetctl")
@click.option("-v", "--verbose", count=True, help="Increase log verbosity; repeat for debug.")
@click.option("--config-dir", type=click.Path(path_type=Path), default=None, help="Directory holding fleet.yml and inventory/. Defaults to ./config.")
@click.option("--home", type=click.Path(path_type=Path), default=None, help="Runtime state directory. Defaults to ~/.fleetctl.")
@click.pass_context
def main(ctx: click.Context, verbose: int, config_dir: Path | None, home: Path | None) -> None:
    """Manage a fleet of home devices."""
    configure_logging(verbose)
    ctx.obj = {"config_dir": config_dir, "home": home}


def _container(ctx: click.Context) -> Container:
    options = ctx.obj or {}
    return build_container(config_dir=options.get("config_dir"), home=options.get("home"))


@main.command(name="packs")
@click.pass_context
def list_packs(ctx: click.Context) -> None:
    """List installed device packs and app packs."""
    container = _container(ctx)
    packs = container.registry.device_packs()
    if not packs:
        click.echo("No device packs installed.")
    for pack in packs:
        verbs = ", ".join(sorted(capability.value for capability in pack.capabilities))
        click.echo(f"{pack.id:<12} platform={pack.platform:<10} {verbs}")


@main.command(name="steps")
@click.pass_context
def list_steps(ctx: click.Context) -> None:
    """List every registered step."""
    container = _container(ctx)
    for step in container.registry.steps():
        click.echo(f"{step.spec.id:<20} [{step.spec.effect.value:<11}] {step.spec.summary}")


@main.group()
def devices() -> None:
    """Inspect the known fleet."""


@devices.command(name="list")
@click.pass_context
def devices_list(ctx: click.Context) -> None:
    """List known devices."""
    container = _container(ctx)
    known = container.inventory.list()
    if not known:
        click.echo("No devices in inventory.")
        return
    for device in known:
        tags = ",".join(device.tags) or "-"
        marker = "" if device.is_actionable else f"  [{device.status.value}]"
        click.echo(f"{device.id:<16} {device.type or '?':<10} {device.address or '?':<16} {device.label!r:<28} tags={tags}{marker}")


@devices.command(name="rename")
@click.argument("device_id")
@click.argument("name", required=False, default="")
@click.option("--clear", is_flag=True, help="Drop the rename, so the device shows the name it reports again.")
@click.pass_context
def devices_rename(ctx: click.Context, device_id: str, name: str, clear: bool) -> None:
    """Give DEVICE_ID the name fleetctl shows for it.

    The device itself keeps its own name: a Fire TV restores its Amazon-account
    name at every boot, so rename the box itself there.
    """
    if bool(name) == clear:
        raise click.UsageError("Give a NAME, or --clear to remove the rename.")
    container = _container(ctx)
    try:
        result = Toolkit(container, actor=container.actor).rename_device(device_id, "" if clear else name)
    except FleetError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"{result['id']} is now shown as {result['name']!r}")


@main.command(name="config")
@click.argument("device_id")
@click.pass_context
def show_config(ctx: click.Context, device_id: str) -> None:
    """Explain the resolved config for a device, layer by layer."""
    container = _container(ctx)
    device = container.inventory.get(device_id)
    if device is None:
        raise click.ClickException(f"Unknown device: {device_id}")
    resolved = for_device(fleet=dict(container.config), device=device.vars)
    for line in resolved.explain():
        click.echo(line)


@main.command(name="run")
@click.argument("step_id")
@click.option("--device", "device_id", default=None, help="Target device id. Required for device-scoped steps.")
@click.option("--set", "overrides", multiple=True, metavar="KEY=VALUE", help="Config override for this run; repeatable.")
@click.option("--approve", is_flag=True, help="Approve a step the policy flagged as needing it.")
@click.pass_context
def run(ctx: click.Context, step_id: str, device_id: str | None, overrides: tuple[str, ...], approve: bool) -> None:
    """Run a registered step. Use `fleetctl steps` to see what is available."""
    container = _container(ctx)
    try:
        step = container.registry.step(step_id)
    except FleetError as exc:
        raise click.ClickException(str(exc)) from exc

    flags = _parse_overrides(overrides)
    op_id = container.operations.new_id(step_id.replace(".", "-"))

    device = container.inventory.get(device_id) if device_id else None
    decision = container.policy.check(actor=container.actor, step_id=step_id, effect=step.spec.effect, device=device)
    if decision.denied:
        _record_denial(container, step_id, device_id or "fleet", decision.reason)
        raise click.ClickException(decision.reason)
    # `workflow run` has always honoured this; a single step ignoring it made
    # `confirm:` decorative on the shortest path to a destructive change.
    if decision.verdict is Verdict.CONFIRM and not approve:
        raise click.ClickException(f"{decision.reason}. Re-run with --approve once you have reviewed what it will change.")

    try:
        if step.spec.scope == "device":
            status = _run_device_step(container, step, device_id, flags, op_id)
        else:
            status = _run_fleet_step(container, step, flags, op_id)
    except FleetError as exc:
        raise click.ClickException(str(exc)) from exc

    operation = container.operations.get(op_id)
    for entry in operation.logs if operation else []:
        click.echo(f"[*] {entry['message']}")

    if status is not OperationStatus.COMPLETED:
        raise click.ClickException((operation.result if operation else None) or f"{step_id} did not complete")
    click.echo(f"[+] {operation.result if operation else step_id}")


def _run_device_step(container: Container, step: RegisteredStep, device_id: str | None, flags: dict[str, Any], op_id: str) -> OperationStatus:
    if not device_id:
        raise click.UsageError(f"{step.spec.id} targets a device; pass --device")
    device = container.inventory.get(device_id)
    if device is None:
        raise click.ClickException(f"Unknown device: {device_id}")

    # What this hardware needs, for a step that must check an artifact was
    # shaped for it. An explicit flag still wins.
    if not flags.get("profile"):
        needed = _app_profile(container, step.provider, device)
        if needed:
            flags["profile"] = needed

    resolved = for_device(fleet=dict(container.config), device=device.vars, flags=flags)
    transport: Transport | None = None
    try:
        transport = container.transport_for(device)
        pack = container.registry.device_pack(device.type)
        check_capabilities(step.spec, transport, provided_by_pack=getattr(pack, "capabilities", frozenset()))
        # A pack need not have either manager: `linux_host` offers a check and
        # nothing that needs one. The capability check above already refused a
        # step that declares it does.
        state = _or_unavailable(lambda: container.state_for(device, transport))
        app_manager = _or_unavailable(lambda: container.apps_for(device, transport))

        def body(handle: Any, workspace: Path) -> StepResult:
            """RETURNS: StepResult: What the step reported, run inside `run_step`'s envelope."""
            return step.run(
                DeviceStepContext(
                    device=device,
                    transport=transport,
                    state=state,
                    apps=app_manager,
                    artifacts=container.artifacts,
                    inventory=container.inventory,
                    config=resolved.values,
                    handle=handle,
                    workspace=workspace,
                )
            )

        return run_step(
            container.operations,
            step.spec,
            body,
            op_id=op_id,
            target=device.id,
            actor=container.actor,
            run_id=op_id,
            params=flags,
            staging_root=container.staging_root,
            failures_root=container.failures_root,
        )
    except FleetError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        if transport is not None:
            transport.close()


class _Unavailable:
    """Stands in for a manager the device's pack does not have, raising the reason if a step uses it anyway.

    **PARAMETERS:**
        `reason` (str): Why there is no manager.  <br>
    """

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def __getattr__(self, name: str) -> Any:
        raise FleetError(self._reason)


def _or_unavailable(resolve: Callable[[], Any]) -> Any:
    """RETURNS: Any: The manager, or an `_Unavailable` carrying the reason there is none."""
    try:
        return resolve()
    except FleetError as exc:
        return _Unavailable(str(exc))


def _run_fleet_step(container: Container, step: RegisteredStep, flags: dict[str, Any], op_id: str) -> OperationStatus:
    transforms = _transforms_for(container, step.provider, flags)
    resolved = for_device(fleet=dict(container.config), flags=flags)

    def body(handle: Any, workspace: Path) -> StepResult:
        if step.spec.scope == "transform":
            return step.run(
                TransformStepContext(
                    transforms=transforms,
                    artifacts=container.artifacts,
                    config=resolved.values,
                    handle=handle,
                    workspace=workspace,
                )
            )
        if step.spec.scope == "discovery":
            return step.run(DiscoveryStepContext(scanner=_scanner(container), config=resolved.values, handle=handle, workspace=workspace))
        return step.run(
            FleetStepContext(
                artifacts=container.artifacts,
                inventory=container.inventory,
                config=resolved.values,
                handle=handle,
                workspace=workspace,
            )
        )

    return run_step(
        container.operations,
        step.spec,
        body,
        op_id=op_id,
        actor=container.actor,
        run_id=op_id,
        params=flags,
        staging_root=container.staging_root,
        failures_root=container.failures_root,
    )


def _transforms_for(container: Container, provider: str, flags: dict[str, Any]) -> tuple[Any, ...]:
    """Resolve the transform chain a build should apply.

    Which recipe to use is a composition-root decision because it needs three
    things no single ring holds: the artifact store (to learn which device a
    capture came from), the inventory, and the device pack (which knows its
    hardware needs a different recipe). The app pack is handed a name and
    stays device-agnostic.

    The resolved name is written back into `flags` so the build step records it
    on the artifact, which is what lets `deploy` reject a mismatched build.

    A build made *for* a device takes that device's recipe, not the source's.
    Without it, Apply Gold from a Fire TV capture to a Shield produced a `gold`
    build, and the deploy that followed — naming no build — passed over it and
    restored the Shield's own day-old build, reporting success.

    **PARAMETERS:**
        `container` (Container): The composition root's wiring.  <br>
        `provider` (str): Id of the app that registered the step.  <br>
        `flags` (dict[str, Any]): Step parameters. An explicit `profile` wins, then `target_device` (the device the build is for), then the device behind `source` (the capture to build from).  <br>

    **RETURNS:**
        `tuple`: The chain, or empty if the provider has no transforms.  <br>

    **RAISES:**
        `click.ClickException`: If `target_device` names no known device — building with a guessed recipe is the failure this flag exists to prevent — or no source was named and the reference device has no capture.  <br>
        `FleetError`: If the artifact store could not say where a capture came from.  <br>
    """
    try:
        app = container.registry.app_pack(provider)
    except FleetError:
        return ()
    chain_for = getattr(app, "transforms_for", None)
    if chain_for is None:
        return tuple(getattr(app, "transforms", ()))

    kind = str(getattr(app, "source_kind", ""))
    if kind and not flags.get("source"):
        flags["source"] = _reference_source(container, kind)

    profile = str(flags.get("profile") or "") or _profile_for_target(container, provider, flags.get("target_device"))
    profile = profile or _profile_for_source(container, provider, flags.get("source"))
    chain = tuple(chain_for(profile or None))
    flags["profile"] = profile or getattr(app, "profile", "")
    return chain


def _reference_source(container: Container, kind: str) -> str:
    """Pick what to build from when nobody said: the reference device's newest capture.

    "The newest capture" is not it. A Steam Deck backed up before a
    `kodi-refresh` became the source of a build labelled `gold`, which every
    other device then took.

    **RETURNS:**
        `str`: The capture's wire reference.  <br>

    **RAISES:**
        `click.ClickException`: If no device carries the reference tag, or it has no capture.  <br>
        `FleetError`: If a capture's origin could not be read, since it might be the one wanted.  <br>
    """
    reference = {device.id for device in container.inventory.select(tags=[REFERENCE_TAG])}
    if not reference:
        raise click.ClickException(f"No source was named and no device is tagged {REFERENCE_TAG!r}; tag one, or pass `source`")
    found = container.artifacts.list(kind)
    _require_readable(found)
    for info in found:
        if info.meta.get("device_id") in reference:
            return info.ref.wire
    raise click.ClickException(f"No source was named and {', '.join(sorted(reference))} has no capture; capture it, or pass `source`")


def _require_readable(found: list[ArtifactInfo]) -> None:
    """Refuse to choose among artifacts while one cannot say what it is.

    **RAISES:**
        `FleetError`: If any artifact's metadata exists and could not be read.  <br>
    """
    unreadable = next((info for info in found if info.meta_error), None)
    if unreadable is not None:
        raise FleetError(f"Could not read what {unreadable.ref.wire} was made from: {unreadable.meta_error}")


def _profile_for_target(container: Container, provider: str, target: Any) -> str:
    """RETURNS: str: The profile the device a build is for needs, or empty when no target was named."""
    if not target:
        return ""
    device = container.inventory.get(str(target))
    if device is None:
        raise click.ClickException(f"Unknown device: {target}")
    return _app_profile(container, provider, device)


def _profile_for_source(container: Container, provider: str, source: Any) -> str:
    """RETURNS: str: The profile the device behind a capture needs, or empty if that cannot be determined."""
    if not source:
        return ""
    try:
        ref = ArtifactRef.parse(str(source))
    except (FleetError, ValueError):
        return ""
    named = [info for info in container.artifacts.list(ref.kind) if info.ref.name == ref.name]
    _require_readable(named)
    device_id = str(named[0].meta.get("device_id", "")) if named else ""
    device = container.inventory.get(device_id) if device_id else None
    return _app_profile(container, provider, device) if device is not None else ""


def _app_profile(container: Container, provider: str, device: Device) -> str:
    """Which profile of `provider` this device's hardware needs.

    Resolution order: the device's own `vars.<app>.profile`, then its pack's
    declaration, then the app's own default. It falls through to the default
    rather than to nothing so that *every* device names a profile — a device
    that resolved to "no opinion" could be sent a build shaped for different
    hardware, because there would be nothing to disagree with.

    **RETURNS:**
        `str`: The profile name, or empty only if `provider` is not an installed app.  <br>
    """
    named = device.app_vars(provider).get("profile")
    if named:
        return str(named)
    try:
        app = container.registry.app_pack(provider)
    except FleetError:
        return ""  # a device pack's own step: nothing here has a profile
    try:
        pack = container.registry.device_pack(device.type)
    except FleetError:
        return str(getattr(app, "profile", ""))
    return str(dict(getattr(pack, "app_profiles", {})).get(provider, "") or getattr(app, "profile", ""))


def _parse_overrides(overrides: tuple[str, ...]) -> dict[str, Any]:
    """Turn `--set` entries into a config layer.

    Dotted keys nest, so `--set kodi.display.resolution_index=18` lands where
    a device's `vars` would have put it and merges with the rest rather than
    replacing the branch. Values are read as YAML scalars, so numbers and
    booleans arrive typed.

    **PARAMETERS:**
        `overrides` (tuple[str, ...]): Raw `KEY=VALUE` entries.  <br>

    **RETURNS:**
        `dict[str, Any]`: A nested mapping, ready to merge as the highest layer.  <br>

    **RAISES:**
        `click.UsageError`: If an entry is not `KEY=VALUE`.  <br>
    """
    parsed: dict[str, Any] = {}
    for entry in overrides:
        key, separator, raw = entry.partition("=")
        if not separator:
            raise click.UsageError(f"--set expects KEY=VALUE, got {entry!r}")
        try:
            value = yaml.safe_load(raw.strip())
        except yaml.YAMLError:
            value = raw.strip()

        branch = parsed
        *parents, leaf = [part.strip() for part in key.strip().split(".")]
        for part in parents:
            existing = branch.get(part)
            branch[part] = existing if isinstance(existing, dict) else {}
            branch = branch[part]
        branch[leaf] = raw.strip() if value is None else value
    return parsed


@main.group()
def artifacts() -> None:
    """Inspect stored artifacts."""


@artifacts.command(name="list")
@click.argument("kind")
@click.pass_context
def artifacts_list(ctx: click.Context, kind: str) -> None:
    """List artifacts of a kind, newest first (e.g. captures, builds)."""
    container = _container(ctx)
    try:
        found = container.artifacts.list(kind)
    except FleetError as exc:
        raise click.ClickException(str(exc)) from exc
    if not found:
        click.echo(f"No artifacts of kind {kind!r}.")
        return
    for info in found:
        click.echo(f"{info.ref.wire:<44} {info.size // 1024:>8}KB  {info.created_at}")


@main.group()
def audit() -> None:
    """Inspect the audit trail."""


@audit.command(name="verify")
@click.pass_context
def audit_verify(ctx: click.Context) -> None:
    """Verify the audit trail's hash chain is unbroken."""
    container = _container(ctx)
    events = container.audit.records()
    if not events:
        click.echo("No audit records found.")
        return
    intact, first_bad = verify_chain(events)
    if intact:
        click.echo(f"[+] {len(events)} record(s) verified; chain intact.")
        return
    raise click.ClickException(f"Audit chain broken at record {first_bad}")


@audit.command(name="tail")
@click.option("-n", "count", default=20, show_default=True, help="How many records to show.")
@click.pass_context
def audit_tail(ctx: click.Context, count: int) -> None:
    """Show the most recent audit records."""
    container = _container(ctx)
    for event in container.audit.records()[-count:]:
        target = event.target or "-"
        click.echo(f"{event.ts}  {event.actor:<12} {target:<16} {event.outcome.value:<8} {event.action}")


if __name__ == "__main__":
    main()


@main.group()
def workflow() -> None:
    """Plan and run workflows."""


@workflow.command(name="list")
@click.pass_context
def workflow_list(ctx: click.Context) -> None:
    """List available workflows."""
    container = _container(ctx)
    available = container.workflows()
    if not available:
        click.echo("No workflows available.")
        return
    for name in sorted(available):
        steps = len(available[name].steps)
        click.echo(f"{name:<20} {steps} step(s)  {available[name].description.strip().splitlines()[0] if available[name].description else ''}")


def _plan_for(container: Container, name: str) -> Any:
    available = container.workflows()
    if name not in available:
        known = ", ".join(sorted(available)) or "none"
        raise click.ClickException(f"No workflow {name!r} (known: {known})")
    try:
        return build_plan(available[name], container.registry, container.inventory.list(), policy=container.policy, actor=container.actor)
    except FleetError as exc:
        raise click.ClickException(str(exc)) from exc


@workflow.command(name="plan")
@click.argument("name")
@click.pass_context
def workflow_plan(ctx: click.Context, name: str) -> None:
    """Show everything a workflow would do, without doing any of it."""
    container = _container(ctx)
    plan = _plan_for(container, name)
    for line in plan.describe():
        click.echo(line)
    click.echo(f"\ndigest: {plan.digest()}")
    if plan.is_empty:
        click.echo("Nothing to do: no target matched any device.")
    blocked = plan.blocked
    if blocked:
        click.echo(f"{len(blocked)} task(s) blocked and will be skipped.")
    pending = plan.needs_approval
    if pending:
        click.echo(f"{len(pending)} task(s) need approval; re-run with --approve.")


@workflow.command(name="run")
@click.argument("name")
@click.option("--dry-run", is_flag=True, help="Show the plan and stop.")
@click.option("--confirm", "expected_digest", default=None, help="Refuse to run unless the plan still matches this digest.")
@click.option("--approve", is_flag=True, help="Approve tasks the policy flagged as needing it.")
@click.pass_context
def workflow_run(ctx: click.Context, name: str, dry_run: bool, expected_digest: str | None, approve: bool) -> None:
    """Run a workflow."""
    container = _container(ctx)
    plan = _plan_for(container, name)

    if dry_run:
        for line in plan.describe():
            click.echo(line)
        click.echo(f"\ndigest: {plan.digest()}")
        click.echo("Dry run: nothing was executed.")
        return

    if expected_digest and expected_digest != plan.digest():
        raise click.ClickException(f"The fleet changed since that plan was made (now {plan.digest()}). Re-plan and try again.")

    if plan.is_empty:
        click.echo("Nothing to do: no target matched any device.")
        return

    radius = container.policy.check_blast_radius(actor=container.actor, device_count=plan.device_count)
    if radius.denied:
        raise click.ClickException(radius.reason)

    pending = plan.needs_approval
    if pending and not approve:
        for task in pending:
            click.echo(f"[?] {task.step_id} {task.target_id}: {task.needs_approval}")
        raise click.ClickException("Approval required; re-run with --approve once you have reviewed the plan.")

    engine = WorkflowEngine(_task_runner(container), container.audit, actor=container.actor)
    report = engine.run(plan)

    for outcome in report.outcomes:
        operation = container.operations.get(outcome.op_id)
        marker = "+" if outcome.status is OperationStatus.COMPLETED else "!"
        click.echo(f"[{marker}] {outcome.task.step_id} {outcome.task.target_id}: {(operation.result if operation else outcome.status.value)}")

    click.echo(report.summary())
    if not report.succeeded:
        raise click.ClickException("Workflow did not complete cleanly")


def _record_denial(container: Container, step_id: str, target: str, reason: str) -> None:
    """Audit a refusal."""
    # Bound here because a denial happens before any step envelope runs, and a
    # record that cannot say who was refused is half a record.
    with correlate(actor=container.actor, step_id=step_id):
        container.audit.write(AuditEvent.build(AuditKind.DECISION, f"policy.deny {step_id}", target=target, outcome=Outcome.DENIED, detail={"reason": reason}))


def _task_runner(container: Container) -> Any:
    """Build the callback the engine uses to execute one planned task.

    A task that cannot even start is recorded and reported as failed, never
    raised: raising skipped every device after it, whatever `on_error` said,
    and left no record of why.
    """

    def _run(task: Any, op_id: str) -> OperationStatus:
        step = container.registry.step(task.use)
        flags = dict(task.params)
        target = task.device.id if task.device is not None else ""
        try:
            if task.device is None:
                return _run_fleet_step(container, step, flags, op_id)
            return _run_device_step(container, step, target, flags, op_id)
        except Exception as exc:  # noqa: BLE001 - one device's failure must not take the rest of the run with it
            message = exc.format_message() if isinstance(exc, click.ClickException) else str(exc)
            LOGGER.warning("Task %s on %s failed before its step ran: %s", task.use, target or "fleet", message)
            container.operations.fail_setup(op_id, task.use, target, flags, message)
            return OperationStatus.FAILED

    return _run


def _scanner(container: Container) -> Scanner:
    """RETURNS: Scanner: A scanner wired to this container's packs and inventory."""
    packs = container.registry.device_packs()
    # A pack that declares no discovery ports still gets ping; one that does
    # gets its devices found even when they ignore ICMP.
    ports = tuple(sorted({port for pack in packs for port in getattr(pack, "discovery_ports", ())}))
    return Scanner(
        packs=packs,
        connect=container.connector(),
        sweep=Sweeper(ports=ports).sweep,
        inventory=container.inventory,
        approval_connect=container.connector(auth_timeout_s=APPROVAL_WINDOW_S),
    )


@main.command(name="scan")
@click.argument("subnet")
@click.option("--dry-run", is_flag=True, help="Report what was found without writing the inventory.")
@click.pass_context
def scan(ctx: click.Context, subnet: str, dry_run: bool) -> None:
    """Discover devices on a subnet and merge them into the inventory."""
    container = _container(ctx)
    try:
        outcome = _scanner(container).run(subnet, dry_run=dry_run)
    except FleetError as exc:
        raise click.ClickException(str(exc)) from exc
    _report_scan(container, outcome)


def _report_scan(container: Container, outcome: ScanOutcome) -> None:
    """Print a scan, in the detail a terminal wants and the facts do not carry."""
    click.echo(f"{outcome.responded} host(s) responded on {outcome.subnet}")
    for claim in outcome.identified:
        if claim.device is not None:
            click.echo(f"  {claim.device.id:<20} {claim.pack_id:<10} {claim.host.address:<16} {claim.device.model}")

    # Unrecognized hosts are summarised, not listed. On a real /24 they are
    # the overwhelming majority, and 250 lines of noise buries the few that
    # matter. `-v` lists them for when a device you expected is missing.
    if outcome.unrecognized:
        click.echo(f"  ({len(outcome.unrecognized)} host(s) not recognized by any installed pack; -v lists them)")
        for address in outcome.unrecognized:
            LOGGER.info("Unrecognized host: %s", address)
    if outcome.unauthorized:
        click.echo("")
        click.echo(f"  {len(outcome.unauthorized)} host(s) are reachable but refused this key: {', '.join(outcome.unauthorized)}")
        click.echo("  Approve the debugging prompt on those devices, or copy an already-trusted key into")
        click.echo(f"  {container.home / 'keys'}, then scan again.")

    if not outcome.recordable:
        click.echo("No devices found. Devices need network debugging enabled to be discovered.")
        return
    if not outcome.written:
        click.echo(f"\nDry run: {len(outcome.recordable)} device(s) found, inventory not written.")
        return

    click.echo(f"\nAdded {outcome.added}, updated {outcome.updated}, {outcome.total} device(s) total.")
    if outcome.collapsed:
        click.echo(f"Collapsed {outcome.collapsed} duplicate record(s) into a device already known.")
    click.echo(f"Inventory: {container.inventory_path}")
    click.echo("Edit that file directly to set tags, names, or per-app vars — a scan never overwrites them.")


@main.command(name="mcp")
@click.option("--actor", default="mcp:agent", help="Identity recorded on every audit record and matched against policy.")
@click.pass_context
def mcp_serve(ctx: click.Context, actor: str) -> None:
    """Serve the agent toolkit over MCP on stdio."""
    options = ctx.obj or {}
    try:
        from fleetctl.mcp.server import serve
    except ImportError as exc:  # pragma: no cover - depends on an optional extra
        raise click.ClickException("MCP support is optional: pip install 'fleetctl[mcp]'") from exc
    try:
        serve(config_dir=options.get("config_dir"), home=options.get("home"), actor=actor)
    except FleetError as exc:
        raise click.ClickException(str(exc)) from exc
