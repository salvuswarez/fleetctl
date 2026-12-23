"""Android device actions, as functions over a `CommandRunner`."""

from __future__ import annotations

import logging
import posixpath
import re
import shlex
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from fleetctl.core.effects import Effect
from fleetctl.core.errors import CommandFailedError
from fleetctl.core.transport.base import CommandRunner
from fleetctl.packs.android.quirks import AndroidQuirks

LOGGER = logging.getLogger(__name__)

# `pm install-create` answers `Success: created install session [1149622195]`.
_SESSION_ID = re.compile(r"\[(\d+)\]")


@dataclass(frozen=True, slots=True)
class PackageOutcome:
    """What happened when a package was disabled.

    **PARAMETERS:**
        `package` (str): The package acted on.  <br>
        `disabled` (bool): Whether it is actually disabled now.  <br>
        `verified` (bool): Whether that was confirmed by re-reading device state rather than assumed from the command returning.  <br>
    """

    package: str
    disabled: bool
    verified: bool


def read_facts(runner: CommandRunner) -> dict[str, str]:
    """Collect identifying properties from a device.

    **PARAMETERS:**
        `runner` (CommandRunner): Connection to the device.  <br>

    **RETURNS:**
        `dict[str, str]`: Any of `model`, `manufacturer`, `serial`, `os_version`, `name`, `abi`, `abilist` that could be read. A missing key means the device did not answer, which is different from answering with an empty value.  <br>
    """
    probes = {
        "model": "getprop ro.product.model",
        "manufacturer": "getprop ro.product.manufacturer",
        "serial": "getprop ro.serialno",
        "os_version": "getprop ro.build.version.release",
        "name": "settings get global device_name",
        # Which machine code this device can execute. A Kodi profile carries
        # compiled binary addons, so a build shaped on one device is only
        # deployable to another that can run them -- a 64-bit-only Android TV
        # cannot execute the 32-bit ARM binaries a Fire Stick capture carries.
        # `abilist` is the authority (a 64-bit device usually still runs
        # 32-bit); `abi` is only its preferred one.
        "abi": "getprop ro.product.cpu.abi",
        "abilist": "getprop ro.product.cpu.abilist",
    }
    facts: dict[str, str] = {}
    for key, command in probes.items():
        value = runner.exec_ok(command, effect=Effect.READ).strip()
        # `settings get` prints the literal string "null" for an unset value.
        if value and value.lower() != "null":
            facts[key] = value
    return facts


def list_disabled_packages(runner: CommandRunner) -> set[str]:
    """RETURNS: set[str]: Packages the device currently reports as disabled."""
    output = runner.exec_ok("pm list packages -d", effect=Effect.READ)
    return {line.partition(":")[2].strip() for line in output.splitlines() if line.strip().startswith("package:")}


def disable_packages(runner: CommandRunner, packages: Iterable[str], quirks: AndroidQuirks) -> list[PackageOutcome]:
    """Disable packages, reporting per-package whether it actually took.

    **PARAMETERS:**
        `runner` (CommandRunner): Connection to the device.  <br>
        `packages` (Iterable[str]): Packages to disable.  <br>
        `quirks` (AndroidQuirks): Whether verification is required here.  <br>

    **RETURNS:**
        `list[PackageOutcome]`: One entry per requested package, in order.  <br>
    """
    requested = list(packages)
    for package in requested:
        runner.exec_ok(f"pm disable-user --user 0 {shlex.quote(package)}", effect=Effect.DESTRUCTIVE)

    if not quirks.verify_disable_user:
        return [PackageOutcome(package=package, disabled=True, verified=False) for package in requested]

    disabled = list_disabled_packages(runner)
    return [PackageOutcome(package=package, disabled=package in disabled, verified=True) for package in requested]


