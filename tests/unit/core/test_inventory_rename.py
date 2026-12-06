"""Renaming a device: a name given here, kept beside the one the box reports.

A scan rewrites `name` from the device every time, and a Fire TV restores its
Amazon-account name at every boot, so the rename has to live in a field
discovery never touches. These tests pin that.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fleetctl.core.errors import ConfigError, FleetError
from fleetctl.core.inventory.device import MAX_DISPLAY_NAME_LENGTH, Device, normalize_display_name
from fleetctl.core.inventory.reconcile import collapse, reconcile
from fleetctl.core.inventory.store import DeviceStore

DEVICES = (
    "devices:\n"
    "  - id: stick-1\n    type: firetv\n    address: 192.168.1.50\n    name: Example Fire TV\n    tags: [kodi]\n"
    "  - id: den-shield\n    type: shield\n    address: 192.168.1.60\n    name: SHIELD\n"
)


def _store(tmp_path: Path) -> DeviceStore:
    path = tmp_path / "devices.yml"
    path.write_text(DEVICES, encoding="utf-8")
    return DeviceStore(path)


def test_a_rename_is_persisted_and_leaves_the_reported_name_alone(tmp_path: Path) -> None:
    # Arrange
    store = _store(tmp_path)

    # Act
    store.rename("stick-1", "Living Room")

    # Assert
    reloaded = _store_at(tmp_path).get("stick-1")
    assert reloaded is not None
    assert (reloaded.display_name, reloaded.name, reloaded.label) == ("Living Room", "Example Fire TV", "Living Room")


def test_renaming_touches_no_other_device(tmp_path: Path) -> None:
    # Arrange
    store = _store(tmp_path)

    # Act
    store.rename("stick-1", "Living Room")

    # Assert
    other = store.get("den-shield")
    assert other is not None and other.display_name == ""


def test_an_empty_name_clears_the_rename(tmp_path: Path) -> None:
    """Clearing is how a device goes back to showing its own name."""
    # Arrange
    store = _store(tmp_path)
    store.rename("stick-1", "Living Room")

    # Act
    device = store.rename("stick-1", "")

    # Assert
    assert device.label == "Example Fire TV"


def test_renaming_an_unknown_device_is_an_error(tmp_path: Path) -> None:
    """Unlike forgetting, there is nothing sensible to do with the name."""
    # Act / Assert
    with pytest.raises(FleetError, match="Unknown device"):
        _store(tmp_path).rename("absent", "Living Room")


def test_a_scan_refreshes_the_reported_name_but_keeps_the_rename() -> None:
    """The failure this field exists to prevent: a rename stored in `name`
    lasts only until the next scan reads the box's own name back."""
    # Arrange
    known = Device(id="stick-1", address="192.168.1.50", serial="SER1", name="Example Fire TV", display_name="Living Room")
    found = Device(id="example-fire-tv", address="192.168.1.50", serial="SER1", name="Renamed in the account")

    # Act
    merged = reconcile([known], [found]).devices[0]

    # Assert
    assert (merged.name, merged.display_name, merged.label) == ("Renamed in the account", "Living Room", "Living Room")


def test_discovery_can_never_overwrite_a_rename_even_if_a_probe_reports_one() -> None:
    """A rename is made by a person. Today no probe fills `display_name`, so
    this guards the merge rule itself, for the day one does."""
    # Arrange
    known = Device(id="stick-1", address="192.168.1.50", serial="SER1", name="Example Fire TV", display_name="Living Room")
    found = Device(id="example-fire-tv", address="192.168.1.50", serial="SER1", name="Example Fire TV", display_name="Probe's idea")

    # Act
    merged = reconcile([known], [found]).devices[0]

    # Assert
    assert merged.display_name == "Living Room"


def test_collapsing_duplicates_keeps_a_rename_only_the_second_record_carried() -> None:
    """A rename is hand-made, like a tag: folding a duplicate must not lose it."""
    # Arrange
    keeper = Device(id="stick-1", serial="SER1", name="Example Fire TV")
    duplicate = Device(id="stick-1-copy", serial="SER1", name="Example Fire TV", display_name="Living Room")

    # Act
    kept, folded = collapse([keeper, duplicate])

    # Assert
    assert folded == 1
    assert kept[0].display_name == "Living Room"


@pytest.mark.parametrize(
    ("display_name", "name", "expected"),
    [("Living Room", "Example Fire TV", "Living Room"), ("", "Example Fire TV", "Example Fire TV"), ("", "", "stick-1")],
)
def test_the_label_falls_back_from_rename_to_reported_name_to_id(display_name: str, name: str, expected: str) -> None:
    # Arrange
    device = Device(id="stick-1", name=name, display_name=display_name)

    # Act / Assert
    assert device.label == expected


@pytest.mark.parametrize(("typed", "stored"), [("  Living Room  ", "Living Room"), ("Kid's Room TV", "Kid's Room TV"), ("   ", "")])
def test_a_display_name_is_trimmed_and_otherwise_kept_as_typed(typed: str, stored: str) -> None:
    """Nothing matches on a name, so unlike a tag its case and spacing are what was meant."""
    # Act / Assert
    assert normalize_display_name(typed) == stored


@pytest.mark.parametrize("typed", ["Living\nRoom", "Tab\there", "x" * (MAX_DISPLAY_NAME_LENGTH + 1)])
def test_a_display_name_that_would_corrupt_the_inventory_is_refused(typed: str) -> None:
    """It lands in YAML and becomes a Home Assistant device name."""
    # Act / Assert
    with pytest.raises(ConfigError):
        normalize_display_name(typed)


def _store_at(tmp_path: Path) -> DeviceStore:
    return DeviceStore(tmp_path / "devices.yml")
