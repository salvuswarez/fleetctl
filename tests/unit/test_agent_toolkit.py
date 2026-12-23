"""Tests for the agent-facing toolkit.

Weighted toward what an agent must *not* be able to do, because the caller
cannot read a convention and will retry anything that merely looks like a
transient failure.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Iterable, cast

import pytest

from fleetctl.agent.toolkit import ApprovalRequired, PolicyDenied, Toolkit
from fleetctl.cli.bootstrap import build_container
from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.effects import Capability, Effect
from fleetctl.core.errors import ConfigError, FleetError, TransportError
from fleetctl.core.inventory.device import Device, DeviceStatus
from fleetctl.core.observability.audit import AuditKind, Outcome
from fleetctl.core.registry import RegisteredStep, Registry
from fleetctl.core.transport.base import CommandRunner, Transport
from fleetctl.core.transport.exclusion import DeviceBusyError
from fleetctl.core.transport.fake import FakeTransport
from fleetctl.core.workflow.step import DeviceStepContext, StepResult, StepSpec

TOUCH = StepSpec(
    id="stub.touch",
    summary="Touch a device.",
    effect=Effect.DESTRUCTIVE,
    requires=frozenset({Capability.EXEC}),
    scope="device",
)
LOOK = StepSpec(id="stub.look", summary="Read something.", effect=Effect.READ, requires=frozenset({Capability.EXEC}), scope="device")
REPORT = StepSpec(id="stub.report", summary="Report versions.", effect=Effect.READ, requires=frozenset({Capability.EXEC}), scope="device")
BOOM = StepSpec(id="stub.boom", summary="Fail on purpose.", effect=Effect.READ, requires=frozenset({Capability.EXEC}), scope="device")

WORKFLOW = "name: tidy\nsteps:\n  - id: touch\n    use: stub.touch\n    targets: {tags: [managed]}\n    on_error: continue\n"


class _StubApps:
    """An application manager for a pack with no real device behind it."""

    def installed_version(self, identifier: str) -> str:
        return ""

    def install(self, package: Path, *, identifier: str = "") -> None:
        return None

    def stop(self, identifier: str) -> None:
        return None


class _StubState:
    platform = "stub"

    def state_root(self, spec: object) -> str:
        return "/state"

    def snapshot(self, spec: object, destination: Path) -> Path:
        return destination

    def restore(self, spec: object, archive: Path) -> None:
        return None


class _StubPack:
    id = "stub"
    platform = "stub"
    capabilities = frozenset({Capability.EXEC})
    probe_priority = 5
    app_profiles: dict[str, str] = {}

    def __init__(self) -> None:
        self.transport = FakeTransport(target="192.168.1.50", responses={"touch": "ok"}, supported=self.capabilities)

    def probe(self, runner: CommandRunner) -> dict[str, str] | None:
        return None

    def transport_for(self, device: Device, settings: Any) -> Transport:
        return self.transport

    def state_manager(self, transport: Transport) -> _StubState:
        return _StubState()

    def app_manager(self, transport: Transport) -> _StubApps:
        return _StubApps()

    def steps(self) -> Iterable[RegisteredStep]:
        return [
            RegisteredStep(spec=TOUCH, run=self._touch, provider=self.id),
            RegisteredStep(spec=LOOK, run=self._touch, provider=self.id),
            RegisteredStep(spec=REPORT, run=self._report, provider=self.id),
            RegisteredStep(spec=BOOM, run=self._boom, provider=self.id),
        ]

    def _boom(self, context: DeviceStepContext) -> StepResult:
        raise FleetError("detonated")

    def _report(self, context: DeviceStepContext) -> StepResult:
        return StepResult(summary="21.2 -> 21.3", facts={"current": "21.2", "latest": "21.3", "update_available": True})

    def _touch(self, context: DeviceStepContext) -> StepResult:
        context.transport.exec("touch", effect=Effect.DESTRUCTIVE)
        return StepResult(summary=f"touched {context.device.id}")


def _workspace(tmp_path: Path, policy: str = "", devices: str | None = None) -> Path:
    (tmp_path / "config" / "inventory").mkdir(parents=True)
    (tmp_path / "config" / "workflows").mkdir(parents=True)
    (tmp_path / "config" / "fleet.yml").write_text(policy or "{}\n", encoding="utf-8")
    (tmp_path / "config" / "workflows" / "tidy.yml").write_text(WORKFLOW, encoding="utf-8")
    (tmp_path / "config" / "inventory" / "devices.yml").write_text(
        devices or ("devices:\n  - id: stub-1\n    type: stub\n    address: 192.168.1.50\n    tags: [managed]\n"),
        encoding="utf-8",
    )
    return tmp_path


def _toolkit(tmp_path: Path, policy: str = "", devices: str | None = None, actor: str = "mcp:claude") -> Toolkit:
    root = _workspace(tmp_path, policy, devices)
    registry = Registry()
    registry.register_device_pack(_StubPack())
    container = build_container(config_dir=root / "config", home=root / "home", actor=actor, registry=registry)
    return Toolkit(container=container, actor=actor)


PERMISSIVE = "policy:\n  actors:\n    'mcp:*': {allow: ['*']}\n"
GATED = "policy:\n  actors:\n    'mcp:*': {allow: ['*'], confirm: [destructive]}\n"


def test_reads_need_no_approval(tmp_path: Path) -> None:
    """An agent that cannot look before it acts will act without looking."""
    # Arrange
    toolkit = _toolkit(tmp_path, GATED)

    # Act / Assert
    assert [device["id"] for device in toolkit.list_devices()] == ["stub-1"]
    assert {step["id"] for step in toolkit.list_steps()} == {"stub.touch", "stub.look", "stub.report", "stub.boom", "fleet.scan", "fleet.authorize"}
    assert [workflow["name"] for workflow in toolkit.list_workflows()] == ["fleet-scan", "tidy"]


def test_the_step_listing_exposes_the_effect_class(tmp_path: Path) -> None:
    """It is what decides whether the agent must ask first, so it must be
    visible to the agent."""
    # Act
    steps = {step["id"]: step for step in _toolkit(tmp_path, GATED).list_steps()}

    # Assert
    assert steps["stub.touch"]["effect"] == "destructive"
    assert steps["stub.look"]["effect"] == "read"


def test_planning_is_always_allowed_and_touches_nothing(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, GATED)

    # Act
    plan = toolkit.plan_workflow("tidy")

    # Assert
    assert plan["digest"]
    assert plan["device_count"] == 1
    assert [task["target"] for task in plan["tasks"]] == ["stub-1"]


def test_a_plan_reports_what_will_need_approval(tmp_path: Path) -> None:
    # Act
    plan = _toolkit(tmp_path, GATED).plan_workflow("tidy")

    # Assert
    assert [task["target"] for task in plan["needs_approval"]] == ["stub-1"]


def test_running_without_confirming_a_plan_is_refused(tmp_path: Path) -> None:
    """A run that did not confirm a plan is a run nobody reviewed."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act / Assert
    with pytest.raises(FleetError) as caught:
        toolkit.run_workflow("tidy", confirm="not-the-digest", approve=True)
    assert "changed since" in str(caught.value)


