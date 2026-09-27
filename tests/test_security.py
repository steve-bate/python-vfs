"""Security tests: the escapes that bit fs and fsspec must not work here."""

import asyncio
import os
from pathlib import Path
from typing import Any, AsyncIterator, Coroutine, TypeVar

import pytest

from vfs import InvalidPath, LocalBackend, NotFound, Unsupported, VFS

T = TypeVar("T")

pytestmark = pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def arun(agen: AsyncIterator[Any]) -> list[Any]:
    async def collect() -> list[Any]:
        return [x async for x in agen]
    return asyncio.run(collect())


@pytest.fixture
def world(tmp_path: Path) -> Path:
    """A layout that mirrors the multi-tenant case, with hostile symlinks."""
    users = tmp_path / "users"
    for u in ("alice", "bob"):
        (users / u).mkdir(parents=True)
    (users / "alice" / "own.txt").write_text("alice own")
    (users / "bob" / "bob-secret.txt").write_text("BOB SECRET")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "global.txt").write_text("GLOBAL SECRET")
    # the two escapes that defeated fs.OSFS.opendir and fsspec.DirFileSystem
    os.symlink(outside, users / "alice" / "link_out")
    os.symlink(users / "bob", users / "alice" / "link_bob")
    return tmp_path


def test_symlink_to_outside_cannot_be_read(world: Path) -> None:
    backend = LocalBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    with pytest.raises((Unsupported, NotFound, InvalidPath)):
        run(alice.read("link_out/global.txt"))


def test_symlink_to_other_user_cannot_be_read(world: Path) -> None:
    backend = LocalBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    with pytest.raises((Unsupported, NotFound, InvalidPath)):
        run(alice.read("link_bob/bob-secret.txt"))


def test_symlinks_are_not_enumerated(world: Path) -> None:
    backend = LocalBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    assert run(alice.listdir("")) == ["own.txt"]          # links are invisible
    assert not [p for p in arun(alice.iterdir("", recursive=True)) if "link" in p]


def test_symlink_in_parent_component_is_blocked(world: Path) -> None:
    os.symlink(world / "outside", world / "users" / "alice" / "d")
    backend = LocalBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    with pytest.raises((Unsupported, NotFound)):
        run(alice.read("d/global.txt"))


def test_write_through_symlinked_dir_is_blocked(world: Path) -> None:
    backend = LocalBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    with pytest.raises((Unsupported, NotFound)):
        run(alice.write("link_out/pwned.txt", b"x"))
    assert not (world / "outside" / "pwned.txt").exists()


def test_backend_root_rmtree_is_refused(world: Path) -> None:
    backend = LocalBackend(str(world / "users"))
    with pytest.raises(Unsupported):
        run(backend.rmtree(""))
    assert (world / "users" / "bob" / "bob-secret.txt").exists()


def test_vfs_root_rmtree_is_refused(world: Path) -> None:
    alice = VFS(LocalBackend(str(world / "users")), "alice")
    with pytest.raises(Exception):
        run(alice.rmtree(""))


def test_subdir_root_is_relative_to_its_own_root(world: Path) -> None:
    """The critical multi-tenant property: a rooted view cannot see siblings."""
    backend = LocalBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    sub = run(alice.subdir("."))
    assert run(sub.readtext("own.txt")) == "alice own"
    for bad in ("../bob/bob-secret.txt", "/../bob/bob-secret.txt", "..", "a/../../bob"):
        with pytest.raises(InvalidPath):
            run(sub.read(bad))


def test_repeated_dotdot_cannot_walk_out(world: Path) -> None:
    backend = LocalBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    for bad in ("../../outside/global.txt", "a/../../../outside/global.txt",
                "./.././../outside/global.txt"):
        with pytest.raises(InvalidPath):
            run(alice.read(bad))


def test_absolute_path_is_rooted_not_system(world: Path) -> None:
    backend = LocalBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    assert run(alice.readtext("/own.txt")) == "alice own"
    with pytest.raises((InvalidPath, NotFound)):
        run(alice.read("/etc/passwd"))
    with pytest.raises((InvalidPath, NotFound)):
        run(alice.read("/" + str(world / "outside" / "global.txt")))


def test_null_and_control_bytes_rejected(world: Path) -> None:
    alice = VFS(LocalBackend(str(world / "users")), "alice")
    for bad in ("a\x00b", "a\rb", "a\x1fb"):
        with pytest.raises(InvalidPath):
            run(alice.write(bad, b"x"))


def test_hard_link_inside_root_is_just_a_file(world: Path) -> None:
    """Hard links cannot escape the root; they are the same inode inside it."""
    os.link(world / "users" / "bob" / "bob-secret.txt",
            world / "users" / "alice" / "hardlink.txt")
    alice = VFS(LocalBackend(str(world / "users")), "alice")
    # alice can read it because it lives in her root — this is a storage-admin
    # concern, not a VFS escape: document rather than pretend to block it.
    assert run(alice.readtext("hardlink.txt")) == "BOB SECRET"


def test_user_vfs_isolates_two_users(world: Path) -> None:
    import vfs
    backend = LocalBackend(str(world / "users"))
    a = vfs.user_vfs(backend, "alice")
    b = vfs.user_vfs(backend, "bob")
    run(a.write("f.txt", b"from alice"))
    run(b.write("f.txt", b"from bob"))
    assert run(a.readtext("f.txt")) == "from alice"
    assert run(b.readtext("f.txt")) == "from bob"
    assert sorted(run(a.listdir(""))) == ["f.txt"]
