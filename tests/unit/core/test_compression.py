"""Tests for compressing on several cores."""

from __future__ import annotations

import gzip
import io
import random
import zlib

import pytest

from fleetctl.core.artifacts.compression import GzipWriter, spare_cores

_MB = 1024 * 1024


def _packed(pieces: list[bytes], workers: int = 3) -> bytes:
    target = io.BytesIO()
    with GzipWriter(target, level=1, workers=workers) as writer:
        for piece in pieces:
            writer.write(piece)
    return target.getvalue()


@pytest.mark.parametrize("size", [0, 1, _MB - 1, _MB, _MB + 1, 9 * _MB + 7])
def test_what_is_written_reads_back_the_same(size: int) -> None:
    # Arrange
    original = random.Random(size).randbytes(size)

    # Act / Assert
    assert gzip.decompress(_packed([original])) == original


def test_blocks_stay_in_order_when_written_in_small_pieces() -> None:
    """Compressible and incompressible blocks finish at different times, so a race would reorder them."""
    # Arrange
    source = random.Random(1)
    pieces = [source.randbytes(300_000) if index % 2 else bytes([index]) * 700_000 for index in range(24)]

    # Act / Assert
    assert gzip.decompress(_packed(pieces)) == b"".join(pieces)


def test_the_result_is_a_single_gzip_member() -> None:
    """Not every set-top gzip reads past the first member, and one that stops there would deploy the first megabyte."""
    # Arrange
    reader = zlib.decompressobj(zlib.MAX_WBITS | 16)
    original = random.Random(2).randbytes(3 * _MB)

    # Act
    restored = reader.decompress(_packed([original]))

    # Assert
    assert restored == original
    assert reader.eof
    assert reader.unused_data == b""


def test_an_interrupted_write_does_not_read_as_a_whole_archive() -> None:
    # Arrange
    target = io.BytesIO()

    # Act
    with pytest.raises(OSError, match="disk full"):
        with GzipWriter(target, level=1, workers=2) as writer:
            writer.write(bytes(3 * _MB))
            raise OSError("disk full")

    # Assert
    with pytest.raises(EOFError):
        gzip.decompress(target.getvalue())


def test_a_failing_target_is_reported() -> None:
    # Arrange
    class _Full(io.BytesIO):
        def write(self, data: object) -> int:
            if self.tell() or len(bytes(data)) > 10:  # type: ignore[call-overload]
                raise OSError("disk full")
            return 10

    # Act / Assert
    with pytest.raises(OSError, match="disk full"):
        with GzipWriter(_Full(), level=1, workers=2) as writer:
            writer.write(bytes(2 * _MB))


@pytest.mark.parametrize(("cores", "expected"), [(None, 1), (1, 1), (2, 1), (4, 3), (16, 4)])
def test_a_core_is_left_for_the_rest_of_the_machine(monkeypatch: pytest.MonkeyPatch, cores: int | None, expected: int) -> None:
    # Arrange
    monkeypatch.setattr("os.cpu_count", lambda: cores)

    # Act / Assert
    assert spare_cores() == expected
