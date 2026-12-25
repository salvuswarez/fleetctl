"""Tests for the Android `state` verb.

This is where decision 3 is cashed out: the pack owns paths, archive tooling,
staging and free space. An app pack issues no `tar` command and knows no
on-device path — so a vendor quirk cannot leak into `apps/`.
"""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from fleetctl.core.errors import FleetError, TransportError
from fleetctl.core.state import AppStateSpec
from fleetctl.core.transport.fake import FakeTransport
from fleetctl.packs.android.quirks import AndroidQuirks
from fleetctl.packs.android.state import AndroidStateManager

SPEC = AppStateSpec(
    app_id="demo",
    identifiers={"android": "com.example.demo"},
    app_roots={"android": ".demo"},
    members=("addons", "userdata"),
    exclude=("userdata/Thumbnails", "temp"),
)

ROOT = "/sdcard/Android/data/com.example.demo/files/.demo"
DONE = "__fleetctl_done__"
CLEAR_STAGING = "rm -rf /sdcard/fleetctl && mkdir -p /sdcard/fleetctl"

FIRE_OS = AndroidQuirks(split_gzip=True, verify_disable_user=True)
STOCK = AndroidQuirks()


def _ok_responses(archive: str) -> dict[str, str]:
    plain = archive.removesuffix(".gz")
    return {
        CLEAR_STAGING: "",
        f"rm -f {archive} {plain}": "",
        f"tar cf {plain} -C /sdcard/Android/data/com.example.demo/files .demo && echo {DONE}": DONE,
        f"gzip {plain} && echo {DONE}": DONE,
        f"tar czf {archive} -C /sdcard/Android/data/com.example.demo/files .demo && echo {DONE}": DONE,
        archive: "archive-bytes",
        f"gzip -d {archive} && echo {DONE}": DONE,
        f"tar xf {plain} -C {ROOT} && echo {DONE}": DONE,
        f"tar xzf {archive} -C {ROOT} && echo {DONE}": DONE,
        f"mkdir -p {ROOT}": "",
        f"ls -1 {ROOT}/addons 2>/dev/null | wc -l": "1",
        f"ls -1 {ROOT}/userdata 2>/dev/null | wc -l": "1",
    }


def test_state_root_is_resolved_from_the_apps_own_identifier() -> None:
    """The app declares a package name; the pack knows the layout."""
    # Arrange
    manager = AndroidStateManager(FakeTransport(), FIRE_OS)

    # Act / Assert
    assert manager.state_root(SPEC) == ROOT


def test_an_app_with_no_identifier_for_this_platform_is_rejected() -> None:
    # Arrange
    manager = AndroidStateManager(FakeTransport(), FIRE_OS)
    spec = AppStateSpec(app_id="other", identifiers={"linux": "demo"})

    # Act / Assert
    with pytest.raises(FleetError):
        manager.state_root(spec)


def test_snapshot_splits_tar_and_gzip_when_the_quirk_is_declared(tmp_path: Path) -> None:
    """toybox `tar -z` silently truncates on Fire OS; `tar` then `gzip` is
    the verified-clean path."""
    # Arrange
    destination = tmp_path / "capture.tar.gz"
    transport = FakeTransport(responses=_ok_responses("/sdcard/fleetctl/capture.tar.gz"))
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    manager.snapshot(SPEC, destination)

    # Assert
    issued = transport.commands()
    assert f"tar cf /sdcard/fleetctl/capture.tar -C /sdcard/Android/data/com.example.demo/files .demo && echo {DONE}" in issued
    assert f"gzip /sdcard/fleetctl/capture.tar && echo {DONE}" in issued
    assert not [command for command in issued if "tar czf" in command]


def test_snapshot_uses_single_step_tar_on_stock_android(tmp_path: Path) -> None:
    """The quirk is Amazon's, so a device without it must not pay the cost."""
    # Arrange
    destination = tmp_path / "capture.tar.gz"
    transport = FakeTransport(responses=_ok_responses("/sdcard/fleetctl/capture.tar.gz"))
    manager = AndroidStateManager(transport, STOCK)

    # Act
    manager.snapshot(SPEC, destination)

    # Assert
    issued = transport.commands()
    assert any(command.startswith("tar czf") for command in issued)
    assert not [command for command in issued if command.startswith("gzip /sdcard")]


