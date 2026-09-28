"""composite.py — a backend that mounts other backends into a root namespace.

A `CompositeBackend` implements the full `Backend` protocol, so a `VFS` built on
it inherits every core semantic (glob, walk, usage, move, copy_tree, subdir, the
sync facade) with no duplicated logic. It routes keys by longest prefix between a
root backend and a flat table of mounts:

  * `mount(path, target)` puts `target` (a Backend, or a VFS whose scoped backend
    is used) at `path` in the root's namespace.
  * A path *at or under* a mount delegates to that mount's backend; everything
    else delegates to the root.
  * Root keys hidden under a mount are shadowed — invisible but untouched. An
    `on_shadow="error"` mount refuses if the root already has keys there.
  * Mounts do not nest (a mount under a mount, or over an existing mount, is a
    `MountConflict`). The table stays flat; longest-prefix routing already
    anticipates nesting later.
  * `rmtree`/`rename`/`removedir` at a mount point, or a `rmtree` that would
    reach *over* a mount, raise `MountConflict` — the shadowed keys must not be
    disturbed behind the caller's back. `unmount()` is the way to remove a mount.

Read-only mounts wrap the target in `ReadOnlyBackend`, whose mutators raise
`Unsupported` while reads and listing delegate.

The composite reports `caps` as the conjunction of the root and every mount, so
the core adapts automatically: a mix of local (native rename, real dirs) and
object-store (no rename, implied dirs) backends degrades to the weakest link.
With any mount present, `native_rename` is reported False so the core's `move`
falls back to the copy+delete path, which routes correctly per entry.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, AsyncIterator

from .backend import Backend, Capabilities, Entry
from .errors import (AlreadyExists, InvalidPath, IsADirectory, MountConflict,
                     NotFound, ReadOnly, Unsupported)

if TYPE_CHECKING:
    from .core import VFS

_INVALID = re.compile(r"[\x00-\x1f]")


def _as_read_only(e: Entry) -> Entry:
    """The same entry, marked read-only (a read-only mount makes every path so)."""
    return Entry(e.key, e.size, e.mtime, e.is_dir, True, e.mount)


def _norm_mount(path: str) -> str:
    """A mount path -> a clean, non-empty, traversal-free key."""
    if not isinstance(path, str):
        raise InvalidPath(f"path must be str, got {type(path).__name__}")
    if _INVALID.search(path):
        raise InvalidPath(f"control characters in path: {path!r}")
    parts: list[str] = []
    for part in path.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise InvalidPath(f"mount path escapes root: {path!r}")
        parts.append(part)
    key = "/".join(parts)
    if not key:
        raise InvalidPath("cannot mount at the root")
    return key


def _strictly_under(key: str, prefix: str) -> bool:
    """Is `key` strictly deeper than `prefix`? ('' means "the root".)"""
    if not prefix:
        return bool(key)
    return key.startswith(prefix + "/")


def _top_segment(key: str, prefix: str) -> str:
    """The first segment of `key` below `prefix`."""
    rest = key[len(prefix) + 1:] if prefix else key
    return rest.split("/", 1)[0]


class CompositeBackend:
    """A namespace: a root backend plus backends mounted at fixed paths."""

    def __init__(self, root: Backend) -> None:
        self._root = root
        self._mounts: dict[str, Backend] = {}
        self.caps: Capabilities = root.caps

    # ---------- mounting ----------
    async def mount(self, path: str, target: "Backend | VFS", *,
                    read_only: bool = False, on_shadow: str = "allow") -> None:
        """Mount `target` at `path` in the root namespace.

        Parameters
        ----------
        path:
            Where the mount appears. Normalised like any path (`.` dropped,
            `\\` treated as a separator); control characters, `..`, or the
            empty path raise `InvalidPath` (a mount cannot sit at the root).
        target:
            A `Backend`, or a `VFS` whose already-scoped backend is used (the
            public `VFS.backend` property). Mounting a rooted VFS anchors the
            mount at that VFS's own root rather than the storage root.
        read_only:
            Wrap the target so `write`/`delete`/`mkdir`/`rmtree`/`rename` raise
            `Unsupported` while reads and listing pass through. Preserved under
            `subdir()`.
        on_shadow:
            ``"allow"`` (default) silently shadows any root keys already under
            `path` — they stay stored but become invisible until `unmount`.
            ``"error"`` refuses the mount instead, raising `AlreadyExists` if
            the root holds anything at or under `path`. Any other value raises
            `InvalidPath`.

        Raises
        ------
        MountConflict:
            `path` duplicates an existing mount, or nests under/over one.
        InvalidPath:
            bad `path` (root, traversal, control characters) or unknown
            `on_shadow`.
        AlreadyExists:
            only with `on_shadow="error"`, when the root already has keys there.
        """
        key = _norm_mount(path)
        if key in self._mounts:
            raise MountConflict(f"already mounted at {path!r}")
        for mpath in self._mounts:
            if key.startswith(mpath + "/") or mpath.startswith(key + "/"):
                raise MountConflict(
                    f"mount {path!r} would nest with existing mount {mpath!r}")
        if on_shadow not in ("allow", "error"):
            raise InvalidPath(f"unknown on_shadow {on_shadow!r}")
        from .core import VFS
        t = target.backend if isinstance(target, VFS) else target
        if read_only:
            t = ReadOnlyBackend(t)
        if on_shadow == "error" and await self._root_has(key):
            raise AlreadyExists(f"root already has entries under {path!r}")
        self._mounts[key] = t
        self._recompute_caps()

    def _add_mount(self, key: str, backend: Backend) -> None:
        """Internal, sync, already-validated mount (used by `scope`)."""
        self._mounts[key] = backend
        self._recompute_caps()

    def unmount(self, path: str) -> None:
        key = _norm_mount(path)
        if key not in self._mounts:
            raise NotFound(path)
        del self._mounts[key]
        self._recompute_caps()

    async def _root_has(self, key: str) -> bool:
        """Does the root backend already hold anything at or under `key`?"""
        if await self._root.stat(key) is not None:
            return True
        async for _ in self._root.list(key, recursive=True):
            return True
        return False

    # ---------- routing ----------
    def _route(self, key: str) -> tuple[Backend, str, str]:
        """(backend, mount_path, rest). mount_path is '' for the root."""
        if not key:
            return self._root, "", ""
        for mpath, b in self._mounts.items():
            if key == mpath:
                return b, mpath, ""
            if key.startswith(mpath + "/"):
                return b, mpath, key[len(mpath) + 1:]
        return self._root, "", key

    def _shadowed(self, key: str) -> bool:
        return self._route(key)[0] is not self._root

    def _recompute_caps(self) -> None:
        """caps = the weakest link across the root and every mount. Kept as a
        plain attribute (the Backend protocol requires a settable `caps`)."""
        base = self._root.caps
        if not self._mounts:
            self.caps = base
            return
        c = base
        for b in self._mounts.values():
            m = b.caps
            c = Capabilities(
                real_dirs=c.real_dirs and m.real_dirs,
                atomic_write=c.atomic_write and m.atomic_write,
                native_rename=False,        # mounts force copy+delete moves
                ranged_read=c.ranged_read and m.ranged_read,
                cheap_dir_stat=c.cheap_dir_stat and m.cheap_dir_stat,
            )
        self.caps = c

    # ---------- listing ----------
    async def list(self, prefix: str, *, recursive: bool = False) -> AsyncIterator[Entry]:
        backend, mpath, rest = self._route(prefix)
        if backend is not self._root:
            # at/under a mount: the whole subtree is the mount's.
            ro_mount = isinstance(backend, ReadOnlyBackend)
            async for e in backend.list(rest, recursive=recursive):
                yield Entry(f"{mpath}/{e.key}" if e.key else mpath,
                            e.size, e.mtime, e.is_dir,
                            True if ro_mount else e.read_only, e.mount)
            return

        seen: set[str] = set()
        async for e in self._root.list(prefix, recursive=recursive):
            if self._shadowed(e.key):
                continue
            if e.key not in seen:
                seen.add(e.key)
                yield e

        for mpath, mb in sorted(self._mounts.items()):
            if not _strictly_under(mpath, prefix):
                continue
            if recursive:
                async for e in mb.list("", recursive=True):
                    if e.is_dir:
                        continue
                    k = f"{mpath}/{e.key}"
                    if k not in seen:
                        seen.add(k)
                        yield Entry(k, e.size, e.mtime, False, e.read_only, e.mount)
            else:
                child = f"{prefix}/{_top_segment(mpath, prefix)}" if prefix \
                    else _top_segment(mpath, prefix)
                if child not in seen:
                    seen.add(child)
                    yield Entry(child, 0, 0.0, is_dir=True,
                                read_only=True if isinstance(mb, ReadOnlyBackend) else None,
                                mount=True)

    # ---------- metadata / read ----------
    async def stat(self, key: str) -> Entry | None:
        backend, mpath, rest = self._route(key)
        if backend is self._root:
            return await self._root.stat(key)
        if not rest:
            return Entry(key, 0, 0.0, is_dir=True,
                         read_only=True if isinstance(backend, ReadOnlyBackend) else None,
                         mount=True)
        e = await backend.stat(rest)
        if e is None:
            return None
        return Entry(key, e.size, e.mtime, e.is_dir, e.read_only, e.mount)

    async def read(self, key: str, offset: int = 0, length: int | None = None) -> bytes:
        backend, _mpath, rest = self._route(key)
        if backend is self._root:
            return await self._root.read(key, offset, length)
        if not rest:
            raise IsADirectory(key)
        return await backend.read(rest, offset, length)

    # ---------- write / mutate ----------
    async def write(self, key: str, data: bytes) -> None:
        backend, _mpath, rest = self._route(key)
        if backend is self._root:
            await self._root.write(key, data)
        elif not rest:
            raise IsADirectory(key)
        else:
            await backend.write(rest, data)

    async def delete(self, key: str) -> None:
        backend, _mpath, rest = self._route(key)
        if backend is self._root:
            await self._root.delete(key)
        elif not rest:
            raise IsADirectory(key)
        else:
            await backend.delete(rest)

    async def mkdir(self, key: str) -> None:
        backend, _mpath, rest = self._route(key)
        if backend is self._root:
            await self._root.mkdir(key)
        elif not rest:
            raise AlreadyExists(key)        # the mount point is already a directory
        else:
            await backend.mkdir(rest)

    async def ensure_dir(self, key: str) -> None:
        backend, _mpath, rest = self._route(key)
        if backend is self._root:
            await self._root.ensure_dir(key)
        elif not rest:
            return                          # the mount point is a directory already
        else:
            await backend.ensure_dir(rest)

    async def rmtree(self, key: str) -> None:
        backend, _mpath, rest = self._route(key)
        if backend is self._root:
            if any(_strictly_under(m, key) for m in self._mounts):
                raise MountConflict(
                    f"cannot rmtree across a mount point under {key!r}")
            await self._root.rmtree(key)
        elif not rest:
            raise MountConflict(
                f"cannot rmtree a mount point {key!r}; use unmount()")
        else:
            await backend.rmtree(rest)

    async def rename(self, src: str, dst: str) -> None:
        # The core's `move()` consults `caps.native_rename`, which is False
        # whenever a mount exists, and falls back to copy+delete (which routes
        # per entry). So this is only reached with no mounts — honour the leaf
        # contract: backends that report no native rename raise Unsupported.
        if self._mounts:
            raise Unsupported("composite with mounts has no native rename")
        await self._root.rename(src, dst)

    # ---------- scoping ----------
    def scope(self, prefix: str, *, create: bool = False) -> Backend:
        if not prefix:
            return self
        key = _norm_mount(prefix)
        backend, _mpath, rest = self._route(key)
        if backend is not self._root:
            # at/under a mount: scope into that backend (read-only preserved).
            if not rest:
                return backend
            return backend.scope(rest, create=create)
        child = CompositeBackend(self._root.scope(key, create=create))
        for mpath, b in sorted(self._mounts.items()):
            if _strictly_under(mpath, key):
                child._add_mount(mpath[len(key) + 1:], b)
        return child


class ReadOnlyBackend:
    """Wraps a backend so writes raise `Unsupported`; reads and listing pass through.

    `scope()` preserves the read-only wrapper, so a read-only mount stays
    read-only under `subdir()`.
    """

    def __init__(self, inner: Backend) -> None:
        self._inner = inner
        self.caps = Capabilities(
            real_dirs=inner.caps.real_dirs,
            atomic_write=False,
            native_rename=False,
            ranged_read=inner.caps.ranged_read,
            cheap_dir_stat=inner.caps.cheap_dir_stat,
        )

    def scope(self, prefix: str, *, create: bool = False) -> "ReadOnlyBackend":
        if not prefix:
            return self
        return ReadOnlyBackend(self._inner.scope(prefix, create=create))

    async def list(self, prefix: str, *, recursive: bool = False) -> AsyncIterator[Entry]:
        async for e in self._inner.list(prefix, recursive=recursive):
            yield _as_read_only(e)

    async def stat(self, key: str) -> Entry | None:
        e = await self._inner.stat(key)
        return None if e is None else _as_read_only(e)

    async def read(self, key: str, offset: int = 0, length: int | None = None) -> bytes:
        return await self._inner.read(key, offset, length)

    async def write(self, key: str, data: bytes) -> None:
        raise ReadOnly("mount is read-only")

    async def delete(self, key: str) -> None:
        raise ReadOnly("mount is read-only")

    async def mkdir(self, key: str) -> None:
        raise ReadOnly("mount is read-only")

    async def ensure_dir(self, key: str) -> None:
        raise ReadOnly("mount is read-only")

    async def rmtree(self, key: str) -> None:
        raise ReadOnly("mount is read-only")

    async def rename(self, src: str, dst: str) -> None:
        raise ReadOnly("mount is read-only")


__all__ = ["CompositeBackend", "ReadOnlyBackend"]
