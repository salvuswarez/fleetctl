"""Deleting a capture or a build.

It cannot be undone, so what matters is what is refused, and that a failure is
never reported as a deletion.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fleetctl.agent.toolkit import ApprovalRequired, PolicyDenied, Toolkit
from fleetctl.cli.bootstrap import build_container
from fleetctl.core.artifacts.ref import ArtifactRef, captured_device
from fleetctl.core.errors import ArtifactError, FleetError
from fleetctl.core.registry import Registry

CAPTURE = "captures/den-tv_20260805_015009.tar.gz"
BUILD = "builds/build_20260805_020006.tar.gz"


def _toolkit(tmp_path: Path, policy: str = "{}\n") -> Toolkit:
    (tmp_path / "config" / "inventory").mkdir(parents=True)
    (tmp_path / "config" / "fleet.yml").write_text(policy, encoding="utf-8")
    (tmp_path / "config" / "inventory" / "devices.yml").write_text("devices: []\n", encoding="utf-8")
    container = build_container(config_dir=tmp_path / "config", home=tmp_path / "home", actor="ha:test", registry=Registry())
    toolkit = Toolkit(container=container, actor="ha:test")
    payload = tmp_path / "payload.tar.gz"
    payload.write_bytes(b"x")
    container.artifacts.put(payload, ArtifactRef.parse(CAPTURE), meta={"device_id": "den-tv"})
    container.artifacts.put(payload, ArtifactRef.parse(BUILD), meta={"source": CAPTURE})
    return toolkit


def _refs(toolkit: Toolkit, kind: str) -> list[str]:
    return [item["ref"] for item in toolkit.list_artifacts(kind)]


def _policy(rule: str) -> str:
    return f"policy:\n  actors:\n    'ha:*':\n      {rule}\n"


def test_a_build_outlives_its_capture_and_still_names_its_device(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path)

    # Act
    result = toolkit.delete_artifact(CAPTURE)

    # Assert
    assert result == {"ref": CAPTURE, "removed": True}
    assert _refs(toolkit, "captures") == []
    assert [item["device_id"] for item in toolkit.list_artifacts("builds")] == ["den-tv"]


def test_a_build_with_no_recorded_source_belongs_to_no_device(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path)
    toolkit.container.artifacts.put(tmp_path / "payload.tar.gz", ArtifactRef.parse("builds/build_20260801_070213.tar.gz"))

    # Act
    origins = {item["ref"]: item["device_id"] for item in toolkit.list_artifacts("builds")}

    # Assert
    assert origins == {BUILD: "den-tv", "builds/build_20260801_070213.tar.gz": ""}


def test_deleting_what_is_already_gone_says_so(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path)
    toolkit.delete_artifact(BUILD)

    # Act
    result = toolkit.delete_artifact(BUILD)

    # Assert
    assert result["removed"] is False


@pytest.mark.parametrize("wire", ["base/kodi.apk", "device-state/den-tv.tar.gz", "builds/../../etc", "builds"])
def test_only_captures_and_builds_can_be_deleted(tmp_path: Path, wire: str) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path)

    # Act / Assert
    with pytest.raises(FleetError):
        toolkit.delete_artifact(wire, approve=True)


@pytest.mark.parametrize(
    ("wire", "step_id", "params"),
    [
        (CAPTURE, "kodi.build", {"source": CAPTURE}),
        (BUILD, "kodi.deploy", {"build": BUILD}),
        (BUILD, "kodi.deploy", {}),  # it picks the newest, which may be this one
    ],
)
def test_an_artifact_in_use_is_refused_until_the_work_ends(tmp_path: Path, wire: str, step_id: str, params: dict[str, Any]) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path)
    handle = toolkit.container.operations.start("op-1", step_id, "den-tv", params)

    # Act / Assert
    with pytest.raises(FleetError, match="busy"):
        toolkit.delete_artifact(wire, approve=True)
    handle.fail("over")
    assert toolkit.delete_artifact(wire)["removed"] is True


def test_work_on_another_artifact_does_not_block(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path)
    toolkit.container.operations.start("op-1", "kodi.deploy", "den-tv", {"build": "builds/other.tar.gz"})

    # Act
    result = toolkit.delete_artifact(BUILD)

    # Assert
    assert result["removed"] is True


def test_the_policy_can_ask_or_refuse(tmp_path: Path) -> None:
    # Arrange
    asks = _toolkit(tmp_path / "asks", _policy("confirm: [destructive]"))
    refuses = _toolkit(tmp_path / "refuses", _policy("deny: ['artifacts.*']"))

    # Act / Assert
    with pytest.raises(ApprovalRequired):
        asks.delete_artifact(BUILD)
    with pytest.raises(PolicyDenied):
        refuses.delete_artifact(BUILD, approve=True)
    assert _refs(asks, "builds") == _refs(refuses, "builds") == [BUILD]
    assert asks.delete_artifact(BUILD, approve=True)["removed"] is True


def test_a_failed_delete_is_raised_and_audited_as_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path)

    def _refuse(self: Any, ref: ArtifactRef) -> None:
        raise ArtifactError("share said no", ref=ref.wire)

    monkeypatch.setattr(type(toolkit.container.artifacts), "delete", _refuse)

    # Act / Assert
    with pytest.raises(ArtifactError):
        toolkit.delete_artifact(BUILD)
    last = toolkit.audit_tail(1)[0]
    assert (last["target"], last["outcome"]) == (BUILD, "failed")


@pytest.mark.parametrize(
    ("name", "device"),
    [(CAPTURE, "den-tv"), ("a_b_20260805_015009.tar.gz", "a_b"), ("notes.tar.gz", ""), ("", "")],
)
def test_a_captures_name_says_which_device_it_came_from(name: str, device: str) -> None:
    # Act / Assert
    assert captured_device(name) == device
