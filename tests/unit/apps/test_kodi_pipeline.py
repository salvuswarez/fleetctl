"""The capture -> build -> deploy pipeline, end to end without hardware.

The load-bearing assertion in this file is `test_the_app_pack_issues_no_tar_
command`: the Fire OS archive quirk appears in the commands sent to the
device, but `apps/kodi` never wrote one. That is decision 3 working.
"""

from __future__ import annotations

import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from fleetctl.apps.kodi import steps
from fleetctl.apps.kodi.spec import PROFILE_MEMBERS, state_spec
from fleetctl.apps.kodi.transforms.addons import PruneAddons
from fleetctl.apps.kodi.transforms.settings import ApplySettings
from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.artifacts.store import LocalArtifactStore
from fleetctl.core.effects import Effect
from fleetctl.core.errors import ArtifactError, FleetError
from fleetctl.core.inventory.device import Device
from fleetctl.core.inventory.store import DeviceStore
from fleetctl.core.observability.audit import ChainedAuditWriter, InMemoryAuditSink
from fleetctl.core.operations.registry import OperationRegistry
from fleetctl.core.state import AppStateSpec, StateManager
from fleetctl.core.transport.auditing import AuditingTransport
from fleetctl.core.transport.fake import FakeTransport
from fleetctl.core.workflow.step import DeviceStepContext, TransformStepContext
from fleetctl.packs.android.appmgr import AndroidAppManager
from fleetctl.packs.android.quirks import AndroidQuirks
from fleetctl.packs.android.state import AndroidStateManager

FIRE_OS = AndroidQuirks(split_gzip=True, push_via_netcat=True, verify_disable_user=True)
ROOT = "/sdcard/Android/data/org.xbmc.kodi/files/.kodi"
DONE = "__fleetctl_done__"
CLEAR_STAGING = "rm -rf /sdcard/fleetctl && mkdir -p /sdcard/fleetctl"


def _make_profile(root: Path) -> Path:
    """Build a small but realistic profile tree."""
    for addon in ("skin.example", "plugin.video.example", "script.module.dep", "plugin.video.unwanted"):
        (root / "addons" / addon).mkdir(parents=True)
        (root / "addons" / addon / "addon.xml").write_text("<addon/>", encoding="utf-8")
    (root / "userdata" / "addon_data" / "skin.example").mkdir(parents=True)
    (root / "userdata" / "addon_data" / "skin.example" / "settings.xml").write_text(
        '<settings version="2"><setting id="startup.preload">true</setting></settings>', encoding="utf-8"
    )
    (root / "userdata" / "Thumbnails").mkdir(parents=True)
    (root / "media").mkdir(parents=True)
    return root


@pytest.fixture
def store(tmp_path: Path) -> LocalArtifactStore:
    return LocalArtifactStore(tmp_path / "store")


@pytest.fixture
def capture_artifact(tmp_path: Path, store: LocalArtifactStore) -> ArtifactRef:
    """A published capture, wrapped in `.kodi/` the way a device produces it."""
    staging = tmp_path / "src"
    _make_profile(staging / ".kodi")
    archive = tmp_path / "capture.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(staging / ".kodi", arcname=".kodi")
    ref = ArtifactRef(kind=steps.CAPTURES, name="capture.tar.gz")
    store.put(archive, ref)
    return ref


def _transform_context(tmp_path: Path, store: LocalArtifactStore, config: dict[str, object]) -> TransformStepContext:
    registry = OperationRegistry()
    workspace = tmp_path / "ws-build"
    workspace.mkdir(exist_ok=True)
    return TransformStepContext(
        transforms=(
            PruneAddons(allow=["skin.example", "plugin.video.example"], allow_prefixes=("script.module.",)),
            ApplySettings(overrides={"addon_data/skin.example/settings.xml": {"startup.preload": "false"}}),
        ),
        artifacts=store,
        config=config,
        handle=registry.start("op-build", steps.BUILD.id),
        workspace=workspace,
    )