def apply_settings(runner: CommandRunner, settings: Mapping[str, Mapping[str, str]]) -> list[str]:
    """Apply namespaced settings, e.g. ``{"global": {"window_animation_scale": "0.0"}}``.

    **PARAMETERS:**
        `runner` (CommandRunner): Connection to the device.  <br>
        `settings` (Mapping[str, Mapping[str, str]]): Namespace to key/value pairs.  <br>

    **RETURNS:**
        `list[str]`: Human-readable descriptions of what was set.  <br>
    """
    changes: list[str] = []
    for namespace, entries in settings.items():
        for key, value in entries.items():
            runner.exec_ok(f"settings put {shlex.quote(namespace)} {shlex.quote(key)} {shlex.quote(str(value))}", effect=Effect.MUTATING)
            changes.append(f"{namespace}.{key} = {value}")
    return changes


def remove_paths(runner: CommandRunner, paths: Iterable[str]) -> list[str]:
    """Delete paths on the device.

    **PARAMETERS:**
        `runner` (CommandRunner): Connection to the device.  <br>
        `paths` (Iterable[str]): Absolute paths to remove.  <br>

    **RETURNS:**
        `list[str]`: The paths that were acted on.  <br>
    """
    removed: list[str] = []
    for path in paths:
        runner.exec_ok(f"rm -rf {shlex.quote(path)}", effect=Effect.DESTRUCTIVE)
        removed.append(path)
    return removed


def trim_caches(runner: CommandRunner, reserve: str = "16G") -> None:
    """Ask the platform to free cached data down to `reserve` free space."""
    runner.exec_ok(f"pm trim-caches {shlex.quote(reserve)}", effect=Effect.DESTRUCTIVE)


def install_package(runner: CommandRunner, remote_apk: str) -> None:
    """Install an APK already staged on the device.

    **RAISES:**
        `CommandFailedError`: If the install failed.  <br>
    """
    run_pm(runner, f"install -r {shlex.quote(remote_apk)}")


def install_split_package(runner: CommandRunner, remote_apks: Sequence[str], *, timeout_s: float | None = None) -> None:
    """Install a base APK and its splits, already staged on the device, as one package.

    Goes through an install session. `install-multiple` is a command of the
    host `adb` client: the on-device `pm` answers "Unknown command", checked
    on Fire OS 7 and 5.1.1, where create, write and abandon all work.

    **PARAMETERS:**
        `runner` (CommandRunner): Connection to the device.  <br>
        `remote_apks` (Sequence[str]): Staged APK paths, base first.  <br>
        `timeout_s` (float | None): Allowance for each session command. Defaults to the transport's own.  <br>

    **RAISES:**
        `CommandFailedError`: If any part of the session failed. Nothing is installed in that case.  <br>
    """
    created = run_pm(runner, "install-create -r", timeout_s=timeout_s)
    match = _SESSION_ID.search(created)
    if match is None:
        raise CommandFailedError(f"pm install-create named no session: {created}", command="pm install-create -r")
    session = match.group(1)
    try:
        for remote in remote_apks:
            run_pm(runner, f"install-write {session} {shlex.quote(posixpath.basename(remote))} {shlex.quote(remote)}", timeout_s=timeout_s)
        run_pm(runner, f"install-commit {session}", timeout_s=timeout_s)
    except CommandFailedError:
        runner.exec_ok(f"pm install-abandon {session}", effect=Effect.DESTRUCTIVE)
        raise


def run_pm(runner: CommandRunner, arguments: str, *, timeout_s: float | None = None) -> str:
    """Run a `pm install*` command and require it to say `Success`.

    `pm` reports failure on stdout and ADB returns no exit status. Checking
    that the package is present afterwards is not enough on its own: a failed
    upgrade leaves the old version in place, which reads as an install.

    **PARAMETERS:**
        `runner` (CommandRunner): Connection to the device.  <br>
        `arguments` (str): Everything after ``pm``, already quoted.  <br>
        `timeout_s` (float | None): Defaults to the transport's own.  <br>

    **RETURNS:**
        `str`: What `pm` printed.  <br>

    **RAISES:**
        `CommandFailedError`: If it did not report success.  <br>
    """
    command = f"pm {arguments}"
    output = runner.exec(command, effect=Effect.DESTRUCTIVE, timeout_s=timeout_s)
    lines = [line.strip() for line in output.splitlines()]
    if not any(line.startswith("Success") for line in lines):
        reason = next((line for line in lines if line.startswith(("Failure", "Error"))), output.strip()[-200:] or "no output")
        raise CommandFailedError(f"pm {arguments.split()[0]} failed: {reason}", command=command)
    return output


