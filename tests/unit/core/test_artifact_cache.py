"""Tests for the local cache in front of a slow artifact store."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Mapping

import pytest

from fleetctl.core.artifacts.cache import CachingArtifactStore
from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.artifacts.store import ArtifactInfo, ArtifactStore, LocalArtifactStore
from fleetctl.core.errors import ArtifactError

BUILD = ArtifactRef(kind="builds", name="build_1.tar.gz")
OTHER = ArtifactRef(kind="builds", name="build_2.tar.gz")
ROOMY = 1024 * 1024


class _Share(LocalArtifactStore):
    """A real store that counts transfers, and can refuse or hold uploads."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.uploads: list[ArtifactRef] = []
        self.downloads: list[ArtifactRef] = []
        self.refuse = False
        self.gate = threading.Event()
        self.gate.set()
        self.started = threading.Event()

    def put(self, local_path: Path, ref: ArtifactRef, *, meta: Mapping[str, Any] | None = None) -> ArtifactInfo:
        self.started.set()
        assert self.gate.wait(10)
        self.uploads.append(ref)
        if self.refuse:
            raise ArtifactError("SMB socket was closed", ref=ref.wire)
        return super().put(local_path, ref, meta=meta)

    def get(self, ref: ArtifactRef, local_path: Path) -> Path:
        self.downloads.append(ref)
        return super().get(ref, local_path)


@pytest.fixture
def share(tmp_path: Path) -> _Share:
    return _Share(tmp_path / "share")


def _cache(share: _Share, tmp_path: Path, max_bytes: int = ROOMY) -> CachingArtifactStore:
    return CachingArtifactStore(share, tmp_path / "cache", max_bytes=max_bytes)


def _file(tmp_path: Path, content: bytes = b"profile", name: str = "work.tar.gz") -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


def test_the_cache_satisfies_the_store_protocol(share: _Share, tmp_path: Path) -> None:
    assert isinstance(_cache(share, tmp_path), ArtifactStore)


def test_a_build_just_stored_is_deployed_without_downloading_it(share: _Share, tmp_path: Path) -> None:
    """Every audited deploy spent 300-430s downloading a build the same process had uploaded minutes before."""
    # Arrange
    store = _cache(share, tmp_path)
    store.put(_file(tmp_path), BUILD)
    store.flush()

    # Act
    landed = store.get(BUILD, tmp_path / "deploy" / "build.tar.gz")

    # Assert
    assert landed.read_bytes() == b"profile"
    assert share.downloads == []


def test_put_does_not_wait_for_the_upload(share: _Share, tmp_path: Path) -> None:
    # Arrange
    share.gate.clear()
    store = _cache(share, tmp_path)

    # Act
    store.put(_file(tmp_path), BUILD, meta={"profile": "gold"})

    # Assert
    assert share.uploads == []
    assert store.exists(BUILD)
    assert store.latest("builds") == BUILD
    assert [info.meta["profile"] for info in store.list("builds")] == ["gold"]
    assert store.get(BUILD, tmp_path / "out.tar.gz").read_bytes() == b"profile"
    share.gate.set()
    store.flush()


def test_the_upload_lands_with_its_metadata_and_original_creation_time(share: _Share, tmp_path: Path) -> None:
    # Arrange
    store = _cache(share, tmp_path)

    # Act
    stored = store.put(_file(tmp_path), BUILD, meta={"profile": "gold"})
    store.flush()

    # Assert
    published = share.list("builds")[0]
    assert published.meta["profile"] == "gold"
    assert published.meta["created_at"] == stored.created_at
    assert len(store.list("builds")) == 1


def test_a_failed_upload_stays_listed_and_is_retried_by_the_next_put(share: _Share, tmp_path: Path) -> None:
    # Arrange
    share.refuse = True
    store = _cache(share, tmp_path)
    store.put(_file(tmp_path), BUILD)
    store.flush()
    listed_while_failed = [info.ref for info in store.list("builds")]
    share.refuse = False

    # Act
    store.put(_file(tmp_path, name="second.tar.gz"), OTHER)
    store.flush()

    # Assert
    assert listed_while_failed == [BUILD]
    assert share.exists(BUILD) and share.exists(OTHER)


