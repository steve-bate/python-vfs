"""vfs — minimal multi-tenant virtual filesystem. Async-native core, sync facade."""

from .backend import Backend, Capabilities, Entry, LocalBackend, AsyncMemoryObjectStore
from .context import bind, current, open_vfs, sync_vfs, unbind
from .errors import NoVFSBound as NoVFSBound
from .core import VFS
from .errors import (
    AlreadyExists, Conflict, DirectoryNotEmpty, InvalidPath, IsADirectory,
    NoVFSBound, NotADirectory, NotFound, SyncInEventLoop, Unsupported, VFSError,
)
from .sync import SyncVFS

__all__ = [
    "VFS", "SyncVFS", "Backend", "Capabilities", "Entry", "LocalBackend",
    "AsyncMemoryObjectStore", "VFSError", "NotFound", "NotADirectory",
    "IsADirectory", "AlreadyExists", "DirectoryNotEmpty", "InvalidPath",
    "Unsupported", "Conflict", "SyncInEventLoop", "NoVFSBound",
    "bind", "unbind", "current", "open_vfs", "sync_vfs", "user_vfs",
]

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