def installed_version(runner: CommandRunner, package: str) -> str:
    """RETURNS: str: The installed `versionName` for `package`, or ``""`` if absent."""
    output = runner.exec_ok(f"dumpsys package {shlex.quote(package)}", effect=Effect.READ)
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("versionName="):
            return stripped.partition("=")[2].strip()
    return ""


def installed_abi(runner: CommandRunner, package: str) -> str:
    """RETURNS: str: The `primaryCpuAbi` an installed package runs as, or ``""`` if absent or not reported.

    A package with no native code reports ``null`` here, which is not an
    architecture and must not be returned as one.
    """
    output = runner.exec_ok(f"dumpsys package {shlex.quote(package)}", effect=Effect.READ)
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("primaryCpuAbi="):
            value = stripped.partition("=")[2].strip()
            return "" if value.lower() in ("", "null") else value
    return ""


def power_state(runner: CommandRunner) -> str:
    """Read whether the device is awake, without waking it.

    A set-top device stays on the network while asleep — it answers ping, TCP
    and ADB throughout — so reachability says nothing about whether anyone is
    watching it. This is the signal that does.

    `grep -m1` is deliberately not used: it closes the pipe on a still-writing
    `dumpsys`, which prints "Failed to write while dumping service power" to
    the merged stream and makes a clean read look like a failure.

    **PARAMETERS:**
        `runner` (CommandRunner): Connection to the device.  <br>

    **RETURNS:**
        `str`: The lowercased wakefulness, one of ``awake``, ``asleep``, ``dozing``, ``dreaming``, or ``""`` when the device did not answer.  <br>
    """
    output = runner.exec_ok("dumpsys power | grep mWakefulness=", effect=Effect.READ)
    for line in output.splitlines():
        _, separator, value = line.strip().partition("mWakefulness=")
        if separator and value.strip():
            return value.strip().split()[0].lower()
    return ""


_LAUNCHER_CATEGORIES = ("android.intent.category.LEANBACK_LAUNCHER", "android.intent.category.LAUNCHER")
_MONKEY_MATCH = re.compile(r"\+ Using main activity (\S+) \(from package (\S+)\)")


def launch_activity(runner: CommandRunner, package: str) -> str:
    """Resolve a package's launchable activity, without knowing what the package is.

    Asks the platform rather than hardcoding a component: an app pack must not
    have to name its own activity here, and the answer differs between a TV
    launcher entry and a phone one. Leanback is tried first because on a TV
    that is the entry the launcher itself would use.

    `cmd` arrived in Android 7. A Fire OS 5 box (Android 5.1) answers
    `cmd: not found`, which `exec_ok` reads as "no activity", so when `cmd`
    resolves nothing `monkey` is asked instead. `dumpsys package` is no
    substitute there: on Android 5 its resolver table lists MAIN activities
    without their categories, and Prime Video alone has seven of them.

    **PARAMETERS:**
        `runner` (CommandRunner): Connection to the device.  <br>
        `package` (str): Package to resolve.  <br>

    **RETURNS:**
        `str`: A ``package/activity`` component, or ``""`` when the package exposes no launchable activity.  <br>
    """
    for category in _LAUNCHER_CATEGORIES:
        output = runner.exec_ok(
            f"cmd package resolve-activity --brief -c {category} -a android.intent.action.MAIN {shlex.quote(package)}",
            effect=Effect.READ,
        )
        # The component is the last line; the preceding lines are match detail.
        for line in reversed(output.splitlines()):
            candidate = line.strip()
            if candidate.startswith(f"{package}/"):
                return candidate
    for category in _LAUNCHER_CATEGORIES:
        component = _resolve_with_monkey(runner, package, category)
        if component:
            return component
    return ""


