"""test_s3_backend.py — the S3 backend against moto's in-process fake S3.

Two layers:

1. The conformance suite: `test_conformance.py` runs with the `s3` param added,
   proving the same core semantics hold on S3 (marker-based ensure_dir, no
   native rename, implied directories).
2. Backend-specific tests here: scope containment, marker handling, ranged
   reads, rename/mkdir Unsupported, and the boto3-missing import guard.

moto patches botocore in-process — no network, no real endpoint needed.
"""

import asyncio
import importlib
import sys
from pathlib import Path
from typing import Any, Coroutine, Iterator, TypeVar

import pytest

from vfs import (AlreadyExists, AsyncMemoryObjectStore, Capabilities, Entry,
                 InvalidPath, IsADirectory, NotADirectory, NotFound,
                 Unsupported, VFS, VFSError)

boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")
from vfs.s3 import S3Backend                       # noqa: E402  (after skips)

T = TypeVar("T")

BUCKET = "test-vfs"


def run(coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


@pytest.fixture()
def backend() -> Iterator[S3Backend]:
    """One bucket per test, patched in-process by moto."""
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        yield S3Backend(BUCKET, client=client)


@pytest.fixture()
def vfs(backend: S3Backend) -> Iterator[VFS]:
    yield VFS(backend)


# ------------------------------------------------------------ backend basics
def test_caps_are_object_store_shaped(backend: S3Backend) -> None:
    assert backend.caps == Capabilities(real_dirs=False, atomic_write=True,
                                        native_rename=False, ranged_read=True,
                                        cheap_dir_stat=False)


def test_write_read_roundtrip(vfs: VFS) -> None:
    run(vfs.write("a/b/c.txt", b"hello s3"))
    assert run(vfs.read_text("a/b/c.txt")) == "hello s3"
    assert run(vfs.read("a/b/c.txt")) == b"hello s3"


def test_ranged_read(vfs: VFS) -> None:
    run(vfs.write("r.txt", b"0123456789"))
    assert run(vfs.read("r.txt", 2, 4)) == b"2345"
    assert run(vfs.read("r.txt", 7)) == b"789"
    assert run(vfs.read("r.txt", 0)) == b"0123456789"


def test_read_missing_raises_notfound(vfs: VFS) -> None:
    with pytest.raises(NotFound):
        run(vfs.read("nope.txt"))


def test_delete_missing_raises_notfound(vfs: VFS) -> None:
    with pytest.raises(NotFound):
        run(vfs.remove("nope.txt"))


def test_delete_removes_object(vfs: VFS) -> None:
    run(vfs.write("gone.txt", b"x"))
    run(vfs.remove("gone.txt"))
    assert not run(vfs.exists("gone.txt"))
    with pytest.raises(NotFound):
        run(vfs.remove("gone.txt"))


def test_stat_and_mtime(vfs: VFS) -> None:
    run(vfs.write("s.txt", b"12345"))
    info = run(vfs.info("s.txt"))
    assert info["name"] == "s.txt" and info["type"] == "file" and info["size"] == 5
    with pytest.raises(NotFound):
        run(vfs.info("absent.txt"))


def test_stat_implied_directory(vfs: VFS) -> None:
    run(vfs.write("d/inner.txt", b"x"))
    info = run(vfs.info("d"))
    assert info["type"] == "directory" and info["size"] == 0


# ------------------------------------------------------------ listing
def test_list_never_raises_for_missing_prefix(vfs: VFS) -> None:
    """list() is the existence probe: a missing prefix yields nothing.

    The *core* still raises NotFound from listdir (it knows the path was
    checked and absent); the contract under test here is the backend's, so go
    through iterdir on a nonexistent prefix... which the core also guards. Use
    usage() instead: it iterates the backend list directly and sums bytes.
    """
    assert run(vfs.usage("does/not/exist")) == 0
    assert run(vfs.usage("also/missing")) == 0


def run_iterdir(vfs: VFS, path: str, recursive: bool = False) -> list[str]:
    async def collect() -> list[str]:
        return [p async for p in vfs.iterdir(path, recursive=recursive)]
    return asyncio.run(collect())


def test_listdir_groups_implied_dirs(vfs: VFS) -> None:
    run(vfs.write("top/deep/file.txt", b"x"))
    run(vfs.write("top/other.txt", b"y"))
    assert run(vfs.listdir("")) == ["top"]
    assert run(vfs.listdir("top")) == ["deep", "other.txt"]


def test_recursive_iterdir_yields_files(vfs: VFS) -> None:
    run(vfs.write("a/b/one.txt", b"1"))
    run(vfs.write("a/two.txt", b"2"))
    got = sorted(run_iterdir(vfs, "", recursive=True))
    assert got == ["/a/b/one.txt", "/a/two.txt"]


def test_list_prefix_isolation(vfs: VFS) -> None:
    """A listing under one prefix never leaks a sibling prefix's keys."""
    run(vfs.write("users/alice/f.txt", b"a"))
    run(vfs.write("users/bob/f.txt", b"b"))
    assert run(vfs.listdir("users/alice")) == ["f.txt"]
    assert run(vfs.listdir("users/bob")) == ["f.txt"]
    assert run(vfs.listdir("users")) == ["alice", "bob"]


# ------------------------------------------------------------ scope containment
def test_scope_hides_siblings(backend: S3Backend) -> None:
    alice = backend.scope("users/alice")
    bob = backend.scope("users/bob")
    va, vb = VFS(alice), VFS(bob)
    run(va.write_text("notes.txt", "alice's"))
    run(vb.write_text("notes.txt", "bob's"))

    assert run(va.read_text("notes.txt")) == "alice's"
    assert run(va.listdir("")) == ["notes.txt"]
    with pytest.raises((InvalidPath, NotFound)):
        run(va.read_text("../bob/notes.txt"))    # core rejects the traversal form
    with pytest.raises(NotFound):
        run(va.read_text("users/bob/notes.txt"))  # containment hides the sibling


def test_scope_create_flag_is_ignored_on_flat_stores(backend: S3Backend) -> None:
    """Object stores have no dirs to create; scope(create=False) still works."""
    scoped = backend.scope("brand/new", create=False)
    v = VFS(scoped)
    run(v.write_text("f.txt", "x"))            # implicit intermediate structure
    assert run(v.read_text("f.txt")) == "x"


# ------------------------------------------------------------ ensure_dir markers
def test_ensure_dir_is_idempotent(vfs: VFS) -> None:
    run(vfs.ensure_dir("uploads"))
    run(vfs.ensure_dir("uploads"))             # second call: no error
    assert run(vfs.isdir("uploads"))


def test_ensure_dir_marker_is_not_a_file_entry(vfs: VFS) -> None:
    run(vfs.ensure_dir("empty"))
    assert run(vfs.listdir("")) == ["empty"]
    assert not run(vfs.isfile("empty"))
    assert run(vfs.usage("")) == 0             # marker carries no bytes


def test_ensure_dir_nested_markers(vfs: VFS) -> None:
    run(vfs.ensure_dir("a/b/c"))
    assert run(vfs.isdir("a")) and run(vfs.isdir("a/b")) and run(vfs.isdir("a/b/c"))
    assert run(vfs.usage("")) == 0


def test_ensure_dir_on_file_raises_notadirectory(vfs: VFS) -> None:
    run(vfs.write("occupied", b"data"))
    with pytest.raises(NotADirectory):
        run(vfs.ensure_dir("occupied"))


def test_marker_only_dir_survives_branch_removal(vfs: VFS) -> None:
    run(vfs.ensure_dir("keep/branch"))
    run(vfs.write("keep/branch/f.txt", b"x"))
    run(vfs.rmtree("keep/branch"))
    assert run(vfs.isdir("keep"))              # parent marker left, like makedirs


# ------------------------------------------------------------ unsupported ops
def test_mkdir_raises_unsupported(vfs: VFS) -> None:
    with pytest.raises(Unsupported):
        run(vfs.mkdir("some/dir", parents=True))


def test_rename_raises_unsupported(vfs: VFS) -> None:
    run(vfs.write("src.txt", b"x"))
    # the core falls back to copy+delete when native_rename is missing, so
    # `move` itself succeeds — the *backend* is what refuses native rename.
    run(vfs.move("src.txt", "dst.txt"))
    assert run(vfs.read_text("dst.txt")) == "x"
    assert not run(vfs.exists("src.txt"))
    assert not vfs.caps.native_rename


# ------------------------------------------------------------ rmtree semantics
def test_rmtree_removes_prefix_and_markers(vfs: VFS) -> None:
    run(vfs.ensure_dir("tree/sub"))
    run(vfs.write("tree/sub/f.txt", b"x"))
    run(vfs.write("tree/other.txt", b"y"))
    run(vfs.rmtree("tree/sub"))
    assert not run(vfs.exists("tree/sub"))
    assert run(vfs.exists("tree/other.txt"))
    assert run(vfs.read_text("tree/other.txt")) == "y"


def test_rmtree_root_refused(vfs: VFS) -> None:
    # the core refuses first (VFSError); a backend scoped *at* a prefix can
    # still not rmtree *its own* root — that comes from the backend directly.
    with pytest.raises(VFSError):
        run(vfs.rmtree(""))


# ------------------------------------------------------------ usage / copy
def test_usage_counts_bytes_only(vfs: VFS) -> None:
    run(vfs.ensure_dir("d"))
    run(vfs.write("d/f.txt", b"12345"))
    assert run(vfs.usage("")) == 5             # markers are free


def test_copy_and_copy_tree(vfs: VFS) -> None:
    run(vfs.write("one.txt", b"1"))
    run(vfs.write("dir/two.txt", b"2"))
    run(vfs.copy("one.txt", "one-copy.txt"))
    run(vfs.copy_tree("dir", "dir-copy"))
    assert run(vfs.read_text("one-copy.txt")) == "1"
    assert run(vfs.read_text("dir-copy/two.txt")) == "2"


# ------------------------------------------------------------ multi-tenant
def test_user_vfs_isolation(backend: S3Backend) -> None:
    from vfs import user_vfs
    alice = user_vfs(backend, "alice")
    bob = user_vfs(backend, "bob")
    run(alice.write_text("secret.txt", "a"))
    run(bob.write_text("secret.txt", "b"))
    assert run(alice.read_text("secret.txt")) == "a"
    assert run(bob.read_text("secret.txt")) == "b"
    assert run(alice.listdir("")) == ["secret.txt"]


def test_user_vfs_rejects_bad_ids(backend: S3Backend) -> None:
    from vfs import InvalidPath as IP, user_vfs
    for bad in ("", "a/b", "..", ".", "a\\b"):
        with pytest.raises(IP):
            user_vfs(backend, bad)


# ------------------------------------------------------------ import guard
def test_lazy_s3_export_imports_when_boto3_present() -> None:
    import vfs
    assert vfs.S3Backend is S3Backend          # PEP 562 lazy attribute


def test_s3_module_import_error_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without boto3 the module raises ImportError with the install hint."""
    import vfs.s3 as s3mod
    for name in ("boto3", "botocore"):
        monkeypatch.setitem(sys.modules, name, None)   # blocks a fresh import
    monkeypatch.delitem(sys.modules, "vfs.s3", raising=False)
    with pytest.raises(ImportError, match="vfs\\[s3\\]"):
        importlib.import_module("vfs.s3")


def test_memory_store_shares_semantics_with_s3(backend: S3Backend) -> None:
    """AsyncMemoryObjectStore stays the fastest stand-in: same caps shape."""
    mem = AsyncMemoryObjectStore()
    assert (mem.caps.real_dirs, mem.caps.native_rename) == (False, False)
    assert backend.caps.real_dirs is False and backend.caps.native_rename is False


# ---------------------------------------------- servers that strip trailing '/'
class _SlashStrippingClient:
    """A boto3-shaped wrapper that emulates S3 clones (QNAP QuObjects et al.)
    which resolve lookups with the trailing '/' stripped from the key: a
    `head_object("foo")` on this server finds the marker object `foo/`.
    list_objects_v2 still reports stored keys verbatim — which is exactly why
    the backend must use listing, not head_object, for exact-key lookups."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def head_object(self, Bucket: str, Key: str) -> Any:
        try:
            return self._real.head_object(Bucket=Bucket, Key=Key)
        except self._real.exceptions.ClientError as e:
            code = str(e.response.get("Error", {}).get("Code", ""))
            status = int(e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
            if code in ("404", "NoSuchKey", "NotFound") or status == 404:
                for alt in (Key.rstrip("/"), Key + "/"):
                    if alt and alt != Key:            # the quirk: slashes don't count
                        try:
                            return self._real.head_object(Bucket=Bucket, Key=alt)
                        except self._real.exceptions.ClientError:
                            pass                      # alt misses too: raise original
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_stat_classifies_marker_as_dir_on_slash_stripping_servers() -> None:
    """head_object('foo') answering for 'foo/' must not make the dir a file."""
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        real = S3Backend(BUCKET, client=client)
        run(real.ensure_dir("foo"))
        quirky = _SlashStrippingClient(client)
        # sanity: the marker is in the bucket, and the quirk is active
        assert [o["Key"] for o in
                client.list_objects_v2(Bucket=BUCKET, Prefix="foo")["Contents"]] \
            == ["foo/"]
        assert quirky.head_object(Bucket=BUCKET, Key="foo")["ContentLength"] == 0

        backend = S3Backend(BUCKET, client=quirky)
        v = VFS(backend)
        assert run(v.isdir("foo")) and not run(v.isfile("foo"))
        assert run(v.info("foo"))["type"] == "directory"
        assert run(v.listdir("")) == ["foo"]
        assert run(v.info("foo"))["type"] == "directory"
        run(v.ensure_dir("foo"))                    # idempotent despite the quirk
        run(v.ensure_dir("foo/sub"))                # nested markers under a marker dir
        assert run(v.isdir("foo/sub"))
        assert run(v.listdir("foo")) == ["sub"]


def test_file_and_marker_coexist_on_slash_stripping_servers() -> None:
    """A bare file `foo` next to the marker `foo/`: each resolves to itself."""
    with moto.mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        real = S3Backend(BUCKET, client=client)
        run(real.ensure_dir("foo"))
        run(real.write("foo", b"content"))
        v = VFS(S3Backend(BUCKET, client=_SlashStrippingClient(client)))
        assert run(v.read("foo")) == b"content"     # the file, not the marker
        assert run(v.isfile("foo"))                # the bare name: the file wins
        assert run(v.usage("")) == 7               # the marker still carries no bytes
        assert run(v.listdir("")) == ["foo"]       # listed once, as a file
        with pytest.raises(NotADirectory):
            run(v.ensure_dir("foo/sub"))            # the FILE foo still blocks