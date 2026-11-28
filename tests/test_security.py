"""Security tests: the escapes that bit fs and fsspec must not work here."""

import asyncio
import os
from pathlib import Path
from typing import Any, AsyncIterator, Coroutine, TypeVar

import pytest

from vfs import InvalidPath, FileSystemBackend, NotFound, Unsupported, VFS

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
    backend = FileSystemBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    with pytest.raises((Unsupported, NotFound, InvalidPath)):
        run(alice.read("link_out/global.txt"))


def test_symlink_to_other_user_cannot_be_read(world: Path) -> None:
    backend = FileSystemBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    with pytest.raises((Unsupported, NotFound, InvalidPath)):
        run(alice.read("link_bob/bob-secret.txt"))


def test_scope_escape_raises_unsupported_not_invalid_path(world: Path) -> None:
    """The vocabulary split, pinned: core gate -> InvalidPath, backend -> Unsupported.

    A crafted key is a *path* problem and fails in the core; a symlink that
    resolves out of the scoped root is a *storage* problem and fails in the
    backend. `scope()` is the direct expression of that check.
    """
    backend = FileSystemBackend(str(world / "users"))
    scoped = backend.scope("alice")
    with pytest.raises(Unsupported):
        run(scoped.write("link_out/pwned.txt", b"x"))
    assert not (world / "outside" / "pwned.txt").exists()


def test_symlinks_are_not_enumerated(world: Path) -> None:
    backend = FileSystemBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    assert run(alice.listdir("")) == ["own.txt"]          # links are invisible
    assert not [p for p in arun(alice.iterdir("", recursive=True)) if "link" in p]


def test_symlink_in_parent_component_is_blocked(world: Path) -> None:
    os.symlink(world / "outside", world / "users" / "alice" / "d")
    backend = FileSystemBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    with pytest.raises((Unsupported, NotFound)):
        run(alice.read("d/global.txt"))


def test_write_through_symlinked_dir_is_blocked(world: Path) -> None:
    backend = FileSystemBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    with pytest.raises((Unsupported, NotFound)):
        run(alice.write("link_out/pwned.txt", b"x"))
    assert not (world / "outside" / "pwned.txt").exists()


def test_backend_root_rmtree_is_refused(world: Path) -> None:
    backend = FileSystemBackend(str(world / "users"))
    with pytest.raises(Unsupported):
        run(backend.rmtree(""))
    assert (world / "users" / "bob" / "bob-secret.txt").exists()


def test_vfs_root_rmtree_is_refused(world: Path) -> None:
    alice = VFS(FileSystemBackend(str(world / "users")), "alice")
    with pytest.raises(Exception):
        run(alice.rmtree(""))


def test_subdir_root_is_relative_to_its_own_root(world: Path) -> None:
    """The critical multi-tenant property: a rooted view cannot see siblings."""
    backend = FileSystemBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    sub = run(alice.subdir("."))
    assert run(sub.read_text("own.txt")) == "alice own"
    for bad in ("../bob/bob-secret.txt", "/../bob/bob-secret.txt", "..", "a/../../bob"):
        with pytest.raises(InvalidPath):
            run(sub.read(bad))


def test_repeated_dotdot_cannot_walk_out(world: Path) -> None:
    backend = FileSystemBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    for bad in ("../../outside/global.txt", "a/../../../outside/global.txt",
                "./.././../outside/global.txt"):
        with pytest.raises(InvalidPath):
            run(alice.read(bad))


def test_traversal_raises_invalid_path_specifically(world: Path) -> None:
    """The gate's vocabulary, pinned: traversal is InvalidPath, not NotFound.

    `_check_key` rejects the escape before any backend call, so the failure must
    be InvalidPath rather than a storage-level NotFound/Unsupported.
    """
    alice = VFS(FileSystemBackend(str(world / "users")), "alice")
    for bad in ("../bob/bob-secret.txt", "/../bob/bob-secret.txt",
                "a/../../bob/bob-secret.txt", "..", "../.."):
        with pytest.raises(InvalidPath):
            run(alice.read(bad))


