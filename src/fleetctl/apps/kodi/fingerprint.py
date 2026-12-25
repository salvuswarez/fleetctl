"""Identify a build by everything that went into it."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from fleetctl._version import get_version
from fleetctl.core.workflow.step import ProfileTransform

LOGGER = logging.getLogger(__name__)

_PACK = Path(__file__).resolve().parent


def build_fingerprint(source: str, profile: str, transforms: Sequence[ProfileTransform], config: Mapping[str, Any]) -> str:
    """Hash what a build is made from: the capture, the recipe, and the code that applies it.

    Two builds with the same fingerprint hold the same profile. The capture is
    identified by name, which is enough because a name is only ever written once.

    **PARAMETERS:**
        `source` (str): Wire ref of the capture.  <br>
        `profile` (str): Name of the recipe, empty for the default.  <br>
        `transforms` (Sequence[ProfileTransform]): The chain, in application order.  <br>
        `config` (Mapping[str, Any]): Step config, of which each transform reads the block under its own name.  <br>

    **RETURNS:**
        `str`: Hex SHA-256, or ``""`` when some input has no stable written form, so that the build is never mistaken for another.  <br>
    """
    chain: list[Any] = []
    for transform in transforms:
        if not is_dataclass(transform) or isinstance(transform, type):
            LOGGER.debug("No fingerprint: %s does not expose its settings", transform.name)
            return ""
        chain.append([transform.name, asdict(transform), config.get(transform.name, {})])
    try:
        encoded = json.dumps([source, profile, chain, get_version(), _pack_digest()], separators=(",", ":"))
    except TypeError as exc:
        LOGGER.debug("No fingerprint: %s", exc)
        return ""
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _pack_digest() -> str:
    """Hash this pack's code and data files.

    The version alone is not enough. It changes only at a release, so a build
    made from a checkout would pass for one made by the release before it.

    **RETURNS:**
        `str`: Hex SHA-256.  <br>
    """
    digest = hashlib.sha256()
    for path in sorted(_PACK.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            digest.update(path.relative_to(_PACK).as_posix().encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()
