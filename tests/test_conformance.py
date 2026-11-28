"""The same behaviour tests, run against every backend. This is the conformance suite:
if a backend passes, the core's semantics hold on it."""

import asyncio
import unicodedata
from pathlib import Path
from typing import Any, AsyncIterator, Coroutine, Iterator, TypeVar

import pytest

from vfs import (AlreadyExists, AsyncMemoryObjectStore, CompositeBackend,
                  DirectoryNotEmpty, InvalidPath, IsADirectory, FileSystemBackend,
                  NotADirectory, NotFound, Stream, Unsupported, VFSError, VFS)

T = TypeVar("T")

BACKENDS = ["memory", "local", "s3", "composite-memory", "composite-mixed"]

_S3_IMPORT_ERROR = None
try:
    import boto3  # type: ignore[import-untyped]  # noqa: F401,E402
    import moto  # noqa: F401,E402
    from vfs.s3 import S3Backend as _S3Backend  # noqa: E402
    _HAVE_S3 = True
except ImportError:
    _HAVE_S3 = False


@pytest.fixture(params=BACKENDS)
def vfs(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[VFS]:
    if request.param == "memory":
        yield VFS(AsyncMemoryObjectStore())
    elif request.param == "local":
        yield VFS(FileSystemBackend(str(tmp_path / "store")))
    elif request.param == "composite-memory":
        cb = CompositeBackend(AsyncMemoryObjectStore())
        run(cb.mount("mnt", AsyncMemoryObjectStore()))
        yield VFS(cb)
    elif request.param == "composite-mixed":
        cb = CompositeBackend(FileSystemBackend(str(tmp_path / "root")))
        run(cb.mount("mnt", AsyncMemoryObjectStore()))
        yield VFS(cb)
    else:
        if not _HAVE_S3:
            pytest.skip("s3 extra not installed (boto3/moto)")
        import moto
        with moto.mock_aws():
            boto3.client("s3", region_name="us-east-1").create_bucket(
                Bucket="conformance")
            yield VFS(_S3Backend("conformance", client=boto3.client(
                "s3", region_name="us-east-1")))


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def arun(agen: AsyncIterator[T]) -> list[T]:
    """Consume an async iterator into a list, safely from a sync test."""
    async def collect() -> list[T]:
        return [x async for x in agen]
    return asyncio.run(collect())


# A composite fixture mounts a second backend at "mnt"; that mount point is a
# legitimate directory in the root namespace. Root-listing assertions that are
# about *the root backend's own entries* (not the mount) exclude it here.
def root_entries(vfs: VFS) -> list[str]:
    return [n for n in run(vfs.listdir("")) if n != "mnt"]


# ---------------------------------------------------------------- paths
def test_relative_and_absolute_paths_are_equivalent(vfs: VFS) -> None:
    run(vfs.write("a/b.txt", b"x"))
    assert run(vfs.read_text("/a/b.txt")) == "x"
    assert run(vfs.read_text("a//b.txt")) == "x"
    assert run(vfs.read_text("./a/./b.txt")) == "x"


def test_inner_dotdot_is_resolved(vfs: VFS) -> None:
    run(vfs.mkdir("d", parents=True)) if vfs.caps.real_dirs else None
    run(vfs.write("a/b.txt", b"x"))
    assert run(vfs.read_text("a/../a/b.txt")) == "x"


@pytest.mark.parametrize("bad", ["../x", "/../x", "..", "a/../../x"])
def test_escaping_paths_are_rejected(vfs: VFS, bad: str) -> None:
    with pytest.raises(InvalidPath):
        run(vfs.read(bad))


def test_extra_dotdot_is_absorbed_not_escaped(vfs: VFS) -> None:
    """'~/x/../../y' has more '..' than depth: it must stay inside, never escape."""
    run(vfs.write("y", b"inside"))
    try:
        assert run(vfs.read("~/x/../../y")) == b"inside"
    except InvalidPath:
        pass                      # raising is also acceptable; escaping is not
    with pytest.raises(InvalidPath):
        run(vfs.exists("../y"))


@pytest.mark.parametrize("bad", ["a\x00b", "a\nb", "a\tb"])
def test_control_characters_are_rejected(vfs: VFS, bad: str) -> None:
    with pytest.raises(InvalidPath):
        run(vfs.write(bad, b"x"))


def test_backslash_treated_as_separator(vfs: VFS) -> None:
    run(vfs.write("a\\b.txt", b"x"))
    assert run(vfs.read_text("a/b.txt")) == "x"


def test_non_str_path_rejected(vfs: VFS) -> None:
    with pytest.raises(InvalidPath):
        run(vfs.read(123))   # type: ignore[arg-type]


# ---------------------------------------------------------------- files
def test_write_read_roundtrip(vfs: VFS) -> None:
    run(vfs.write("f.bin", b"\x00\x01\x02"))
    assert run(vfs.read("f.bin")) == b"\x00\x01\x02"
    assert run(vfs.read("f.bin", 1, 1)) == b"\x01"


def test_write_text_utf8(vfs: VFS) -> None:
    text = "héllo wörld \U0001F600"
    run(vfs.write_text("u.txt", text))
    assert run(vfs.read_text("u.txt")) == text
    assert run(vfs.size("u.txt")) == len(text.encode())


def test_unicode_normalisation_is_not_silently_applied(vfs: VFS) -> None:
    a, b = "café", unicodedata.normalize("NFD", "café")
    run(vfs.write_text(a + ".txt", "a"))
    run(vfs.write_text(b + ".txt", "b"))
    assert run(vfs.read_text(a + ".txt")) == "a"
    assert run(vfs.read_text(b + ".txt")) == "b"


def test_overwrite_is_idempotent(vfs: VFS) -> None:
    run(vfs.write("f.txt", b"1"))
    run(vfs.write("f.txt", b"2"))
    assert run(vfs.read("f.txt")) == b"2"


def test_missing_file_raises_notfound(vfs: VFS) -> None:
    with pytest.raises(NotFound):
        run(vfs.read("nope.txt"))


def test_read_dir_raises_isadirectory(vfs: VFS) -> None:
    run(vfs.write("d/f.txt", b"x"))
    with pytest.raises(IsADirectory):
        run(vfs.read("d"))


def test_write_over_directory_raises(vfs: VFS) -> None:
    run(vfs.write("d/f.txt", b"x"))
    with pytest.raises(IsADirectory):
        run(vfs.write("d", b"x"))


def test_remove(vfs: VFS) -> None:
    run(vfs.write("f.txt", b"x"))
    run(vfs.remove("f.txt"))
    with pytest.raises(NotFound):
        run(vfs.read("f.txt"))


def test_remove_missing_raises(vfs: VFS) -> None:
    with pytest.raises(NotFound):
        run(vfs.remove("nope.txt"))


def test_remove_directory_raises_isadirectory(vfs: VFS) -> None:
    run(vfs.write("d/f.txt", b"x"))
    with pytest.raises(IsADirectory):
        run(vfs.remove("d"))


def test_append(vfs: VFS) -> None:
    run(vfs.write("f.txt", b"a"))
    run(vfs.append("f.txt", b"b"))
    assert run(vfs.read("f.txt")) == b"ab"


def test_touch_creates_empty(vfs: VFS) -> None:
    run(vfs.touch("new.txt"))
    assert run(vfs.size("new.txt")) == 0
    run(vfs.touch("new.txt"))  # idempotent


# ---------------------------------------------------------------- directories
def test_implicit_directories_from_write(vfs: VFS) -> None:
    run(vfs.write("deep/nested/f.txt", b"x"))
    assert run(vfs.isdir("deep")) and run(vfs.isdir("deep/nested"))
    assert run(vfs.listdir("deep")) == ["nested"]


def test_mkdir_requires_parent_unless_parents(vfs: VFS) -> None:
    if not vfs.caps.real_dirs:
        with pytest.raises(Unsupported):
            run(vfs.mkdir("a"))
        return
    with pytest.raises(NotFound):
        run(vfs.mkdir("a/b"))
    run(vfs.mkdir("a"))
    run(vfs.mkdir("a/b"))
    assert run(vfs.isdir("a/b"))


def test_mkdir_existing_raises(vfs: VFS) -> None:
    if not vfs.caps.real_dirs:
        pytest.skip("no real dirs")
    run(vfs.mkdir("a"))
    with pytest.raises(AlreadyExists):
        run(vfs.mkdir("a"))


def test_removedir_only_when_empty(vfs: VFS) -> None:
    run(vfs.write("d/f.txt", b"x"))
    with pytest.raises(DirectoryNotEmpty):
        run(vfs.removedir("d"))
    run(vfs.remove("d/f.txt"))
    if vfs.caps.real_dirs:
        run(vfs.removedir("d"))
        assert not run(vfs.exists("d"))


def test_removedir_on_file_raises_notadirectory(vfs: VFS) -> None:
    run(vfs.write("f.txt", b"x"))
    with pytest.raises(NotADirectory):
        run(vfs.removedir("f.txt"))


def test_removedir_on_missing_raises_notfound(vfs: VFS) -> None:
    with pytest.raises(NotFound):
        run(vfs.removedir("nope"))


def test_rmtree_refuses_root(vfs: VFS) -> None:
    with pytest.raises(Exception):
        run(vfs.rmtree(""))


def test_rmtree_removes_tree(vfs: VFS) -> None:
    run(vfs.write("d/a/f.txt", b"x"))
    run(vfs.write("d/b.txt", b"y"))
    run(vfs.rmtree("d"))
    assert not run(vfs.exists("d"))
    assert root_entries(vfs) == []


def test_rmtree_missing_raises(vfs: VFS) -> None:
    with pytest.raises(NotFound):
        run(vfs.rmtree("nope"))


# --------------------------------------------------------------- ensure_dir (P5-2)
def test_ensure_dir_is_idempotent(vfs: VFS) -> None:
    """The lenient companion to mkdir: callable repeatedly, on any backend."""
    for _ in range(3):
        run(vfs.ensure_dir("uploads"))
    assert run(vfs.isdir("uploads"))
    assert run(vfs.info("uploads"))["type"] == "directory"
    # and it creates missing parents, unlike mkdir() on disk
    run(vfs.ensure_dir("a/b/c"))
    assert run(vfs.isdir("a/b/c"))
    assert run(vfs.listdir("a")) == ["b"]


def test_ensure_dir_on_file_raises_notadirectory(vfs: VFS) -> None:
    run(vfs.write_text("f.txt", "x"))
    with pytest.raises(NotADirectory):
        run(vfs.ensure_dir("f.txt"))
    assert run(vfs.read_text("f.txt")) == "x"       # untouched


def test_ensure_dir_on_root_and_existing_dir_is_noop(vfs: VFS) -> None:
    run(vfs.ensure_dir(""))                        # the root always exists
    run(vfs.write("d/f.txt", b"x"))                # implied dir
    run(vfs.ensure_dir("d"))                       # already a directory: fine
    assert run(vfs.listdir("d")) == ["f.txt"]
    if vfs.caps.real_dirs:
        run(vfs.mkdir("real"))
        run(vfs.ensure_dir("real"))                # existing real dir: fine too
        assert run(vfs.isdir("real"))


def test_ensure_dir_marker_prefix_lists_as_directory(vfs: VFS) -> None:
    """A marker-only prefix is a directory, and never a stray file entry."""
    run(vfs.ensure_dir("empty"))
    assert run(vfs.isdir("empty"))
    assert run(vfs.exists("empty"))
    assert not run(vfs.isfile("empty"))
    assert run(vfs.info("empty"))["type"] == "directory"
    assert root_entries(vfs) == ["empty"]          # appears once, as a dir
    assert run(vfs.listdir("empty")) == []         # nothing inside it
    assert [p for p in arun(vfs.iterdir("")) if p != "/mnt"] == ["/empty"]
    assert arun(vfs.iterdir("", recursive=True)) == []
    assert run(vfs.glob("**/*")) == []
    assert run(vfs.usage("")) == 0
    assert run(vfs.size("empty")) == 0


def test_ensure_dir_marker_is_never_a_file_entry(vfs: VFS) -> None:
    """Zero-byte markers are excluded from enumeration and byte totals."""
    run(vfs.ensure_dir("d"))
    run(vfs.write_text("d/keep.txt", "12345"))
    run(vfs.ensure_dir("d"))                       # marker + a real child
    assert run(vfs.listdir("d")) == ["keep.txt"]   # no "" / "/" phantom entry
    assert run(vfs.usage("")) == 5                 # marker contributes 0 bytes
    assert run(vfs.usage("d")) == 5
    assert arun(vfs.iterdir("d", recursive=True)) == ["/d/keep.txt"]
    got = {p: (sorted(d), sorted(f)) for p, d, f in arun(vfs.walk("d"))}
    assert got == {"/d": ([], ["keep.txt"])}


def test_ensure_dir_only_dir_survives_rmtree_and_removedir(vfs: VFS) -> None:
    run(vfs.ensure_dir("a/b"))
    run(vfs.removedir("a/b"))                      # empty: removable
    assert not run(vfs.exists("a/b"))
    assert run(vfs.isdir("a"))                     # parent still implied
    run(vfs.ensure_dir("c/d/e"))
    run(vfs.rmtree("c"))
    assert not run(vfs.exists("c"))


def test_ensure_dir_marker_not_copied_as_a_file(vfs: VFS) -> None:
    """copy_tree enumerates; the marker must not become a destination object."""
    run(vfs.ensure_dir("src"))
    run(vfs.write_text("src/f.txt", "x"))
    run(vfs.copy_tree("src", "dst"))
    assert run(vfs.read_text("dst/f.txt")) == "x"
    assert run(vfs.listdir("dst")) == ["f.txt"]
    assert run(vfs.usage("dst")) == 1
    run(vfs.ensure_dir("dst"))                     # and dst is a real directory
    assert run(vfs.isdir("dst"))


def test_ensure_dir_rejects_traversal(vfs: VFS) -> None:
    for bad in ("../escape", "/../escape", "a/../../escape"):
        with pytest.raises(InvalidPath):
            run(vfs.ensure_dir(bad))


def test_ensure_dir_rejects_file_in_parent_component(vfs: VFS) -> None:
    run(vfs.write_text("afile", "x"))
    with pytest.raises(NotADirectory):
        run(vfs.ensure_dir("afile/sub"))
    assert run(vfs.read_text("afile")) == "x"


def test_ensure_dir_marks_parents_so_they_survive(vfs: VFS) -> None:
    """ensure_dir(a/b/c) then removing c leaves a/b a directory, as makedirs does."""
    run(vfs.ensure_dir("a/b/c"))
    run(vfs.removedir("a/b/c"))
    assert not run(vfs.exists("a/b/c"))
    assert run(vfs.isdir("a/b"))
    run(vfs.removedir("a/b"))
    assert run(vfs.isdir("a")) and not run(vfs.exists("a/b"))


def test_ensure_dir_rmtree_removes_markers_without_trace(vfs: VFS) -> None:
    run(vfs.ensure_dir("t/a/b"))
    run(vfs.ensure_dir("t/empty"))
    run(vfs.write_text("t/f.txt", "zz"))
    run(vfs.rmtree("t"))
    assert not run(vfs.exists("t")) and root_entries(vfs) == []
    assert run(vfs.usage("")) == 0


def test_ensure_dir_scoped_user_view_stays_inside_its_root() -> None:
    """A per-user VFS writing markers must not leak into a sibling's prefix."""
    import vfs as vfs_mod
    backend = AsyncMemoryObjectStore()
    alice = vfs_mod.user_vfs(backend, "alice")
    bob = vfs_mod.user_vfs(backend, "bob")
    run(alice.ensure_dir("uploads"))
    run(bob.ensure_dir("uploads"))
    assert run(alice.listdir("")) == ["uploads"]
    assert run(bob.listdir("")) == ["uploads"]
    assert run(alice.usage("")) == 0 and run(bob.usage("")) == 0
    keys = sorted(backend._objects)
    assert keys == ["users/alice/uploads/", "users/bob/uploads/"]


# ---------------------------------------------------------------- listing
def test_listdir_sorted_and_flat(vfs: VFS) -> None:
    for n in ("c.txt", "a.txt", "b.txt"):
        run(vfs.write(n, b"x"))
    assert root_entries(vfs) == ["a.txt", "b.txt", "c.txt"]


def test_listdir_missing_raises(vfs: VFS) -> None:
    with pytest.raises(NotFound):
        run(vfs.listdir("nope"))


def test_listdir_on_file_raises(vfs: VFS) -> None:
    run(vfs.write("f.txt", b"x"))
    with pytest.raises(NotADirectory):
        run(vfs.listdir("f.txt"))


def test_iterdir_recursive(vfs: VFS) -> None:
    run(vfs.write("d/a/f.txt", b"x"))
    run(vfs.write("d/b.txt", b"y"))
    # always VFS-root-relative, recursive or not
    assert sorted(arun(vfs.iterdir("d", recursive=True))) == ["/d/a/f.txt", "/d/b.txt"]
    assert sorted(arun(vfs.iterdir("", recursive=True))) == ["/d/a/f.txt", "/d/b.txt"]


def test_iterdir_non_recursive_lists_dirs_and_files(vfs: VFS) -> None:
    run(vfs.write("d/a/f.txt", b"x"))
    run(vfs.write("d/b.txt", b"y"))
    assert arun(vfs.iterdir("d")) == ["/d/a", "/d/b.txt"]


def test_iterdir_results_feed_back_in(vfs: VFS) -> None:
    """Root-relative output must be valid input — that is the whole point."""
    run(vfs.write("d/f.txt", b"x"))
    for p in arun(vfs.iterdir("d", recursive=True)):
        assert run(vfs.isfile(p))


def test_walk(vfs: VFS) -> None:
    run(vfs.write("d/a/f.txt", b"x"))
    got = {p: (sorted(d), sorted(f)) for p, d, f in arun(vfs.walk("d"))}
    assert got["/d"] == (["a"], [])
    assert got["/d/a"] == ([], ["f.txt"])


def test_glob(vfs: VFS) -> None:
    run(vfs.write("a/x.txt", b"1"))
    run(vfs.write("a/y.md", b"2"))
    run(vfs.write("b/z.txt", b"3"))
    assert run(vfs.glob("**/*.txt")) == ["/a/x.txt", "/b/z.txt"]


def test_glob_star_does_not_cross_separator(vfs: VFS) -> None:
    run(vfs.write("x.txt", b"1"))
    run(vfs.write("a/y.txt", b"2"))
    assert run(vfs.glob("*.txt")) == ["/x.txt"]
    assert run(vfs.glob("a/*.txt")) == ["/a/y.txt"]


def test_glob_question_mark_and_class(vfs: VFS) -> None:
    run(vfs.write("a1.txt", b"1"))
    run(vfs.write("b2.txt", b"2"))
    run(vfs.write("ab.txt", b"3"))
    assert run(vfs.glob("?1.txt")) == ["/a1.txt"]
    assert run(vfs.glob("[ab]*.txt")) == ["/a1.txt", "/ab.txt", "/b2.txt"]


# ---------------------------------------------------------------- metadata
def test_info_shape(vfs: VFS) -> None:
    run(vfs.write("f.txt", b"abc"))
    i = run(vfs.info("f.txt"))
    assert i["type"] == "file" and i["size"] == 3 and i["path"] == "/f.txt"
    d = run(vfs.info("")) if False else None


def test_info_directory_shape(vfs: VFS) -> None:
    run(vfs.write("d/f.txt", b"abc"))
    i = run(vfs.info("d"))
    assert i["type"] == "directory" and i["size"] == 0 and i["path"] == "/d"


def test_exists_isfile_isdir_matrix(vfs: VFS) -> None:
    run(vfs.write("f.txt", b"x"))
    run(vfs.write("d/g.txt", b"x"))
    assert (run(vfs.exists("f.txt")), run(vfs.isfile("f.txt")), run(vfs.isdir("f.txt"))) == (True, True, False)
    assert (run(vfs.exists("d")), run(vfs.isfile("d")), run(vfs.isdir("d"))) == (True, False, True)
    assert (run(vfs.exists("nope")), run(vfs.isfile("nope")), run(vfs.isdir("nope"))) == (False, False, False)


def test_usage_counts_bytes(vfs: VFS) -> None:
    run(vfs.write("a/f.txt", b"12345"))
    run(vfs.write("b/g.txt", b"678"))
    assert run(vfs.usage("")) == 8
    assert run(vfs.usage("a")) == 5


# ---------------------------------------------------------------- move/copy
def test_copy_file(vfs: VFS) -> None:
    run(vfs.write("a.txt", b"x"))
    run(vfs.copy("a.txt", "b.txt"))
    assert run(vfs.read("b.txt")) == b"x" and run(vfs.read("a.txt")) == b"x"


def test_copy_into_directory(vfs: VFS) -> None:
    run(vfs.write("a.txt", b"x"))
    run(vfs.write("d/keep.txt", b"k"))
    run(vfs.copy("a.txt", "d"))
    assert run(vfs.read("d/a.txt")) == b"x"


def test_copy_directory_raises(vfs: VFS) -> None:
    run(vfs.write("d/f.txt", b"x"))
    with pytest.raises(IsADirectory):
        run(vfs.copy("d", "e"))


def test_copy_tree(vfs: VFS) -> None:
    run(vfs.write("src/a/f.txt", b"1"))
    run(vfs.write("src/b.txt", b"2"))
    run(vfs.copy_tree("src", "dst"))
    assert run(vfs.read("dst/a/f.txt")) == b"1"
    assert run(vfs.read("dst/b.txt")) == b"2"
    assert run(vfs.exists("src/a/f.txt"))


def test_move_file(vfs: VFS) -> None:
    run(vfs.write("a.txt", b"x"))
    run(vfs.move("a.txt", "sub/b.txt"))
    assert run(vfs.read("sub/b.txt")) == b"x"
    assert not run(vfs.exists("a.txt"))


def test_move_directory(vfs: VFS) -> None:
    run(vfs.write("src/a/f.txt", b"1"))
    run(vfs.move("src", "dst"))
    assert run(vfs.read("dst/a/f.txt")) == b"1"
    assert not run(vfs.exists("src"))


def test_move_to_same_path_is_noop(vfs: VFS) -> None:
    run(vfs.write("a.txt", b"x"))
    run(vfs.move("a.txt", "a.txt"))
    assert run(vfs.read("a.txt")) == b"x"


def test_move_missing_raises(vfs: VFS) -> None:
    with pytest.raises(NotFound):
        run(vfs.move("nope.txt", "x.txt"))


# ---------------------------------------------------------------- subdir / rooting
def test_subdir_isolates(vfs: VFS) -> None:
    run(vfs.write("alice/secret.txt", b"a"))
    run(vfs.write("bob/secret.txt", b"b"))
    alice = run(vfs.subdir("alice"))
    bob = run(vfs.subdir("bob"))
    assert run(alice.read_text("secret.txt")) == "a"
    assert run(bob.read_text("secret.txt")) == "b"
    assert run(alice.listdir("")) == ["secret.txt"]
    with pytest.raises(NotFound):
        run(alice.read_text("bob/secret.txt"))


def test_subdir_cannot_escape_up(vfs: VFS) -> None:
    run(vfs.write("alice/secret.txt", b"a"))
    alice = run(vfs.subdir("alice"))
    with pytest.raises(InvalidPath):
        run(alice.read_text("../bob/secret.txt"))


def test_subdir_deep_chain(vfs: VFS) -> None:
    run(vfs.write("a/b/c/f.txt", b"x"))
    v = run(vfs.subdir("a"))
    v = run(v.subdir("b"))
    v = run(v.subdir("c"))
    assert run(v.read_text("f.txt")) == "x"


def test_subdir_missing_raises(vfs: VFS) -> None:
    with pytest.raises(NotFound):
        run(vfs.subdir("nope"))


def test_subdir_objects_are_independent(vfs: VFS) -> None:
    run(vfs.write("a/f.txt", b"x"))
    v1 = run(vfs.subdir("a"))
    v2 = run(vfs.subdir("a"))
    assert v1 is not v2
    run(v1.write("g.txt", b"y"))
    assert run(v2.exists("g.txt"))       # same storage...
    assert v1.caps is v2.caps            # ...but no shared mutable state of their own


def test_instances_do_not_interfere(vfs: VFS) -> None:
    """The fsspec failure mode, asserted against: separate roots stay separate."""
    a = run(vfs.subdir("a")) if False else None
    run(vfs.write("u1/x.txt", b"1"))
    run(vfs.write("u2/x.txt", b"2"))
    u1, u2 = run(vfs.subdir("u1")), run(vfs.subdir("u2"))
    run(u1.write("y.txt", b"only-u1"))
    assert not run(u2.exists("y.txt"))


def test_user_vfs_helper_rejects_bad_ids() -> None:
    import vfs
    b = AsyncMemoryObjectStore()
    for bad in ("", "..", "../x", "a/b", "a\\b"):
        with pytest.raises(InvalidPath):
            vfs.user_vfs(b, bad)
    assert run(vfs.user_vfs(b, "alice").listdir("")) == []


# ---------------------------------------------------------------- capabilities
def test_capabilities_are_truthful_for_backend(vfs: VFS) -> None:
    c = vfs.caps
    if c.real_dirs:                        # local disk: full capability set
        assert c.native_rename and c.atomic_write and c.ranged_read \
            and c.cheap_dir_stat
    else:                                  # object stores: no dirs, no rename
        assert not c.native_rename and not c.cheap_dir_stat
        assert c.atomic_write and c.ranged_read


def test_object_store_has_no_rename(vfs: VFS) -> None:
    if vfs.caps.native_rename:
        pytest.skip("backend has rename")
    with pytest.raises(Unsupported):
        run(vfs._backend.rename("a", "b"))


# ---------------------------------------------------------------- open / stream
def test_open_read_stream_roundtrip(vfs: VFS) -> None:
    run(vfs.write("s/big.bin", b"0123456789"))
    async def go() -> None:
        async with vfs.open("s/big.bin", "rb") as f:
            assert await f.read() == b"0123456789"
    run(go())


def test_open_stream_is_seekable(vfs: VFS) -> None:
    run(vfs.write("s/f.bin", bytes(range(256))))
    async def go() -> None:
        async with vfs.open("s/f.bin", "rb") as f:
            await f.seek(100)
            assert await f.tell() == 100
            assert await f.read(4) == bytes([100, 101, 102, 103])
            await f.seek(-4, 2)
            assert await f.read() == bytes([252, 253, 254, 255])
            await f.seek(0)
            assert await f.read(2) == b"\x00\x01"
    run(go())


def test_open_read_text_helper(vfs: VFS) -> None:
    run(vfs.write("s/t.txt", "héllo wörld".encode()))
    async def go() -> str:
        async with vfs.open("s/t.txt", "rb") as f:
            return await f.read_text()
    assert run(go()) == "héllo wörld"


def test_open_write_stream_persists_on_close(vfs: VFS) -> None:
    async def go() -> None:
        async with vfs.open("s/out.bin", "wb") as f:
            assert await f.write(b"hello ") == 6
            assert await f.write(b"streamed world") == 14
        # the staged bytes are stored exactly once, whole-object, on close
        assert await vfs.read("s/out.bin") == b"hello streamed world"
        assert await vfs.size("s/out.bin") == 20
    run(go())


def test_open_write_text_helper(vfs: VFS) -> None:
    async def go() -> None:
        async with vfs.open("s/t2.txt", "wb") as f:
            await f.write_text("héllo wörld")
    run(go())
    assert run(vfs.read_text("s/t2.txt")) == "héllo wörld"


def test_open_exception_discards_staged_bytes(vfs: VFS) -> None:
    """An exception unwinding through the block must not store the staged bytes."""
    async def go() -> None:
        with pytest.raises(RuntimeError):
            async with vfs.open("s/never.bin", "wb") as f:
                await f.write(b"do not persist")
                raise RuntimeError("boom")
    run(go())
    assert not run(vfs.exists("s/never.bin"))


def test_open_read_missing_raises_notfound(vfs: VFS) -> None:
    async def go() -> None:
        with pytest.raises(NotFound):
            async with vfs.open("s/nope.bin", "rb") as f:
                await f.read()
    run(go())
    assert not run(vfs.exists("s/nope.bin"))   # nothing was created either


def test_open_directory_raises_isadirectory(vfs: VFS) -> None:
    run(vfs.ensure_dir("s/dir"))
    async def go() -> None:
        with pytest.raises(IsADirectory):
            async with vfs.open("s/dir", "rb") as f:
                await f.read()
    run(go())


def test_open_mode_enforcement(vfs: VFS) -> None:
    run(vfs.write("s/m.txt", b"x"))
    async def go() -> None:
        async with vfs.open("s/m.txt", "rb") as f:
            with pytest.raises(VFSError):
                await f.write(b"no")
        async with vfs.open("s/m.txt", "wb") as f:
            with pytest.raises(VFSError):
                await f.read()
    run(go())


def test_open_rejects_other_modes(vfs: VFS) -> None:
    for bad in ("r+", "w+", "a", "x", "ab", "br", "rw"):
        with pytest.raises(Unsupported):
            vfs.open("s/f.bin", bad)


def test_open_stream_chunked_read_matches_whole(vfs: VFS) -> None:
    """Reading in chunks through the stream equals one whole-object read."""
    payload = bytes((i * 7 + 13) % 256 for i in range(3 * 1024 * 1024 + 17))
    run(vfs.write("s/chunks.bin", payload))
    async def go() -> None:
        async with vfs.open("s/chunks.bin", "rb") as f:
            got = bytearray()
            while True:
                chunk = await f.read(1 << 20)
                if not chunk:
                    break
                got.extend(chunk)
        assert bytes(got) == payload
    run(go())


def test_open_spills_large_writes_to_disk(vfs: VFS) -> None:
    """More than the spool threshold (8 MiB) must still roundtrip byte-exact."""
    payload = (b"abcdefghijklmnopqrstuvwxyz0123456789" * 300000)[:9 * 1024 * 1024]
    async def go() -> None:
        async with vfs.open("s/huge.bin", "wb") as f:
            for i in range(0, len(payload), 1 << 20):
                await f.write(payload[i:i + (1 << 20)])
    run(go())
    assert run(_read_all(vfs, "s/huge.bin")) == payload


async def _read_all(vfs: VFS, path: str) -> bytes:
    return await vfs.read(path)


def test_open_writes_only_on_explicit_close(vfs: VFS) -> None:
    """close() outside a with-block persists too (aclose is the close)."""
    async def go() -> None:
        f = vfs.open("s/manual.bin", "wb")
        stream = await f.__aenter__()
        await stream.write(b"manual close")
        await stream.aclose()
    run(go())
    assert run(vfs.read("s/manual.bin")) == b"manual close"