def _device_context(
    tmp_path: Path, store: LocalArtifactStore, transport: AuditingTransport, config: dict[str, object], name: str, state: StateManager | None = None
) -> DeviceStepContext:
    device = Device(id="stick-1", type="firetv", address="192.168.1.50", name="Living Room")
    inventory = DeviceStore(tmp_path / "devices.yml")
    inventory.save([device])
    registry = OperationRegistry()
    workspace = tmp_path / name
    workspace.mkdir(exist_ok=True)
    return DeviceStepContext(
        device=device,
        transport=transport,
        state=state if state is not None else AndroidStateManager(transport, FIRE_OS),
        apps=AndroidAppManager(transport, FIRE_OS),
        artifacts=store,
        inventory=inventory,
        config=config,
        handle=registry.start(f"op-{name}", steps.DEPLOY.id, device.id),
        workspace=workspace,
    )


def test_build_applies_every_transform_and_publishes_a_flat_archive(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    # Arrange
    context = _transform_context(tmp_path, store, {"source": capture_artifact.wire})

    # Act
    result = steps.build(context)

    # Assert
    ref = result.artifacts["build"]
    local = store.get(ref, tmp_path / "out.tar.gz")
    with tarfile.open(local, "r:gz") as archive:
        names = archive.getnames()
    assert "addons" in names
    assert not [name for name in names if name.startswith(".kodi")]
    assert not [name for name in names if "plugin.video.unwanted" in name]
    assert "addons/script.module.dep" in names


def test_build_refuses_to_guess_which_capture_to_use(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """The newest capture may be anyone's. Defaulting to it shipped whichever
    device was captured last to the whole fleet."""
    # Arrange
    context = _transform_context(tmp_path, store, {})

    # Act / Assert
    with pytest.raises(FleetError, match="No source capture"):
        steps.build(context)


def test_build_fails_clearly_when_the_named_capture_is_missing(tmp_path: Path, store: LocalArtifactStore) -> None:
    # Arrange
    context = _transform_context(tmp_path, store, {"source": "captures/absent.tar.gz"})

    # Act / Assert
    with pytest.raises(ArtifactError):
        steps.build(context)


def test_a_build_can_be_rebuilt_from_its_own_flat_output(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """A capture is wrapped; a build is flat. Accepting both avoids a special
    case that would otherwise bite on a rebuild."""
    # Arrange
    first = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire}))

    # Act
    second = steps.build(_transform_context(tmp_path, store, {"source": first.artifacts["build"].wire}))

    # Assert
    assert second.artifacts["build"].kind == steps.BUILDS


def test_deploy_hands_the_build_to_the_device_pack(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    # Arrange
    built = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire}))
    inner = FakeTransport(
        responses={
            CLEAR_STAGING: "",
            f"mkdir -p {ROOT}": "",
            f"ls -1 {ROOT}/addons 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/userdata 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/media 2>/dev/null | wc -l": "1",
        }
    )
    inner.responses = {**inner.responses, **{f"gzip -d /sdcard/fleetctl/{built.artifacts['build'].name} && echo {DONE}": DONE}}
    inner.responses = {**inner.responses, **{f"tar xf /sdcard/fleetctl/{built.artifacts['build'].name.removesuffix('.gz')} -C {ROOT} && echo {DONE}": DONE}}
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))
    context = _device_context(tmp_path, store, transport, {"build": built.artifacts["build"].wire}, "ws-deploy")

    # Act
    result = steps.deploy(context)

    # Assert
    assert built.artifacts["build"].wire in result.summary
    assert f"rm -rf {ROOT}/addons" in inner.commands()


