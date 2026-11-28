"""test_readonly.py — the read-only attribute, from both of its sources.

`Entry.read_only` is tri-state: True (known read-only), False (known writable),
None (unknown). Two things can make a path read-only:

  * a POSIX mode with no write bit, on a *writable* backend (per file/dir);
  * a read-only *mount*, which makes everything under it read-only.

Both must be reported by the metadata surface AND enforced on mutation, and a
read-only file must refuse a write even though POSIX itself would let a
directory-writable `os.replace` clobber it.
"""

import asyncio
import os
from pathlib import Path
from typing import Coroutine, TypeVar

import pytest

from vfs import (AsyncMemoryObjectStore, CompositeBackend, Entry,
                  FileSystemBackend, ReadOnly, Unsupported, VFS)

T = TypeVar("T")


def run(coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


@pytest.fixture
def store(tmp_path: Path) -> Path:
    return tmp_path / "store"


@pytest.fixture
def lvfs(store: Path) -> VFS:
    return VFS(FileSystemBackend(str(store)))


# ---------------------------------------------------------------- error type
def test_readonly_error_is_an_unsupported_error() -> None:
    """Back-compat: existing `except Unsupported` handlers keep working."""
    assert issubclass(ReadOnly, Unsupported)


# ---------------------------------------------------------------- metadata
def test_writable_file_reports_false(lvfs: VFS) -> None:
    run(lvfs.write("f.txt", b"x"))
    assert run(lvfs.info("f.txt"))["read_only"] is False


def test_chmod_readonly_file_reports_true(store: Path, lvfs: VFS) -> None:
    run(lvfs.write("f.txt", b"x"))
    os.chmod(store / "f.txt", 0o444)
    assert run(lvfs.info("f.txt"))["read_only"] is True


def test_readonly_directory_reports_true(store: Path, lvfs: VFS) -> None:
    run(lvfs.write("d/f.txt", b"x"))
    os.chmod(store / "d", 0o555)
    try:
        assert run(lvfs.info("d"))["read_only"] is True
    finally:
        os.chmod(store / "d", 0o755)


def test_object_store_reports_unknown() -> None:
    """S3-shaped storage carries no per-object permissions: not False, unknown."""
    vfs = VFS(AsyncMemoryObjectStore())
    run(vfs.write("f.txt", b"x"))
    assert run(vfs.info("f.txt"))["read_only"] is None


def test_backend_stat_entry_carries_the_flag(store: Path, lvfs: VFS) -> None:
    run(lvfs.write("f.txt", b"x"))
    os.chmod(store / "f.txt", 0o444)
    e = run(lvfs.backend.stat("f.txt"))
    assert isinstance(e, Entry) and e.read_only is True


# ---------------------------------------------------------------- enforcement
def test_write_to_readonly_file_refused(store: Path, lvfs: VFS) -> None:
    run(lvfs.write("f.txt", b"x"))
    os.chmod(store / "f.txt", 0o444)
    with pytest.raises(ReadOnly):
        run(lvfs.write("f.txt", b"y"))
    assert run(lvfs.read("f.txt")) == b"x"          # untouched


def test_append_to_readonly_file_refused(store: Path, lvfs: VFS) -> None:
    run(lvfs.write("f.txt", b"x"))
    os.chmod(store / "f.txt", 0o444)
    with pytest.raises(ReadOnly):
        run(lvfs.append("f.txt", b"y"))


def test_delete_readonly_file_refused(store: Path, lvfs: VFS) -> None:
    run(lvfs.write("f.txt", b"x"))
    os.chmod(store / "f.txt", 0o444)
    with pytest.raises(ReadOnly):
        run(lvfs.remove("f.txt"))
    assert run(lvfs.read("f.txt")) == b"x"


def test_readonly_file_still_readable(store: Path, lvfs: VFS) -> None:
    run(lvfs.write("f.txt", b"hello"))
    os.chmod(store / "f.txt", 0o444)
    assert run(lvfs.read_text("f.txt")) == "hello"


def test_native_rename_over_readonly_target_refused(store: Path, lvfs: VFS) -> None:
    """os.replace keys on the *directory*, so the file mode must be checked."""
    run(lvfs.write("a.txt", b"new"))
    run(lvfs.write("b.txt", b"old"))
    os.chmod(store / "b.txt", 0o444)
    with pytest.raises(ReadOnly):
        run(lvfs.move("a.txt", "b.txt"))
    assert run(lvfs.read("b.txt")) == b"old"


def test_writing_a_new_file_is_unaffected(store: Path, lvfs: VFS) -> None:
    """A read-only sibling must not block unrelated writes."""
    run(lvfs.write("ro.txt", b"x"))
    os.chmod(store / "ro.txt", 0o444)
    run(lvfs.write("ok.txt", b"y"))
    assert run(lvfs.read("ok.txt")) == b"y"


# ---------------------------------------------------------------- read-only mount
def test_read_only_mount_reports_true_and_refuses_writes() -> None:
    cb = CompositeBackend(AsyncMemoryObjectStore())
    ro = AsyncMemoryObjectStore()
    run(ro.write("seed.txt", b"x"))
    run(ro.write("sub/nested.txt", b"y"))
    run(cb.mount("ro", ro, read_only=True))
    vfs = VFS(cb)
    # metadata surface: the mount point, a file, and a directory under it
    assert run(vfs.info("ro"))["read_only"] is True
    assert run(vfs.info("ro/seed.txt"))["read_only"] is True
    assert run(vfs.info("ro/sub"))["read_only"] is True
    # enforcement
    with pytest.raises(ReadOnly):
        run(vfs.write("ro/new.txt", b"n"))


def test_read_only_mount_flag_preserved_under_subdir() -> None:
    cb = CompositeBackend(AsyncMemoryObjectStore())
    ro = AsyncMemoryObjectStore()
    run(ro.write("seed.txt", b"x"))
    run(cb.mount("ro", ro, read_only=True))
    sub = run(VFS(cb).subdir("ro"))
    assert run(sub.info("seed.txt"))["read_only"] is True


def test_only_read_only_mount_is_flagged() -> None:
    """A writable mount beside a read-only one is not tarred with the same brush."""
    rw, ro = AsyncMemoryObjectStore(), AsyncMemoryObjectStore()
    run(rw.write("a.txt", b"a"))
    run(ro.write("b.txt", b"b"))
    cb = CompositeBackend(AsyncMemoryObjectStore())
    run(cb.mount("rw", rw))
    run(cb.mount("ro", ro, read_only=True))
    vfs = VFS(cb)
    assert run(vfs.info("rw/a.txt"))["read_only"] is None     # memory: unknown
    assert run(vfs.info("ro/b.txt"))["read_only"] is True      # mount: read-only


def test_read_only_mount_over_readonly_backend_stays_true() -> None:
    """OR semantics: a read-only mount wins over a per-file read-only mode."""
    cb = CompositeBackend(AsyncMemoryObjectStore())
    ro = AsyncMemoryObjectStore()
    run(ro.write("f.txt", b"x"))
    run(cb.mount("ro", ro, read_only=True))
    assert run(VFS(cb).info("ro/f.txt"))["read_only"] is True
