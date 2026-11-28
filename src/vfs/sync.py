"""sync.py — the sync facade. Same semantics as core.py, driven by it.

Two modes:
  * Plain thread (Flask, scripts, sync workers): runs the coroutine on a private
    event loop. No nesting, no interference with anything else in the process.
  * Inside a running event loop: raises SyncInEventLoop rather than deadlocking —
    you cannot block an async worker on itself. Use the async API there.
"""
from __future__ import annotations

import asyncio
import threading
from typing import (Any, AsyncIterator, Awaitable, Coroutine, Iterator,
                    TypeVar)

from .backend import Capabilities
from .core import VFS
from .errors import SyncInEventLoop, VFSError

T = TypeVar("T")


class SyncVFS:
    """Synchronous, thread-confined facade over the async VFS core."""

    def __init__(self, vfs: VFS) -> None:
        self._async = vfs
        self.caps: Capabilities = vfs.caps
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()

    # ---------- plumbing ----------
    def _get_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
            return self._loop

    def _run(self, coro: Coroutine[Any, Any, T] | Awaitable[T]) -> T:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass                                   # no loop: safe to block
        else:
            # close the coroutine we are refusing to run, so it is not "never awaited"
            if isinstance(coro, Coroutine):
                coro.close()
            raise SyncInEventLoop(
                "sync VFS call inside a running event loop would deadlock; "
                "use the async API (await vfs.*) inside async code"
            )
        result: T = self._get_loop().run_until_complete(coro)
        return result

    def close(self) -> None:
        with self._lock:
            if self._loop is not None and not self._loop.is_closed():
                self._loop.close()
            self._loop = None

    def __enter__(self) -> "SyncVFS":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    # ---------- read / metadata ----------
    def exists(self, path: str) -> bool: return self._run(self._async.exists(path))
    def isfile(self, path: str) -> bool: return self._run(self._async.isfile(path))
    def isdir(self, path: str) -> bool: return self._run(self._async.isdir(path))
    def info(self, path: str) -> dict: return self._run(self._async.info(path))
    def size(self, path: str) -> int: return self._run(self._async.size(path))
    def usage(self, path: str = "") -> int: return self._run(self._async.usage(path))
    def listdir(self, path: str = "") -> list[str]: return self._run(self._async.listdir(path))
    def read(self, path: str, offset: int = 0, length: int | None = None) -> bytes:
        return self._run(self._async.read(path, offset, length))
    def read_text(self, path: str, encoding: str = "utf-8", errors: str = "strict") -> str:
        return self._run(self._async.read_text(path, encoding, errors))
    def glob(self, pattern: str) -> list[str]: return self._run(self._async.glob(pattern))

    def iterdir(self, path: str = "", *, recursive: bool = False) -> Iterator[str]:
        yield from self._drain(self._async.iterdir(path, recursive=recursive))

    def walk(self, path: str = "") -> Iterator[tuple[str, list[str], list[str]]]:
        yield from self._drain(self._async.walk(path))

    def _drain(self, agen: AsyncIterator[T]) -> Iterator[T]:
        """Drive an async generator from sync code.

        Each step must run on the SAME event loop, and StopAsyncIteration must
        end the loop rather than escape it — a bare `except` around the yield
        swallows the generator's real return value.
        """
        loop = self._get_loop()
        try:
            while True:
                try:
                    item = loop.run_until_complete(agen.__anext__())
                except StopAsyncIteration:
                    return
                yield item
        finally:
            aclose = getattr(agen, "aclose", None)
            if aclose is not None:
                loop.run_until_complete(aclose())

    # ---------- write ----------
    def write(self, path: str, data: bytes) -> None: self._run(self._async.write(path, data))
    def write_text(self, path: str, text: str, encoding: str = "utf-8") -> None:
        self._run(self._async.write_text(path, text, encoding))
    def append(self, path: str, data: bytes) -> None: self._run(self._async.append(path, data))
    def touch(self, path: str) -> None: self._run(self._async.touch(path))
    def mkdir(self, path: str, *, parents: bool = False) -> None:
        self._run(self._async.mkdir(path, parents=parents))
    def ensure_dir(self, path: str) -> None: self._run(self._async.ensure_dir(path))
    def remove(self, path: str) -> None: self._run(self._async.remove(path))
    def removedir(self, path: str) -> None: self._run(self._async.removedir(path))
    def rmtree(self, path: str) -> None: self._run(self._async.rmtree(path))
    def copy(self, src: str, dst: str) -> None: self._run(self._async.copy(src, dst))
    def copy_tree(self, src: str, dst: str) -> None: self._run(self._async.copy_tree(src, dst))
    def move(self, src: str, dst: str) -> None: self._run(self._async.move(src, dst))

    def subdir(self, path: str) -> "SyncVFS":
        return SyncVFS(self._run(self._async.subdir(path)))

    def open(self, path: str, mode: str = "r") -> "_SyncStream":
        return _SyncStream(self._async, path, mode)