def _deployable(build: ArtifactRef) -> dict[str, str]:
    """Every response a successful restore of `build` reads."""
    return {
        CLEAR_STAGING: "",
        f"mkdir -p {ROOT}": "",
        **{f"ls -1 {ROOT}/{member} 2>/dev/null | wc -l": "1" for member in ("addons", "userdata", "media")},
        f"gzip -d /sdcard/fleetctl/{build.name} && echo {DONE}": DONE,
        f"tar xf /sdcard/fleetctl/{build.name.removesuffix('.gz')} -C {ROOT} && echo {DONE}": DONE,
    }


def test_deploy_puts_the_devices_own_settings_back(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """A deploy started on one device has no workflow step after it to do this."""
    # Arrange
    build = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire})).artifacts["build"]
    remote = f"{ROOT}/userdata/addon_data/skin.example/settings.xml"
    inner = FakeTransport(responses={**_deployable(build), remote: '<settings version="2"><setting id="quality" default="true">0</setting></settings>'})
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))
    context = _device_context(tmp_path, store, transport, {"build": build.wire}, "ws-own")
    own = {"kodi": {"settings": {"addon_data/skin.example/settings.xml": {"quality": "1"}}}}
    context = replace(context, device=context.device.model_copy(update={"vars": own}))

    # Act
    result = steps.deploy(context)

    # Assert
    assert result.facts["device_changes"] == 1
    assert (context.workspace / "userdata_addon_data_skin.example_settings.xml").read_text(encoding="utf-8").count('<setting id="quality">1</setting>') == 1
    uploaded = next(i for i, call in enumerate(inner.calls) if (call.kind, call.argument) == ("put", remote))
    unpacked = next(i for i, call in enumerate(inner.calls) if call.argument.startswith("tar xf"))
    assert uploaded > unpacked


@pytest.mark.parametrize("own", [{"settings": {"guisettings.xml": "1"}}, {"settings": ["guisettings.xml"]}, {"display": {"resolution_index": "18"}}])
def test_deploy_refuses_malformed_device_settings_before_replacing_anything(
    tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef, own: dict[str, object]
) -> None:
    # Arrange
    build = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire})).artifacts["build"]
    inner = FakeTransport(responses=_deployable(build))
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))
    context = _device_context(tmp_path, store, transport, {"build": build.wire}, "ws-malformed")
    context = replace(context, device=context.device.model_copy(update={"vars": {"kodi": own}}))

    # Act / Assert
    with pytest.raises(FleetError):
        steps.deploy(context)
    assert not [command for command in inner.commands() if command.startswith(("rm -rf", "am force-stop"))]


def test_deploy_refuses_a_raw_capture(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """Deploy ships built profiles. A raw capture has had no transform run."""
    # Arrange
    transport = AuditingTransport(FakeTransport(), ChainedAuditWriter(InMemoryAuditSink()))
    context = _device_context(tmp_path, store, transport, {"build": capture_artifact.wire}, "ws-bad")

    # Act / Assert
    with pytest.raises(ArtifactError):
        steps.deploy(context)


def test_the_app_pack_issues_no_tar_command(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """Decision 3, asserted.

    The Fire OS split-gzip quirk shows up in what the device is sent, but
    `apps/kodi` never wrote a `tar` or a path — the device pack did, from its
    own quirk data. A Shield swapping in different quirks changes these
    commands without touching this app pack.
    """
    # Arrange
    built = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire}))
    name = built.artifacts["build"].name
    inner = FakeTransport(
        responses={
            f"gzip -d /sdcard/fleetctl/{name} && echo {DONE}": DONE,
            f"tar xf /sdcard/fleetctl/{name.removesuffix('.gz')} -C {ROOT} && echo {DONE}": DONE,
            CLEAR_STAGING: "",
            f"mkdir -p {ROOT}": "",
            f"ls -1 {ROOT}/addons 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/userdata 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/media 2>/dev/null | wc -l": "1",
        }
    )
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))
    context = _device_context(tmp_path, store, transport, {"build": built.artifacts["build"].wire}, "ws-seam")

    # Act
    steps.deploy(context)

    # Assert
    issued = inner.commands()
    assert any(command.startswith("gzip -d") for command in issued)
    assert any(command.startswith("tar xf") for command in issued)

    source = Path(steps.__file__).read_text(encoding="utf-8")
    assert "tar " not in source
    assert "/sdcard" not in source


