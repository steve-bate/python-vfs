"""context.py — per-request binding. The only module holding mutable state, and it
holds it in a ContextVar, so it is per-task/per-thread by construction.

  ASGI:  middleware sets the VFS for the request context.
  WSGI:  the same ContextVar works because Flask runs each request in its own
         context; a threading.local fallback is provided for the edge case of
         reusing a thread across requests with a stale token.

Both facades are available: `open_vfs()` (async) and `sync_vfs()` (sync).
"""
from __future__ import annotations

import contextvars
import threading

from .core import VFS
from .errors import NoVFSBound
from .sync import SyncVFS

_current: contextvars.ContextVar[VFS | None] = contextvars.ContextVar("current_vfs", default=None)
_fallback = threading.local()


def bind(vfs: VFS) -> contextvars.Token:
    """Bind a VFS to the current context. Returns a token; pass it to unbind()."""
    _fallback.vfs = vfs
    return _current.set(vfs)


def unbind(token: contextvars.Token) -> None:
    _current.reset(token)
    _fallback.vfs = None


def current() -> VFS:
    """The VFS for this request. Raises if nothing is bound."""
    vfs = _current.get()
    if vfs is None:
        vfs = getattr(_fallback, "vfs", None)
    if vfs is None:
        raise NoVFSBound("no VFS bound to this request; add the middleware")
    return vfs


def open_vfs() -> VFS:
    """Async callers: `vfs = open_vfs(); await vfs.read_text('a.txt')`."""
    return current()


# One sync facade per VFS, cached on the VFS object itself so a request-level
# `with` block is unnecessary and no state is shared between users.
def sync_vfs() -> SyncVFS:
    vfs = current()
    facade = getattr(vfs, "_sync_facade", None)
    if facade is None:
        facade = SyncVFS(vfs)
        object.__setattr__(vfs, "_sync_facade", facade)
    return facade