def _resolve_with_monkey(runner: CommandRunner, package: str, category: str) -> str:
    # With an event count of 0, monkey queries the package manager for
    # MAIN + `category`, prints each match at `-v -v`, and injects nothing:
    # on a Fire OS 5 AFTS the foreground activity was the same record before
    # and after. It is still declared MUTATING, because it registers itself as
    # the activity controller and sends a (non-persistent) rotation event on
    # the way out. Matches arrive in the package manager's priority order, so
    # the first is the one a launcher would pick.
    output = runner.exec_ok(f"monkey -p {shlex.quote(package)} -c {category} -v -v 0", effect=Effect.MUTATING)
    for line in output.splitlines():
        match = _MONKEY_MATCH.search(line)
        if match and match.group(2) == package:
            return f"{package}/{match.group(1)}"
    return ""


def is_running(runner: CommandRunner, package: str) -> bool:
    """RETURNS: bool: Whether the package currently has a process."""
    return bool(runner.exec_ok(f"pidof {shlex.quote(package)}", effect=Effect.READ).strip())


def start_app(runner: CommandRunner, component: str) -> None:
    """Start an activity by its `package/activity` component."""
    runner.exec_ok(f"am start -n {shlex.quote(component)}", effect=Effect.MUTATING)


def stop_app(runner: CommandRunner, package: str) -> None:
    """Force-stop an app so its files can be replaced safely."""
    runner.exec_ok(f"am force-stop {shlex.quote(package)}", effect=Effect.MUTATING)


def reboot(runner: CommandRunner) -> None:
    """Reboot the device."""
    runner.exec_ok("reboot", effect=Effect.DESTRUCTIVE)


def health(runner: CommandRunner, *, storage_path: str = "/sdcard") -> dict[str, str]:
    """Collect a quick health picture from a device.

    **PARAMETERS:**
        `runner` (CommandRunner): Connection to the device.  <br>
        `storage_path` (str): Filesystem to report free space for.  <br>

    **RETURNS:**
        `dict[str, str]`: Facts plus `uptime` and `free_mb` where the device answered.  <br>
    """
    facts = read_facts(runner)
    uptime = runner.exec_ok("cat /proc/uptime", effect=Effect.READ).split(" ")[0]
    if uptime:
        facts["uptime_hours"] = f"{float(uptime) / 3600:.1f}" if uptime.replace(".", "", 1).isdigit() else uptime
    free = free_bytes_from_df(runner.exec_ok(f"df -k {shlex.quote(storage_path)}", effect=Effect.READ))
    if free:
        facts["free_mb"] = str(free // (1024 * 1024))
    return facts


_FREE_HEADERS = ("Available", "Avail", "Free")
_UNITS = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def free_bytes_from_df(output: str) -> int:
    """Read the free space out of `df -k` output, in either format Android prints.

    Android 6+ prints `Filesystem 1K-blocks Used Available ...` in KiB. Android 5's
    toolbox `df` has no `-k`: it reports "-k: No such file or directory", then
    prints `Filesystem Size Used Free Blksize` with unit suffixes (`2.7G`). Taking
    the last number on the line, as this once did, read that format's `Blksize`
    (4096) as KiB and reported a Fire OS 5.1.1 box with 2.7GB free as having 4MB,
    which blocked every deploy to it. So the column is found by its header.

    **PARAMETERS:**
        `output` (str): What `df -k <path>` printed, stderr included.  <br>

    **RETURNS:**
        `int`: Free bytes, or `0` if the output could not be read. A suffixed value is toolbox-rounded to one decimal place.  <br>
    """
    lines = output.splitlines()
    header = next((line.split() for line in lines if line.startswith("Filesystem")), None)
    if header is None or len(lines) < 2:
        return 0
    column = next((header.index(name) for name in _FREE_HEADERS if name in header), None)
    row = lines[-1].split()
    if column is None or len(row) <= column:
        return 0
    return _to_bytes(row[column])


def _to_bytes(value: str) -> int:
    """RETURNS: int: `value` in bytes — bare digits are KiB, as `df -k` reports them; `0` if unreadable."""
    if value.isdigit():
        return int(value) * 1024
    number, unit = value[:-1], value[-1:].upper()
    try:
        return int(float(number) * _UNITS[unit])
    except (KeyError, ValueError):
        return 0
