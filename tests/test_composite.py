"""test_composite.py — mount-point semantics for the CompositeBackend."""

import asyncio
from pathlib import Path
from typing import AsyncIterator, Coroutine, TypeVar

import pytest

from vfs import (AlreadyExists, AsyncMemoryObjectStore, CompositeBackend,
                  FileSystemBackend, MountConflict, NotFound, Unsupported, VFS)

T = TypeVar("T")


def run(coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


def arun(agen: AsyncIterator[T]) -> list[T]:
    async def collect() -> list[T]:
        return [x async for x in agen]
    return asyncio.run(collect())


@pytest.fixture
def mem() -> AsyncMemoryObjectStore:
    return AsyncMemoryObjectStore()


# ---------------------------------------------------------------- routing
def test_root_and_mount_routing(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("objects", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    run(vfs.write("home.txt", b"root"))
    run(vfs.write("objects/a.txt", b"mounted"))
    assert run(vfs.read("home.txt")) == b"root"
    assert run(vfs.read("objects/a.txt")) == b"mounted"
    # the two namespaces do not collide
    assert run(vfs.listdir("")) == ["home.txt", "objects"]
    assert run(vfs.listdir("objects")) == ["a.txt"]


def test_mount_a_vfs(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    other = VFS(AsyncMemoryObjectStore())
    run(other.write("x.txt", b"deep"))
    run(cb.mount("shared", other))
    vfs = VFS(cb)
    assert run(vfs.read("shared/x.txt")) == b"deep"


# ---------------------------------------------------------------- shadowing
def test_mount_shadows_root_keys(mem: AsyncMemoryObjectStore) -> None:
    run(mem.write("objects/old.txt", b"hidden"))
    cb = CompositeBackend(mem)
    run(cb.mount("objects", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    assert run(vfs.listdir("objects")) == []          # root's old.txt is hidden
    with pytest.raises(NotFound):
        run(vfs.read("objects/old.txt"))
    # the root key is untouched, just shadowed
    assert run(mem.read("objects/old.txt")) == b"hidden"


def test_on_shadow_error_refuses(mem: AsyncMemoryObjectStore) -> None:
    run(mem.write("objects/old.txt", b"x"))
    cb = CompositeBackend(mem)
    with pytest.raises(AlreadyExists):
        run(cb.mount("objects", AsyncMemoryObjectStore(), on_shadow="error"))


def test_on_shadow_allow_succeeds_when_empty(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("objects", AsyncMemoryObjectStore(), on_shadow="error"))


def test_unmount_restores_shadowed_visibility(mem: AsyncMemoryObjectStore) -> None:
    run(mem.write("objects/old.txt", b"hidden"))
    cb = CompositeBackend(mem)
    run(cb.mount("objects", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    with pytest.raises(NotFound):
        run(vfs.read("objects/old.txt"))
    cb.unmount("objects")
    assert run(vfs.read("objects/old.txt")) == b"hidden"


# ---------------------------------------------------------------- read-only
def test_read_only_mount_blocks_writes(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    ro = AsyncMemoryObjectStore()
    run(ro.write("seed.txt", b"fixed"))
    run(ro.write("sub/nested.txt", b"x"))
    run(cb.mount("ro", ro, read_only=True))
    vfs = VFS(cb)
    assert run(vfs.read("ro/seed.txt")) == b"fixed"
    with pytest.raises(Unsupported):
        run(vfs.write("ro/new.txt", b"nope"))
    with pytest.raises(Unsupported):
        run(vfs.rmtree("ro/sub"))          # writes under a read-only mount
    with pytest.raises(MountConflict):
        run(vfs.rmtree("ro"))              # the mount point itself is protected
    assert run(ro.read("seed.txt")) == b"fixed"


def test_read_only_preserved_under_subdir(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("ro", AsyncMemoryObjectStore(), read_only=True))
    vfs = VFS(cb)
    sub = run(vfs.subdir("ro"))
    with pytest.raises(Unsupported):
        run(sub.write("x.txt", b"nope"))


# ---------------------------------------------------------------- mount rules
def test_duplicate_mount_rejected(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("a", AsyncMemoryObjectStore()))
    with pytest.raises(MountConflict):
        run(cb.mount("a", AsyncMemoryObjectStore()))


def test_nested_mount_rejected(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("a", AsyncMemoryObjectStore()))
    with pytest.raises(MountConflict):
        run(cb.mount("a/b", AsyncMemoryObjectStore()))


def test_root_mount_rejected(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    from vfs import InvalidPath
    with pytest.raises(InvalidPath):
        run(cb.mount("", AsyncMemoryObjectStore()))


def test_mount_point_rmtree_rejected(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    with pytest.raises(MountConflict):
        run(vfs.rmtree("mnt"))


def test_rmtree_over_mount_rejected(mem: AsyncMemoryObjectStore) -> None:
    run(mem.write("keep/f.txt", b"x"))
    cb = CompositeBackend(mem)
    run(cb.mount("keep/mnt", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    with pytest.raises(MountConflict):
        run(vfs.rmtree("keep"))


# ---------------------------------------------------------------- move/copy
def test_cross_mount_move(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    run(vfs.write("src.txt", b"data"))
    run(vfs.move("src.txt", "mnt/dst.txt"))
    assert run(vfs.read("mnt/dst.txt")) == b"data"
    assert not run(vfs.exists("src.txt"))


def test_cross_mount_copy(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    run(vfs.write("src.txt", b"data"))
    run(vfs.copy("src.txt", "mnt/dst.txt"))
    assert run(vfs.read("mnt/dst.txt")) == b"data"
    assert run(vfs.read("src.txt")) == b"data"


def test_same_mount_rename_native_when_supported(tmp_path: Path) -> None:
    root = FileSystemBackend(str(tmp_path / "root"))
    cb = CompositeBackend(root)
    run(cb.mount("mnt", FileSystemBackend(str(tmp_path / "mnt"))))
    vfs = VFS(cb)
    run(vfs.write("mnt/a.txt", b"x"))
    run(vfs.move("mnt/a.txt", "mnt/b.txt"))
    assert run(vfs.read("mnt/b.txt")) == b"x"


# ---------------------------------------------------------------- listing/traversal
def test_walk_iterdir_glob_span_mounts(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    run(vfs.write("root.txt", b"1"))
    run(vfs.write("mnt/nested/f.txt", b"2"))
    assert sorted(arun(vfs.iterdir("", recursive=True))) == ["/mnt/nested/f.txt", "/root.txt"]
    got = {p: (sorted(d), sorted(f)) for p, d, f in arun(vfs.walk(""))}
    assert got["/"] == (["mnt"], ["root.txt"])
    assert got["/mnt"] == (["nested"], [])
    assert run(vfs.glob("**/*.txt")) == ["/mnt/nested/f.txt", "/root.txt"]
    assert run(vfs.usage("")) == 2


def test_usage_counts_across_mounts(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    run(vfs.write("a.txt", b"12345"))
    run(vfs.write("mnt/b.txt", b"678"))
    assert run(vfs.usage("")) == 8
    assert run(vfs.usage("mnt")) == 3


# ---------------------------------------------------------------- subdir / scope
def test_subdir_at_mount_point(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    run(vfs.write("mnt/f.txt", b"x"))
    sub = run(vfs.subdir("mnt"))
    assert run(sub.read("f.txt")) == b"x"
    assert run(sub.listdir("")) == ["f.txt"]


def test_subdir_over_composite_drops_unrelated_mounts(mem: AsyncMemoryObjectStore) -> None:
    cb = CompositeBackend(mem)
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    vfs = VFS(cb)
    run(vfs.write("sub/f.txt", b"x"))
    sub = run(vfs.subdir("sub"))
    assert run(sub.listdir("")) == ["f.txt"]       # no "mnt" here


# ---------------------------------------------------------------- caps
def test_caps_conjunction(tmp_path: Path) -> None:
    cb = CompositeBackend(FileSystemBackend(str(tmp_path / "root")))
    assert cb.caps.native_rename and cb.caps.real_dirs
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    c = cb.caps
    assert not c.native_rename                       # mounts force copy+delete moves
    assert not c.real_dirs and not c.cheap_dir_stat  # weakest link wins
    assert c.ranged_read and c.atomic_write


# ---------------------------------------------------------------- sync facade
def test_sync_facade_over_composite(mem: AsyncMemoryObjectStore) -> None:
    from vfs import SyncVFS
    cb = CompositeBackend(mem)
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    s = SyncVFS(VFS(cb))
    s.write("root.txt", b"r")
    s.write("mnt/f.txt", b"m")
    assert s.read("root.txt") == b"r"
    assert s.read("mnt/f.txt") == b"m"
    assert sorted(s.listdir("")) == ["mnt", "root.txt"]
