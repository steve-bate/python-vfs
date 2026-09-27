"""backend.py — the pluggable storage interface + two implementations.

The core never touches the OS. It talks to this interface only, so the core
cannot itself leak a path and an object store is a drop-in replacement.

Contract every backend must honour (this is the whole surface — which is why a
new backend is cheap):
  * list()   NEVER raises for a missing prefix; it yields nothing. It is used as
             an existence probe because a real directory stat may be unavailable
             (object stores have no directories at all).
  * stat()   returns None when absent; must not traverse symlinks out of the root.
  * read()   raises NotFound for a missing key.
  * write()  creates intermediate structure implicitly (whole-object put).
  * delete() raises NotFound for a missing key.
Backends raise the shared errors from errors.py, so callers need no translation
layer and `except vfs.NotFound` works whatever the storage behind it.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from typing import AsyncIterator, Protocol, runtime_checkable

from .errors import NotFound, Unsupported


@dataclass(frozen=True)
class Entry:
    key: str          # full backend key, no leading slash
    size: int
    mtime: float
    is_dir: bool = False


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


class LocalBackend:
    """POSIX directory. Containment is enforced here as well as in the core.

    All work is blocking and is pushed to a worker thread via asyncio.to_thread:
    that keeps the event loop free without pretending local disk is async.

    `symlinks` sets the *policy* for symlinks found inside the root; containment
    is not configurable:

      * ``"skip"`` (default) — symlinks are invisible to listing and refuse
        traversal. Nothing under the root resolves through a link.
      * ``"follow"`` — a symlink whose realpath stays inside the root behaves as
        the file or directory it points at: listing shows it, read/stat resolve
        it, delete removes the link itself (never the target). A symlink
        resolving *outside* the root is still refused in this mode — the option
        decides visibility of in-root links, never containment.
    """

    caps = Capabilities(real_dirs=True, atomic_write=True, native_rename=True,
                        ranged_read=True, cheap_dir_stat=True)

    SYMLINK_POLICIES = ("skip", "follow")

    def __init__(self, root: str, *, symlinks: str = "skip",
                 _parent_root: str | None = None) -> None:
        if symlinks not in self.SYMLINK_POLICIES:
            raise Unsupported(
                f"unknown symlink policy: {symlinks!r} "
                f"(expected one of {', '.join(self.SYMLINK_POLICIES)})"
            )
        self.symlinks = symlinks
        self.root = os.path.realpath(root)
        self._parent_root = os.path.realpath(_parent_root) if _parent_root else None
        os.makedirs(self.root, exist_ok=True)
        if self._parent_root and not (
            self.root == self._parent_root
            or self.root.startswith(self._parent_root + os.sep)
        ):
            raise Unsupported(f"scope escapes backend root: {root!r}")

    def scope(self, prefix: str, *, create: bool = False) -> "LocalBackend":
        """A LocalBackend rooted at `prefix` inside this one.

        Refuses if the prefix resolves (through symlinks) to anywhere outside
        this backend's root — so a scoped view stays contained even if someone
        planted a symlink at the prefix. The symlink policy is inherited.
        """
        if not prefix:
            return self
        real = os.path.realpath(os.path.join(self.root, prefix))
        if real != self.root and not real.startswith(self.root + os.sep):
            raise Unsupported(f"scope escapes backend root: {prefix!r}")
        if not os.path.isdir(real):
            if not create:
                raise NotFound(prefix)
            os.makedirs(real, exist_ok=True)
        return LocalBackend(real, symlinks=self.symlinks, _parent_root=self.root)

    # --- containment: realpath resolves symlinks in every component ---
    def _resolve(self, p: str, key: str) -> str:
        """realpath + containment, mapping a symlink *loop* to NotFound.

        `os.path.realpath` swallows ELOOP and returns the unresolved path, so the
        loop is caught by the `isfile`/`stat` call that follows. That must surface
        as NotFound, not a raw OSError: the vocabulary rule (errors.py) holds
        whatever the storage does.
        """
        try:
            real = os.path.realpath(p)
        except OSError:
            raise NotFound(key) from None
        if real != self.root and not real.startswith(self.root + os.sep):
            raise Unsupported(f"path escapes backend root: {key!r}")
        return real

    def _path(self, key: str) -> str:
        p = os.path.join(self.root, key) if key else self.root
        return self._resolve(p, key)

    def _target(self, key: str) -> str:
        """Write target: containment is decided on the resolved parent."""
        p = os.path.join(self.root, key)
        parent = os.path.realpath(os.path.dirname(p) or self.root)
        if parent != self.root and not parent.startswith(self.root + os.sep):
            raise Unsupported(f"path escapes backend root: {key!r}")
        return p

    # --- sync implementations ---
    def _list(self, prefix: str, recursive: bool) -> list[Entry]:
        try:
            base = self._path(prefix) if prefix else self.root
        except Unsupported:
            return []
        if not os.path.isdir(base):
            return []                       # probe: absent is empty, not an error
        out: list[Entry] = []
        if recursive:
            for dirpath, _dirs, filenames in os.walk(base, followlinks=False):
                for name in filenames:
                    full = os.path.join(dirpath, name)
                    st = os.lstat(full)
                    if self.symlinks == "skip" and stat.S_ISLNK(st.st_mode):
                        continue    # skip policy: links are invisible, recursive too
                    rel = os.path.relpath(full, self.root)
                    if self.symlinks == "follow":
                        # resolve so listing agrees with read(); a link leaving the
                        # root is still invisible, which is containment, not policy
                        try:
                            real = self._path(rel)
                        except Unsupported:
                            continue
                        if os.path.isfile(real):
                            rst = os.stat(real)
                            out.append(Entry(rel, rst.st_size, rst.st_mtime))
                        continue
                    out.append(Entry(rel, st.st_size, st.st_mtime))
            return out
        with os.scandir(base) as it:
            for e in it:
                rel = os.path.relpath(e.path, self.root)
                if e.is_symlink():
                    if self.symlinks == "skip":
                        continue            # never enumerate links we will not follow
                    try:
                        real = self._path(rel)
                    except Unsupported:
                        continue            # out-of-root link: invisible in every mode
                    if os.path.isdir(real):
                        out.append(Entry(rel, 0, os.stat(real).st_mtime, is_dir=True))
                    elif os.path.isfile(real):
                        rst = os.stat(real)
                        out.append(Entry(rel, rst.st_size, rst.st_mtime))
                    continue
                st = e.stat(follow_symlinks=False)
                if e.is_dir(follow_symlinks=False):
                    out.append(Entry(rel, 0, st.st_mtime, is_dir=True))
                elif e.is_file(follow_symlinks=False):
                    out.append(Entry(rel, st.st_size, st.st_mtime))
        return out

    # --- symlink policy helper ---
    def _link_hidden(self, key: str) -> bool:
        """True when `key` addresses a symlink that the skip policy makes invisible.

        Skip mode means "links are not part of the tree": not listed, not
        addressable. Without this, `delete('alias')` resolves through the link and
        unlinks the *target*, which is exactly the surprise the policy exists to
        avoid.
        """
        if self.symlinks != "skip" or not key:
            return False
        raw = os.path.join(self.root, key)
        return os.path.islink(raw)

    def _stat(self, key: str) -> Entry | None:
        if self._link_hidden(key):
            return None
        try:
            real = self._path(key)
        except Unsupported:
            return None
        if not os.path.lexists(real):
            return None
        try:
            st = os.stat(real)
        except OSError:             # symlink loop (ELOOP) or a race with a delete
            return None
        return Entry(key, st.st_size, st.st_mtime, is_dir=os.path.isdir(real))

    def _read(self, key: str, offset: int, length: int | None) -> bytes:
        if self._link_hidden(key):
            raise NotFound(key)
        real = self._path(key)
        try:
            is_file = os.path.isfile(real)
        except OSError:             # symlink loop (ELOOP)
            raise NotFound(key) from None
        if not is_file:
            raise NotFound(key)
        with open(real, "rb") as f:
            if offset:
                f.seek(offset)
            return f.read() if length is None else f.read(length)

    def _write(self, key: str, data: bytes) -> None:
        target = self._target(key)
        os.makedirs(os.path.dirname(target) or self.root, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target) or self.root)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, target)         # atomic on POSIX
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _delete(self, key: str) -> None:
        # Containment first, in every mode: an escaping link is never touched.
        self._path(key)
        if self._link_hidden(key):
            raise NotFound(key)             # skip policy: the link is not addressable
        raw = os.path.join(self.root, key) if key else self.root
        if self.symlinks == "follow" and os.path.islink(raw):
            os.unlink(raw)                  # remove the link, never its target
            return
        real = self._path(key)
        if not os.path.lexists(real) or os.path.isdir(real):
            raise NotFound(key)
        os.unlink(real)

    def _mkdir(self, key: str) -> None:
        os.makedirs(self._target(key), exist_ok=True)

    def _rmtree(self, key: str) -> None:
        if key in ("", ".", "/"):
            raise Unsupported("refusing to rmtree the backend root")
        target = self._target(key)
        if not os.path.lexists(target):
            raise NotFound(key)
        if os.path.islink(target):
            os.unlink(target)               # never rmtree through a symlink
            return
        shutil.rmtree(target)

    def _rename(self, src: str, dst: str) -> None:
        s = self._path(src)
        if not os.path.lexists(s):
            raise NotFound(src)
        d = self._target(dst)
        os.makedirs(os.path.dirname(d) or self.root, exist_ok=True)
        os.replace(s, d)

    # --- async surface: offload to a worker thread ---
    async def list(self, prefix: str, *, recursive: bool = False) -> AsyncIterator[Entry]:
        items = await asyncio.to_thread(self._list, prefix, recursive)
        for e in items:
            yield e

    async def stat(self, key: str) -> Entry | None:
        return await asyncio.to_thread(self._stat, key)

    async def read(self, key: str, offset: int = 0, length: int | None = None) -> bytes:
        return await asyncio.to_thread(self._read, key, offset, length)

    async def write(self, key: str, data: bytes) -> None:
        await asyncio.to_thread(self._write, key, data)

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._delete, key)

    async def mkdir(self, key: str) -> None:
        await asyncio.to_thread(self._mkdir, key)

    async def rmtree(self, key: str) -> None:
        await asyncio.to_thread(self._rmtree, key)

    async def rename(self, src: str, dst: str) -> None:
        await asyncio.to_thread(self._rename, src, dst)


class AsyncMemoryObjectStore:
    """S3-shaped: flat keys, no directories, whole-object PUT, no rename,
    atomic per object, ranged reads. Runs in-process so tests are instant."""

    caps = Capabilities(real_dirs=False, atomic_write=True, native_rename=False,
                        ranged_read=True, cheap_dir_stat=False)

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

    async def rmtree(self, key: str) -> None:
        k = self._k(key)
        if not k:
            raise Unsupported("refusing to rmtree the backend root")
        for o in [o for o in self._objects if o == k or o.startswith(k + "/")]:
            del self._objects[o]
