"""Moving a disk store written by nontainer 0.16 or earlier onto kvgit
0.5's disk format: ``python -m nontainer.store_upgrade STORE``.

kvgit 0.4 and earlier kept a store's ``kvgit`` directory in diskcache's
layout. kvgit 0.5 keeps one SQLite table there (``kvgit.sqlite3``) and
refuses the old layout, so opening such a store raises
:class:`~nontainer.errors.LegacyDiskStoreError`, naming this command.
The copy is kvgit's own ``Disk.import_diskcache``: every key with its
bytes, nothing unpickled, the new database linked into place whole, so
an upgrade that fails leaves nothing half made. Run it once per store,
with nothing else using the store.

The old files stay beside the new database, unread, until
``remove_old`` (``--remove-old``) or their owner removes them.

This module is for the move from 0.16 alone, and goes in a later
release.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

# diskcache's database, and the files SQLite keeps beside it.
_DISKCACHE_FILES = ("cache.db", "cache.db-wal", "cache.db-shm")

# kvgit 0.5's database in the directory.
_DISK_DB = "kvgit.sqlite3"


@dataclass(frozen=True)
class DiskUpgrade:
    """What :func:`upgrade` did to one store."""

    directory: str
    """The kvgit directory it upgraded."""

    imported: bool
    """Whether it copied the old store; ``False`` for a directory
    already in kvgit 0.5's format."""

    old_files: tuple[str, ...]
    """diskcache's files and value directories still there (or that
    were, if ``removed_old``), by name within ``directory``."""

    old_bytes: int
    """Their size in bytes."""

    removed_old: bool
    """Whether the old files were removed."""


def kvgit_directory(path: str | Path) -> Path:
    """The kvgit directory of the store at ``path``: ``path`` itself
    where it holds a kvgit store of either format, else its ``kvgit``
    subdirectory, which is where a ``Store`` keeps it."""
    path = Path(path).expanduser()
    if any((path / name).exists() for name in (_DISK_DB, _DISKCACHE_FILES[0])):
        return path
    return path / "kvgit"


def _old_files(directory: Path) -> list[Path]:
    """diskcache's files in ``directory``: its database, and the
    two-hex-digit directories holding the values it kept as files."""
    found = [directory / n for n in _DISKCACHE_FILES if (directory / n).exists()]
    found += sorted(
        p
        for p in directory.iterdir()
        if p.is_dir()
        and len(p.name) == 2
        and all(c in "0123456789abcdef" for c in p.name)
    )
    return found


def _size(paths: list[Path]) -> int:
    total = 0
    for p in paths:
        if p.is_file():
            total += p.stat().st_size
        else:
            total += sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    return total


def upgrade(path: str | Path, *, remove_old: bool = False) -> DiskUpgrade:
    """Copy the store at ``path`` (a store directory, or its ``kvgit``
    directory) into kvgit 0.5's disk format, unless it is in that
    format already; then, with ``remove_old``, remove diskcache's files.

    Run it with nothing else using the store: a write made during the
    copy would be lost from it. Running it again changes nothing.

    Raises:
        FileNotFoundError: ``path`` holds no kvgit store.
    """
    from kvgit.kv.disk import Disk

    directory = kvgit_directory(path)
    imported = False
    if not (directory / _DISK_DB).exists():
        if not (directory / _DISKCACHE_FILES[0]).exists():
            raise FileNotFoundError(f"no kvgit store in {str(path)!r}")
        Disk.import_diskcache(str(directory)).close()
        imported = True
    old = _old_files(directory)
    old_bytes = _size(old)
    if remove_old:
        for p in old:
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
    return DiskUpgrade(
        directory=str(directory),
        imported=imported,
        old_files=tuple(p.name for p in old),
        old_bytes=old_bytes,
        removed_old=remove_old and bool(old),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m nontainer.store_upgrade",
        description="Move a disk store written by nontainer 0.16 or earlier "
        "onto kvgit 0.5's format. Run it with nothing else using the store.",
    )
    parser.add_argument("store", help="the store directory, or its kvgit directory")
    parser.add_argument(
        "--remove-old",
        action="store_true",
        help="remove the old store's files once the copy is in place",
    )
    args = parser.parse_args(argv)
    try:
        report = upgrade(args.store, remove_old=args.remove_old)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    mib = report.old_bytes / (1 << 20)
    if report.imported:
        print(f"{report.directory}: upgraded")
    else:
        print(f"{report.directory}: already upgraded")
    if report.removed_old:
        print(f"removed the old store's files ({mib:.1f} MiB)")
    elif report.old_files:
        print(
            f"the old store's files ({mib:.1f} MiB) are still there, unread; "
            "--remove-old removes them"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