def test_a_stale_digest_is_refused_after_the_fleet_changes(tmp_path: Path) -> None:
    """The property that stops an agent planning against one fleet and
    executing against a larger one."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    digest = toolkit.plan_workflow("tidy")["digest"]
    toolkit.container.inventory.save(
        [
            Device(id="stub-1", type="stub", address="192.168.1.50", tags=["managed"]),
            Device(id="stub-2", type="stub", address="192.168.1.51", tags=["managed"]),
        ]
    )

    # Act / Assert
    with pytest.raises(FleetError):
        toolkit.run_workflow("tidy", confirm=digest, approve=True)


def test_a_confirmed_plan_runs(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    digest = toolkit.plan_workflow("tidy")["digest"]

    # Act
    report = toolkit.run_workflow("tidy", confirm=digest)

    # Assert
    assert report["succeeded"] is True
    assert [task["target"] for task in report["tasks"]] == ["stub-1"]


def test_approval_is_required_before_a_destructive_run(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, GATED)
    digest = toolkit.plan_workflow("tidy")["digest"]

    # Act / Assert
    with pytest.raises(ApprovalRequired) as caught:
        toolkit.run_workflow("tidy", confirm=digest)
    assert caught.value.tasks
    assert "stub-1" in caught.value.tasks[0]


def test_approving_lets_the_same_run_proceed(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, GATED)
    digest = toolkit.plan_workflow("tidy")["digest"]

    # Act
    report = toolkit.run_workflow("tidy", confirm=digest, approve=True)

    # Assert
    assert report["succeeded"] is True


def test_a_denied_step_cannot_be_approved_away(tmp_path: Path) -> None:
    """Approval answers a question. A denial is not a question."""
    # Arrange
    toolkit = _toolkit(tmp_path, "policy:\n  actors:\n    'mcp:*': {allow: ['*'], deny: ['stub.touch']}\n")

    # Act / Assert
    with pytest.raises(PolicyDenied):
        toolkit.run_step("stub.touch", device_id="stub-1", approve=True)


def test_an_unknown_actor_gets_nothing(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, "policy:\n  actors:\n    'cli:*': {allow: ['*']}\n")

    # Act / Assert
    with pytest.raises(PolicyDenied):
        toolkit.run_step("stub.look", device_id="stub-1", approve=True)


def test_a_protected_device_is_refused_even_with_approval(tmp_path: Path) -> None:
    # Arrange
    policy = (
        "policy:\n"
        "  protected:\n"
        "    - match: {tags: [managed]}\n"
        "      deny: ['stub.touch']\n"
        "      reason: held back\n"
        "  actors:\n    'mcp:*': {allow: ['*']}\n"
    )
    toolkit = _toolkit(tmp_path, policy)

    # Act / Assert
    with pytest.raises(PolicyDenied) as caught:
        toolkit.run_step("stub.touch", device_id="stub-1", approve=True)
    assert "held back" in str(caught.value)


def test_the_blast_radius_cap_stops_an_oversized_run(tmp_path: Path) -> None:
    # Arrange
    devices = "devices:\n" + "".join(f"  - id: stub-{n}\n    type: stub\n    address: 192.168.1.5{n}\n    tags: [managed]\n" for n in range(4))
    toolkit = _toolkit(tmp_path, "policy:\n  actors:\n    'mcp:*': {allow: ['*'], max_devices: 2}\n", devices)
    digest = toolkit.plan_workflow("tidy")["digest"]

    # Act / Assert
    with pytest.raises(PolicyDenied) as caught:
        toolkit.run_workflow("tidy", confirm=digest, approve=True)
    assert "at most 2" in str(caught.value)


def test_every_refusal_is_audited_with_the_actor(tmp_path: Path) -> None:
    """A policy that silently says no is indistinguishable from a broken tool."""
    # Arrange
    toolkit = _toolkit(tmp_path, "policy:\n  actors:\n    'mcp:*': {allow: ['*'], deny: ['stub.touch']}\n")

    # Act
    with pytest.raises(PolicyDenied):
        toolkit.run_step("stub.touch", device_id="stub-1")

    # Assert
    recorded = [event for event in toolkit.container.audit.records() if event.kind is AuditKind.DECISION]
    assert recorded[-1].outcome is Outcome.DENIED
    assert recorded[-1].actor == "mcp:claude"
    assert recorded[-1].detail["surface"] == "agent"


def test_an_unusable_device_is_refused_with_a_reason(tmp_path: Path) -> None:
    # Arrange
    devices = "devices:\n  - id: stub-1\n    type: stub\n    address: 192.168.1.50\n    tags: [managed]\n    status: unauthorized\n"
    toolkit = _toolkit(tmp_path, PERMISSIVE, devices)

    # Act / Assert
    with pytest.raises(FleetError) as caught:
        toolkit.run_step("stub.look", device_id="stub-1", approve=True)
    assert "unauthorized" in str(caught.value)


def test_an_unknown_workflow_names_what_exists(tmp_path: Path) -> None:
    # Act / Assert
    with pytest.raises(FleetError) as caught:
        _toolkit(tmp_path, PERMISSIVE).plan_workflow("nope")
    assert "tidy" in str(caught.value)


def test_an_unknown_device_is_reported_clearly(tmp_path: Path) -> None:
    # Act / Assert
    with pytest.raises(FleetError) as caught:
        _toolkit(tmp_path, PERMISSIVE).run_step("stub.look", device_id="ghost")
    assert "ghost" in str(caught.value)


def test_a_run_that_matches_no_device_says_so(tmp_path: Path) -> None:
    """Rather than reporting a vacuous success."""
    # Arrange
    devices = "devices:\n  - id: stub-1\n    type: stub\n    address: 192.168.1.50\n    tags: [other]\n"
    toolkit = _toolkit(tmp_path, PERMISSIVE, devices)
    digest = toolkit.plan_workflow("tidy")["digest"]

    # Act / Assert
    with pytest.raises(FleetError) as caught:
        toolkit.run_workflow("tidy", confirm=digest, approve=True)
    assert "no devices" in str(caught.value).lower()


def test_a_successful_run_shows_up_in_the_audit_tail(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    digest = toolkit.plan_workflow("tidy")["digest"]

    # Act
    toolkit.run_workflow("tidy", confirm=digest)

    # Assert
    actions = [event["action"] for event in toolkit.audit_tail(50)]
    assert any("touch" in action for action in actions)


# -- Cancel and rerun: what the Home Assistant panel drives ------------------


def test_a_finished_operation_can_be_rerun_with_the_flags_it_had(tmp_path: Path) -> None:
    """Rerunning with default flags instead of the recorded ones silently
    reruns a different job than the one the user is looking at."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    first = toolkit.run_step("stub.touch", device_id="stub-1", params={"profile": "gold"})

    # Act
    second = toolkit.rerun_operation(first["op_id"])

    # Assert
    assert second["rerun_of"] == first["op_id"]
    assert second["op_id"] != first["op_id"]
    assert second["status"] == "completed"
    rerun = toolkit.get_operation(second["op_id"])
    assert rerun is not None and rerun["params"] == {"profile": "gold"}


