"""core.py — async-native VFS core: path handling, semantics, one implementation.

Design rules, each one earning its place:
  * Async-native: object stores get real concurrency; the ASGI path pays no
    thread hop. The sync facade (sync.py) drives this same code, so semantics
    exist exactly once.
  * The VFS owns its root and never exposes a system path, a file descriptor,
    or a backend key. Callers must go through this interface.
  * No module-level mutable state: no instance cache, no shared transaction
    flag, no global current-filesystem. Two VFS objects cannot affect each other.
  * Every path is normalised and containment-checked before a backend sees it.
    Backends check again (backend.py) — defence in depth.
  * Directory semantics that differ per backend (real dirs vs implied) are
    resolved here, so callers never branch on backend kind.
"""
from __future__ import annotations

import io
import posixpath
import re
import sys
import tempfile
from dataclasses import dataclass
from typing import AsyncIterator

from .backend import Backend, Entry
from .errors import (AlreadyExists, DirectoryNotEmpty, InvalidPath, IsADirectory,
                     NotADirectory, NotFound, SyncInEventLoop, Unsupported, VFSError)

_INVALID = re.compile(r"[\x00-\x1f]")


class VFS:
    """A filesystem rooted at a backend key prefix. One instance per request/user."""

    def __init__(self, backend: Backend, root: str = "") -> None:
        # The backend is SCOPED to the root, not merely prefixed: containment is
        # enforced against this VFS's own root, so a rooted view cannot reach a
        # sibling even through a symlink (cf. fs.OSFS.opendir / fsspec DirFileSystem).
        self._backend = backend.scope(root) if root else backend
        self._root = ""
        self.caps = backend.caps

    @property
    def backend(self) -> Backend:
        """The backend this VFS delegates to, scoped to the VFS's own root.

        This is what lets a rooted VFS be mounted into a composite (the mount
        target's containment anchors at its own root either way). Writing
        through the backend directly bypasses the core's semantics — read-only
        use (or mounting) is the intended purpose.
        """
        return self._backend

    # ---------- path handling ----------
    def _full(self, key: str) -> str:
        if not key:
            return self._root
        return f"{self._root}/{key}" if self._root else key

    def _rel(self, full: str) -> str:
        if not self._root:
            return full
        return full[len(self._root) + 1:] if full.startswith(self._root + "/") else ""

    async def _children(self, full: str) -> list[Entry]:
        """Direct children of a full key, whatever the backend's dir semantics."""
        out: dict[str, Entry] = {}
        async for e in self._backend.list(full):
            rel = e.key[len(full) + 1:] if full and e.key.startswith(full + "/") else e.key
            if rel and "/" not in rel:
                out[rel] = e
        return sorted(out.values(), key=lambda e: e.key)

    async def _children_of(self, key: str) -> list[Entry]:
        return await self._children(self._full(key))

    # ---------- metadata ----------
    async def exists(self, path: str) -> bool:
        return await self._backend.stat(self._full(_check_key(path))) is not None

    async def isfile(self, path: str) -> bool:
        e = await self._backend.stat(self._full(_check_key(path)))
        return e is not None and not e.is_dir

    async def isdir(self, path: str) -> bool:
        key = _check_key(path)
        if not key:
            return True
        e = await self._backend.stat(self._full(key))
        if e is not None and e.is_dir:
            return True
        return bool(await self._children_of(key))   # implied dirs (object stores)

    async def info(self, path: str) -> dict:
        key = _check_key(path)
        e = await self._backend.stat(self._full(key))
        if e is None:
            if key and await self._children_of(key):
                return {"name": posixpath.basename(key), "path": "/" + key,
                        "type": "directory", "size": 0, "mtime": None,
                        "read_only": None, "mount": False}
            raise NotFound(path)
        return {"name": posixpath.basename(key) if key else "/", "path": "/" + key,
                "type": "directory" if e.is_dir else "file",
                "size": 0 if e.is_dir else e.size, "mtime": e.mtime,
                "read_only": e.read_only, "mount": e.mount}

    async def size(self, path: str) -> int:
        info = await self.info(path)
        size = info["size"]
        if not isinstance(size, int):
            raise VFSError(f"backend returned non-integer size for {path!r}")
        return size

    async def usage(self, path: str = "") -> int:
        """Bytes under a path — the basis for a per-user quota."""
        total = 0
        async for e in self._backend.list(self._full(_check_key(path)), recursive=True):
            if not e.is_dir:
                total += e.size
        return total

    # ---------- listing ----------
    async def listdir(self, path: str = "") -> list[str]:
        key = _check_key(path)
        if key:
            e = await self._backend.stat(self._full(key))
            if e is not None and not e.is_dir:
                raise NotADirectory(path)
            children = await self._children_of(key)
            if e is None and not children:
                raise NotFound(path)
        else:
            children = await self._children_of("")
        return [posixpath.basename(c.key) for c in children]

    async def iterdir(self, path: str = "", *, recursive: bool = False) -> AsyncIterator[str]:
        """Paths contained in `path`, always expressed relative to the VFS root.

        Non-recursive yields files AND directories (like listdir); recursive
        yields files only (like walk). Both forms are root-relative, so
        iterdir(path) results can be fed straight back into other methods.
        """
        found: list[str] = []
        async for e in self._backend.list(self._full(_check_key(path)), recursive=recursive):
            rel = self._rel(e.key)
            if rel and not (recursive and e.is_dir):
                found.append("/" + rel)
        for p in sorted(found):        # deterministic: backend order is arbitrary
            yield p

    async def walk(self, path: str = "") -> AsyncIterator[tuple[str, list[str], list[str]]]:
        base = _check_key(path)

        async def rec(key: str) -> AsyncIterator[tuple[str, list[str], list[str]]]:
            dirs: list[str] = []
            files: list[str] = []
            for e in await self._children_of(key):
                (dirs if e.is_dir else files).append(posixpath.basename(e.key))
            yield "/" + key, dirs, files
            for d in dirs:
                async for item in rec(f"{key}/{d}" if key else d):
                    yield item
        async for item in rec(base):
            yield item

    async def glob(self, pattern: str) -> list[str]:
        """Shell-style glob. '*' does not cross '/'; '**' spans any depth."""
        pat = _check_key(pattern).split("/")
        out: list[str] = []
        async for p in self.iterdir(recursive=True):
            if _glob_match(p.lstrip("/").split("/"), pat):
                out.append(p)
        return sorted(out)

    # ---------- reading ----------
    async def read(self, path: str, offset: int = 0, length: int | None = None) -> bytes:
        full = self._full(_check_key(path))
        e = await self._backend.stat(full)
        if e is None:
            raise NotFound(path)
        if e.is_dir:
            raise IsADirectory(path)
        if not self.caps.ranged_read:
            length = None          # backend must fetch the whole object anyway
        return await self._backend.read(full, offset, length)

    async def read_text(self, path: str, encoding: str = "utf-8", errors: str = "strict") -> str:
        return (await self.read(path)).decode(encoding, errors)

    def open(self, path: str, mode: str = "r") -> "Stream":
        return Stream(self, _check_key(path), mode)

    # ---------- writing ----------
    async def write(self, path: str, data: bytes) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("write() takes bytes")
        key = _check_key(path)
        if not key:
            raise InvalidPath("cannot write the root")
        e = await self._backend.stat(self._full(key))
        if e is not None and e.is_dir:
            raise IsADirectory(path)
        if e is None and await self._children_of(key):
            raise IsADirectory(path)
        await self._backend.write(self._full(key), bytes(data))

    async def write_text(self, path: str, text: str, encoding: str = "utf-8") -> None:
        await self.write(path, text.encode(encoding))

    async def append(self, path: str, data: bytes) -> None:
        """Read-modify-write; not atomic on any backend."""
        try:
            existing = await self.read(path)
        except NotFound:
            existing = b""
        await self.write(path, existing + data)

    async def touch(self, path: str) -> None:
        if not await self.exists(path):
            await self.write(path, b"")

    # ---------- directories ----------
    async def ensure_dir(self, path: str) -> None:
        """Idempotent "make sure this directory exists", on any backend.

        `mkdir` is the strict form: it raises `Unsupported` where directories
        cannot exist and `AlreadyExists` where one already does. This is the
        lenient companion — real directories on disk, a zero-byte ``key + "/"``
        marker object on an object store. Called twice, or on a directory that
        already exists implicitly, it is a no-op; a *file* occupying the path
        raises `NotADirectory`.
        """
        key = _check_key(path)
        if not key:
            return                       # the root always exists
        e = await self._backend.stat(self._full(key))
        if e is not None and not e.is_dir:
            raise NotADirectory(path)
        await self._backend.ensure_dir(self._full(key))

    async def mkdir(self, path: str, *, parents: bool = False) -> None:
        key = _check_key(path)
        if not key:
            raise AlreadyExists("/")
        if not self.caps.real_dirs:
            raise Unsupported("backend has no real directories (keys imply structure)")
        if parents:
            parts = key.split("/")
            for i in range(1, len(parts) + 1):
                await self._backend.mkdir(self._full("/".join(parts[:i])))
            return
        if await self.exists(key):
            raise AlreadyExists(path)
        parent = posixpath.dirname(key)
        if parent and not await self.isdir(parent):
            raise NotFound(f"parent does not exist: {parent!r}")
        await self._backend.mkdir(self._full(key))

    async def remove(self, path: str) -> None:
        key = _check_key(path)
        e = await self._backend.stat(self._full(key))
        if e is not None and e.is_dir:
            raise IsADirectory(path)
        if e is None and await self._children_of(key):
            raise IsADirectory(path)
        if e is None:
            raise NotFound(path)
        await self._backend.delete(self._full(key))

    async def removedir(self, path: str) -> None:
        key = _check_key(path)
        if not key:
            raise VFSError("cannot remove the root")
        e = await self._backend.stat(self._full(key))
        children = await self._children_of(key)
        if e is None and not children:
            raise NotFound(path)
        if children:
            raise DirectoryNotEmpty(path)
        if e is not None and not e.is_dir:
            raise NotADirectory(path)
        if e is not None and e.is_dir:
            # An explicit directory is removable — a real one on disk, or an
            # object store's ensure_dir() marker (which has no children of its
            # own, or we would have raised DirectoryNotEmpty above). An
            # *implied* directory has no separate existence to remove.
            await self._backend.rmtree(self._full(key))

    async def rmtree(self, path: str) -> None:
        key = _check_key(path)
        if not key:
            raise VFSError("refusing to remove the root")
        if not await self.isdir(key):
            raise NotFound(path)
        await self._backend.rmtree(self._full(key))

    # ---------- moving ----------
    async def copy(self, src: str, dst: str) -> None:
        src_key, dst_key = _check_key(src), _check_key(dst)
        src_stat = await self._backend.stat(self._full(src_key))
        if src_stat is not None and src_stat.is_dir:
            raise IsADirectory(src)
        if src_stat is None and await self._children_of(src_key):
            raise IsADirectory(src)
        data = await self.read(src_key)
        dst_stat = await self._backend.stat(self._full(dst_key))
        if (dst_stat is not None and dst_stat.is_dir) or \
                (dst_stat is None and await self._children_of(dst_key)):
            dst_key = f"{dst_key}/{posixpath.basename(src_key)}"
        await self.write(dst_key, data)

    async def copy_tree(self, src: str, dst: str) -> None:
        """Recursive copy — works on backends with no native rename (object stores)."""
        src_key = _check_key(src)
        if await self.isfile(src_key):
            await self.copy(src_key, dst)
            return
        prefix = "/" + src_key if src_key else ""
        async for p in self.iterdir(src_key, recursive=True):
            rel = p[len(prefix) + 1:] if prefix else p.lstrip("/")
            await self.copy(p, f"{dst}/{rel}")

    async def move(self, src: str, dst: str) -> None:
        """Native rename when the backend has it, else copy+delete."""
        src_key, dst_key = _check_key(src), _check_key(dst)
        if src_key == dst_key:
            return
        if not self.caps.native_rename:
            if await self.isdir(src_key):
                await self.copy_tree(src_key, dst_key)
                await self.rmtree(src_key)
            else:
                await self.copy(src_key, dst_key)
                await self.remove(src_key)
            return
        await self._backend.rename(self._full(src_key), self._full(dst_key))

    async def subdir(self, path: str) -> "VFS":
        """A separate VFS rooted deeper — scoped the same way as construction."""
        key = _check_key(path)
        if key and not await self.isdir(key):
            raise NotFound(path)
        child = object.__new__(VFS)
        child._backend = self._backend.scope(key)
        child._root = ""
        child.caps = self.caps
        return child

    async def close(self) -> None:
        """No-op by design: the backend may be shared (one object-store client per
        process). There is deliberately no closed state to get stuck in."""


