"""Portable exclusive file lock for Linux and Windows (fcntl / msvcrt)."""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import IO, Iterator


def _ensure_lock_byte(fp: IO) -> None:
    """msvcrt.locking needs at least one byte; do not truncate existing files."""
    fp.seek(0, os.SEEK_END)
    if fp.tell() == 0:
        fp.write("0")
        fp.flush()
    fp.seek(0)


def acquire(fp: IO, blocking: bool = True) -> None:
    if os.name == "nt":
        import msvcrt

        _ensure_lock_byte(fp)
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(fp.fileno(), mode, 1)
        except OSError as e:
            raise BlockingIOError(f"file already locked: {e}") from e
    else:
        import fcntl

        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(fp.fileno(), flags)


def release(fp: IO) -> None:
    if os.name == "nt":
        import msvcrt

        fp.seek(0)
        try:
            msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)


@contextmanager
def locked(fp: IO, blocking: bool = True) -> Iterator[IO]:
    acquire(fp, blocking=blocking)
    try:
        yield fp
    finally:
        release(fp)