def test_the_original_operation_survives_its_rerun(tmp_path: Path) -> None:
    """A failed attempt's logs are the evidence for why it was rerun."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    first = toolkit.run_step("stub.touch", device_id="stub-1")

    # Act
    toolkit.rerun_operation(first["op_id"])

    # Assert
    assert toolkit.get_operation(first["op_id"]) is not None
    assert len(toolkit.list_operations()) == 2


def test_a_rerun_is_gated_afresh(tmp_path: Path) -> None:
    """Approving a destructive step once must not license repeating it."""
    # Arrange
    toolkit = _toolkit(tmp_path, GATED)
    first = toolkit.run_step("stub.touch", device_id="stub-1", approve=True)

    # Act / Assert
    with pytest.raises(ApprovalRequired):
        toolkit.rerun_operation(first["op_id"])
    assert toolkit.rerun_operation(first["op_id"], approve=True)["status"] == "completed"


def test_rerunning_an_unknown_operation_says_so(tmp_path: Path) -> None:
    # Act / Assert
    with pytest.raises(FleetError) as caught:
        _toolkit(tmp_path, PERMISSIVE).rerun_operation("no-such-op")
    assert "Unknown operation" in str(caught.value)


def test_cancelling_a_finished_operation_is_refused_not_silently_accepted(tmp_path: Path) -> None:
    """A panel that shows "cancelled" for work that already ran is lying."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    finished = toolkit.run_step("stub.touch", device_id="stub-1")

    # Act
    outcome = toolkit.cancel_operation(finished["op_id"])

    # Assert
    assert outcome["requested"] is False
    assert outcome["reason"] == "Already completed"