def test_snapshot_trims_excluded_paths_on_device_first(tmp_path: Path) -> None:
    """Trimming before archiving keeps the archive small, rather than
    shipping caches and cleaning up afterwards."""
    # Arrange
    transport = FakeTransport(responses=_ok_responses("/sdcard/fleetctl/capture.tar.gz"))
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    issued = transport.commands()
    assert f"rm -rf {ROOT}/userdata/Thumbnails" in issued
    assert f"rm -rf {ROOT}/temp" in issued


def test_restore_replaces_members_and_extracts_flat(tmp_path: Path) -> None:
    # Arrange
    archive = tmp_path / "build.tar.gz"
    archive.write_bytes(b"x" * 1024)
    transport = FakeTransport(responses=_ok_responses("/sdcard/fleetctl/build.tar.gz"))
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    manager.restore(SPEC, archive)

    # Assert
    issued = transport.commands()
    assert f"rm -rf {ROOT}/addons" in issued
    assert f"rm -rf {ROOT}/userdata" in issued
    assert f"gzip -d /sdcard/fleetctl/build.tar.gz && echo {DONE}" in issued
    assert f"tar xf /sdcard/fleetctl/build.tar -C {ROOT} && echo {DONE}" in issued


def test_restore_refuses_when_the_device_lacks_headroom(tmp_path: Path) -> None:
    """At peak the device holds the archive, its decompressed form, and the
    extracted tree at once."""
    # Arrange
    archive = tmp_path / "build.tar.gz"
    archive.write_bytes(b"x" * 1_000_000)
    transport = FakeTransport(responses=_ok_responses("/sdcard/fleetctl/build.tar.gz"), free_space=1_500_000)
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act / Assert
    with pytest.raises(FleetError) as caught:
        manager.restore(SPEC, archive)
    assert "free space" in str(caught.value)


def test_restore_verifies_the_extracted_tree(tmp_path: Path) -> None:
    """`tar` exiting cleanly is not proof the payload arrived: a truncated
    archive extracts into a half-populated tree the app then rebuilds from."""
    # Arrange
    archive = tmp_path / "build.tar.gz"
    archive.write_bytes(b"x" * 1024)
    responses = _ok_responses("/sdcard/fleetctl/build.tar.gz")
    responses[f"ls -1 {ROOT}/userdata 2>/dev/null | wc -l"] = "0"
    transport = FakeTransport(responses=responses)
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act / Assert
    with pytest.raises(TransportError) as caught:
        manager.restore(SPEC, archive)
    assert "userdata" in str(caught.value)


def test_unpack_timeout_scales_with_archive_size(tmp_path: Path) -> None:
    """A flat timeout is how the predecessor silently truncated archives on
    slower devices."""
    # Arrange
    manager = AndroidStateManager(FakeTransport(), FIRE_OS)

    # Act
    small = manager._unpack_timeout(1024)
    large = manager._unpack_timeout(2_000_000_000)

    # Assert
    assert small == 180.0
    assert large > 180.0


def _execs_after(transport: FakeTransport, kind: str) -> list[str]:
    """RETURNS: list[str]: Commands issued after the last `kind` transfer — what a `finally` ran."""
    kinds = [call.kind for call in transport.calls]
    start = len(kinds) - kinds[::-1].index(kind)
    return [call.argument for call in transport.calls[start:] if call.kind == "exec"]


def test_snapshot_removes_the_staging_archive_when_the_pull_fails(tmp_path: Path) -> None:
    """A pull that died mid-stream left its archive on the device; fourteen of
    those filled a SHIELD's external storage."""
    # Arrange
    responses = _ok_responses("/sdcard/fleetctl/capture.tar.gz")
    del responses["/sdcard/fleetctl/capture.tar.gz"]
    transport = FakeTransport(responses=responses)
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    with pytest.raises(TransportError) as caught:
        manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    assert "no scripted content" in str(caught.value)
    assert transport.commands()[-1] == "rm -f /sdcard/fleetctl/capture.tar.gz /sdcard/fleetctl/capture.tar"