def test_the_kodi_package_names_no_device_path() -> None:
    """A grep-level guard on the whole app pack, not just the steps module."""
    # Arrange
    package = Path(steps.__file__).parent

    # Act
    offenders = [
        f"{path.name}: {line.strip()}"
        for path in package.rglob("*.py")
        for line in path.read_text(encoding="utf-8").splitlines()
        if "/sdcard" in line.split("#", 1)[0]
    ]

    # Assert
    assert offenders == []


def test_capture_publishes_a_verified_artifact(tmp_path: Path, store: LocalArtifactStore) -> None:
    # Arrange
    staged = _make_profile(tmp_path / "live" / ".kodi")
    archive = tmp_path / "snap.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(staged, arcname=".kodi")

    class _Manager:
        platform = "android"

        def state_root(self, spec: object) -> str:
            return ROOT

        def snapshot(self, spec: object, destination: Path) -> Path:
            destination.write_bytes(archive.read_bytes())
            return destination

        def restore(self, spec: object, archive_path: Path) -> None:
            raise AssertionError("capture must not restore")

    transport = AuditingTransport(FakeTransport(), ChainedAuditWriter(InMemoryAuditSink()))
    context = _device_context(tmp_path, store, transport, {}, "ws-capture", state=_Manager())

    # Act
    result = steps.capture(context)

    # Assert
    ref = result.artifacts["capture"]
    assert ref.kind == steps.CAPTURES
    assert store.exists(ref)


def test_a_truncated_capture_is_rejected_rather_than_published(tmp_path: Path, store: LocalArtifactStore) -> None:
    """The predecessor published bad archives as if good; they surfaced much
    later on an unrelated device's deploy."""

    # Arrange
    class _Manager:
        platform = "android"

        def state_root(self, spec: object) -> str:
            return ROOT

        def snapshot(self, spec: object, destination: Path) -> Path:
            destination.write_bytes(b"\x1f\x8b\x08\x00 truncated nonsense")
            return destination

        def restore(self, spec: object, archive_path: Path) -> None:
            raise AssertionError("capture must not restore")

    transport = AuditingTransport(FakeTransport(), ChainedAuditWriter(InMemoryAuditSink()))
    context = _device_context(tmp_path, store, transport, {}, "ws-bad-capture", state=_Manager())

    # Act / Assert
    with pytest.raises(FleetError):
        steps.capture(context)
    assert store.list(steps.CAPTURES) == []


def test_the_state_spec_declares_kodis_members_and_exclusions() -> None:
    # Act
    spec = state_spec()

    # Assert
    assert spec.identifiers["android"] == "org.xbmc.kodi"
    assert spec.members == PROFILE_MEMBERS
    assert "userdata/Thumbnails" in spec.exclude
    assert "userdata/Database/Textures13.db" in spec.exclude


def test_deploy_refuses_a_build_shaped_for_other_hardware(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """`kodi-refresh` deploys the newest build to everything tagged `kodi`. A
    gold build carries ARM addon binaries, so reaching an x86 Steam Deck that
    way installs cleanly and then crashes on playback -- the failure this
    guard exists to make loud and early."""
    # Arrange
    built = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire, "profile": "gold"}))
    inner = FakeTransport()
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))
    config: dict[str, object] = {"build": built.artifacts["build"].wire, "profile": "deck"}
    context = _device_context(tmp_path, store, transport, config, "ws-mismatch")

    # Act / Assert
    with pytest.raises(FleetError, match="built with the 'gold' profile"):
        steps.deploy(context)
    # Refused before the profile was wiped, not part-way through restoring it.
    assert not inner.commands()


