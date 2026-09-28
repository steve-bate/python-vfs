"""backend.py — the pluggable storage interface + the in-process object store.

The core never touches storage directly. It talks to this interface only, so the
core cannot itself leak a path and an object store is a drop-in replacement.
The concrete backends live beside it:

  * filesystem.py  — FileSystemBackend (POSIX directories; alias: LocalBackend)
  * s3.py          — S3Backend (any S3 API endpoint; optional boto3 extra)
  * backend.py     — the Backend protocol, Entry/Capabilities, and
                     AsyncMemoryObjectStore (an in-process S3-shaped store used
                     by tests as the fastest stand-in for s3.py)

Contract every backend must honour (this is the whole surface — which is why a
new backend is cheap):
  * list()   NEVER raises for a missing prefix; it yields nothing. It is used as
             an existence probe because a real directory stat may be unavailable
             (object stores have no directories at all).
  * stat()   returns None when absent; must not traverse symlinks out of the root.
  * read()   raises NotFound for a missing key.
  * write()  creates intermediate structure implicitly (whole-object put).
  * delete() raises NotFound for a missing key.
  * ensure_dir() makes a directory idempotently: real dirs where they can exist,
             a zero-byte "key/" marker object where they cannot (object stores).
             A marker is never a file entry — listing, usage() and copies skip it.
Backends raise the shared errors from errors.py, so callers need no translation
layer and `except vfs.NotFound` works whatever the storage behind it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, Protocol, runtime_checkable

from .errors import NotADirectory, NotFound, Unsupported


@dataclass(frozen=True)
class Entry:
    key: str          # full backend key, no leading slash
    size: int
    mtime: float
    is_dir: bool = False
    # Tri-state so "cannot tell" is distinct from "writable":
    #   True  -> known read-only (a POSIX mode with no write bit, or a
    #            read-only mount the entry sits under)
    #   False -> known writable (the backend reports mode bits and they allow it)
    #   None  -> unknown (object stores carry no per-object permissions)
    # This is a permission *attribute*, not merely mount policy: a writable mount
    # can still contain individual read-only files.
    read_only: bool | None = None
    # True for a mount-point directory in a composite. Such a directory can never
    # be renamed or deleted (that would disturb the mount) even when the mount is
    # writable — so callers that offer rename/delete treat it as read-only. Its
    # *contents* may still be writable, which is why this is not folded into
    # `read_only`.
    mount: bool = False


@dataclass(frozen=True)
class Capabilities:
    real_dirs: bool = False       # can a directory exist with no files in it?
    atomic_write: bool = False    # is a single-object write crash-safe?
    native_rename: bool = False   # rename without copy+delete?
    ranged_read: bool = True      # can we read a byte range without the whole object?
    cheap_dir_stat: bool = False  # can we test dir existence without listing?


@runtime_checkable
class Backend(Protocol):
    caps: Capabilities

    def list(self, prefix: str, *, recursive: bool = False) -> AsyncIterator[Entry]:
        """Entries under a key prefix (prefix '' = whole backend). Never raises."""

    async def stat(self, key: str) -> Entry | None:
        """Metadata for a single key, or None."""

    async def read(self, key: str, offset: int = 0, length: int | None = None) -> bytes:
        """Read bytes. Simple backends may ignore offset/length."""

    async def write(self, key: str, data: bytes) -> None:
        """Create/overwrite a whole object. Atomicity is backend-defined."""

    async def delete(self, key: str) -> None:
        """Remove a single object. Missing key raises NotFound."""

    async def mkdir(self, key: str) -> None:
        """Create a directory. Backends without real dirs raise Unsupported."""

    async def ensure_dir(self, key: str) -> None:
        """Idempotent "make sure this directory exists".

        `os.makedirs(key, exist_ok=True)` where the backend has real directories;
        a zero-byte `key + "/"` marker object where it does not. Unlike `mkdir`
        this never reports AlreadyExists and never raises Unsupported; a *file*
        already at `key` is NotADirectory.
        """

    async def rmtree(self, key: str) -> None:
        """Remove a directory and everything under it."""

    async def rename(self, src: str, dst: str) -> None:
        """Rename/move without a copy. Backends without rename raise Unsupported."""

    def scope(self, prefix: str, *, create: bool = False) -> "Backend":
        """A backend view whose own root is `prefix`, so containment is enforced
        against THAT root, not the storage root. This is what makes per-user
        isolation structural: a scoped view cannot reach a sibling scope even
        through a symlink or a crafted key, because its realpath check is
        anchored at its own root. Views share the underlying storage/client."""


# LocalBackend lives in filesystem.py now; re-exported for backwards
# compatibility so `from vfs.backend import LocalBackend` keeps working.
from .filesystem import FileSystemBackend as FileSystemBackend  # noqa: E402,F401
from .filesystem import LocalBackend as LocalBackend            # noqa: E402,F401

__all__ = ["Backend", "Capabilities", "Entry", "FileSystemBackend",
           "LocalBackend", "AsyncMemoryObjectStore"]


class AsyncMemoryObjectStore:
    """S3-shaped: flat keys, no directories, whole-object PUT, no rename,
    atomic per object, ranged reads. Runs in-process so tests are instant.

    Directories are implied by keys, except that `ensure_dir()` writes a
    zero-byte marker object named `key + "/"`. A marker is a *directory*
    placeholder, never a file: it is excluded from listing entries (`list`),
    and therefore from `usage()`, `iterdir()` and `copy_tree()`; `stat()` and
    `list()` report its prefix as a directory, and `rmtree()` removes it.
    """

    caps = Capabilities(real_dirs=False, atomic_write=True, native_rename=False,
                        ranged_read=True, cheap_dir_stat=False)

    MARKER_SUFFIX = "/"

    def __init__(self, _objects: dict | None = None, _prefix: str = "") -> None:
        self._objects: dict[str, tuple[bytes, float]] = (
            {} if _objects is None else _objects)
        self._prefix = _prefix.strip("/")

    def scope(self, prefix: str, *, create: bool = False) -> "AsyncMemoryObjectStore":
        """Prefix view sharing the same object dict. Object stores are flat, so a
        prefix is sufficient containment — there are no symlinks to escape through."""
        child = AsyncMemoryObjectStore(self._objects, f"{self._prefix}/{prefix}".strip("/"))
        return child

    def _k(self, key: str) -> str:
        k = key.strip("/")
        return f"{self._prefix}/{k}" if self._prefix and k else (self._prefix or k)

    @staticmethod
    def _norm(key: str) -> str:
        return key.strip("/")

    @classmethod
    def _is_marker(cls, key: str) -> bool:
        """A `key + "/"` placeholder written by ensure_dir — a directory, not a file."""
        return key.endswith(cls.MARKER_SUFFIX)

    async def list(self, prefix: str, *, recursive: bool = False) -> AsyncIterator[Entry]:
        base = self._k(prefix)
        head = base + "/" if base else ""
        strip = len(self._prefix) + 1 if self._prefix else 0
        seen: set[str] = set()
        for key, (data, mtime) in sorted(self._objects.items()):
            if head and not key.startswith(head):
                continue
            rest = key[len(head):]
            if not rest:
                continue
            if "/" in rest and not recursive:
                top = rest.split("/", 1)[0]
                if top not in seen:
                    seen.add(top)
                    # keys are always relative to this backend's own root
                    yield Entry((head + top)[strip:], 0, mtime, is_dir=True)
                continue
            if self._is_marker(key):
                continue          # a marker is the directory itself, never a file entry
            yield Entry(key[strip:], len(data), mtime)

    async def stat(self, key: str) -> Entry | None:
        k = self._k(key)
        if k in self._objects:
            data, mtime = self._objects[k]
            return Entry(self._norm(key), len(data), mtime)
        if any(o.startswith(k + "/") for o in self._objects):
            return Entry(self._norm(key), 0, 0.0, is_dir=True)
        return None

    async def read(self, key: str, offset: int = 0, length: int | None = None) -> bytes:
        k = self._k(key)
        if k not in self._objects:
            raise NotFound(key)
        data = self._objects[k][0]
        return data[offset:] if length is None else data[offset:offset + length]

    async def write(self, key: str, data: bytes) -> None:
        self._objects[self._k(key)] = (data, 0.0)      # one atomic replace

    async def delete(self, key: str) -> None:
        k = self._k(key)
        if k not in self._objects:
            raise NotFound(key)
        del self._objects[k]

    async def rename(self, src: str, dst: str) -> None:
        raise Unsupported("object stores have no rename")

    async def mkdir(self, key: str) -> None:
        raise Unsupported("object stores have no empty directories")

    async def ensure_dir(self, key: str) -> None:
        """Zero-byte `key + "/"` marker: an object store's way of holding a directory.

        Idempotent, and never a file entry — `list` skips markers, so `usage()`,
        `iterdir()` and `copy_tree()` never see one. Marker objects are written
        for every missing component, so a marker-only prefix survives removing a
        deeper branch exactly as `makedirs` leaves parents on disk.
        """
        k = self._k(key)
        if not k:
            return
        if k in self._objects:
            raise NotADirectory(key)        # a file occupies this key
        parts = k.split("/")
        start = len(self._prefix.split("/")) if self._prefix else 0
        # markers from just below this backend's own root down to the key: the
        # root itself is implied, and nothing outside the scope is ever written
        for i in range(start, len(parts)):
            prefix = "/".join(parts[:i + 1])
            if prefix in self._objects:
                raise NotADirectory(key)    # a file occupies a parent component
        for i in range(start, len(parts)):
            self._objects.setdefault("/".join(parts[:i + 1]) + self.MARKER_SUFFIX,
                                     (b"", 0.0))

    async def rmtree(self, key: str) -> None:
        k = self._k(key)
        if not k:
            raise Unsupported("refusing to rmtree the backend root")
        for o in [o for o in self._objects if o == k or o.startswith(k + "/")]:
            del self._objects[o]