def test_snapshot_raises_and_removes_the_plain_tar_when_gzip_fails(tmp_path: Path) -> None:
    """With the disk full, `gzip` fails and leaves the plain `.tar` — 1.45GB of it."""
    # Arrange
    responses = _ok_responses("/sdcard/fleetctl/capture.tar.gz")
    responses[f"gzip /sdcard/fleetctl/capture.tar && echo {DONE}"] = "gzip: /sdcard/fleetctl/capture.tar.gz: No space left on device"
    transport = FakeTransport(responses=responses)
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    with pytest.raises(TransportError) as caught:
        manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    assert "No space left" in str(caught.value)
    assert not [call for call in transport.calls if call.kind == "get"]
    assert transport.commands()[-1] == "rm -f /sdcard/fleetctl/capture.tar.gz /sdcard/fleetctl/capture.tar"


def test_snapshot_does_not_compress_a_tar_that_failed(tmp_path: Path) -> None:
    """ADB reports no exit status, so a failed `tar` used to be noticed only at the pull."""
    # Arrange
    responses = _ok_responses("/sdcard/fleetctl/capture.tar.gz")
    responses[f"tar cf /sdcard/fleetctl/capture.tar -C /sdcard/Android/data/com.example.demo/files .demo && echo {DONE}"] = "tar: write error"
    transport = FakeTransport(responses=responses)
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    with pytest.raises(TransportError) as caught:
        manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    assert "tar failed" in str(caught.value)
    assert not [command for command in transport.commands() if command.startswith("gzip")]


def test_snapshot_refuses_before_archiving_when_the_device_lacks_space(tmp_path: Path) -> None:
    """Split gzip holds the plain tar and its compressed copy at once: 2x the tree."""
    # Arrange
    responses = _ok_responses("/sdcard/fleetctl/capture.tar.gz")
    responses[f"du -sk {ROOT}"] = f"1000000\t{ROOT}"
    transport = FakeTransport(responses=responses, free_space=1_500_000 * 1024)
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    with pytest.raises(FleetError) as caught:
        manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    assert "free space" in str(caught.value)
    assert not [command for command in transport.commands() if command.startswith(("tar", "gzip"))]


def test_snapshot_proceeds_when_the_tree_fits(tmp_path: Path) -> None:
    # Arrange
    responses = _ok_responses("/sdcard/fleetctl/capture.tar.gz")
    responses[f"du -sk {ROOT}"] = f"1000000\t{ROOT}"
    transport = FakeTransport(responses=responses, free_space=2_500_000 * 1024)
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    result = manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    assert result.read_text() == "archive-bytes"


def test_snapshot_removes_the_staging_archive_exactly_once_on_success(tmp_path: Path) -> None:
    # Arrange
    transport = FakeTransport(responses=_ok_responses("/sdcard/fleetctl/capture.tar.gz"))
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    assert _execs_after(transport, "get") == ["rm -f /sdcard/fleetctl/capture.tar.gz /sdcard/fleetctl/capture.tar"]


def test_a_failed_cleanup_does_not_mask_the_original_error(tmp_path: Path) -> None:
    # Arrange
    responses = _ok_responses("/sdcard/fleetctl/capture.tar.gz")
    del responses["/sdcard/fleetctl/capture.tar.gz"]
    del responses["rm -f /sdcard/fleetctl/capture.tar.gz /sdcard/fleetctl/capture.tar"]
    transport = FakeTransport(responses=responses, failures={"rm -f /sdcard/fleetctl/capture.tar.gz /sdcard/fleetctl/capture.tar": "device offline"})
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    with pytest.raises(TransportError) as caught:
        manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    assert "no scripted content" in str(caught.value)


def test_restore_removes_the_staged_archive_when_the_push_fails(tmp_path: Path) -> None:
    # Arrange
    archive = tmp_path / "build.tar.gz"
    archive.write_bytes(b"x" * 1024)
    transport = FakeTransport(responses=_ok_responses("/sdcard/fleetctl/build.tar.gz"), failures={"/sdcard/fleetctl/build.tar.gz": "connection reset"})
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    with pytest.raises(TransportError):
        manager.restore(SPEC, archive)

    # Assert
    assert _execs_after(transport, "put") == ["rm -f /sdcard/fleetctl/build.tar.gz /sdcard/fleetctl/build.tar"]


def test_restore_removes_the_unpacked_tar_when_extraction_fails(tmp_path: Path) -> None:
    # Arrange
    archive = tmp_path / "build.tar.gz"
    archive.write_bytes(b"x" * 1024)
    responses = _ok_responses("/sdcard/fleetctl/build.tar.gz")
    del responses[f"tar xf /sdcard/fleetctl/build.tar -C {ROOT} && echo {DONE}"]
    transport = FakeTransport(responses=responses)
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    with pytest.raises(TransportError):
        manager.restore(SPEC, archive)

    # Assert
    assert transport.commands()[-1] == "rm -f /sdcard/fleetctl/build.tar.gz /sdcard/fleetctl/build.tar"