def test_an_upload_a_restart_cut_short_is_finished_by_the_next_process(share: _Share, tmp_path: Path) -> None:
    # Arrange
    share.refuse = True
    interrupted = _cache(share, tmp_path)
    interrupted.put(_file(tmp_path), BUILD)
    interrupted.flush()
    share.refuse = False

    # Act
    restarted = _cache(share, tmp_path)
    found = restarted.exists(BUILD)
    restarted.flush()

    # Assert
    assert found
    assert share.exists(BUILD)


def test_a_first_download_is_kept_for_the_next_one(share: _Share, tmp_path: Path) -> None:
    """Deploying one build to several devices downloads it once."""
    # Arrange
    LocalArtifactStore.put(share, _file(tmp_path), BUILD)
    store = _cache(share, tmp_path)

    # Act
    store.get(BUILD, tmp_path / "first.tar.gz")
    store.get(BUILD, tmp_path / "second.tar.gz")

    # Assert
    assert share.downloads == [BUILD]
    assert (tmp_path / "second.tar.gz").read_bytes() == b"profile"


def test_a_copy_of_something_deleted_from_the_share_is_not_served(share: _Share, tmp_path: Path) -> None:
    # Arrange
    store = _cache(share, tmp_path)
    store.put(_file(tmp_path), BUILD)
    store.flush()
    LocalArtifactStore.delete(share, BUILD)

    # Act / Assert
    with pytest.raises(ArtifactError):
        store.get(BUILD, tmp_path / "out.tar.gz")


def test_delete_during_an_upload_leaves_it_in_neither_store(share: _Share, tmp_path: Path) -> None:
    """Deleting only the local copy would let the upload bring it back."""
    # Arrange
    share.gate.clear()
    store = _cache(share, tmp_path)
    store.put(_file(tmp_path), BUILD)
    assert share.started.wait(10)
    threading.Timer(0.1, share.gate.set).start()

    # Act
    store.delete(BUILD)

    # Assert
    assert not share.exists(BUILD)
    assert not store.exists(BUILD)
    assert store.list("builds") == []


def test_the_least_recently_stored_copy_is_evicted_first(share: _Share, tmp_path: Path) -> None:
    # Arrange
    store = _cache(share, tmp_path, max_bytes=10)
    store.put(_file(tmp_path, b"x" * 8, "one.tar.gz"), BUILD)
    store.flush()

    # Act
    store.put(_file(tmp_path, b"y" * 8, "two.tar.gz"), OTHER)
    store.flush()

    # Assert
    held = {path.name for path in (tmp_path / "cache" / "builds").glob("*.tar.gz")}
    assert held == {OTHER.name}
    assert share.exists(BUILD)


def test_an_unpublished_copy_is_never_evicted(share: _Share, tmp_path: Path) -> None:
    """Until the upload lands, the cached copy is the only one."""
    # Arrange
    share.refuse = True
    store = _cache(share, tmp_path, max_bytes=10)

    # Act
    store.put(_file(tmp_path, b"x" * 8, "one.tar.gz"), BUILD)
    store.put(_file(tmp_path, b"y" * 8, "two.tar.gz"), OTHER)
    store.flush()

    # Assert
    assert {path.name for path in (tmp_path / "cache" / "builds").glob("*.tar.gz")} == {BUILD.name, OTHER.name}


def test_an_artifact_too_big_to_cache_is_published_directly(share: _Share, tmp_path: Path) -> None:
    # Arrange
    store = _cache(share, tmp_path, max_bytes=3)

    # Act
    store.put(_file(tmp_path), BUILD)

    # Assert
    assert share.exists(BUILD)
    assert not (tmp_path / "cache" / "builds").exists()


def test_retrieving_over_an_earlier_retrieval_leaves_the_cached_copy_intact(share: _Share, tmp_path: Path) -> None:
    """Copies are hard links, so writing into one would rewrite the cache."""
    # Arrange
    store = _cache(share, tmp_path)
    store.put(_file(tmp_path, b"first"), BUILD)
    store.put(_file(tmp_path, b"second", "two.tar.gz"), OTHER)
    target = tmp_path / "out.tar.gz"

    # Act
    store.get(BUILD, target)
    store.get(OTHER, target)
    store.flush()

    # Assert
    assert target.read_bytes() == b"second"
    assert store.get(BUILD, tmp_path / "again.tar.gz").read_bytes() == b"first"