def test_deploy_allows_a_build_with_no_recorded_profile(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """A build with no recorded profile predates per-device profiles, so it can
    only have been made with the default -- the app was constructed with no
    arguments and no caller could name another recipe. It stays deployable to
    a device wanting the default, and is refused for any other."""
    # Arrange
    built = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire}))
    name = built.artifacts["build"].name
    inner = FakeTransport(
        responses={
            CLEAR_STAGING: "",
            f"mkdir -p {ROOT}": "",
            f"ls -1 {ROOT}/addons 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/userdata 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/media 2>/dev/null | wc -l": "1",
            f"gzip -d /sdcard/fleetctl/{name} && echo {DONE}": DONE,
            f"tar xf /sdcard/fleetctl/{name.removesuffix('.gz')} -C {ROOT} && echo {DONE}": DONE,
        }
    )
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))
    wire = built.artifacts["build"].wire

    # Act
    result = steps.deploy(_device_context(tmp_path, store, transport, {"build": wire, "profile": "gold"}, "ws-legacy"))

    # Assert
    assert wire in result.summary
    with pytest.raises(FleetError, match="built with the 'gold' profile"):
        steps.deploy(_device_context(tmp_path, store, transport, {"build": wire, "profile": "deck"}, "ws-legacy-deck"))


def test_deploy_refuses_a_deck_build_on_a_fire_stick(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """The guard is symmetric. It first protected only the Deck, because a
    Fire Stick resolved to no profile and so had nothing to disagree with --
    a deck build would have carried that Deck's keymap and SD-card sources
    onto every stick."""
    # Arrange
    built = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire, "profile": "deck"}))
    inner = FakeTransport()
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))
    config: dict[str, object] = {"build": built.artifacts["build"].wire, "profile": "gold"}

    # Act / Assert
    with pytest.raises(FleetError, match="built with the 'deck' profile"):
        steps.deploy(_device_context(tmp_path, store, transport, config, "ws-deck-on-stick"))
    assert not inner.commands()


def test_deploy_without_a_named_build_picks_one_for_this_device(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """A workflow that names no build deploys to a mixed fleet, so "newest
    overall" is wrong: publishing a deck build after a gold one would send it
    to every Fire Stick. This is the real `kodi-refresh` hazard."""
    # Arrange
    built = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire, "profile": "gold"}))
    payload = store.get(built.artifacts["build"], tmp_path / "payload.tar.gz")
    # Dropped once its payload is in hand. `build` names artifacts by current
    # timestamp, so it outsorts both fixed-date fixtures below on name — and
    # `list` breaks a `created_at` tie by name, which all three hit whenever
    # the three writes land in the same second. Leaving it published made this
    # test fail roughly one run in five.
    store.delete(built.artifacts["build"])
    # Published by hand so the deck build sorts ahead of the gold one; two
    # `steps.build` calls in the same second would collide on the timestamp.
    gold_ref = ArtifactRef(kind=steps.BUILDS, name="build_20260101_000000.tar.gz")
    deck_ref = ArtifactRef(kind=steps.BUILDS, name="build_20260102_000000.tar.gz")
    store.put(payload, gold_ref, meta={"app": "kodi", "profile": "gold"})
    store.put(payload, deck_ref, meta={"app": "kodi", "profile": "deck"})
    assert store.list("builds")[0].ref.name == deck_ref.name, "the deck build must be the newest"

    name = gold_ref.name
    inner = FakeTransport(
        responses={
            CLEAR_STAGING: "",
            f"mkdir -p {ROOT}": "",
            f"ls -1 {ROOT}/addons 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/userdata 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/media 2>/dev/null | wc -l": "1",
            f"gzip -d /sdcard/fleetctl/{name} && echo {DONE}": DONE,
            f"tar xf /sdcard/fleetctl/{name.removesuffix('.gz')} -C {ROOT} && echo {DONE}": DONE,
        }
    )
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))

    # Act
    result = steps.deploy(_device_context(tmp_path, store, transport, {"profile": "gold"}, "ws-pick"))

    # Assert
    assert gold_ref.wire in result.summary
    assert deck_ref.name not in result.summary


