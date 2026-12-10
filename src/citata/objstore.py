"""Original files by SHA-256, written once and never overwritten.

This is a directory (`CITATA_OBJECTS`, default `./objects`) laid out as `ab/cdef...`. An S3-compatible store can
take its place behind the same two functions; that is not built.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path


def root() -> Path:
    return Path(os.environ.get("CITATA_OBJECTS", "objects"))


def put(data: bytes) -> str:
    h = hashlib.sha256(data).hexdigest()
    p = root() / h[:2] / h[2:]
    if p.exists():
        if hashlib.sha256(p.read_bytes()).hexdigest() != h:
            raise RuntimeError(f"object {h} in the store does not match its hash")
        return h
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o444)
    tmp.replace(p)
    return h


def get(h: str) -> bytes:
    data = (root() / h[:2] / h[2:]).read_bytes()
    if hashlib.sha256(data).hexdigest() != h:
        raise RuntimeError(f"object {h} in the store does not match its hash")
    return data
