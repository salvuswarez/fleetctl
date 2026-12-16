"""The cheap handheld read a Home Assistant sensor polls: battery, heat, storage.

Like `device_power`, deliberately not a step — a polled read through `run_step`
records an operation per poll. The pack under test is the real Steam Deck
pack; its sysfs responses follow the kernel ABI and are not yet read off a
Deck (see `packs/steamdeck/data/health.yml`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fleetctl.agent.toolkit import Toolkit
from fleetctl.cli.bootstrap import build_container
from fleetctl.core.errors import TransportError
from fleetctl.core.inventory.device import Device
from fleetctl.core.registry import Registry
from fleetctl.core.transport.base import Transport
from fleetctl.core.transport.fake import FakeTransport
from fleetctl.packs.posix import actions
from fleetctl.packs.steamdeck.pack import SteamDeckPack

DEVICES = "devices:\n  - id: deck-1\n    type: steamdeck\n    address: 192.168.1.50\n"
BATTERY = "capacity=64\nstatus=Discharging\ncycle_count=\ncharge_full=4600000\ncharge_full_design=5313000\nenergy_full=\nenergy_full_design="
RESPONSES = {
    actions._READ_BATTERY: BATTERY,
    actions._READ_TEMPERATURES: "48000",
    "df -kP": "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/nvme0n1p8 984009868 615398940 368594544 63% /home",
}


class _Deck(SteamDeckPack):
    """The real pack's reads over a scripted transport instead of SSH."""

    def __init__(self, responses: dict[str, str], *, connect_fails: bool = False) -> None:
        super().__init__()
        self._responses = responses
        self._connect_fails = connect_fails
        self.opened: list[FakeTransport] = []

    def transport_for(self, device: Device, settings: Any) -> Transport:  # type: ignore[override]
        if self._connect_fails:
            raise TransportError("asleep", target=device.address)
        transport = FakeTransport(target=device.address, responses=self._responses)
        self.opened.append(transport)
        return transport


def _toolkit(tmp_path: Path, pack: Any) -> Toolkit:
    (tmp_path / "config" / "inventory").mkdir(parents=True)
    (tmp_path / "config" / "fleet.yml").write_text("{}\n", encoding="utf-8")
    (tmp_path / "config" / "inventory" / "devices.yml").write_text(DEVICES, encoding="utf-8")
    registry = Registry()
    registry.register_device_pack(pack)
    container = build_container(config_dir=tmp_path / "config", home=tmp_path / "home", actor="ha:test", registry=registry)
    return Toolkit(container=container, actor="ha:test")


def test_vitals_report_battery_heat_and_storage(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, _Deck(RESPONSES))

    # Act
    reading = toolkit.device_vitals("deck-1")

    # Assert
    assert reading["reachable"] is True
    assert reading["vitals"] == {
        "battery_percent": "64",
        "battery_status": "Discharging",
        "battery_health_percent": "87",
        "max_temp_c": "48",
        "removable_mount": "none",
    }


def test_vitals_record_no_operation(tmp_path: Path) -> None:
    """Polled every few minutes; an operation per poll buries real work."""
    # Arrange
    toolkit = _toolkit(tmp_path, _Deck(RESPONSES))

    # Act
    toolkit.device_vitals("deck-1")

    # Assert
    assert toolkit.container.operations.all_snapshots() == {}


def test_vitals_never_raise_for_a_sleeping_deck(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, _Deck({}, connect_fails=True))

    # Act / Assert
    assert toolkit.device_vitals("deck-1") == {"device": "deck-1", "reachable": False, "busy": False, "vitals": {}}


def test_a_held_deck_is_skipped_not_reported_unreachable(tmp_path: Path) -> None:
    # Arrange
    pack = _Deck(RESPONSES)
    toolkit = _toolkit(tmp_path, pack)
    device = toolkit.container.inventory.get("deck-1")
    assert device is not None
    held = toolkit.container.transport_for(device)

    # Act
    try:
        reading = toolkit.device_vitals("deck-1")
    finally:
        held.close()

    # Assert
    assert reading["busy"] is True
    assert len(pack.opened) == 1


def test_an_unknown_device_reports_nothing(tmp_path: Path) -> None:
    # Arrange
    toolkit = _toolkit(tmp_path, _Deck(RESPONSES))

    # Act
    reading = toolkit.device_vitals("no-such-device")

    # Assert
    assert reading == {"device": "no-such-device", "reachable": False, "busy": False, "vitals": {}}
