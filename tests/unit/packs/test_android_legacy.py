"""Tests for the pinned busybox a toybox-less Android box is given. No network: downloads are stubbed."""

from __future__ import annotations

import hashlib
from pathlib import Path
from urllib.error import URLError

import pytest

from fleetctl.core.errors import FleetError
from fleetctl.packs.android.legacy import LegacyTools

_BODY = b"static busybox stand-in"


def _tools(tmp_path: Path, body: bytes = _BODY) -> LegacyTools:
    return LegacyTools(
        url="https://example.com/busybox",
        sha256=hashlib.sha256(body).hexdigest(),
        md5=hashlib.md5(body).hexdigest(),
        remote_dir="/data/local/tmp/fleetctl-bin",
        cache_dir=tmp_path / "tools",
    )


def test_the_shipped_pin_names_a_url_and_both_digests() -> None:
    # Act
    tools = LegacyTools.load(Path("unused"))

    # Assert
    assert tools.url.startswith("https://")
    assert len(tools.sha256) == 64 and len(tools.md5) == 32
    assert tools.remote_binary == f"{tools.remote_dir}/busybox"


def test_a_download_matching_the_pin_is_cached_and_returned(tmp_path: Path) -> None:
    # Arrange
    tools = _tools(tmp_path)
    fetched: list[str] = []

    def download(url: str) -> bytes:
        fetched.append(url)
        return _BODY

    # Act
    path = tools.fetch(download)

    # Assert
    assert path.read_bytes() == _BODY
    assert fetched == ["https://example.com/busybox"]


def test_a_good_cached_copy_is_used_without_downloading(tmp_path: Path) -> None:
    # Arrange
    tools = _tools(tmp_path)
    tools.fetch(lambda url: _BODY)

    def refuse(url: str) -> bytes:
        raise AssertionError("the cache should have been used")

    # Act
    path = tools.fetch(refuse)

    # Assert
    assert path.read_bytes() == _BODY


def test_a_download_that_does_not_match_the_pin_is_refused_and_not_cached(tmp_path: Path) -> None:
    """The binary runs on the device: anything other than the pinned build must never get that far."""
    # Arrange
    tools = _tools(tmp_path)

    # Act / Assert
    with pytest.raises(FleetError, match="refusing to install it"):
        tools.fetch(lambda url: b"something else")
    assert list(tools.cache_dir.glob("busybox-*")) == []


def test_a_failed_download_is_reported_as_the_projects_own_error(tmp_path: Path) -> None:
    """A scan continues past a `FleetError` on one box. A bare `URLError`
    ended it, and every device after that box went unrecorded."""

    # Arrange
    def offline(url: str) -> bytes:
        raise URLError("no route to host")

    # Act / Assert
    with pytest.raises(FleetError, match="Could not download busybox"):
        _tools(tmp_path).fetch(offline)
