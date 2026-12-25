"""The artifact store seam, and a local-filesystem adapter."""

from __future__ import annotations

import json
import os
import shutil
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

from fleetctl.core.artifacts.ref import ArtifactRef
from fleetctl.core.errors import ArtifactError

# A payload carries this suffix until it is whole, and `list` skips it.
UPLOADING = ".uploading"


@dataclass(frozen=True, slots=True)
class ArtifactInfo:
    """What is known about a stored artifact without downloading it.

    **PARAMETERS:**
        `ref` (ArtifactRef): The artifact this describes.  <br>
        `size` (int): Size in bytes.  <br>
        `created_at` (str): ISO-8601 creation timestamp.  <br>
        `meta` (Mapping[str, Any]): Sidecar metadata, empty when absent or unreadable.  <br>
        `meta_error` (str): Why a sidecar that exists could not be read, empty otherwise. "Has no metadata" and "could not say" lead to different decisions: treating the second as the first sent a build past the checks on what it was made for.  <br>
    """

    ref: ArtifactRef
    size: int = 0
    created_at: str = ""
    meta: Mapping[str, Any] = field(default_factory=dict)
    meta_error: str = ""


@runtime_checkable
class ArtifactStore(Protocol):
    """Where artifacts live."""

    def put(self, local_path: Path, ref: ArtifactRef, *, meta: Mapping[str, Any] | None = None) -> ArtifactInfo:
        """Store `local_path` under `ref`, optionally with sidecar metadata."""

    def get(self, ref: ArtifactRef, local_path: Path) -> Path:
        """Retrieve `ref` into `local_path` and return it."""

    def list(self, kind: str) -> list[ArtifactInfo]:
        """List everything under `kind`, newest first.

        **RETURNS:**
            `list[ArtifactInfo]`: Descriptions, empty only when the store holds none.  <br>

        **RAISES:**
            `ArtifactError`: If the store could not be listed.  <br>
        """

    def exists(self, ref: ArtifactRef) -> bool:
        """RETURNS: bool: Whether `ref` is present."""

    def delete(self, ref: ArtifactRef) -> None:
        """Remove `ref`. Absent artifacts are not an error.

        **RAISES:**
            `ArtifactError`: If `ref` is still there afterwards.  <br>
        """

    def latest(self, kind: str) -> ArtifactRef:
        """RETURNS: ArtifactRef: The newest artifact under `kind`."""


def require_kind(ref: ArtifactRef, kind: str) -> ArtifactRef:
    """Reject a reference that points outside the expected namespace.

    **PARAMETERS:**
        `ref` (ArtifactRef): Reference to check.  <br>
        `kind` (str): The namespace it must belong to.  <br>

    **RETURNS:**
        `ArtifactRef`: `ref`, unchanged.  <br>

    **RAISES:**
        `ArtifactError`: If `ref` belongs to a different namespace.  <br>
    """
    if ref.kind != kind:
        raise ArtifactError(f"{ref.wire!r} is not a {kind!r} artifact", ref=ref.wire)
    return ref


