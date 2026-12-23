"""The toolset an Android box without toybox needs, and where its binary comes from.

Android 5 ships a toolbox with no `nc`, `tar`, `md5sum` or `wc`, so a box
like a Fire OS 5.1.1 AFTS can neither receive an archive the way every other
device does nor unpack it. A pinned static busybox supplies all of them. The
binary is fetched once into a local cache and checked against its digest; the
transport installs it on a box that needs it.
"""

from __future__ import annotations

import hashlib
import http.client
import posixpath
import urllib.request
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Callable

import yaml

from fleetctl.core.errors import FleetError

_DATA_PACKAGE = "fleetctl.packs.android.data"
_DOWNLOAD_TIMEOUT_S = 60.0
_USER_AGENT = "fleetctl"


def _download(url: str) -> bytes:
    """RETURNS: bytes: The body at `url`."""
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(request, timeout=_DOWNLOAD_TIMEOUT_S) as response:  # noqa: S310 - a fixed, digest-pinned URL
        body: bytes = response.read()
    return body


@dataclass(frozen=True, slots=True)
class LegacyTools:
    """A pinned static busybox, for boxes whose own shell lacks the tools a transfer needs.

    **PARAMETERS:**
        `url` (str): Where the binary is downloaded from.  <br>
        `sha256` (str): Digest the download must match before it is used.  <br>
        `md5` (str): Digest the device computes to confirm its installed copy, since an Android 5 toolbox offers `md5` and nothing stronger.  <br>
        `remote_dir` (str): Device directory holding the binary and its applet links.  <br>
        `cache_dir` (Path): Local directory the download is cached in.  <br>
    """

    url: str
    sha256: str
    md5: str
    remote_dir: str
    cache_dir: Path

    @classmethod
    def load(cls, cache_dir: Path) -> LegacyTools:
        """Read the pinned toolset from `data/legacy_tools.yml`.

        **PARAMETERS:**
            `cache_dir` (Path): Local directory to cache the download in.  <br>

        **RETURNS:**
            `LegacyTools`: The pinned toolset.  <br>
        """
        data = yaml.safe_load(resources.files(_DATA_PACKAGE).joinpath("legacy_tools.yml").read_text(encoding="utf-8"))
        return cls(url=str(data["url"]), sha256=str(data["sha256"]), md5=str(data["md5"]), remote_dir=str(data["remote_dir"]), cache_dir=cache_dir)

    @property
    def remote_binary(self) -> str:
        """RETURNS: str: Device path of the binary itself."""
        return posixpath.join(self.remote_dir, "busybox")

    def fetch(self, download: Callable[[str], bytes] = _download) -> Path:
        """Return the cached binary, downloading it first if the cache lacks a good copy.

        **PARAMETERS:**
            `download` (Callable[[str], bytes]): Fetches a URL. Defaults to an HTTPS GET.  <br>

        **RETURNS:**
            `Path`: The local binary, matching `sha256`.  <br>

        **RAISES:**
            `FleetError`: If the download failed, or does not match the pinned digest. Nothing unverified is ever left in the cache.  <br>
        """
        cached = self.cache_dir / f"busybox-{self.sha256[:12]}"
        if cached.is_file() and hashlib.sha256(cached.read_bytes()).hexdigest() == self.sha256:
            return cached
        try:
            body = download(self.url)
        except (OSError, http.client.HTTPException) as exc:
            raise FleetError(f"Could not download busybox from {self.url}: {exc}") from exc
        actual = hashlib.sha256(body).hexdigest()
        if actual != self.sha256:
            raise FleetError(f"Downloaded busybox from {self.url} has sha256 {actual}, expected {self.sha256}; refusing to install it")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        partial = cached.with_suffix(".partial")
        partial.write_bytes(body)
        partial.replace(cached)
        return cached