class Stream:
    """Binary, seekable file object for streaming reads and writes.

    `VFS.open(path, mode)` returns one; use it as an async context manager:

        async with v.open("video.mp4", "rb") as f:
            chunk = await f.read(1 << 20)

    The whole file is staged in a spooled temp file, never held in RAM:

      * read modes (`"r"`/`"rb"`): the object is downloaded once, in ranges
        where the backend supports them (`caps.ranged_read`), into the spool.
        Seeks and partial reads then hit local storage, not the network. A
        missing path raises `NotFound` on entry, a directory
        `IsADirectory`.
      * write modes (`"w"`/`"wb"`): writes land in the spool; on a clean
        `close()` the spool is stored with one whole-object `write()` (the
        backend's atomic put). If the block exits with an exception the
        staged bytes are discarded and nothing is stored.

    Scratch space is a `tempfile.SpooledTemporaryFile`: small files stay in
    memory (as fast as the old buffering), large ones spill to the OS temp
    dir and are removed on close. No system path or file descriptor of the
    *storage* is ever exposed — the spool belongs to the VFS, on every
    backend, which is what keeps streaming semantics identical everywhere.

    Text convenience: `read_text()`/`write_text()` decode/encode on top of
    the binary stream, so the former text-only `AFile` usage keeps working
    through one object type.
    """

    _CHUNK = 1 << 20                     # 1 MiB staged-read chunks

    def __init__(self, vfs: "VFS", key: str, mode: str = "r") -> None:
        if not isinstance(mode, str) or mode not in ("r", "w", "rb", "wb"):
            raise Unsupported(
                f"mode {mode!r} not supported (use 'r', 'rb', 'w' or 'wb')")
        self._vfs, self._key = vfs, key
        self._mode_label = mode
        self._binary = mode.endswith("b")
        self._reading = mode in ("r", "rb")
        self._spool: tempfile.SpooledTemporaryFile[bytes] | None = None
        self._entered = False
        self._closed = False

    # ---------- async context management ----------
    async def __aenter__(self) -> "Stream":
        if self._entered:
            raise VFSError("stream already entered")
        self._spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024,
                                                    mode="w+b")
        if self._reading:
            full = self._vfs._full(self._key)
            e = await self._vfs._backend.stat(full)
            if e is None:
                self._spool.close()
                self._spool = None
                raise NotFound(self._key)
            if e.is_dir:
                self._spool.close()
                self._spool = None
                raise IsADirectory(self._key)
            # Stage through ranged reads when the backend has them; a backend
            # without ranges must fetch whole objects anyway, so chunk = all.
            chunk_len: int | None = self._CHUNK if self._vfs.caps.ranged_read \
                else None
            offset = 0
            try:
                while True:
                    data = await self._vfs._backend.read(full, offset, chunk_len)
                    if not data:
                        break
                    self._spool.write(data)
                    if chunk_len is None or len(data) < chunk_len:
                        break
                    offset += len(data)
            except BaseException:
                self._spool.close()
                self._spool = None
                raise
            self._spool.seek(0)
        self._entered = True
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()

    def _need_spool(self, writing: bool) -> io.IOBase:
        if self._spool is None or not self._entered or self._closed:
            raise VFSError("stream is not open (use 'async with')")
        if writing and self._reading:
            raise VFSError("stream opened for reading")
        if not writing and not self._reading:
            raise VFSError("stream opened for writing")
        return self._spool

    # ---------- binary API (sync methods on an async object) ----------
    async def read(self, size: int | None = -1) -> bytes:
        """Up to `size` bytes from the current position; -1/None to the end."""
        spool = self._need_spool(writing=False)
        out: bytes = spool.read(-1 if size is None else size)
        return out

    async def write(self, data: bytes) -> int:
        """Append bytes; they are staged until the stream is closed."""
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("write() takes bytes")
        spool = self._need_spool(writing=True)
        spool.write(bytes(data))
        return len(data)

    async def seek(self, offset: int, whence: int = 0) -> int:
        """Move the stream position (0=start, 1=current, 2=end)."""
        spool = self._need_spool(writing=not self._reading)
        return spool.seek(offset, whence)

    async def tell(self) -> int:
        return self._need_spool(writing=not self._reading).tell()

    async def flush(self) -> None:
        self._need_spool(writing=not self._reading).flush()

    # ---------- text convenience (mirrors read_text/write_text) ----------
    async def read_text(self, encoding: str = "utf-8",
                        errors: str = "strict") -> str:
        """Whole-file decode: `async with v.open(p, "rb") as f: await f.read_text()`"""
        data = await self.read(-1)
        return data.decode(encoding, errors)

    async def write_text(self, text: str, encoding: str = "utf-8") -> int:
        """Encode and stage text; stored on close like any write."""
        if not isinstance(text, str):
            raise TypeError("write_text() takes str")
        return await self.write(text.encode(encoding))

    async def readline(self) -> bytes:
        spool = self._need_spool(writing=False)
        return spool.readline()

    # ---------- teardown ----------
    async def aclose(self) -> None:
        """Close the stream. Write mode stores the staged bytes on a clean
        exit; an exception unwinding through `__aexit__` discards them."""
        if self._closed and self._spool is None:
            return                                 # already closed, idempotent
        if self._spool is None:
            raise VFSError("stream is not open (use 'async with')")
        spool, self._spool = self._spool, None
        self._closed = True
        try:
            if not self._reading and sys.exc_info()[0] is None:
                # Clean exit: persist the staged bytes with one whole-object
                # write (the backend's atomic put). An in-flight exception
                # (visible via sys.exc_info inside __aexit__) discards them.
                spool.seek(0)
                await self._vfs.write(self._key, spool.read())
        finally:
            spool.close()

    # Sync-style alias: `with`-less code can call aclose() explicitly.
    close = aclose

    # ---------- introspection ----------
    def readable(self) -> bool:
        return self._reading

    def writable(self) -> bool:
        return not self._reading

    def seekable(self) -> bool:
        return True

    @property
    def mode(self) -> str:
        return self._mode_label

    @property
    def name(self) -> str:
        return "/" + self._key

    @property
    def closed(self) -> bool:
        return self._closed