class LocalArtifactStore:
    """Artifact store backed by a local directory tree.

    **PARAMETERS:**
        `root` (Path): Directory holding one subdirectory per `kind`.  <br>
        `link` (bool): Hard-link files in and out rather than copying them, where the filesystem allows it. Only for callers that never modify a file they stored or retrieved: both names are one file. Defaults to ``False``.  <br>
    """

    def __init__(self, root: Path, *, link: bool = False) -> None:
        self._root = root
        self._link = link

    def _path(self, ref: ArtifactRef) -> Path:
        return self._root / ref.kind / ref.name

    def _meta_path(self, ref: ArtifactRef) -> Path:
        return self._root / ref.kind / ref.meta_name

    def put(self, local_path: Path, ref: ArtifactRef, *, meta: Mapping[str, Any] | None = None) -> ArtifactInfo:
        """Copy `local_path` into the store under `ref`, publishing it by rename.

        A copy cut short under the real name lists as the newest artifact and
        deploys like a whole one.

        **RETURNS:**
            `ArtifactInfo`: Description of what was stored.  <br>

        **RAISES:**
            `ArtifactError`: If `local_path` does not exist, or could not be stored.  <br>
        """
        if not local_path.is_file():
            raise ArtifactError(f"No such file to store: {local_path}", ref=ref.wire)
        destination = self._path(ref)
        staged = destination.with_name(destination.name + UPLOADING)
        created_at = datetime.now(timezone.utc).isoformat()
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            self._place(local_path, staged)
            record = {"created_at": created_at, "size": staged.stat().st_size, **(meta or {})}
            self._meta_path(ref).write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
            staged.replace(destination)
        except OSError as exc:
            with suppress(OSError):
                staged.unlink(missing_ok=True)
            raise ArtifactError(f"Could not store {ref.wire}: {exc}", ref=ref.wire) from exc
        return ArtifactInfo(ref=ref, size=record["size"], created_at=created_at, meta=record)

    def get(self, ref: ArtifactRef, local_path: Path) -> Path:
        """Copy `ref` out of the store to `local_path`.

        **RETURNS:**
            `Path`: `local_path`.  <br>

        **RAISES:**
            `ArtifactError`: If `ref` is not present.  <br>
        """
        source = self._path(ref)
        if not source.is_file():
            raise ArtifactError(f"No such artifact: {ref.wire}", ref=ref.wire)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._place(source, local_path)
        except OSError as exc:
            raise ArtifactError(f"Could not retrieve {ref.wire}: {exc}", ref=ref.wire) from exc
        return local_path

    def _place(self, source: Path, destination: Path) -> None:
        """Link or copy `source` to `destination`."""
        if self._link:
            # Copying onto an existing link would rewrite the file behind its other name.
            destination.unlink(missing_ok=True)
            with suppress(OSError):
                os.link(source, destination)
                return
        shutil.copy2(source, destination)

    def list(self, kind: str) -> list[ArtifactInfo]:
        """List everything under `kind`, newest first.

        **RETURNS:**
            `list[ArtifactInfo]`: Descriptions, newest first.  <br>
        """
        directory = self._root / kind
        if not directory.is_dir():
            return []
        found: list[ArtifactInfo] = []
        for path in directory.iterdir():
            if not path.is_file() or path.name.endswith((".meta.json", UPLOADING)):
                continue
            ref = ArtifactRef(kind=kind, name=path.name)
            meta, error = self._meta(ref)
            created_at = str(meta.get("created_at") or "") or datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
            found.append(ArtifactInfo(ref=ref, size=path.stat().st_size, created_at=created_at, meta=meta, meta_error=error))
        return sorted(found, key=lambda info: (info.created_at, info.ref.name), reverse=True)

    def exists(self, ref: ArtifactRef) -> bool:
        """RETURNS: bool: Whether `ref` is present in the store."""
        return self._path(ref).is_file()

    def delete(self, ref: ArtifactRef) -> None:
        """Remove `ref` and its sidecar. Absent artifacts are not an error.

        **RAISES:**
            `ArtifactError`: If either file could not be removed.  <br>
        """
        try:
            self._path(ref).unlink(missing_ok=True)
            self._meta_path(ref).unlink(missing_ok=True)
        except OSError as exc:
            raise ArtifactError(f"Could not delete {ref.wire}: {exc}", ref=ref.wire) from exc

    def latest(self, kind: str) -> ArtifactRef:
        """Resolve the newest artifact under `kind`.

        **RETURNS:**
            `ArtifactRef`: The newest artifact.  <br>

        **RAISES:**
            `ArtifactError`: If `kind` holds nothing.  <br>
        """
        found = self.list(kind)
        if not found:
            raise ArtifactError(f"No artifacts of kind {kind!r}", ref=kind)
        return found[0].ref

    def _meta(self, ref: ArtifactRef) -> tuple[Mapping[str, Any], str]:
        """RETURNS: tuple[Mapping[str, Any], str]: The sidecar's contents, and why it could not be read if it exists and could not be."""
        path = self._meta_path(ref)
        if not path.is_file():
            return {}, ""
        try:
            return parse_meta(path.read_text(encoding="utf-8")), ""
        except (OSError, ValueError) as exc:
            return {}, str(exc)


def parse_meta(text: str) -> dict[str, Any]:
    """Parse a sidecar.

    **PARAMETERS:**
        `text` (str): Its contents.  <br>

    **RETURNS:**
        `dict[str, Any]`: The recorded metadata.  <br>

    **RAISES:**
        `ValueError`: If it is not a JSON object.  <br>
    """
    loaded: Any = json.loads(text)
    if not isinstance(loaded, dict):
        raise ValueError("sidecar is not a JSON object")
    return loaded
