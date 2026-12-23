"""Tests for the Android `apps` verb, and the check step both packs provide."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fleetctl.apps.kodi.spec import state_spec
from fleetctl.core.appmgr import AppManager
from fleetctl.core.errors import TransportError
from fleetctl.core.transport.fake import FakeTransport
from fleetctl.packs.android.appmgr import AndroidAppManager
from fleetctl.packs.android.quirks import AndroidQuirks
from fleetctl.packs.firetv.pack import FireTvPack
from fleetctl.packs.shield.pack import ShieldPack

DUMPSYS = "dumpsys package org.xbmc.kodi"


def test_the_android_manager_satisfies_the_protocol() -> None:
    assert isinstance(AndroidAppManager(FakeTransport()), AppManager)


def test_it_reads_the_installed_version() -> None:
    # Arrange
    transport = FakeTransport(responses={DUMPSYS: "  versionCode=213\n  versionName=21.3\n"})

    # Act / Assert
    assert AndroidAppManager(transport).installed_version("org.xbmc.kodi") == "21.3"


def test_an_absent_package_reports_no_version_rather_than_failing() -> None:
    """ "Not installed" is a normal answer, not an error."""
    # Arrange
    transport = FakeTransport(responses={DUMPSYS: ""})

    # Act / Assert
    assert AndroidAppManager(transport).installed_version("org.xbmc.kodi") == ""


STAGED = "/data/local/tmp/kodi.apk"


def test_installing_stages_the_apk_and_cleans_up(tmp_path: Path) -> None:
    """`pm install` reads a path on the device, so the file has to get there
    first -- and leaving it behind wastes space a stick does not have."""
    # Arrange
    apk = tmp_path / "kodi.apk"
    apk.write_bytes(b"apk" * 100)
    transport = FakeTransport(responses={f"pm install -r {STAGED}": "Success", DUMPSYS: "  versionName=21.3\n"})

    # Act
    AndroidAppManager(transport).install(apk, identifier="org.xbmc.kodi")

    # Assert
    issued = transport.commands()
    assert f"pm install -r {STAGED}" in issued
    assert issued.count(f"rm -f {STAGED}") == 2  # before and after
    assert any(call.kind == "put" for call in transport.calls)


def test_an_apk_is_never_staged_on_external_storage(tmp_path: Path) -> None:
    """From Android 11 /sdcard is a FUSE mount the installer has no SELinux
    permission to read: the push succeeds, `pm install` cannot open the file,
    and nothing in the command layer notices."""
    # Arrange
    apk = tmp_path / "kodi.apk"
    apk.write_bytes(b"apk")
    transport = FakeTransport(responses={f"pm install -r {STAGED}": "Success", DUMPSYS: "  versionName=21.3\n"})

    # Act
    AndroidAppManager(transport).install(apk, identifier="org.xbmc.kodi")

    # Assert
    assert not [command for command in transport.commands() if "/sdcard/kodi.apk" in command]


def test_an_install_that_reports_nothing_but_installed_nothing_is_an_error(tmp_path: Path) -> None:
    """The exact failure seen on real hardware: `pm install` wrote its error to
    stdout, the transport cannot read an exit status, and the step reported
    success for an install that never happened."""
    # Arrange
    apk = tmp_path / "kodi.apk"
    apk.write_bytes(b"apk")
    transport = FakeTransport(responses={f"pm install -r {STAGED}": "Error: Can't open file", DUMPSYS: ""})

    # Act / Assert
    with pytest.raises(TransportError, match="Can't open file"):
        AndroidAppManager(transport).install(apk, identifier="org.xbmc.kodi")


def test_the_staged_apk_is_removed_even_when_the_install_fails(tmp_path: Path) -> None:
    # Arrange
    apk = tmp_path / "kodi.apk"
    apk.write_bytes(b"apk")
    transport = FakeTransport(failures={f"pm install -r {STAGED}": "INSTALL_FAILED"})

    # Act
    with pytest.raises(Exception):
        AndroidAppManager(transport).install(apk)

    # Assert
    assert transport.commands().count(f"rm -f {STAGED}") == 2


def test_staging_follows_the_packs_own_quirks(tmp_path: Path) -> None:
    # Arrange
    apk = tmp_path / "kodi.apk"
    apk.write_bytes(b"apk")
    quirks = AndroidQuirks(apk_staging_dir="/data/local/tmp/custom")
    transport = FakeTransport(responses={"pm install -r /data/local/tmp/custom/kodi.apk": "Success"})

    # Act
    AndroidAppManager(transport, quirks).install(apk)

    # Assert
    assert "pm install -r /data/local/tmp/custom/kodi.apk" in transport.commands()


def test_it_reads_the_installed_abi() -> None:
    """The app's own architecture, not the device's — a process loads only
    libraries matching itself."""
    # Arrange
    transport = FakeTransport(responses={DUMPSYS: "  primaryCpuAbi=armeabi-v7a\n  versionName=21.3\n"})

    # Act / Assert
    assert AndroidAppManager(transport).installed_abi("org.xbmc.kodi") == "armeabi-v7a"


def test_a_package_with_no_native_code_reports_no_abi() -> None:
    """`dumpsys` prints the literal string "null" — returning that as an
    architecture would make it look like a real, unsatisfiable requirement."""
    # Arrange
    transport = FakeTransport(responses={DUMPSYS: "  primaryCpuAbi=null\n"})

    # Act / Assert
    assert AndroidAppManager(transport).installed_abi("org.xbmc.kodi") == ""


def test_an_absent_package_reports_no_abi() -> None:
    # Arrange
    transport = FakeTransport(responses={DUMPSYS: ""})

    # Act / Assert
    assert AndroidAppManager(transport).installed_abi("org.xbmc.kodi") == ""


def test_stopping_an_app_force_stops_it() -> None:
    # Arrange
    transport = FakeTransport(responses={"am force-stop org.xbmc.kodi": ""})

    # Act
    AndroidAppManager(transport).stop("org.xbmc.kodi")

    # Assert
    assert "am force-stop org.xbmc.kodi" in transport.commands()


def test_where_monkey_lists_several_launcher_activities_the_first_is_started() -> None:
    """Observed for Prime Video on a Fire OS 5.1.1 AFTS: two LAUNCHER matches, in
    the package manager's priority order, which is the one a launcher uses."""
    # Arrange
    package = "com.amazon.avod"
    first = f"{package}/com.amazon.avod.client.activity.FireTvHomeScreenActivity"
    listing = (
        "// Selecting main activities from category android.intent.category.LAUNCHER\n"
        f"//   + Using main activity com.amazon.avod.client.activity.FireTvHomeScreenActivity (from package {package})\n"
        f"//   + Using main activity com.amazon.avod.client.activity.SplashScreenActivity (from package {package})\n"
        "Events injected: 0"
    )
    transport = FakeTransport(
        responses={
            f"monkey -p {package} -c android.intent.category.LAUNCHER -v -v 0": listing,
            f"am start -n {first}": "Starting: Intent",
            f"pidof {package}": "4321",
        }
    )

    # Act
    AndroidAppManager(transport).launch(package)

    # Assert
    assert f"am start -n {first}" in transport.commands()


