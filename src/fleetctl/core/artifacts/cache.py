"""An artifact store decorator that keeps recent artifacts on local disk."""

from __future__ import annotations

import logging
import os
import shutil
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any, Mapping

from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.artifacts.store import UPLOADING, ArtifactInfo, ArtifactStore, LocalArtifactStore
from fleetctl.core.errors import ArtifactError

LOGGER = logging.getLogger(__name__)

_PENDING_DIR = ".pending"
# Space to leave free beyond an artifact's own size, so the cache never
# competes with the workspaces a build extracts into on the same disk.
_FREE_MULTIPLE = 4


class CachingArtifactStore:
    """Serves artifacts from local disk, and publishes new ones in the background.

    Every deploy audited on the fleet spent 300-430 seconds downloading a build
    from a router-hosted share before touching the device, usually a build the
    same process had uploaded minutes earlier. A build did the same for its
    capture.

    `put` returns once the artifact is on local disk; the upload follows on one
    background thread. Until it lands, the artifact is listed and served from
    here. An upload that fails, or that a restart cuts short, is retried on the
    next `put` or the next start, so it is never evicted before it is on the
    share.

    Assumes a name is written once, which holds for timestamped and versioned
    names: a cached copy is trusted as long as the inner store still has `ref`.

    **PARAMETERS:**
        `inner` (ArtifactStore): The store of record.  <br>
        `root` (Path): Directory for cached copies. On the same filesystem as the workspaces, copies are hard links and cost nothing.  <br>
        `max_bytes` (int): Size to keep the cache under. Unpublished artifacts may exceed it.  <br>
    """

    def __init__(self, inner: ArtifactStore, root: Path, *, max_bytes: int) -> None:
        self._inner = inner
        self._root = root
        self._local = LocalArtifactStore(root, link=True)
        self._max_bytes = max_bytes
        # One at a time: the share is a small router that runs out of handles
        # when several transfers compete.
        self._uploads = ThreadPoolExecutor(max_workers=1, thread_name_prefix="artifact-upload")
        self._lock = threading.RLock()
        self._pending: dict[ArtifactRef, Future[None]] = {}
        self._resumed = False

    def put(self, local_path: Path, ref: ArtifactRef, *, meta: Mapping[str, Any] | None = None) -> ArtifactInfo:
        """Keep `local_path` locally and publish it in the background.

        Falls back to publishing in the foreground when there is no room for a copy.

        **RETURNS:**
            `ArtifactInfo`: Description of what was stored.  <br>

        **RAISES:**
            `ArtifactError`: If `local_path` is missing, or could be stored neither here nor in the inner store.  <br>
        """
        self._resume()
        if not local_path.is_file():
            raise ArtifactError(f"No such file to store: {local_path}", ref=ref.wire)
        if not self._has_room(local_path.stat().st_size):
            return self._inner.put(local_path, ref, meta=meta)
        try:
            info = self._local.put(local_path, ref, meta=meta)
            marker = self._marker(ref)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        except (ArtifactError, OSError) as exc:
            LOGGER.warning("Could not cache %s, publishing it directly: %s", ref.wire, exc)
            return self._inner.put(local_path, ref, meta=meta)
        self._submit(ref)
        self._evict()
        return info

    def get(self, ref: ArtifactRef, local_path: Path) -> Path:
        """Retrieve `ref`, from local disk when a copy is there.

        **RETURNS:**
            `Path`: `local_path`.  <br>

        **RAISES:**
            `ArtifactError`: If `ref` is in neither store, or the download failed.  <br>
        """
        self._resume()
        if self._local.exists(ref) and (self._is_pending(ref) or self._inner.exists(ref)):
            # Evicted since it was checked is the only ordinary failure here.
            with suppress(ArtifactError):
                self._local.get(ref, local_path)
                with suppress(OSError):
                    os.utime(self._root / ref.kind / ref.name)
                LOGGER.info("Using the local copy of %s", ref.wire)
                return local_path
        self._inner.get(ref, local_path)
        if self._has_room(local_path.stat().st_size):
            try:
                self._local.put(local_path, ref)
                self._evict()
            except ArtifactError as exc:
                LOGGER.warning("Could not cache %s: %s", ref.wire, exc)
        return local_path

    def list(self, kind: str) -> list[ArtifactInfo]:
        """List everything under `kind`, newest first, including what is still being published.

        **RETURNS:**
            `list[ArtifactInfo]`: Descriptions, newest first.  <br>

        **RAISES:**
            `ArtifactError`: If the inner store could not be listed.  <br>
        """
        self._resume()
        # Before the inner listing: an upload finishing in between would
        # otherwise be in neither answer.
        with self._lock:
            pending = {ref for ref in self._pending if ref.kind == kind}
        unpublished = [info for info in self._local.list(kind) if info.ref in pending] if pending else []
        found = self._inner.list(kind)
        published = {info.ref for info in found}
        found.extend(info for info in unpublished if info.ref not in published)
        return sorted(found, key=lambda info: (info.created_at, info.ref.name), reverse=True)

    def exists(self, ref: ArtifactRef) -> bool:
        """RETURNS: bool: Whether `ref` is published, or waiting to be."""
        self._resume()
        return self._is_pending(ref) or self._inner.exists(ref)

    def delete(self, ref: ArtifactRef) -> None:
        """Remove `ref` from both stores, waiting out an upload of it already under way.

        **RAISES:**
            `ArtifactError`: If it is still in either store afterwards.  <br>
        """
        self._resume()
        with self._lock:
            upload = self._pending.pop(ref, None)
            self._marker(ref).unlink(missing_ok=True)
        if upload is not None and not upload.cancel():
            upload.exception()
        self._local.delete(ref)
        self._inner.delete(ref)

    def latest(self, kind: str) -> ArtifactRef:
        """Resolve the newest artifact under `kind`.

        **RETURNS:**
            `ArtifactRef`: The newest artifact, published or not.  <br>

        **RAISES:**
            `ArtifactError`: If `kind` holds nothing.  <br>
        """
        found = self.list(kind)
        if not found:
            raise ArtifactError(f"No artifacts of kind {kind!r}", ref=kind)
        return found[0].ref

    def flush(self) -> None:
        """Block until every upload queued so far has finished or failed."""
        with self._lock:
            uploads = list(self._pending.values())
        for upload in uploads:
            upload.exception()

    def _submit(self, ref: ArtifactRef) -> None:
        """Queue `ref`, and anything whose last attempt failed."""
        with self._lock:
            failed = [other for other, upload in self._pending.items() if other != ref and upload.done()]
            for each in (*failed, ref):
                self._pending[each] = self._uploads.submit(self._publish, each)

    def _publish(self, ref: ArtifactRef) -> None:
        """Upload one artifact, clearing its marker once it is on the share. Failures are logged, not raised: nobody is waiting."""
        marker = self._marker(ref)
        if not marker.exists():
            # Deleted, or published meanwhile by another store on this directory.
            self._settle(ref)
            return
        try:
            info = next((item for item in self._local.list(ref.kind) if item.ref == ref), None)
            if info is None:
                raise ArtifactError(f"The local copy of {ref.wire} is gone", ref=ref.wire)
            # Carries `created_at`, so the share records when the artifact was
            # made rather than when its upload got a turn.
            self._inner.put(self._root / ref.kind / ref.name, ref, meta=info.meta)
        except Exception as exc:  # noqa: BLE001 - kept for a later attempt, whatever went wrong
            LOGGER.error("Could not publish %s; it is kept locally and will be retried: %s", ref.wire, exc, exc_info=True)
            return
        self._settle(ref)
        LOGGER.info("Published %s", ref.wire)
        self._evict()

    def _settle(self, ref: ArtifactRef) -> None:
        """Forget a finished upload, unless the same name was stored again meanwhile and still has its own to come."""
        with self._lock:
            upload = self._pending.get(ref)
            if upload is not None and upload.running():
                del self._pending[ref]
                self._marker(ref).unlink(missing_ok=True)

    def _resume(self) -> None:
        """Queue what an earlier process did not finish publishing. On first use, so building a store starts no work."""
        with self._lock:
            if self._resumed:
                return
            self._resumed = True
            for marker in sorted((self._root / _PENDING_DIR).glob("*/*")):
                ref = ArtifactRef(kind=marker.parent.name, name=marker.name)
                if self._local.exists(ref):
                    self._pending[ref] = self._uploads.submit(self._publish, ref)
                else:
                    marker.unlink(missing_ok=True)

    def _is_pending(self, ref: ArtifactRef) -> bool:
        with self._lock:
            return ref in self._pending

    def _marker(self, ref: ArtifactRef) -> Path:
        return self._root / _PENDING_DIR / ref.kind / ref.name

    def _has_room(self, size: int) -> bool:
        """RETURNS: bool: Whether an artifact of `size` belongs in the cache and fits on the disk."""
        if size > self._max_bytes:
            return False
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            return shutil.disk_usage(self._root).free > size * _FREE_MULTIPLE
        except OSError:
            return False

    def _evict(self) -> None:
        """Drop the least recently used published copies until the cache fits."""
        with self._lock:
            held: list[tuple[float, int, ArtifactRef]] = []
            for path in self._root.glob("*/*"):
                if path.parent.name == _PENDING_DIR or path.name.endswith((".meta.json", UPLOADING)):
                    continue
                with suppress(OSError):
                    stat = path.stat()
                    held.append((stat.st_mtime, stat.st_size, ArtifactRef(kind=path.parent.name, name=path.name)))
            excess = sum(size for _, size, _ in held) - self._max_bytes
            for _, size, ref in sorted(held, key=lambda item: item[0]):
                if excess <= 0:
                    return
                if ref in self._pending:
                    continue
                with suppress(ArtifactError):
                    self._local.delete(ref)
                    excess -= size
