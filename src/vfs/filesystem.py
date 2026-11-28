"""filesystem.py — the local-disk backend: POSIX directories.

Renamed from `LocalBackend`, which remains as an alias for backwards
compatibility. Containment is enforced here as well as in the core; all blocking
work is pushed to a worker thread via asyncio.to_thread; writes are atomic
(temp file + os.replace); symlink handling is explicit policy (see below).
"""
from __future__ import annotations

import asyncio
import os
import shutil
import stat
import tempfile
from typing import AsyncIterator

from .backend import Capabilities, Entry
from .errors import NotADirectory, NotFound, ReadOnly, Unsupported


# `tempfile.mkstemp` creates files 0600 by design. A written file should carry
# the deployment's normal mode instead, so capture the umask once at import
# (the get-and-restore dance is not safe to repeat from worker threads).
_UMASK = os.umask(0)
os.umask(_UMASK)
_DEFAULT_FILE_MODE = 0o666 & ~_UMASK


def _mode_read_only(st: os.stat_result) -> bool:
    """The POSIX read-only attribute: nobody has write permission."""
    return st.st_mode & 0o222 == 0


def _written_mode(target: str) -> int:
    """A written file keeps its prior mode, or gets the umask default."""
    try:
        return stat.S_IMODE(os.stat(target).st_mode)
    except OSError:
        return _DEFAULT_FILE_MODE


class FileSystemBackend:
    """POSIX directory. Containment is enforced here as well as in the core.

    All work is blocking and is pushed to a worker thread via asyncio.to_thread:
    that keeps the event loop free without pretending local disk is async.

    `symlinks` sets the *policy* for symlinks found inside the root —
    containment is not configurable:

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

    def scope(self, prefix: str, *, create: bool = False) -> "FileSystemBackend":
        """A FileSystemBackend rooted at `prefix` inside this one.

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
        return FileSystemBackend(real, symlinks=self.symlinks,
                                 _parent_root=self.root)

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
                            out.append(Entry(rel, rst.st_size, rst.st_mtime,
                                             read_only=_mode_read_only(rst)))
                        continue
                    out.append(Entry(rel, st.st_size, st.st_mtime,
                                     read_only=_mode_read_only(st)))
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
                        rst = os.stat(real)
                        out.append(Entry(rel, 0, rst.st_mtime, is_dir=True,
                                         read_only=_mode_read_only(rst)))
                    elif os.path.isfile(real):
                        rst = os.stat(real)
                        out.append(Entry(rel, rst.st_size, rst.st_mtime,
                                         read_only=_mode_read_only(rst)))
                    continue
                st = e.stat(follow_symlinks=False)
                if e.is_dir(follow_symlinks=False):
                    out.append(Entry(rel, 0, st.st_mtime, is_dir=True,
                                     read_only=_mode_read_only(st)))
                elif e.is_file(follow_symlinks=False):
                    out.append(Entry(rel, st.st_size, st.st_mtime,
                                     read_only=_mode_read_only(st)))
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
        return Entry(key, st.st_size, st.st_mtime, is_dir=os.path.isdir(real),
                     read_only=_mode_read_only(st))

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

    @staticmethod
    def _refuse_read_only(real: str, key: str) -> None:
        """Refuse to mutate a regular file whose mode has no write bit.

        POSIX itself would allow the replace/unlink when the *directory* is
        writable, so this deliberately enforces the read-only attribute the
        metadata advertises — otherwise `Entry.read_only` and behaviour disagree.
        """
        try:
            st = os.stat(real)
        except OSError:
            return
        if stat.S_ISREG(st.st_mode) and _mode_read_only(st):
            raise ReadOnly(key)

    def _write(self, key: str, data: bytes) -> None:
        target = self._target(key)
        self._refuse_read_only(target, key)
        os.makedirs(os.path.dirname(target) or self.root, exist_ok=True)
        mode = _written_mode(target)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target) or self.root)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp, mode)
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
        self._refuse_read_only(real, key)
        os.unlink(real)

    def _mkdir(self, key: str) -> None:
        os.makedirs(self._target(key), exist_ok=True)

    def _ensure_dir(self, key: str) -> None:
        """Idempotent makedirs. A file in the way is NotADirectory, not a raw OSError."""
        if not key:
            return                          # the backend root exists by construction
        target = self._target(key)
        if os.path.lexists(target) and not os.path.isdir(target):
            raise NotADirectory(key)        # a file (or a dangling link) occupies the key
        try:
            os.makedirs(target, exist_ok=True)
        except NotADirectoryError:
            raise NotADirectory(key) from None   # a file occupies a parent component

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
        if os.path.lexists(d):
            # clobbering an existing read-only file is a write to it
            self._refuse_read_only(d, dst)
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

    async def ensure_dir(self, key: str) -> None:
        await asyncio.to_thread(self._ensure_dir, key)

    async def rmtree(self, key: str) -> None:
        await asyncio.to_thread(self._rmtree, key)

    async def rename(self, src: str, dst: str) -> None:
        await asyncio.to_thread(self._rename, src, dst)


# Backwards-compat alias: `LocalBackend` was the original name.
LocalBackend = FileSystemBackend