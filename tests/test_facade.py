"""test_facade.py — the dual-mode guarantees: async core, sync facade, and the
refusal to deadlock when the sync API is called inside a running event loop."""

import asyncio
import pathlib
import threading
from typing import Any, Coroutine, TypeVar

import pytest

from vfs import (AsyncMemoryObjectStore, InvalidPath, FileSystemBackend,
                  NotFound, SyncInEventLoop, SyncVFS, VFS, bind, current,
                  open_vfs, sync_vfs, unbind, user_vfs)


T = TypeVar("T")


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


# ------------------------------------------------------------------- sync facade
def test_sync_facade_matches_async_semantics(tmp_path: pathlib.Path) -> None:
    vfs = VFS(FileSystemBackend(str(tmp_path)))
    s = SyncVFS(vfs)
    try:
        s.write_text("d/f.txt", "hello")
        assert s.read_text("d/f.txt") == "hello"
        assert s.listdir("") == ["d"]
        assert s.listdir("d") == ["f.txt"]
        assert s.isdir("d") and s.isfile("d/f.txt")
        assert s.usage("") == 5
        assert sorted(s.iterdir("d", recursive=True)) == ["/d/f.txt"]
        assert [tup[0] for tup in s.walk("")] == ["/", "/d"]
        s.mkdir("new", parents=True)
        assert s.isdir("new")
        with pytest.raises(NotFound):
            s.read_text("nope.txt")
        with pytest.raises(InvalidPath):
            s.read_text("../x")
    finally:
        s.close()


def test_sync_facade_context_manager(tmp_path: pathlib.Path) -> None:
    with SyncVFS(VFS(FileSystemBackend(str(tmp_path)))) as s:
        s.write_text("a.txt", "x")
        assert s.read_text("a.txt") == "x"


def test_sync_file_object(tmp_path: pathlib.Path) -> None:
    with SyncVFS(VFS(FileSystemBackend(str(tmp_path)))) as s:
        with s.open("f.txt", "w") as f:
            f.write_text("line1\n")
            f.write_text("line2\n")
        with s.open("f.txt", "r") as f:
            assert f.read_text() == "line1\nline2\n"


def test_sync_stream_binary_seek(tmp_path: pathlib.Path) -> None:
    payload = bytes(range(256)) * 4
    with SyncVFS(VFS(FileSystemBackend(str(tmp_path)))) as s:
        with s.open("blob.bin", "wb") as f:
            assert f.writable() and not f.readable()
            f.write(payload)
        with s.open("blob.bin", "rb") as f:
            assert f.readable() and f.seekable() and not f.writable()
            f.seek(256)
            assert f.tell() == 256
            assert f.read(4) == payload[256:260]
            f.seek(0)
            assert f.read(1 << 20) == payload[:1 << 20]
            f.seek(-4, 2)
            assert f.read() == payload[-4:]


def test_sync_facade_ensure_dir(tmp_path: pathlib.Path) -> None:
    """ensure_dir works through the sync facade too (both backends)."""
    for backend in (FileSystemBackend(str(tmp_path / "d")), AsyncMemoryObjectStore()):
        s = SyncVFS(VFS(backend))
        try:
            s.ensure_dir("uploads/photos")
            s.ensure_dir("uploads/photos")             # idempotent
            assert s.isdir("uploads/photos")
            assert s.listdir("uploads") == ["photos"]
            assert s.usage("") == 0                    # marker-only: no bytes
            s.write_text("uploads/photos/p.jpg", "x")
            assert s.listdir("uploads/photos") == ["p.jpg"]
            assert s.usage("") == 1
        finally:
            s.close()


def test_sync_open_inside_loop_raises() -> None:
    vfs = VFS(AsyncMemoryObjectStore())

    async def inner() -> None:
        s = SyncVFS(vfs)
        with pytest.raises(SyncInEventLoop):
            s.read_text("x.txt")

    run(inner())


def test_sync_facade_in_thread_pool() -> None:
    """The Flask-in-ASGI-workload case: sync calls from worker threads must work."""
    vfs = VFS(AsyncMemoryObjectStore())

    results: list[str] = []
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            s = SyncVFS(vfs)
            s.write_text(f"t{n}.txt", f"from {n}")
            results.append(s.read_text(f"t{n}.txt"))
            s.close()
        except BaseException as e:              # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert sorted(results) == sorted(f"from {i}" for i in range(8))


def test_sync_facade_is_concurrency_safe_across_threads(tmp_path: pathlib.Path) -> None:
    """Each SyncVFS owns its loop; two of them in two threads must not interfere."""
    backend = FileSystemBackend(str(tmp_path))

    def worker(user: str) -> None:
        vfs = user_vfs(backend, user)
        s = SyncVFS(vfs)
        for i in range(25):
            s.write_text(f"f{i}.txt", f"{user}-{i}")
        assert len(s.listdir("")) == 25
        s.close()

    ts = [threading.Thread(target=worker, args=(u,)) for u in ("alice", "bob")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert run(user_vfs(backend, "alice").read_text("f0.txt")) == "alice-0"
    assert run(user_vfs(backend, "bob").read_text("f0.txt")) == "bob-0"


# ------------------------------------------------------------------- contextvar
def test_context_binding_isolated_between_async_tasks() -> None:
    backend = AsyncMemoryObjectStore()

    async def handler(user: str, delay: float) -> tuple[str, str]:
        token = bind(user_vfs(backend, user))
        try:
            await asyncio.sleep(delay)                  # force interleaving
            vfs = open_vfs()
            await vfs.write_text("who.txt", user)
            await asyncio.sleep(delay)
            return user, await open_vfs().read_text("who.txt")
        finally:
            unbind(token)

    async def main() -> list[tuple[str, str]]:
        out = await asyncio.gather(handler("alice", 0.05), handler("bob", 0.01))
        return list(out)

    assert run(main()) == [("alice", "alice"), ("bob", "bob")]


def test_context_binding_isolated_between_threads() -> None:
    backend = AsyncMemoryObjectStore()
    seen: dict[str, str] = {}

    def worker(user: str) -> None:
        token = bind(user_vfs(backend, user))
        try:
            seen[user] = str(getattr(current()._backend, "_prefix"))
        finally:
            unbind(token)

    ts = [threading.Thread(target=worker, args=(u,)) for u in ("alice", "bob")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert seen == {"alice": "users/alice", "bob": "users/bob"}


def test_unbound_context_raises() -> None:
    with pytest.raises(Exception):
        current()


def test_sync_vfs_helper_uses_binding() -> None:
    backend = AsyncMemoryObjectStore()
    token = bind(user_vfs(backend, "alice"))
    try:
        sync_vfs().write_text("a.txt", "hi")
        assert sync_vfs().read_text("a.txt") == "hi"
    finally:
        unbind(token)