def test_absolute_path_is_rooted_not_system(world: Path) -> None:
    """Absolute paths resolve *inside* the root, so they miss — not InvalidPath.

    A leading '/' is stripped by the gate (it is not a traversal token), and
    '/etc/passwd' then addresses '<root>/etc/passwd', which does not exist. The
    containment guarantee is that the system path is unreachable, whichever
    exception reports it.
    """
    backend = FileSystemBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    assert run(alice.read_text("/own.txt")) == "alice own"
    with pytest.raises(NotFound):
        run(alice.read("/etc/passwd"))
    with pytest.raises(NotFound):
        run(alice.read("/" + str(world / "outside" / "global.txt")))
    assert (world / "outside" / "global.txt").read_text() == "GLOBAL SECRET"


def test_null_and_control_bytes_rejected(world: Path) -> None:
    alice = VFS(FileSystemBackend(str(world / "users")), "alice")
    for bad in ("a\x00b", "a\rb", "a\x1fb"):
        with pytest.raises(InvalidPath):
            run(alice.write(bad, b"x"))


def test_hard_link_inside_root_is_just_a_file(world: Path) -> None:
    """Hard links cannot escape the root; they are the same inode inside it."""
    os.link(world / "users" / "bob" / "bob-secret.txt",
            world / "users" / "alice" / "hardlink.txt")
    alice = VFS(FileSystemBackend(str(world / "users")), "alice")
    # alice can read it because it lives in her root — this is a storage-admin
    # concern, not a VFS escape: document rather than pretend to block it.
    assert run(alice.read_text("hardlink.txt")) == "BOB SECRET"


def test_user_vfs_isolates_two_users(world: Path) -> None:
    import vfs
    backend = FileSystemBackend(str(world / "users"))
    a = vfs.user_vfs(backend, "alice")
    b = vfs.user_vfs(backend, "bob")
    run(a.write("f.txt", b"from alice"))
    run(b.write("f.txt", b"from bob"))
    assert run(a.read_text("f.txt")) == "from alice"
    assert run(b.read_text("f.txt")) == "from bob"
    assert sorted(run(a.listdir(""))) == ["f.txt"]


# ------------------------------------------------- symlink policy ("skip"/"follow")
def test_unknown_symlink_policy_is_rejected(world: Path) -> None:
    with pytest.raises(Unsupported):
        FileSystemBackend(str(world / "users"), symlinks="sideways")


def test_skip_mode_hides_links_recursively(world: Path) -> None:
    """The skip policy is uniform: shallow *and* recursive listing agree."""
    alice = VFS(FileSystemBackend(str(world / "users")), "alice")
    assert run(alice.listdir("")) == ["own.txt"]
    assert arun(alice.iterdir("", recursive=True)) == ["/own.txt"]
    assert run(alice.usage("")) == len("alice own")


def test_follow_mode_lists_and_reads_in_root_link(world: Path) -> None:
    """An in-root link behaves as its target in follow mode; scope still holds."""
    os.symlink("own.txt", world / "users" / "alice" / "alias.txt")
    alice = VFS(FileSystemBackend(str(world / "users"), symlinks="follow"), "alice")
    assert run(alice.read_text("alias.txt")) == "alice own"
    assert run(alice.listdir("")) == ["alias.txt", "own.txt"]


def test_follow_mode_still_refuses_out_of_root_link(world: Path) -> None:
    """Containment is not configurable: follow() applies to in-root links only."""
    alice = VFS(FileSystemBackend(str(world / "users"), symlinks="follow"), "alice")
    assert run(alice.listdir("")) == ["own.txt"]        # escaping link invisible
    with pytest.raises((Unsupported, NotFound, InvalidPath)):
        run(alice.read("link_bob/bob-secret.txt"))
    with pytest.raises((Unsupported, NotFound, InvalidPath)):
        run(alice.read("link_out/global.txt"))
    assert (world / "users" / "bob" / "bob-secret.txt").exists()


