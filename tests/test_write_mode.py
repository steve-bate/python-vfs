"""Atomic writes must not leave `tempfile.mkstemp`'s 0600 mode behind.

A written file is a normal file: a new one follows the process umask, and an
overwrite keeps the mode the file already had.
"""

import asyncio
import os
import stat
from pathlib import Path
from typing import Coroutine, TypeVar

import pytest

from vfs import FileSystemBackend, VFS

T = TypeVar("T")


def run(coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


def mode_of(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def store(tmp_path: Path) -> Path:
    return tmp_path / "store"


@pytest.fixture
def lvfs(store: Path) -> VFS:
    return VFS(FileSystemBackend(str(store)))


def test_a_new_file_gets_the_process_umask_mode(store: Path, lvfs: VFS) -> None:
    run(lvfs.write("new.txt", b"x"))

    umask = os.umask(0)
    os.umask(umask)
    assert mode_of(store / "new.txt") == 0o666 & ~umask


def test_overwriting_preserves_the_existing_mode(store: Path, lvfs: VFS) -> None:
    run(lvfs.write("keep.txt", b"x"))
    os.chmod(store / "keep.txt", 0o640)

    run(lvfs.write("keep.txt", b"y"))

    assert mode_of(store / "keep.txt") == 0o640
