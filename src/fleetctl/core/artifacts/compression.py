"""Gzip that uses more than one core.

`tarfile` compresses on the thread that also walks the tree, so packing a build
used one core of a Home Assistant box's four and took over a minute. zlib releases
the GIL, so compressing on other threads is enough.

Only compression: inflating a real profile on a thread of its own was measured too
and gained nothing, because creating thousands of files is what takes the time.
"""

from __future__ import annotations

import os
import struct
import zlib
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from types import TracebackType
from typing import IO, Self

_BLOCK = 1024 * 1024
# Magic, deflate, no flags, no timestamp, "fastest", unknown OS.
_HEADER = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x04\xff"
# An empty final deflate block. Every real block ends on a byte boundary without
# claiming to be the last, so this is what ends the stream.
_END = b"\x03\x00"


def spare_cores() -> int:
    """RETURNS: int: Threads to compress with. One core is left for whatever else the machine is doing, and four is the most used."""
    return max(1, min(4, (os.cpu_count() or 1) - 1))


class GzipWriter:
    """Writes one ordinary gzip stream, compressing its blocks in parallel.

    A single member, not one per block: several concatenated members are valid
    gzip, but not every set-top `gzip` reads past the first.

    **PARAMETERS:**
        `target` (IO[bytes]): Where the compressed bytes go. Not closed here.  <br>
        `level` (int): zlib compression level.  <br>
        `workers` (int): Threads to compress with.  <br>
    """

    def __init__(self, target: IO[bytes], *, level: int, workers: int) -> None:
        self._target = target
        self._level = level
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gzip")
        # Bounds memory: without it a fast disk queues the whole tree.
        self._limit = workers * 2
        self._waiting: deque[Future[bytes]] = deque()
        self._buffer = bytearray()
        self._crc = 0
        self._size = 0
        target.write(_HEADER)

    def write(self, data: bytes) -> int:
        """Queue `data` for compression.

        **PARAMETERS:**
            `data` (bytes): Uncompressed bytes.  <br>

        **RETURNS:**
            `int`: How many bytes were accepted, always all of them.  <br>
        """
        self._crc = zlib.crc32(data, self._crc)
        self._size += len(data)
        self._buffer += data
        while len(self._buffer) >= _BLOCK:
            self._submit(bytes(self._buffer[:_BLOCK]))
            del self._buffer[:_BLOCK]
        return len(data)

    def tell(self) -> int:
        """RETURNS: int: Uncompressed bytes written so far, which `tarfile` asks for."""
        return self._size

    def _submit(self, block: bytes) -> None:
        if len(self._waiting) >= self._limit:
            self._target.write(self._waiting.popleft().result())
        self._waiting.append(self._pool.submit(_deflate, block, self._level))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, trace: TracebackType | None) -> None:
        try:
            # A failed write must not be finished off into something that reads
            # as a whole archive.
            if kind is None:
                self._finish()
        finally:
            self._pool.shutdown(cancel_futures=True)

    def _finish(self) -> None:
        if self._buffer:
            self._submit(bytes(self._buffer))
        while self._waiting:
            self._target.write(self._waiting.popleft().result())
        self._target.write(_END + struct.pack("<LL", self._crc, self._size & 0xFFFFFFFF))


def _deflate(block: bytes, level: int) -> bytes:
    """RETURNS: bytes: `block` as raw deflate ending on a byte boundary, so that blocks compressed apart can be joined."""
    packer = zlib.compressobj(level, zlib.DEFLATED, -zlib.MAX_WBITS)
    return packer.compress(block) + packer.flush(zlib.Z_SYNC_FLUSH)
