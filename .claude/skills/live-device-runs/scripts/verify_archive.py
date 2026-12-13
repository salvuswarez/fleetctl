"""Read-only check: is a build or rollback archive complete, and what architecture are its binaries?

Reads every member to the end, because a truncated `.tar.gz` opens fine and fails only at the last
block (an interrupted build once produced a 129MB file that looked plausible next to a 342MB real
one). Then counts the ELF binaries inside by machine type, read from the header rather than the
filename. Nothing is written, moved or deleted.

Exit codes: 0 complete, 1 truncated or unreadable, 2 bad usage.

Usage:  uv run python .claude/skills/live-device-runs/scripts/verify_archive.py <archive> [--list-elf]
"""

from __future__ import annotations

import argparse
import struct
import sys
import tarfile
import zlib
from collections import Counter
from pathlib import Path

_MACHINES: dict[int, str] = {0x28: "ARM (32-bit)", 0xB7: "AArch64", 0x3E: "x86-64", 0x03: "x86"}
_ELF_MAGIC = b"\x7fELF"


def _machine(header: bytes) -> str | None:
    """Return the ELF machine name for a file header, or None when it is not an ELF file."""
    if len(header) < 20 or header[:4] != _ELF_MAGIC:
        return None
    endian = "<" if header[5] == 1 else ">"
    code: int = struct.unpack_from(f"{endian}H", header, 18)[0]
    return _MACHINES.get(code, f"other (0x{code:X})")


def main(argv: list[str] | None = None) -> int:
    """Verify one archive and print a summary.

    **PARAMETERS:**
        `argv` (list[str] | None, optional): Command-line arguments; ``sys.argv[1:]`` when None. Defaults to ``None``.  <br>

    **RETURNS:**
        `int`: 0 when the archive reads to the end, 1 when it is truncated or unreadable.  <br>
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("archive", type=Path)
    parser.add_argument("--list-elf", action="store_true", help="print each ELF member with its machine type")
    args = parser.parse_args(argv)

    if not args.archive.is_file():
        print(f"not a file: {args.archive}", file=sys.stderr)
        return 2

    files = 0
    total = 0
    machines: Counter[str] = Counter()
    elf_members: list[tuple[str, str]] = []
    try:
        with tarfile.open(args.archive, "r:*") as archive:
            for member in archive:
                if not member.isfile():
                    continue
                handle = archive.extractfile(member)
                if handle is None:
                    continue
                header = handle.read(20)
                rest = len(handle.read())  # forces a full read: truncation surfaces here
                files += 1
                total += len(header) + rest
                name = _machine(header)
                if name is not None:
                    machines[name] += 1
                    elf_members.append((member.name, name))
    except (EOFError, tarfile.ReadError, zlib.error, OSError) as exc:
        print(f"TRUNCATED or unreadable after {files} files: {type(exc).__name__}: {exc}")
        print("Delete it; do not deploy it.")
        return 1

    size_mb = args.archive.stat().st_size / 1_048_576
    print(f"OK: {args.archive} ({size_mb:.1f} MB on disk, {files} files, {total / 1_048_576:.1f} MB unpacked)")
    if machines:
        print("ELF binaries: " + ", ".join(f"{name} x{count}" for name, count in machines.most_common()))
    else:
        print("ELF binaries: none")
    if args.list_elf:
        for path, name in elf_members:
            print(f"  {name:14} {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