def test_follow_mode_delete_unlinks_the_link_not_the_target(world: Path) -> None:
    """`delete` removes the link itself; the target survives."""
    os.symlink("own.txt", world / "users" / "alice" / "alias.txt")
    alice = VFS(FileSystemBackend(str(world / "users"), symlinks="follow"), "alice")
    run(alice.remove("alias.txt"))
    assert not (world / "users" / "alice" / "alias.txt").is_symlink()
    assert run(alice.read_text("own.txt")) == "alice own"


def test_follow_mode_write_clobbers_link_not_target(tmp_path: Path) -> None:
    """os.replace overwrites the link inode; the pointed-at file keeps its bytes."""
    root = tmp_path / "s"
    root.mkdir()
    (root / "real.txt").write_text("REAL")
    os.symlink("real.txt", root / "alias.txt")
    backend = FileSystemBackend(str(root), symlinks="follow")
    run(backend.write("alias.txt", b"NEW"))
    assert (root / "real.txt").read_text() == "REAL"
    assert not (root / "alias.txt").is_symlink()


def test_skip_mode_delete_of_link_leaves_target_untouched(world: Path) -> None:
    """Skip mode never resolves a link for delete either."""
    os.symlink("own.txt", world / "users" / "alice" / "alias.txt")
    alice = VFS(FileSystemBackend(str(world / "users")), "alice")
    assert run(alice.read_text("own.txt")) == "alice own"
    with pytest.raises((NotFound, Unsupported, InvalidPath)):
        run(alice.remove("alias.txt"))
    assert (world / "users" / "alice" / "own.txt").read_text() == "alice own"


def test_symlink_loop_is_not_found_not_oserror(world: Path) -> None:
    """A self-referential link must surface the vocabulary, not a raw OSError.

    ELOOP is a *dangling* link problem, so it is NotFound like any other missing
    target — never an OSError escaping the backend (errors.py rule).
    """
    os.symlink("loop", world / "users" / "alice" / "loop")
    os.symlink("missing.txt", world / "users" / "alice" / "dangling")
    for policy in ("skip", "follow"):
        alice = VFS(FileSystemBackend(str(world / "users"), symlinks=policy), "alice")
        for name in ("loop", "dangling"):
            with pytest.raises(NotFound):
                run(alice.read(name))
        assert run(alice.exists("loop")) is False
        assert run(alice.listdir("")) == ["own.txt"]      # never enumerated


# --------------------------------------------------- upload filename = vfs key
def test_upload_filenames_as_keys_are_validated(world: Path) -> None:
    """The app validates upload filenames as vfs keys; these must all be refused.

    Cover the traversal/control cases a multipart filename can carry, plus the
    user-id validator that `user_vfs()` applies to the root component.
    """
    import vfs
    backend = FileSystemBackend(str(world / "users"))
    alice = VFS(backend, "alice")
    for bad in ("../bob/bob-secret.txt", "..", "a/b/../..", "/../bob/x",
                "..\\bob\\bob-secret.txt", "nested/../../escape.txt"):
        with pytest.raises(InvalidPath):
            run(alice.write(bad, b"x"))
    for bad in ("a\x00b", "a\rb", "a\x1fb"):
        with pytest.raises(InvalidPath):
            run(alice.write(bad, b"x"))
    for bad_id in ("", "..", ".", "a/b", "a\\b", "a\x00b"):
        with pytest.raises(InvalidPath):
            vfs.user_vfs(backend, bad_id)
    # a legitimate filename is still accepted
    run(alice.write("holiday photo.jpg", b"ok"))
    assert run(alice.read_text("holiday photo.jpg")) == "ok"