def test_a_build_names_itself_in_its_facts(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """Facts are what an operation snapshot carries, so they are how a caller
    chaining build -> deploy learns exactly which build to send."""
    # Arrange
    context = _transform_context(tmp_path, store, {"source": capture_artifact.wire})

    # Act
    result = steps.build(context)

    # Assert
    assert result.facts["build"] == result.artifacts["build"].wire


def _two_profile_store(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> tuple[ArtifactRef, ArtifactRef]:
    """RETURNS: tuple: A shield build and a NEWER gold build, both made from one payload."""
    built = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire}))
    payload = store.get(built.artifacts["build"], tmp_path / "payload.tar.gz")
    store.delete(built.artifacts["build"])  # timestamp-named; would outsort the fixed-date fixtures below
    shield_ref = ArtifactRef(kind=steps.BUILDS, name="build_20260101_000000.tar.gz")
    gold_ref = ArtifactRef(kind=steps.BUILDS, name="build_20260102_000000.tar.gz")
    store.put(payload, shield_ref, meta={"app": "kodi", "profile": "shield", "source": "captures/shield_1.tar.gz"})
    store.put(payload, gold_ref, meta={"app": "kodi", "profile": "gold", "source": "captures/stick_1.tar.gz"})
    return shield_ref, gold_ref


def _restoring_transport(ref: ArtifactRef) -> AuditingTransport:
    """RETURNS: AuditingTransport: A device scripted to accept a restore of `ref`."""
    name = ref.name
    inner = FakeTransport(
        responses={
            CLEAR_STAGING: "",
            f"mkdir -p {ROOT}": "",
            f"ls -1 {ROOT}/addons 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/userdata 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/media 2>/dev/null | wc -l": "1",
            f"gzip -d /sdcard/fleetctl/{name} && echo {DONE}": DONE,
            f"tar xf /sdcard/fleetctl/{name.removesuffix('.gz')} -C {ROOT} && echo {DONE}": DONE,
        }
    )
    return AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))


def test_deploy_logs_the_build_it_chose_and_the_newer_one_it_passed_over(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """The failure this exists for: a Shield given its own day-old build while a
    newer gold build sat beside it, and the operation read as a plain success."""
    # Arrange
    shield_ref, gold_ref = _two_profile_store(tmp_path, store, capture_artifact)
    transport = _restoring_transport(shield_ref)
    registry = OperationRegistry()
    context = replace(_device_context(tmp_path, store, transport, {"profile": "shield"}, "ws-log"), handle=registry.start("op-log", steps.DEPLOY.id, "stick-1"))

    # Act
    steps.deploy(context)

    # Assert
    operation = registry.get("op-log")
    assert operation is not None
    logged = " | ".join(entry["message"] for entry in operation.logs)
    assert f"using {shield_ref.wire}, the newest 'shield' build, made from captures/shield_1.tar.gz" in logged
    assert f"Passed over newer builds shaped for other hardware: {gold_ref.wire} (gold)" in logged


def test_deploy_of_a_named_build_logs_no_choice(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """Naming a build is a decision already made; there is nothing to explain."""
    # Arrange
    shield_ref, _ = _two_profile_store(tmp_path, store, capture_artifact)
    transport = _restoring_transport(shield_ref)
    registry = OperationRegistry()
    config: dict[str, object] = {"profile": "shield", "build": shield_ref.wire}
    context = replace(_device_context(tmp_path, store, transport, config, "ws-named"), handle=registry.start("op-named", steps.DEPLOY.id, "stick-1"))

    # Act
    steps.deploy(context)

    # Assert
    operation = registry.get("op-named")
    assert operation is not None
    assert not [entry for entry in operation.logs if "Passed over" in entry["message"] or "No build named" in entry["message"]]


def test_deploy_says_what_to_build_when_nothing_matches(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """Refusing is right, but it has to name the way out."""
    # Arrange
    steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire, "profile": "gold"}))
    transport = AuditingTransport(FakeTransport(), ChainedAuditWriter(InMemoryAuditSink()))

    # Act / Assert
    with pytest.raises(FleetError, match="No build with the 'deck' profile"):
        steps.deploy(_device_context(tmp_path, store, transport, {"profile": "deck"}, "ws-none"))