class _SyncStream:
    """Sync streaming file object wrapping the async core Stream, so
    `with fs.open(p, "rb") as f:` works in Flask code without the caller
    ever seeing a coroutine. Binary-first and seekable; `read_text()` and
    `write_text()` give the old text-object convenience."""

    def __init__(self, vfs: VFS, path: str, mode: str = "r") -> None:
        self._vfs = vfs
        self._path = path
        self._mode = mode
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stream: Any = None

    def _get_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
        return self._loop

    def _enter(self) -> Any:
        stream = self._vfs.open(self._path, self._mode)
        return self._get_loop().run_until_complete(stream.__aenter__())

    def __enter__(self) -> "_SyncStream":
        self._stream = self._enter()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._stream is not None:
            self._get_loop().run_until_complete(
                self._stream.__aexit__(exc_type, exc, tb))
            self._stream = None
        if self._loop is not None and not self._loop.is_closed():
            self._loop.close()
            self._loop = None

    def _need_stream(self) -> Any:
        if self._stream is None:
            raise VFSError("file not opened (use 'with fs.open(...)')")
        return self._stream

    # ---------- binary ----------
    def read(self, size: int | None = -1) -> bytes:
        out: bytes = self._get_loop().run_until_complete(
            self._need_stream().read(size))
        return out

    def write(self, data: bytes) -> int:
        written: int = self._get_loop().run_until_complete(
            self._need_stream().write(data))
        return written

    def seek(self, offset: int, whence: int = 0) -> int:
        pos: int = self._get_loop().run_until_complete(
            self._need_stream().seek(offset, whence))
        return pos

    def tell(self) -> int:
        pos: int = self._get_loop().run_until_complete(
            self._need_stream().tell())
        return pos

    def flush(self) -> None:
        self._get_loop().run_until_complete(self._need_stream().flush())

    def readline(self) -> bytes:
        line: bytes = self._get_loop().run_until_complete(
            self._need_stream().readline())
        return line

    # ---------- text convenience ----------
    def read_text(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        text: str = self._get_loop().run_until_complete(
            self._need_stream().read_text(encoding, errors))
        return text

    def write_text(self, text: str, encoding: str = "utf-8") -> int:
        written: int = self._get_loop().run_until_complete(
            self._need_stream().write_text(text, encoding))
        return written

    def close(self) -> None:
        if self._stream is not None:
            self._get_loop().run_until_complete(self._stream.aclose())
            self._stream = None
        if self._loop is not None and not self._loop.is_closed():
            self._loop.close()
            self._loop = None

    # ---------- introspection ----------
    def readable(self) -> bool:
        out: bool = self._need_stream().readable()
        return out

    def writable(self) -> bool:
        out: bool = self._need_stream().writable()
        return out

    def seekable(self) -> bool:
        return True

    @property
    def closed(self) -> bool:
        return self._stream is None

    @property
    def name(self) -> str:
        return "/" + self._path

    @property
    def mode(self) -> str:
        return self._mode
