"""`steamdeck.check`'s handheld facts: battery, temperature, SD card.

Unlike `test_steamdeck.py`, the sysfs responses here are NOT read off a Deck.
They follow the kernel's documented ABI, and `data/health.yml` says the same.
What is asserted is the wiring — which reads run, and that they can be turned
off — not what Valve's fuel gauge actually populates.
"""

from __future__ import annotations

from typing import Any

from fleetctl.core.effects import Effect
from fleetctl.core.transport.fake import FakeTransport
from fleetctl.packs.posix import actions
from fleetctl.packs.steamdeck.pack import SteamDeckPack

STEAMOS = {
    "cat /etc/os-release": "ID=steamos\nVARIANT_ID=steamdeck",
    "uname -n": "steamdeck",
    "uname -r": "6.16.12-valve24.5-1-neptune",
    "uname -m": "x86_64",
}

BATTERY = "\n".join(
    [
        "capacity=81",
        "status=Charging",
        "cycle_count=",
        "charge_full=4600000",
        "charge_full_design=5313000",
        "energy_full=",
        "energy_full_design=",
    ]
)

DF = "\n".join(
    [
        "Filesystem 1024-blocks Used Available Capacity Mounted on",
        "/dev/nvme0n1p8 984009868 615398940 368594544 63% /home",
        "/dev/mmcblk0p1 488280064 102400000 385880064 21% /run/media/deck/CARD",
    ]
)


def _transport() -> FakeTransport:
    return FakeTransport(responses={**STEAMOS, actions._READ_BATTERY: BATTERY, actions._READ_TEMPERATURES: "52000\n47000", "df -kP": DF})


def test_check_reports_battery_temperature_and_sd_card(device_context: Any) -> None:
    # Arrange
    context = device_context(_transport(), device_type="steamdeck")

    # Act
    result = SteamDeckPack().check(context)

    # Assert
    assert result.facts["battery_percent"] == "81"
    assert result.facts["battery_status"] == "Charging"
    assert result.facts["battery_health_percent"] == "87"
    assert "battery_cycles" not in result.facts
    assert result.facts["max_temp_c"] == "52"
    assert result.facts["removable_mount"] == "/run/media/deck/CARD"
    assert result.facts["removable_free_mb"] == "376836"


def test_check_stays_read_only(device_context: Any) -> None:
    """The step is declared READ; every command it issues must be too, or the
    policy layer is approving something other than what runs."""
    # Arrange
    transport = _transport()
    context = device_context(transport, device_type="steamdeck")

    # Act
    SteamDeckPack().check(context)

    # Assert
    assert transport.calls
    assert {call.effect for call in transport.calls} == {Effect.READ}


def test_device_config_can_turn_the_handheld_reads_off(device_context: Any) -> None:
    # Arrange
    transport = _transport()
    config = {"health": {"battery": False, "temperature": False, "removable_storage": False}}
    context = device_context(transport, device_type="steamdeck", config=config)

    # Act
    result = SteamDeckPack().check(context)

    # Assert
    assert not {"battery_percent", "max_temp_c", "removable_mount"} & result.facts.keys()
    assert actions._READ_BATTERY not in transport.commands()
