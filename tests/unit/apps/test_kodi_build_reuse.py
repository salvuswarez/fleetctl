"""When a build may stand in for the one about to be made, and when it must not.

Reusing the wrong build deploys the wrong profile and reports success, so most
of these are cases where it has to build again.
"""

from __future__ import annotations

import io
import itertools
import tarfile
from pathlib import Path
from typing import Any, Mapping

import pytest

from fleetctl.apps.kodi import fingerprint, steps
from fleetctl.apps.kodi.fingerprint import build_fingerprint
from fleetctl.apps.kodi.pack import KodiApp, profiles
from fleetctl.apps.kodi.transforms.settings import ApplySettings
from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.artifacts.store import LocalArtifactStore
from fleetctl.core.errors import ArtifactError
from fleetctl.core.operations.registry import OperationRegistry
from fleetctl.core.workflow.step import ProfileTransform, StepResult, TransformStepContext

FIRST = "captures/first.tar.gz"
SECOND = "captures/second.tar.gz"
SETTINGS = "addon_data/skin.example/settings.xml"
CHAIN: tuple[ProfileTransform, ...] = (ApplySettings(overrides={SETTINGS: {"startup.preload": "false"}}),)


class StubTransform:
    """A transform that is not a dataclass, so what it would do cannot be read off it."""

    name = "opaque"

    def apply(self, profile: Path, config: Mapping[str, Any]) -> list[str]:
        """RETURNS: list[str]: Nothing, having changed nothing."""
        return []


class Builder:
    """Runs the real build step against a local store, each time in a workspace of its own."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.store = LocalArtifactStore(root / "store")
        self._runs = itertools.count()

    def capture(self, wire: str) -> None:
        """Publish a one-addon capture whose content is its own name."""
        archive = self.root / "capture.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            member = tarfile.TarInfo(".kodi/addons/skin.example/addon.xml")
            member.size = len(wire)
            tar.addfile(member, io.BytesIO(wire.encode()))
        self.store.put(archive, ArtifactRef.parse(wire))

    def run(self, source: str = FIRST, profile: str = "gold", transforms: tuple[ProfileTransform, ...] = CHAIN, **config: Any) -> StepResult:
        """RETURNS: StepResult: What the build step reported."""
        workspace = self.root / f"ws-{next(self._runs)}"
        workspace.mkdir()
        return steps.build(
            TransformStepContext(
                transforms=transforms,
                artifacts=self.store,
                config={"source": source, "profile": profile, **config},
                handle=OperationRegistry().start("op-build", steps.BUILD.id),
                workspace=workspace,
            )
        )


@pytest.fixture
def builder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Builder:
    # Builds are named to the second, and these run faster than that.
    ticks = itertools.count()
    monkeypatch.setattr(steps, "_timestamp", lambda: f"20260101_{next(ticks):06d}")
    made = Builder(tmp_path)
    made.capture(FIRST)
    made.capture(SECOND)
    return made


def test_an_unchanged_build_is_reused_and_reported_the_same(builder: Builder) -> None:
    """A caller chains its deploy off the facts, so a reused build has to report what a new one would."""
    # Arrange
    built = builder.run()

    # Act
    again = builder.run()

    # Assert
    assert again.facts == built.facts
    assert again.artifacts == built.artifacts
    assert len(builder.store.list(steps.BUILDS)) == 1


def test_the_device_a_build_is_for_does_not_matter(builder: Builder) -> None:
    """Applying one capture to several devices is the case this exists for."""
    # Arrange
    built = builder.run(target_device="living-room")

    # Act
    again = builder.run(target_device="bedroom")

    # Assert
    assert again.facts["build"] == built.facts["build"]


@pytest.mark.parametrize(
    "changed",
    [
        {"source": SECOND},
        {"profile": "shield"},
        {"transforms": (ApplySettings(overrides={SETTINGS: {"startup.preload": "true"}}),)},
        {"transforms": ()},
        {"apply_settings": {"settings": {SETTINGS: {"startup.preload": "true"}}}},
    ],
    ids=["capture", "profile", "recipe", "chain", "config"],
)
def test_a_changed_input_builds_again(builder: Builder, changed: dict[str, Any]) -> None:
    # Arrange
    built = builder.run()

    # Act
    again = builder.run(**changed)

    # Assert
    assert again.facts["build"] != built.facts["build"]


@pytest.mark.parametrize("part", ["get_version", "_pack_digest"])
def test_changed_code_builds_again(builder: Builder, monkeypatch: pytest.MonkeyPatch, part: str) -> None:
    """The version moves only at a release, so a checkout's own changes have to count as well."""
    # Arrange
    built = builder.run()
    monkeypatch.setattr(fingerprint, part, lambda: "changed")

    # Act
    again = builder.run()

    # Assert
    assert again.facts["build"] != built.facts["build"]


def test_a_match_that_is_no_longer_the_newest_is_not_reused(builder: Builder) -> None:
    """A deploy that names no build takes the newest, which would be the second capture's."""
    # Arrange
    built = builder.run(FIRST)
    builder.run(SECOND)

    # Act
    again = builder.run(FIRST)

    # Assert
    assert again.facts["build"] != built.facts["build"]
    assert builder.store.latest(steps.BUILDS).wire == again.facts["build"]


def test_a_newer_build_for_other_hardware_does_not_prevent_reuse(builder: Builder) -> None:
    # Arrange
    built = builder.run(profile="gold")
    builder.run(profile="deck")

    # Act
    again = builder.run(profile="gold")

    # Assert
    assert again.facts["build"] == built.facts["build"]


def test_deleting_a_build_forces_a_new_one(builder: Builder) -> None:
    # Arrange
    built = builder.run()
    builder.store.delete(ArtifactRef.parse(built.facts["build"]))

    # Act
    again = builder.run()

    # Assert
    assert again.facts["build"] != built.facts["build"]


def test_a_build_with_an_unreadable_sidecar_is_not_reused(builder: Builder) -> None:
    # Arrange
    built = builder.run()
    ref = ArtifactRef.parse(built.facts["build"])
    (builder.root / "store" / ref.kind / ref.meta_name).write_text("{broken", encoding="utf-8")

    # Act
    again = builder.run()

    # Assert
    assert again.facts["build"] != built.facts["build"]


def test_a_store_that_cannot_be_listed_still_builds(builder: Builder, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reuse only saves time, so losing the listing must not cost the build."""

    # Arrange
    def _down(kind: str) -> list[Any]:
        raise ArtifactError("share is down")

    monkeypatch.setattr(builder.store, "list", _down)

    # Act
    built = builder.run()

    # Assert
    assert builder.store.exists(ArtifactRef.parse(built.facts["build"]))


def test_builds_whose_inputs_are_unknown_are_never_reused(builder: Builder) -> None:
    """Both record an empty fingerprint, and two unknowns are not a match."""
    # Arrange
    built = builder.run(transforms=(StubTransform(),))

    # Act
    again = builder.run(transforms=(StubTransform(),))

    # Assert
    assert again.facts["build"] != built.facts["build"]


@pytest.mark.parametrize("profile", profiles())
def test_every_shipped_profile_can_be_fingerprinted(profile: str) -> None:
    """One setting without a stable written form would turn reuse off for that profile without a word."""
    # Arrange
    app = KodiApp()

    # Act
    result = build_fingerprint(FIRST, profile, app.transforms_for(profile), {})

    # Assert
    assert len(result) == 64