@pytest.mark.parametrize("archive_name", ["capture.tar.gz", "build.tar.gz"])
def test_staging_is_cleared_before_free_space_is_measured(tmp_path: Path, archive_name: str) -> None:
    """A capture killed by a restart never reaches its `finally`. Its 1.2GB `.tar`
    stayed on a Fire Stick and failed every later deploy's space check by 30MB,
    so the leftover has to be gone before space is measured, not after."""
    # Arrange
    archive = tmp_path / archive_name
    archive.write_bytes(b"x" * 1_000_000)
    responses = _ok_responses(f"/sdcard/fleetctl/{archive_name}")
    responses[f"du -sk {ROOT}"] = f"1000000\t{ROOT}"
    transport = FakeTransport(responses=responses, free_space=1)
    manager = AndroidStateManager(transport, FIRE_OS)

    # Act
    with pytest.raises(FleetError) as caught:
        if archive_name.startswith("build"):
            manager.restore(SPEC, archive)
        else:
            manager.snapshot(SPEC, archive)

    # Assert
    assert "free space" in str(caught.value)
    assert CLEAR_STAGING in transport.commands()


def test_a_failed_decompression_leaves_the_old_profile_in_place(tmp_path: Path) -> None:
    """`gzip` reports a full disk on stdout and ADB returns no exit status.
    Unchecked, the restore went on to delete the only profile the device had."""
    # Arrange
    archive = tmp_path / "build.tar.gz"
    archive.write_bytes(b"x" * 1024)
    responses = _ok_responses("/sdcard/fleetctl/build.tar.gz")
    responses[f"gzip -d /sdcard/fleetctl/build.tar.gz && echo {DONE}"] = "gzip: write: No space left on device"
    transport = FakeTransport(responses=responses)

    # Act
    with pytest.raises(TransportError):
        AndroidStateManager(transport, FIRE_OS).restore(SPEC, archive)

    # Assert
    assert not [command for command in transport.commands() if command.startswith(f"rm -rf {ROOT}")]


@pytest.mark.parametrize("quirks", [FIRE_OS, STOCK], ids=["split-gzip", "single-step"])
def test_an_extraction_cut_short_is_an_error(tmp_path: Path, quirks: AndroidQuirks) -> None:
    # Arrange
    archive = tmp_path / "build.tar.gz"
    archive.write_bytes(b"x" * 1024)
    responses = {
        command: ("tar: write error: No space left on device" if command.startswith(("tar xf", "tar xzf")) else output)
        for command, output in _ok_responses("/sdcard/fleetctl/build.tar.gz").items()
    }

    # Act / Assert
    with pytest.raises(TransportError):
        AndroidStateManager(FakeTransport(responses=responses), quirks).restore(SPEC, archive)


STREAMING = AndroidQuirks(split_gzip=True, stream_archives=True)
STREAM_OUT = "tar cf - -C /sdcard/Android/data/com.example.demo/files .demo | gzip -1"
NEW, OLD = f"{ROOT}.fleetctl-new", f"{ROOT}.fleetctl-old"
STREAM_IN = f"gzip -dc | tar xf - -C {NEW}"
CLEAR = f"rm -rf {NEW} {OLD}"


def _swap(member: str) -> str:
    live, new, old = f"{ROOT}/{member}", f"{NEW}/{member}", f"{OLD}/{member}"
    return f"if [ -e {live} ]; then mv {live} {old}; fi && {{ mv {new} {live} || {{ mv {old} {live}; false; }}; }} && echo {DONE}"


def _build(tmp_path: Path) -> Path:
    archive = tmp_path / "build.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, content in {"addons/a.xml": b"<a/>", "userdata/b.xml": b"<bb/>"}.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    return archive


