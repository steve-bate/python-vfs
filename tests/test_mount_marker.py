"""test_mount_marker.py — mount-point directories are marked, not just read-only.

A mount point in a composite:
  * can never be renamed or deleted (doing so would disturb the mount), so it is
    reported as protected via `Entry.mount`;
  * may still be *writable inside* when the mount is not read-only — so `mount`
    is deliberately kept separate from `read_only`, which stays about permission.

Both are surfaced through `VFS.info()` so a file manager can withhold
rename/delete on a mount point while still allowing uploads into it.
"""

import asyncio
from typing import AsyncIterator, Coroutine, TypeVar

from vfs import AsyncMemoryObjectStore, CompositeBackend, VFS

T = TypeVar("T")


def run(coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


def arun(agen: AsyncIterator[T]) -> list[T]:
    async def collect() -> list[T]:
        return [x async for x in agen]
    return asyncio.run(collect())


def _composite() -> tuple[VFS, CompositeBackend]:
    cb = CompositeBackend(AsyncMemoryObjectStore())
    run(cb.mount("mnt", AsyncMemoryObjectStore()))
    return VFS(cb), cb


# ---------------------------------------------------------------- marker
def test_mount_point_is_marked() -> None:
    vfs, _ = _composite()
    i = run(vfs.info("mnt"))
    assert i["type"] == "directory" and i["mount"] is True


def test_writable_mount_point_is_marked_but_not_read_only() -> None:
    """`mount` is not `read_only`: a writable mount's dir still accepts writes."""
    vfs, _ = _composite()
    i = run(vfs.info("mnt"))
    assert i["mount"] is True
    assert i["read_only"] is not True          # memory backend: unknown (None)
    run(vfs.write("mnt/f.txt", b"x"))          # ...and the write succeeds
    assert run(vfs.read("mnt/f.txt")) == b"x"


def test_read_only_mount_point_is_both_marked_and_read_only() -> None:
    cb = CompositeBackend(AsyncMemoryObjectStore())
    run(cb.mount("ro", AsyncMemoryObjectStore(), read_only=True))
    i = run(VFS(cb).info("ro"))
    assert i["mount"] is True and i["read_only"] is True


def test_regular_directory_is_not_marked() -> None:
    vfs, _ = _composite()
    run(vfs.write("d/f.txt", b"x"))
    assert run(vfs.info("d"))["mount"] is False


def test_mount_marker_survives_listing_and_stat() -> None:
    vfs, cb = _composite()
    e = run(cb.stat("mnt"))
    assert e is not None and e.mount is True and e.is_dir
    entries = {x.key: x for x in arun(cb.list(""))}
    assert entries["mnt"].mount is True


def test_nested_path_under_mount_is_not_marked() -> None:
    """Only the mount point itself is protected; its children are not mounts."""
    vfs, _ = _composite()
    run(vfs.write("mnt/sub/f.txt", b"x"))
    assert run(vfs.info("mnt/sub"))["mount"] is False
    assert run(vfs.info("mnt/sub/f.txt"))["mount"] is False