def _arm_capture(tmp_path: Path, store: LocalArtifactStore) -> ArtifactRef:
    """RETURNS: ArtifactRef: A published capture carrying a 32-bit ARM binary addon."""
    staging = tmp_path / "arm-src"
    profile = _make_profile(staging / ".kodi")
    header = bytearray(b"\x7fELF" + b"\x00" * 16)
    header[18:20] = (0x28).to_bytes(2, "little")
    (profile / "addons" / "script.module.dep" / "dep.so").write_bytes(bytes(header))

    archive = tmp_path / "arm-capture.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(profile, arcname=".kodi")
    ref = ArtifactRef(kind=steps.CAPTURES, name="arm-capture.tar.gz")
    store.put(archive, ref)
    return ref


def test_build_records_the_architectures_it_packed(tmp_path: Path, store: LocalArtifactStore) -> None:
    """Recorded at build because the profile is already extracted there, and
    because a recipe name cannot describe what the binaries actually are."""
    # Arrange
    capture = _arm_capture(tmp_path, store)

    # Act
    built = steps.build(_transform_context(tmp_path, store, {"source": capture.wire, "profile": "gold"}))

    # Assert
    assert built.facts["machines"] == "arm"


def test_deploy_refuses_a_build_the_device_cannot_execute(tmp_path: Path, store: LocalArtifactStore) -> None:
    """The gap the profile guard cannot close: a Shield and a Fire Stick both
    resolve to `gold`, so the names match while the machine code does not."""
    # Arrange
    capture = _arm_capture(tmp_path, store)
    built = steps.build(_transform_context(tmp_path, store, {"source": capture.wire, "profile": "gold"}))
    inner = FakeTransport()
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))
    config: dict[str, object] = {"build": built.artifacts["build"].wire, "profile": "gold", "runtime_abis": "arm64-v8a"}

    # Act / Assert
    with pytest.raises(FleetError, match="carries arm binary addons"):
        steps.deploy(_device_context(tmp_path, store, transport, config, "ws-abi"))

    # Refused before the existing profile was wiped.
    assert not inner.commands()


def test_deploy_allows_a_build_whose_architecture_the_device_covers(tmp_path: Path, store: LocalArtifactStore) -> None:
    """A 64-bit device that still runs 32-bit binaries takes the build."""
    # Arrange
    capture = _arm_capture(tmp_path, store)
    built = steps.build(_transform_context(tmp_path, store, {"source": capture.wire, "profile": "gold"}))
    name = built.artifacts["build"].name
    inner = FakeTransport(
        responses={
            CLEAR_STAGING: "",
            f"mkdir -p {ROOT}": "",
            f"ls -1 {ROOT}/addons 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/userdata 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/media 2>/dev/null | wc -l": "1",
            f"gzip -d /sdcard/fleetctl/{name} && echo {DONE}": DONE,
            f"tar xf /sdcard/fleetctl/{name.removesuffix('.gz')} -C {ROOT} && echo {DONE}": DONE,
        }
    )
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))
    config: dict[str, object] = {"build": built.artifacts["build"].wire, "profile": "gold", "runtime_abis": "arm64-v8a,armeabi-v7a,armeabi"}

    # Act
    result = steps.deploy(_device_context(tmp_path, store, transport, config, "ws-abi-ok"))

    # Assert
    assert built.artifacts["build"].wire in result.summary


