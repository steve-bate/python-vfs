"""vfs — minimal multi-tenant virtual filesystem. Async-native core, sync facade."""
from __future__ import annotations

from typing import Any

from .backend import (
    Backend, Capabilities, Entry, FileSystemBackend, LocalBackend,
    AsyncMemoryObjectStore,
)
from .composite import CompositeBackend, ReadOnlyBackend
from .context import bind, current, open_vfs, sync_vfs, unbind
from .errors import NoVFSBound as NoVFSBound
from .core import VFS
from .core import Stream
from .errors import (
    AlreadyExists, Conflict, DirectoryNotEmpty, InvalidPath, IsADirectory,
    MountConflict, NoVFSBound, NotADirectory, NotFound, ReadOnly,
    SyncInEventLoop, Unsupported, VFSError,
)
from .sync import SyncVFS

__all__ = [
    "VFS", "Stream", "SyncVFS", "Backend", "Capabilities", "Entry",
    "FileSystemBackend", "LocalBackend", "AsyncMemoryObjectStore", "S3Backend",
    "VFSError",
    "NotFound", "NotADirectory", "IsADirectory", "AlreadyExists",
    "DirectoryNotEmpty", "InvalidPath", "Unsupported", "ReadOnly", "Conflict",
    "MountConflict", "SyncInEventLoop", "NoVFSBound",
    "CompositeBackend", "ReadOnlyBackend",
    "bind", "unbind", "current", "open_vfs", "sync_vfs", "user_vfs",
]


def __getattr__(name: str) -> Any:              # module-level __getattr__ (PEP 562)
    """Lazily expose S3Backend so `import vfs` stays stdlib-only.

    `vfs.S3Backend` triggers the boto3 import; its ImportError carries the
    install hint from s3.py. Everything else resolves normally.
    """
    if name == "S3Backend":
        from .s3 import S3Backend
        return S3Backend
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Per-user root helper: one VFS per user, rooted at their own prefix.
USER_PREFIX = "users"


def user_vfs(backend: Backend, user_id: str, *, create: bool = True) -> VFS:
    """A VFS rooted at one user's own area.

    The id is validated (no separators, no traversal tokens) and the root is
    created on first use. Containment is enforced by the scoped backend, so this
    is the single place that decides what "the current user's root" means.
    """
    uid = str(user_id)
    if not uid or "/" in uid or uid in (".", "..") or "\\" in uid or "\x00" in uid:
        raise InvalidPath(f"invalid user id: {user_id!r}")
    scoped = backend.scope(f"{USER_PREFIX}/{uid}", create=create)
    return VFS(scoped)
