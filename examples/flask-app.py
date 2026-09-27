"""flask-app.py — the SAME service code, mounted in Flask (sync only).

Run from the repo root (after `uv sync --extra examples`):

    uv run flask --app examples.flask-app:flask_app run --port 5001

In-process check:

    uv run python -m examples.flask-app

The point of the sync facade: the application logic is written once against the
async core, and Flask routes drive it through the sync facade. The routes never
see a coroutine, and nothing in the service layer knows which backend is behind
it.
"""
from __future__ import annotations

import json
import os
from typing import Any

from vfs import (
    AsyncMemoryObjectStore, Backend, InvalidPath, LocalBackend, NotFound,
    SyncVFS, VFS, bind, sync_vfs, unbind,
)

# ----------------------------------------------------------------- storage
# One backend for the whole process. Local disk by default; set
# VFS_BACKEND=memory to switch to the object-store-shaped backend, proving the
# application code does not care which it is.
def make_backend() -> Backend:
    if os.environ.get("VFS_BACKEND", "local") == "memory":
        return AsyncMemoryObjectStore()
    return LocalBackend(os.environ.get("VFS_ROOT", "/tmp/vfs-store"))


BACKEND = make_backend()


# --------------------------------------------------------------- service layer
# Plain sync service functions. They are written against the SyncVFS facade, so
# a Flask route can call them directly, and no framework imports appear here.
def svc_list(fs: SyncVFS, path: str = "") -> dict[str, Any]:
    return {"path": "/" + path, "entries": fs.listdir(path)}


def svc_read(fs: SyncVFS, path: str) -> dict[str, Any]:
    return {"path": "/" + path, "content": fs.readtext(path),
            "size": fs.size(path)}


def svc_write(fs: SyncVFS, path: str, content: str) -> dict[str, Any]:
    fs.writetext(path, content)
    return {"path": "/" + path, "written": len(content.encode())}


def svc_delete(fs: SyncVFS, path: str) -> dict[str, Any]:
    fs.remove(path)
    return {"deleted": "/" + path}


def svc_usage(fs: SyncVFS, quota: int | None = None) -> dict[str, Any]:
    used = fs.usage("")
    out = {"bytes": used}
    if quota:
        out |= {"quota": quota, "remaining": max(0, quota - used)}
    return out


# -------------------------------------------------------------------- Flask
from flask import Flask, Response, jsonify, request

flask_app = Flask(__name__)


def _user_vfs(user: str) -> VFS:
    """Build the caller's VFS: one per user, rooted at their own prefix."""
    import vfs
    return vfs.user_vfs(BACKEND, user)


@flask_app.before_request
def _bind_vfs() -> None:
    """Bind the caller's filesystem to this request context.

    The facade is created and remembered here, then closed in teardown, so each
    request gets its own event loop and no loop state crosses requests.
    """
    user = (request.view_args or {}).get("user") or request.args.get("user")
    if user:
        vfs = _user_vfs(user)
        request.environ["vfs_token"] = bind(vfs)
        request.environ["vfs_facade"] = SyncVFS(vfs)


@flask_app.teardown_request
def _unbind_vfs(exc: BaseException | None = None) -> None:
    facade = request.environ.get("vfs_facade")
    if facade is not None:
        facade.close()              # release the per-request event loop
    token = request.environ.get("vfs_token")
    if token is not None:
        unbind(token)


@flask_app.get("/files/<user>")
def flask_list(user: str) -> Response:
    return jsonify(sync_vfs().listdir(""))


@flask_app.route("/files/<user>/<path:rel>", methods=["GET", "PUT", "DELETE"])
def flask_file(user: str, rel: str) -> Response | tuple[Response, int]:
    fs = sync_vfs()
    try:
        if request.method == "GET":
            return Response(fs.readtext(rel), mimetype="text/plain")
        if request.method == "PUT":
            fs.writetext(rel, request.get_data(as_text=True))
            return jsonify({"written": rel}), 201
        fs.remove(rel)
        return jsonify({"deleted": rel})
    except InvalidPath as e:
        return jsonify({"error": str(e)}), 400
    except NotFound as e:
        return jsonify({"error": str(e)}), 404


@flask_app.get("/whoami/<user>")
def flask_whoami(user: str) -> Response:
    """Proves the ambient binding works without passing the VFS around."""
    from vfs import sync_vfs as cur
    fs = cur()
    fs.writetext("last-seen.txt", f"hello {user}\n")
    return jsonify({"user": user, "files": fs.listdir("")})


@flask_app.get("/usage/<user>")
def flask_usage(user: str) -> Response:
    return jsonify({"bytes": sync_vfs().usage("")})


@flask_app.get("/healthz")
def flask_health() -> Response:
    return jsonify({"ok": True, "backend": type(BACKEND).__name__})


# ---------------------------------------------------------- demo / self-test
def _demo() -> str:
    """Run the service functions through the sync facade, in-process."""
    if isinstance(BACKEND, AsyncMemoryObjectStore):
        BACKEND._objects.clear()   # in-process store: start from a clean slate
    a = SyncVFS(_user_vfs("alice"))
    b = SyncVFS(_user_vfs("bob"))

    with a, b:                                      # closed loops on exit
        svc_write(a, "notes.txt", "alice notes")
        svc_write(b, "notes.txt", "bob notes")
        a_read = svc_read(a, "notes.txt")
        b_read = svc_read(b, "notes.txt")
        listing = svc_list(a)
        usage = svc_usage(a, quota=1024)

    return json.dumps({"alice": {"read": a_read["content"],
                                 "list": listing["entries"],
                                 "usage": usage}})


if __name__ == "__main__":
    print(_demo())   # not a server: safe to run directly