def test_deploy_gives_no_verdict_when_the_kodi_abi_is_unknown(tmp_path: Path, store: LocalArtifactStore) -> None:
    """Blocking on an unverifiable claim would stop working deploys — every
    device whose Kodi ABI is not yet known."""
    # Arrange
    capture = _arm_capture(tmp_path, store)
    built = steps.build(_transform_context(tmp_path, store, {"source": capture.wire, "profile": "gold"}))
    name = built.artifacts["build"].name
    inner = FakeTransport(
        responses={
            CLEAR_STAGING: "",
            f"mkdir -p {ROOT}": "",
            f"ls -1 {ROOT}/addons 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/userdata 2>/dev/null | wc -l": "1",
            f"ls -1 {ROOT}/media 2>/dev/null | wc -l": "1",
            f"gzip -d /sdcard/fleetctl/{name} && echo {DONE}": DONE,
            f"tar xf /sdcard/fleetctl/{name.removesuffix('.gz')} -C {ROOT} && echo {DONE}": DONE,
        }
    )
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))

    # Act
    result = steps.deploy(_device_context(tmp_path, store, transport, {"build": built.artifacts["build"].wire, "profile": "gold"}, "ws-abi-unknown"))

    # Assert
    assert built.artifacts["build"].wire in result.summary


@pytest.mark.parametrize("entry", ["/sdcard/DCIM", "../other.app", "userdata/../../x", "", ".", "userdata//x", 7])
def test_a_capture_exclusion_outside_the_profile_is_refused(entry: object) -> None:
    """Every exclusion becomes an `rm -rf` on the live device, and joining an
    absolute path drops the profile root it was joined to."""
    # Act / Assert
    with pytest.raises(FleetError, match="capture_exclude"):
        steps.state_spec_for({"capture_exclude": [entry]})


def test_a_capture_exclusion_inside_the_profile_is_honoured() -> None:
    # Act / Assert
    assert steps.state_spec_for({"capture_exclude": ["userdata/Thumbnails"]}).exclude == ("userdata/Thumbnails",)


def test_capture_is_declared_destructive() -> None:
    """It deletes caches from the live profile, so approval must see it."""
    # Act / Assert
    assert steps.CAPTURE.effect is Effect.DESTRUCTIVE


def test_deploy_stops_kodi_before_replacing_its_profile(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    """Kodi writes its in-memory settings back on exit, undoing the deploy."""
    # Arrange
    built = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire})).artifacts["build"]
    order: list[str] = []

    class _Apps(AndroidAppManager):
        def stop(self, identifier: str) -> None:
            order.append(f"stop {identifier}")

    class _State(AndroidStateManager):
        def restore(self, spec: AppStateSpec, archive: Path) -> None:
            order.append("restore")

    transport = AuditingTransport(FakeTransport(), ChainedAuditWriter(InMemoryAuditSink()))
    context = _device_context(tmp_path, store, transport, {"build": built.wire}, "ws-stop", state=_State(transport, FIRE_OS))

    # Act
    steps.deploy(replace(context, apps=_Apps(transport, FIRE_OS)))

    # Assert
    assert order[:2] == ["stop org.xbmc.kodi", "restore"]


def test_deploy_refuses_a_build_that_cannot_say_what_it_was_made_for(tmp_path: Path, store: LocalArtifactStore, capture_artifact: ArtifactRef) -> None:
    # Arrange
    built = steps.build(_transform_context(tmp_path, store, {"source": capture_artifact.wire})).artifacts["build"]
    next((tmp_path / "store" / "builds").glob("*.meta.json")).write_text("{trunc", encoding="utf-8")
    inner = FakeTransport()
    transport = AuditingTransport(inner, ChainedAuditWriter(InMemoryAuditSink()))

    # Act / Assert
    with pytest.raises(FleetError, match="Could not read what"):
        steps.deploy(_device_context(tmp_path, store, transport, {"build": built.wire, "profile": "gold"}, "ws-meta"))
    assert not [call for call in inner.calls if call.kind == "put"]
