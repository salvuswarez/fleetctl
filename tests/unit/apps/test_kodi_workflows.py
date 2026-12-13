"""Tests for the workflows the Kodi app ships."""

from __future__ import annotations

from fleetctl.apps.kodi.pack import KodiApp
from fleetctl.core.workflow.workflow import builtin_workflows


def test_kodi_extends_the_scan_workflow_with_a_display_read() -> None:
    """With Kodi installed, a scan also reads each Kodi device's display calibration."""
    # Act
    shipped = {workflow.name: workflow for workflow in KodiApp().workflows()}

    # Assert
    assert [step.use for step in shipped["fleet-scan"].steps] == ["fleet.scan", "kodi.read_display"]
    assert shipped["fleet-scan"].steps[1].target.tags == ("kodi",)


def test_kodi_scan_step_matches_cores() -> None:
    """The Kodi copy shadows core's, so its scan step must not drift from core's."""
    # Arrange
    core_scan = builtin_workflows()["fleet-scan"].steps[0]

    # Act
    kodi_scan = {workflow.name: workflow for workflow in KodiApp().workflows()}["fleet-scan"].steps[0]

    # Assert
    assert kodi_scan == core_scan
