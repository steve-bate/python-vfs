"""app.py — the SAME service code, mounted in Flask (sync) and ASGI (async).

Run from the repo root (after `uv sync --extra examples`):

    uv run flask --app examples.app:flask_app run --port 5001
    uv run python -m uvicorn examples.app:asgi_app --port 5002

In-process check that both facades agree:

    uv run python -m examples.app

The point of the dual facade: the application logic is written once against the
async core. Flask routes call the sync facade; ASGI routes await the core.
Neither knows which backend is behind it.

Run:
    flask --app app:flask_app run --port 5001
    python -m uvicorn app:asgi_app --port 5002
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable

from vfs import AsyncMemoryObjectStore, Backend, InvalidPath, LocalBackend, NotFound, VFS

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
# Pure async service functions. Callable from ASGI directly, and driven by the
# sync facade under Flask. No framework imports here at all.
async def svc_list(vfs: VFS, path: str = "") -> dict[str, Any]:
    return {"path": "/" + path, "entries": await vfs.listdir(path)}


async def svc_read(vfs: VFS, path: str) -> dict[str, Any]:
    return {"path": "/" + path, "content": await vfs.readtext(path),
            "size": await vfs.size(path)}


async def svc_write(vfs: VFS, path: str, content: str) -> dict[str, Any]:
    await vfs.writetext(path, content)
    return {"path": "/" + path, "written": len(content.encode())}


async def svc_delete(vfs: VFS, path: str) -> dict[str, Any]:
    await vfs.remove(path)
    return {"deleted": "/" + path}


async def svc_usage(vfs: VFS, quota: int | None = None) -> dict[str, Any]:
    used = await vfs.usage("")
    out = {"bytes": used}
    if quota:
        out |= {"quota": quota, "remaining": max(0, quota - used)}
    return out


# --------------------------------------------------------------------- ASGI
async def asgi_app(
    scope: dict[str, Any],
    receive: Callable[[], Any],
    send: Callable[[dict[str, Any]], Any],
) -> None:
    """Minimal ASGI app: /files/{user}/{path}, GET/PUT/DELETE."""
    if scope["type"] != "http":
        return
    path = scope["path"].strip("/")
    parts = path.split("/")
    if len(parts) < 2 or parts[0] != "files":
        return await _send(send, 404, {"error": "use /files/{user}/{path}"})
    user, rel = parts[1], "/".join(parts[2:])
    method = scope["method"]
    try:
        vfs = _user_vfs(user)
        if method == "GET" and not rel:
            body = await svc_list(vfs)
        elif method == "GET":
            body = await svc_read(vfs, rel)
        elif method == "PUT":
            length = int(dict(scope["headers"]).get(b"content-length", b"0"))
            raw = b""
            while len(raw) < length:
                event = await receive()
                raw += event.get("body", b"")
            body = await svc_write(vfs, rel, raw.decode())
        elif method == "DELETE":
            body = await svc_delete(vfs, rel)
        else:
            return await _send(send, 405, {"error": "method not allowed"})
        await _send(send, 200, body)
    except InvalidPath as e:
        await _send(send, 400, {"error": str(e)})
    except NotFound as e:
        await _send(send, 404, {"error": str(e)})
    except Exception as e:                              # noqa: BLE001
        await _send(send, 500, {"error": type(e).__name__, "detail": str(e)})


async def _send(send: Callable[[dict[str, Any]], Any], status: int,
                payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


# -------------------------------------------------------------------- Flask
from flask import Flask, Response, jsonify, request      # noqa: E402

from vfs import SyncVFS, bind, sync_vfs, unbind         # noqa: E402

flask_app = Flask(__name__)


def _user_vfs(user: str) -> VFS:
    """Same construction path in both frameworks."""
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
    """Run the same service functions through both paths, in-process."""
    if isinstance(BACKEND, AsyncMemoryObjectStore):
        BACKEND._objects.clear()   # in-process store: start from a clean slate
    a = _user_vfs("alice")
    b = _user_vfs("bob")

    async def go() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        await svc_write(a, "notes.txt", "alice notes")
        await svc_write(b, "notes.txt", "bob notes")
        return (await svc_read(a, "notes.txt"),
                await svc_read(b, "notes.txt"),
                await svc_list(a),
                await svc_usage(a))

    a_read, b_read, listing, usage = asyncio.run(go())

    # the same calls via the sync facade (the Flask path)
    from vfs import SyncVFS
    s = SyncVFS(a)
    sync_read = s.readtext("notes.txt")
    sync_list = s.listdir("")
    s.close()
    return json.dumps({"async": {"alice": a_read["content"], "bob": b_read["content"],
                                 "list": listing["entries"], "usage": usage},
                       "sync": {"alice": sync_read, "list": sync_list}})


if __name__ == "__main__":
    print(_demo())   # not a server: safe to run directly