def _streaming_responses() -> dict[str, str]:
    return {
        **_ok_responses("/sdcard/fleetctl/build.tar.gz"),
        f"{CLEAR} && mkdir -p {NEW} {OLD} {ROOT}": "",
        CLEAR: "",
        STREAM_IN: "",
        f"find {NEW} -type f | wc -l": "2",
        f"stat -c %s {NEW}/userdata/b.xml": "5",
        f"ls -1 {NEW}/addons 2>/dev/null | wc -l": "1",
        f"ls -1 {NEW}/userdata 2>/dev/null | wc -l": "1",
        _swap("addons"): DONE,
        _swap("userdata"): DONE,
    }


def test_a_streamed_snapshot_stages_nothing_on_the_device(tmp_path: Path) -> None:
    """Tar, gzip and pull took 76s, 125s and 34s in turn on a Fire TV; piped, they overlap."""
    # Arrange
    transport = FakeTransport(responses={**_ok_responses("/sdcard/fleetctl/capture.tar.gz"), STREAM_OUT: "streamed-bytes"})
    manager = AndroidStateManager(transport, STREAMING)

    # Act
    result = manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    assert result.read_text() == "streamed-bytes"
    assert f"rm -rf {ROOT}/userdata/Thumbnails" in transport.commands()
    assert not [command for command in transport.commands() if command.startswith(("tar", "gzip"))]


def test_a_snapshot_whose_stream_fails_is_staged_instead(tmp_path: Path) -> None:
    # Arrange
    transport = FakeTransport(responses=_ok_responses("/sdcard/fleetctl/capture.tar.gz"), failures={STREAM_OUT: "ended early"})
    manager = AndroidStateManager(transport, STREAMING)

    # Act
    result = manager.snapshot(SPEC, tmp_path / "capture.tar.gz")

    # Assert
    assert result.read_text() == "archive-bytes"


def test_a_streamed_restore_swaps_in_a_tree_it_has_checked(tmp_path: Path) -> None:
    # Arrange
    transport = FakeTransport(responses=_streaming_responses())
    manager = AndroidStateManager(transport, STREAMING)

    # Act
    manager.restore(SPEC, _build(tmp_path))

    # Assert
    issued = [call.argument for call in transport.calls]
    assert issued.index(STREAM_IN) < issued.index(f"find {NEW} -type f | wc -l") < issued.index(_swap("addons"))
    assert _swap("userdata") in issued
    assert issued[-1] == CLEAR
    assert not [call for call in transport.calls if call.kind == "put"]
    assert f"rm -rf {ROOT}/addons" not in issued


@pytest.mark.parametrize(
    ("command", "answer"),
    [
        pytest.param(f"find {NEW} -type f | wc -l", "1", id="a-file-is-missing"),
        pytest.param(f"stat -c %s {NEW}/userdata/b.xml", "3", id="the-last-file-is-short"),
    ],
)
def test_a_stream_that_lost_its_tail_never_replaces_the_live_state(command: str, answer: str, tmp_path: Path) -> None:
    # Arrange
    transport = FakeTransport(responses={**_streaming_responses(), command: answer})
    manager = AndroidStateManager(transport, STREAMING)

    # Act
    manager.restore(SPEC, _build(tmp_path))

    # Assert
    issued = [call.argument for call in transport.calls]
    assert _swap("addons") not in issued
    assert f"tar xf /sdcard/fleetctl/build.tar -C {ROOT} && echo {DONE}" in issued


def test_a_restore_without_room_beside_the_live_state_is_staged_instead(tmp_path: Path) -> None:
    # Arrange
    archive = _build(tmp_path)
    transport = FakeTransport(responses=_streaming_responses(), free_space=archive.stat().st_size * 3)
    manager = AndroidStateManager(transport, STREAMING)

    # Act
    manager.restore(SPEC, archive)

    # Assert
    kinds = [call.kind for call in transport.calls]
    assert "write_archive" not in kinds
    assert "put" in kinds


def test_a_corrupt_build_is_refused_rather_than_sent_again(tmp_path: Path) -> None:
    # Arrange
    archive = _build(tmp_path)
    archive.write_bytes(archive.read_bytes()[: archive.stat().st_size // 2])
    # The recorded size is garbage once the end is missing, so allow any.
    transport = FakeTransport(responses=_streaming_responses(), free_space=0)
    manager = AndroidStateManager(transport, STREAMING)

    # Act
    with pytest.raises(FleetError, match="truncated or corrupt"):
        manager.restore(SPEC, archive)

    # Assert
    assert not [call for call in transport.calls if call.kind == "put"]
    assert _swap("addons") not in transport.commands()
