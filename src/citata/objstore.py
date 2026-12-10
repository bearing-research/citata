"""Original files by SHA-256, written once and never overwritten.

The store is a directory (`CITATA_OBJECTS`, default `./objects`) laid out as `ab/cdef...`, one per deployment
database: `citata verify` treats every object no version or asset refers to as an orphan. An S3-compatible store
can take its place behind these functions; that is not built.

A write goes to a temporary file of its own, is flushed to disk, made read-only and then hard-linked to its final
name. A link never replaces an existing file, so two processes storing the same bytes at once cannot clash: the
second finds the object there and checks it instead.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

TMP_SUFFIX = ".tmp"


class ObjectError(Exception):
    """An object is missing from the store or its bytes do not match its hash."""


def root() -> Path:
    return Path(os.environ.get("CITATA_OBJECTS", "objects"))


def hash_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def path_of(h: str) -> Path:
    return root() / h[:2] / h[2:]


def has(h: str) -> bool:
    return path_of(h).is_file()


def put(data: bytes) -> str:
    """Store `data` and return its hash. Storing bytes that are already there checks the stored copy."""
    h = hash_of(data)
    p = path_of(h)
    if p.exists():
        get(h)
        _fsync_dir(p.parent)  # the process that stored it may not have flushed the entry yet
        return h
    if not p.parent.is_dir():
        p.parent.mkdir(parents=True, exist_ok=True)
        _fsync_dir(p.parent.parent)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{h[2:10]}.", suffix=TMP_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o444)
        try:
            os.link(tmp, p)
        except FileExistsError:
            get(h)  # another process stored it first
    finally:
        os.unlink(tmp)
    _fsync_dir(p.parent)  # the new name survives a crash, so a version committed after this never lacks its file
    return h


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def lock_key(h: str) -> int:
    """The PostgreSQL advisory lock key for an object: a load holds it shared until it commits, and
    `verify --remove-orphans` must take it exclusively before deleting the object."""
    return int(h[:15], 16)


def get(h: str) -> bytes:
    """The bytes stored under `h`, checked against it."""
    try:
        data = path_of(h).read_bytes()
    except FileNotFoundError:
        raise ObjectError(f"object {h} is missing from the store") from None
    if hash_of(data) != h:
        raise ObjectError(f"object {h} in the store does not match its hash")
    return data


def objects() -> Iterator[tuple[str, Path]]:
    """Every stored object as (hash, path); temporary files are left out (see `leftovers`)."""
    r = root()
    if not r.is_dir():
        return
    for d in sorted(r.iterdir()):
        if not d.is_dir() or len(d.name) != 2:
            continue
        for f in sorted(d.iterdir()):
            if f.is_file() and not f.name.startswith("."):
                yield d.name + f.name, f


def leftovers() -> Iterator[Path]:
    """Temporary files left by a writer that was killed mid-write."""
    r = root()
    if r.is_dir():
        yield from sorted(r.glob(f"??/.*{TMP_SUFFIX}"))


def remove(h: str) -> None:
    """Delete an object. Only `citata verify --remove-orphans` calls this, for objects nothing refers to, holding
    the object's advisory lock (`lock_key`)."""
    path_of(h).unlink()