HEALTH = {
    "getprop ro.product.model": "AFTKA",
    "getprop ro.product.manufacturer": "Amazon",
    "getprop ro.serialno": "SER1",
    "getprop ro.build.version.release": "9",
    "settings get global device_name": "Living Room",
    "cat /proc/uptime": "77040.5 300000.0",
    "df -k /sdcard": "Filesystem 1K-blocks Used Available\n/dev/fuse 8000000 5000000 3000000",
}


@pytest.mark.parametrize("pack", [FireTvPack(), ShieldPack()])
def test_check_reports_identity_uptime_and_space(pack: Any, device_context: Any) -> None:
    """Read-only throughout, so it stays runnable fleet-wide without approval."""
    # Arrange
    context = device_context(FakeTransport(responses=HEALTH))

    # Act
    result = pack.check(context)

    # Assert
    assert result.facts["model"] == "AFTKA"
    assert result.facts["uptime_hours"] == "21.4"
    assert result.facts["free_mb"] == "2929"


def test_check_reports_android5_free_space_from_the_free_column(device_context: Any) -> None:
    """Observed on Fire OS 5.1.1: toolbox `df` rejects `-k` and prints suffixed sizes with a trailing block size."""
    # Arrange
    toolbox_df = (
        "Filesystem               Size     Used     Free   Blksize\n-k: No such file or directory\n/sdcard                  5.6G     2.9G     2.7G   4096"
    )
    context = device_context(FakeTransport(responses={**HEALTH, "df -k /sdcard": toolbox_df}))

    # Act
    result = FireTvPack().check(context)

    # Assert
    assert result.facts["free_mb"] == "2764"


@pytest.mark.parametrize("pack", [FireTvPack(), ShieldPack()])
def test_check_survives_a_device_that_answers_nothing(pack: Any, device_context: Any) -> None:
    # Arrange
    context = device_context(FakeTransport())

    # Act
    result = pack.check(context)

    # Assert
    assert "no response" in result.summary


def test_the_shield_maintains_when_packages_are_configured(device_context: Any) -> None:
    # Arrange
    transport = FakeTransport(responses={"pm disable-user --user 0 com.example.one": "", "pm list packages -d": "", "pm trim-caches 16G": ""})
    context = device_context(transport, config={"bloat_packages": ["com.example.one"]})

    # Act
    result = ShieldPack().maintain(context)

    # Assert
    assert result.facts["disabled"] == 1
    assert "pm trim-caches 16G" in transport.commands()


def test_the_shield_pack_exposes_its_transport_and_managers(tmp_path: Path) -> None:
    # Arrange
    pack = ShieldPack()
    transport = FakeTransport()

    # Act / Assert
    assert pack.state_manager(transport).platform == "android"
    assert isinstance(pack.app_manager(transport), AppManager)
    assert pack.state_root(transport, state_spec()).endswith(".kodi")


def test_a_failed_upgrade_is_an_error_even_though_the_old_version_is_still_there(tmp_path: Path) -> None:
    """The package being present proves nothing here: it was there before."""
    # Arrange
    apk = tmp_path / "kodi.apk"
    apk.write_bytes(b"apk")
    transport = FakeTransport(responses={f"pm install -r {STAGED}": "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]", DUMPSYS: "  versionName=21.3\n"})

    # Act / Assert
    with pytest.raises(TransportError, match="VERSION_DOWNGRADE"):
        AndroidAppManager(transport).install(apk, identifier="org.xbmc.kodi")