def _check_key(path: str) -> str:
    """Public path -> backend key. Rejects anything that could escape the root.

    Pure function, no state: this is the single containment choke point in the core.
    """
    if not isinstance(path, str):
        raise InvalidPath(f"path must be str, got {type(path).__name__}")
    if _INVALID.search(path):
        raise InvalidPath(f"control characters in path: {path!r}")
    parts: list[str] = []
    for part in path.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                raise InvalidPath(f"path escapes root: {path!r}")
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


def _glob_match(parts: list[str], pat: list[str]) -> bool:
    """Segment-wise glob: '*' and '?' stop at '/', '**' spans any depth."""
    if not pat:
        return not parts
    head, rest = pat[0], pat[1:]
    if head == "**":
        if not rest:
            return True
        return any(_glob_match(parts[i:], rest) for i in range(len(parts) + 1))
    if not parts:
        return False
    if not _seg_match(parts[0], head):
        return False
    return _glob_match(parts[1:], rest)


def _seg_match(segment: str, pattern: str) -> bool:
    """One path segment: fnmatch semantics (*, ?, [seq]) with no '/' crossing,
    because the caller has already split on '/'."""
    import fnmatch
    import re
    return re.match(fnmatch.translate(pattern), segment) is not None


@dataclass(frozen=True)
class Caps:
    """Backend capabilities, surfaced so callers can adapt instead of guess."""
    real_dirs: bool
    atomic_write: bool
    native_rename: bool
    ranged_read: bool
    cheap_dir_stat: bool
