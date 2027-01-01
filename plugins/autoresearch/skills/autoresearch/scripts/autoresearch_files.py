"""Canonical JSON, durable file writes, digests and the clock every other module injects."""

import hashlib
import json
import os
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from autoresearch_errors import ConfigError

FILE_MODE = 0o600
DIRECTORY_MODE = 0o700


def canonical_json(obj: Any) -> str:
    """The one serialization whose bytes are hashed: sorted keys, no spaces, no NaN."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fsync_directory(path: Path) -> None:
    """Make a directory entry (a create, rename or truncate) durable."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_all(fd: int, data: bytes) -> None:
    """Write every byte, looping over short writes."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _write_temporary(path: Path, data: bytes) -> Path:
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    return temporary


def atomic_write(path: Path, data: bytes) -> None:
    """Replace `path` with `data` so a reader sees the old bytes or the new ones, never a mix."""
    temporary = _write_temporary(path, data)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    fsync_directory(path.parent)


def write_once(path: Path, data: bytes) -> bool:
    """Create `path` holding `data`; False when it already holds exactly these bytes.

    The file appears whole or not at all (a hard link of a synced temporary), so a crash never
    leaves a partial immutable file. Different existing bytes raise `immutable_conflict`.
    """
    temporary = _write_temporary(path, data)
    try:
        os.link(temporary, path)
    except FileExistsError:
        if path.read_bytes() == data:
            return False
        raise ConfigError("immutable_conflict", f"{path} exists with different content", {"path": str(path)}) from None
    finally:
        temporary.unlink()
    fsync_directory(path.parent)
    return True


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    """UTC with milliseconds and a `Z`, the ledger's timestamp form."""
    if dt.tzinfo is None:
        raise ValueError("naive datetime: pass an aware one")
    utc = dt.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def compact_stamp(dt: datetime) -> str:
    """`iso` without separators, for file names such as `corrupt/<UTC>-tail.bytes`."""
    return iso(dt).replace("-", "").replace(":", "")