def test_cancelling_an_unknown_operation_reports_it(tmp_path: Path) -> None:
    # Act
    outcome = _toolkit(tmp_path, PERMISSIVE).cancel_operation("no-such-op")

    # Assert
    assert outcome == {"op_id": "no-such-op", "requested": False, "status": None, "reason": "Unknown operation"}


def test_a_running_operation_accepts_a_cancel_request(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    toolkit.container.operations.start("live-op", "stub.touch", "stub-1")

    # Act
    outcome = toolkit.cancel_operation("live-op")

    # Assert
    assert outcome["requested"] is True
    assert toolkit.container.operations.is_cancel_requested("live-op")


def test_every_cancel_is_audited(tmp_path: Path) -> None:
    """Cancellation stops work mid-flight; who asked must be on the record."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    toolkit.container.operations.start("live-op", "stub.touch", "stub-1")

    # Act
    toolkit.cancel_operation("live-op")

    # Assert
    events = [event for event in toolkit.container.audit.records() if event.action.startswith("operation.cancel")]
    assert len(events) == 1
    assert events[0].kind is AuditKind.DECISION
    assert events[0].outcome is Outcome.OK
    assert events[0].target == "stub-1"


def test_an_operation_records_the_step_it_ran(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act
    outcome = toolkit.run_step("stub.look", device_id="stub-1")

    # Assert
    snapshot = toolkit.get_operation(outcome["op_id"])
    assert snapshot is not None
    assert snapshot["step_id"] == "stub.look"
    assert snapshot["target"] == "stub-1"
    assert toolkit.get_operation("nope") is None


def test_the_agent_can_list_stored_artifacts(tmp_path: Path) -> None:
    """The panel's backup list; without it a caller cannot name a build to deploy."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    payload = tmp_path / "build.tar.gz"
    payload.write_bytes(b"x" * 32)
    toolkit.container.artifacts.put(payload, ArtifactRef(kind="builds", name="build.tar.gz"), meta={"profile": "gold"})

    # Act
    listed = toolkit.list_artifacts("builds")

    # Assert
    assert [item["name"] for item in listed] == ["build.tar.gz"]
    assert listed[0]["size"] == 32
    assert listed[0]["meta"]["profile"] == "gold"
    assert toolkit.list_artifacts("captures") == []


def test_a_steps_structured_results_reach_the_caller(tmp_path: Path) -> None:
    """A summary string is for a human; the panel needs the values behind it."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act
    outcome = toolkit.run_step("stub.report", device_id="stub-1")

    # Assert
    assert outcome["facts"] == {"current": "21.2", "latest": "21.3", "update_available": True}
    snapshot = toolkit.get_operation(outcome["op_id"])
    assert snapshot is not None and snapshot["facts"]["latest"] == "21.3"


# -- Background dispatch: what a panel needs instead of a blocking call ------


def test_a_started_step_returns_its_id_before_it_finishes(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act
    started = toolkit.start_step("stub.touch", device_id="stub-1")
    toolkit.container.dispatcher.wait(timeout=10)

    # Assert
    assert started["status"] == "running"
    assert started["target"] == "stub-1"
    finished = toolkit.get_operation(started["op_id"])
    assert finished is not None and finished["status"] == "completed"


def test_policy_is_applied_before_dispatch_not_inside_the_worker(tmp_path: Path) -> None:
    """A caller must learn it needs approval when it asks, not by polling an
    operation that already failed."""
    # Arrange
    toolkit = _toolkit(tmp_path, GATED)

    # Act / Assert
    with pytest.raises(ApprovalRequired):
        toolkit.start_step("stub.touch", device_id="stub-1")
    assert toolkit.list_operations() == []


def test_starting_work_on_a_busy_device_fails_the_caller_not_the_operation(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    toolkit.container.operations.start("live-op", "stub.touch", "stub-1")

    # Act / Assert
    with pytest.raises(FleetError) as caught:
        toolkit.start_step("stub.touch", device_id="stub-1")
    assert "busy with live-op" in str(caught.value)


def test_a_backgrounded_failure_lands_on_the_operation(tmp_path: Path) -> None:
    """Nothing is watching the future, so a failure that only raised there
    would be lost entirely."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act
    started = toolkit.start_step("stub.boom", device_id="stub-1")
    toolkit.container.dispatcher.wait(timeout=10)

    # Assert
    operation = toolkit.get_operation(started["op_id"])
    assert operation is not None
    assert operation["status"] == "failed"
    assert "detonated" in (operation["result"] or "")


def test_shutdown_is_safe_when_nothing_was_ever_dispatched(tmp_path: Path) -> None:
    """A CLI run must not pay for a thread pool it never used."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act
    toolkit.container.shutdown()

    # Assert
    assert "dispatcher" not in toolkit.container.__dict__


def test_set_gold_device_tags_the_target_and_untags_the_previous_one(tmp_path: Path) -> None:
    # Arrange
    devices = "devices:\n  - id: stub-1\n    type: stub\n    address: 192.168.1.50\n    tags: [managed, gold]\n  - id: stub-2\n    type: stub\n    address: 192.168.1.51\n    tags: [managed]\n"
    toolkit = _toolkit(tmp_path, PERMISSIVE, devices=devices)

    # Act
    outcome = toolkit.set_gold_device("stub-2")

    # Assert
    assert outcome == {"id": "stub-2", "tags": ["managed", "gold"]}
    previous = toolkit.container.inventory.get("stub-1")
    assert previous is not None and previous.tags == ["managed"]


def test_set_gold_device_on_an_unknown_device_raises(tmp_path: Path) -> None:
    # Act / Assert
    with pytest.raises(FleetError):
        _toolkit(tmp_path, PERMISSIVE).set_gold_device("nope")


def test_set_gold_device_is_audited(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act
    toolkit.set_gold_device("stub-1")

    # Assert
    events = [event for event in toolkit.container.audit.records() if event.action == "inventory.set_gold_device"]
    assert len(events) == 1
    assert events[0].target == "stub-1"
    assert events[0].outcome is Outcome.OK


def test_set_tag_lets_a_scanned_device_opt_into_tag_targeted_workflows(tmp_path: Path) -> None:
    """Discovery assigns no tags, so without this a scanned device is invisible
    to every workflow whose `targets` name one."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act
    result = toolkit.set_tag("stub-1", "kodi")

    # Assert
    assert sorted(result["tags"]) == ["kodi", "managed"]
    assert toolkit.container.inventory.select(tags=["kodi"])


def test_clear_tag_removes_only_the_named_tag(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    toolkit.set_tag("stub-1", "kodi")

    # Act
    result = toolkit.clear_tag("stub-1", "kodi")

    # Assert
    assert result["tags"] == ["managed"]


def test_clearing_a_tag_a_device_does_not_carry_is_not_an_error(tmp_path: Path) -> None:
    """The caller wanted it gone and it is."""
    # Act
    result = _toolkit(tmp_path, PERMISSIVE).clear_tag("stub-1", "absent")

    # Assert
    assert result["tags"] == ["managed"]


@pytest.mark.parametrize("typed", ["KODI", "  kodi  ", "Kodi"])
def test_a_tag_is_normalized_before_it_is_stored(tmp_path: Path, typed: str) -> None:
    """Workflow targeting, policy matching and `select` all compare literally,
    so an unfolded tag would match nothing and look like it had been set."""
    # Act
    result = _toolkit(tmp_path, PERMISSIVE).set_tag("stub-1", typed)

    # Assert
    assert "kodi" in result["tags"]


@pytest.mark.parametrize("typed", ["", "   ", "has space", "-leading", "sym$bol", "x" * 33])
def test_an_unusable_tag_is_refused(tmp_path: Path, typed: str) -> None:
    # Act / Assert
    with pytest.raises(ConfigError):
        _toolkit(tmp_path, PERMISSIVE).set_tag("stub-1", typed)


def test_the_generic_tag_verb_cannot_create_a_second_gold_device(tmp_path: Path) -> None:
    """`kodi-capture-gold` targets `tags: [gold]`. Two gold devices would make
    it capture from both, with nothing on the build to say which is which."""
    # Arrange
    devices = (
        "devices:\n"
        "  - id: stub-1\n    type: stub\n    address: 192.168.1.50\n    tags: [managed]\n"
        "  - id: stub-2\n    type: stub\n    address: 192.168.1.51\n    tags: []\n"
    )
    toolkit = _toolkit(tmp_path, PERMISSIVE, devices=devices)
    toolkit.set_gold_device("stub-1")

    # Act
    toolkit.set_tag("stub-2", "gold")

    # Assert
    assert [device.id for device in toolkit.container.inventory.select(tags=["gold"])] == ["stub-2"]


def test_a_tag_change_is_audited_because_it_can_change_what_may_reach_a_device(tmp_path: Path) -> None:
    """`policy.protected` matches on tags, so clearing one can be the act that
    unlocks a device."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act
    toolkit.set_tag("stub-1", "kodi")
    toolkit.clear_tag("stub-1", "kodi")

    # Assert
    actions = [event.action for event in toolkit.container.audit.records() if event.action.startswith("inventory.")]
    assert actions == ["inventory.set_tag", "inventory.clear_tag"]


def test_a_rename_becomes_the_name_every_consumer_shows(tmp_path: Path) -> None:
    """Home Assistant and the panel display `name`; carrying the rename there
    is what lets them follow it without each learning a new field."""
    # Arrange
    devices = "devices:\n  - id: stub-1\n    type: stub\n    address: 192.168.1.50\n    name: Example Fire TV\n"
    toolkit = _toolkit(tmp_path, PERMISSIVE, devices=devices)

    # Act
    result = toolkit.rename_device("stub-1", "  Living Room ")

    # Assert
    listed = toolkit.list_devices()[0]
    assert result == {"id": "stub-1", "name": "Living Room", "display_name": "Living Room", "reported_name": "Example Fire TV"}
    assert (listed["name"], listed["display_name"], listed["reported_name"]) == ("Living Room", "Living Room", "Example Fire TV")


def test_clearing_a_rename_shows_the_devices_own_name_again(tmp_path: Path) -> None:
    # Arrange
    devices = "devices:\n  - id: stub-1\n    type: stub\n    address: 192.168.1.50\n    name: Example Fire TV\n"
    toolkit = _toolkit(tmp_path, PERMISSIVE, devices=devices)
    toolkit.rename_device("stub-1", "Living Room")

    # Act
    result = toolkit.rename_device("stub-1", "")

    # Assert
    assert (result["name"], result["display_name"]) == ("Example Fire TV", None)


def test_a_rename_is_audited_with_both_names(tmp_path: Path) -> None:
    """The audit trail is the durable record; a rename with no trace leaves
    "which device was this" unanswerable when reading old operations back."""
    # Arrange
    devices = "devices:\n  - id: stub-1\n    type: stub\n    address: 192.168.1.50\n    name: Example Fire TV\n"
    toolkit = _toolkit(tmp_path, PERMISSIVE, devices=devices)

    # Act
    toolkit.rename_device("stub-1", "Living Room")

    # Assert
    events = [event for event in toolkit.container.audit.records() if event.action == "inventory.rename_device"]
    assert len(events) == 1
    assert events[0].target == "stub-1"
    assert (events[0].detail["from"], events[0].detail["to"]) == ("Example Fire TV", "Living Room")


def test_an_unusable_name_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)

    # Act
    with pytest.raises(ConfigError):
        toolkit.rename_device("stub-1", "Living\nRoom")

    # Assert
    assert toolkit.list_devices()[0]["display_name"] is None
    assert not [event for event in toolkit.container.audit.records() if event.action == "inventory.rename_device"]


def test_the_cli_error_type_never_reaches_a_toolkit_caller(tmp_path: Path) -> None:
    """_invoke goes through the CLI's own step runners, which convert
    FleetError into click.ClickException so a terminal can print it. Any
    other consumer catching FleetError would silently miss every one."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    toolkit.container.operations.start("live-op", "stub.touch", "stub-1")

    # Act / Assert
    with pytest.raises(FleetError) as caught:
        toolkit.run_step("stub.touch", device_id="stub-1")
    assert "busy" in str(caught.value)
    assert "ClickException" not in type(caught.value).__name__


def test_the_device_listing_carries_the_whole_record(tmp_path: Path) -> None:
    """A consumer that can't read serial or vars.kodi has to reach past the
    toolkit into the inventory, which defeats the point of the seam."""
    # Arrange
    devices = (
        "devices:\n"
        "  - id: stub-1\n"
        "    type: stub\n"
        "    address: 192.168.1.50\n"
        "    mac: aa:bb:cc:dd:ee:ff\n"
        "    serial: SERIAL123\n"
        "    os_version: '9'\n"
        "    tags: [managed]\n"
        "    vars:\n"
        "      kodi:\n"
        "        display:\n"
        "          resolution_index: 18\n"
    )
    toolkit = _toolkit(tmp_path, PERMISSIVE, devices=devices)

    # Act
    listed = toolkit.list_devices()[0]

    # Assert
    assert listed["mac"] == "aa:bb:cc:dd:ee:ff"
    assert listed["serial"] == "SERIAL123"
    assert listed["os_version"] == "9"
    assert listed["vars"]["kodi"]["display"]["resolution_index"] == 18


GOLD_PROTECTED = (
    "policy:\n  protected:\n    - tags: [gold]\n      deny: ['stub.touch']\n      reason: reference box\n" "  actors:\n    'mcp:*': {allow: ['*']}\n"
)
GOLD_PAIR = (
    "devices:\n  - {id: stub-1, type: stub, address: 192.168.1.50, tags: [gold]}\n" "  - {id: stub-2, type: stub, address: 192.168.1.51, tags: [managed]}\n"
)


@pytest.mark.parametrize(
    "lift",
    [
        lambda kit, **kw: kit.clear_tag("stub-1", "gold", **kw),
        lambda kit, **kw: kit.set_gold_device("stub-2", **kw),
        lambda kit, **kw: kit.forget_device("stub-1", **kw),
    ],
    ids=["clear", "move", "forget"],
)
def test_lifting_a_protection_needs_approval(tmp_path: Path, lift: Callable[..., Any]) -> None:
    """Refused a deploy, an agent could move the tag that refused it and try again."""
    # Arrange
    toolkit = _toolkit(tmp_path, GOLD_PROTECTED, GOLD_PAIR)

    # Act
    with pytest.raises(ApprovalRequired, match="protection"):
        lift(toolkit)
    held = toolkit.container.inventory.get("stub-1")
    lift(toolkit, approve=True)
    released = toolkit.container.inventory.get("stub-1")

    # Assert
    assert held is not None and held.has_tag("gold")
    assert released is None or not released.has_tag("gold")


def test_a_tag_change_the_policy_denies_is_refused_and_audited(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, "policy:\n  actors:\n    'mcp:*': {allow: ['*'], deny: ['inventory.*']}\n")

    # Act
    with pytest.raises(PolicyDenied):
        toolkit.set_tag("stub-1", "kodi", approve=True)

    # Assert
    assert [(event.action, event.outcome) for event in toolkit.container.audit.records()] == [("policy.deny inventory.set_tag", Outcome.DENIED)]


def test_one_device_that_cannot_start_does_not_cost_the_rest_their_turn(tmp_path: Path) -> None:
    """`on_error: continue` never applied to a failure before the step ran."""
    # Arrange
    devices = (
        "devices:\n  - {id: broken, type: stub, address: 192.168.1.50, tags: [managed]}\n"
        "  - {id: stub-2, type: stub, address: 192.168.1.51, tags: [managed]}\n"
    )
    toolkit = _toolkit(tmp_path, PERMISSIVE, devices)
    pack: Any = toolkit.container.registry.device_pack("stub")
    working = pack.transport

    def _connect(device: Device, settings: Any) -> Transport:
        if device.id == "broken":
            raise TransportError("not reachable", target=device.address)
        return cast(Transport, working)

    pack.transport_for = _connect

    # Act
    toolkit.run_workflow("tidy", confirm=toolkit.plan_workflow("tidy")["digest"], approve=True)

    # Assert
    statuses = {operation["target"]: operation["status"] for operation in toolkit.list_operations()}
    assert statuses == {"broken": "failed", "stub-2": "completed"}


def test_a_step_waiting_for_its_device_can_be_seen_and_cancelled(tmp_path: Path) -> None:
    """The panel was handed an id with nothing behind it until the device came free."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    lock = toolkit.container.device_locks.for_target("192.168.1.50")
    lock.acquire()

    # Act
    started = toolkit.start_step("stub.look", device_id="stub-1")
    waiting = toolkit.get_operation(started["op_id"])
    with pytest.raises(FleetError):
        toolkit.start_step("stub.look", device_id="stub-1")
    toolkit.cancel_operation(started["op_id"])
    lock.release()
    deadline = time.monotonic() + 10
    while (finished := toolkit.get_operation(started["op_id"]) or {}).get("status") == "running" and time.monotonic() < deadline:
        time.sleep(0.02)

    # Assert
    assert waiting is not None and waiting["status"] == "running"
    assert finished["status"] == "cancelled"
    assert toolkit.container.registry.device_pack("stub").transport.calls == []  # type: ignore[attr-defined]


def test_a_scan_does_not_open_a_device_an_operation_holds(tmp_path: Path) -> None:
    """A second session reset a capture halfway through a 350MB transfer."""
    # Arrange
    toolkit = _toolkit(tmp_path, PERMISSIVE)
    lock = toolkit.container.device_locks.for_target("192.168.1.50")
    connect = toolkit.container.connector()

    # Act / Assert
    with lock, pytest.raises(DeviceBusyError):
        connect("192.168.1.50", "stub")
    connect("192.168.1.50", "stub").close()
