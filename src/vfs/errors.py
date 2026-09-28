"""errors.py — the exception vocabulary, shared by the core and all backends.

Backends raise these directly, so the core needs no translation layer and
`except vfs.NotFound` works whatever the storage behind it.
"""
from __future__ import annotations


class VFSError(Exception):
    """Base for everything this package raises."""


class NotFound(VFSError): ...
class NotADirectory(VFSError): ...
class IsADirectory(VFSError): ...
class AlreadyExists(VFSError): ...
class DirectoryNotEmpty(VFSError): ...
class InvalidPath(VFSError): ...
class Unsupported(VFSError):
    """Backend cannot do this natively (no rename, no empty directories, ...)."""


class ReadOnly(Unsupported):
    """The target is read-only, so mutating it is refused.

    Raised for a file/directory whose mode has no write bit, and for anything
    under a read-only mount. Subclasses `Unsupported` so existing
    `except Unsupported` handlers (and the read-only mount's original error
    type) keep working.
    """


class Conflict(VFSError):
    """Lost a concurrent race between check and act."""


class MountConflict(VFSError):
    """An operation would cross or disturb a mount point.

    Raised when mounting would nest inside another mount (or duplicate one),
    and when a removal or rename would reach over a mount point — because the
    shadowed keys in the root underneath the mount would be disturbed or made
    unreachable in ways the caller cannot see.
    """


class SyncInEventLoop(VFSError):
    """The sync API was called from inside a running event loop."""


class NoVFSBound(VFSError):
    """No filesystem is bound to this request; add the middleware."""


__all__ = [
    "VFSError", "NotFound", "NotADirectory", "IsADirectory", "AlreadyExists",
    "DirectoryNotEmpty", "InvalidPath", "Unsupported", "ReadOnly", "Conflict",
    "MountConflict", "SyncInEventLoop", "NoVFSBound",
]
