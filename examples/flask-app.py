"""flask-app.py — the SAME service code, mounted in Flask (sync only).

Run from the repo root (after `uv sync --extra examples`):

    uv run flask --app examples.flask-app:flask_app run --port 5001

In-process check:

    uv run python -m examples.flask-app

The point of the sync facade: the application logic is written once against the
async core, and Flask routes drive it through the sync facade. The routes never
see a coroutine, and nothing in the service layer knows which backend is behind
it.

## Configuration (TOML)

The filesystem comes from a TOML file — `examples/flask-app.toml` by default,
override with the `VFS_CONFIG` environment variable.

The storage is one `[root]` section plus any number of `[mount.NAME]` sections.
Each names its backend with a `type` key; the rest of the keys are that backend's
own parameters. Mounts are attached *inside each user's filesystem* (the service
is multi-tenant), so a `[mount.shared]` shows up as `shared/` for every user.
With no mounts each user sees only their own root.

    [root]
    type = "fs"                 # fs | memory | s3
    root = "/tmp/vfs-store"     # fs: the storage directory

    [mount.objects]             # mount name == the mount path
    type = "s3"
    bucket = "objects"
    per_user = true             # each user gets their own slice (users/<id>/...)
    read_only = true            # optional; also on_shadow = "allow" | "error"

    [mount.shared]
    type = "fs"
    root = "/srv/shared"
    # per_user defaults to false: the SAME backend is mounted for every user

Backend types:

    fs       local disk; the `root` key is the directory (default "/tmp/vfs-store")
    memory   in-process S3-shaped store — no keys, instant tests
    s3       any S3 API endpoint; `bucket` is required (optional vfs[s3] extra)

A mount takes `type`, `read_only`, `on_shadow`, `per_user`, plus that backend's
own keys. `per_user = true` scopes the mount target to the user's own slice
(using the same `users/<id>` prefix as the root); the default (`false`) mounts
one shared backend for everyone.

For an `s3` section, the keys are `bucket` (required), `prefix`, `endpoint_url`,
`region`, `access_key`, `secret_key`. Leave the credentials out to use boto3's
normal chain (env, ~/.aws/credentials, IAM role). S3 secret keys can also come
from the environment: `VFS_S3_ACCESS_KEY`, `VFS_S3_SECRET_KEY`,
`VFS_S3_ENDPOINT_URL`, `VFS_S3_REGION`, `VFS_S3_BUCKET`, `VFS_S3_PREFIX`.

The environment variables `VFS_CONFIG` (config path) also overrides the TOML
default of `[server] run_port` for `python -m`.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys
from pathlib import Path
from typing import Any, cast, Iterator

from vfs import (
    AsyncMemoryObjectStore, Backend, CompositeBackend, FileSystemBackend,
    InvalidPath, IsADirectory, MountConflict, NotADirectory, NotFound, ReadOnly,
    SyncVFS, Unsupported, VFS, bind, sync_vfs, unbind,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

# The S3 backend now lives in the library itself (vfs.s3); boto3 is an optional
# extra, so it is imported lazily inside make_backend() — the default fs/memory
# paths never require it.
# ----------------------------------------------------------------- storage
# One backend for the whole process. The default config ships with the repo;
# point VFS_CONFIG at your own file to change anything. The storage is a [root]
# section plus any number of [mount.NAME] sections; each names its backend with
# a `type` key. The application code never branches on which backend it is.
DEFAULT_CONFIG = str(Path(__file__).with_name("flask-app.toml"))

_BACKEND_TYPES = ("fs", "memory", "s3")


def _env_override(table: dict[str, Any], name: str, env: str) -> dict[str, Any]:
    """`VFS_S3_FOO=bar` overrides table["foo"] — cheap secret injection."""
    v = os.environ.get(env)
    if v is not None and v != "":
        table[name] = v
    return table


def load_config() -> dict[str, Any]:
    """Read the TOML config file (path: VFS_CONFIG, else the bundled default)."""
    path = os.environ.get("VFS_CONFIG", DEFAULT_CONFIG)
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def _backend_type(section: dict[str, Any]) -> str:
    """The `type` key of a [root] / [mount.NAME] section, defaulting to fs."""
    t = section.get("type", "fs")
    if t not in _BACKEND_TYPES:
        raise SystemExit(f"config error: unknown backend type {t!r} "
                         f"(expected one of {', '.join(_BACKEND_TYPES)})")
    return str(t)


def make_backend(config: dict[str, Any] | None = None) -> Backend:
    """Build the root backend from the config's [root] section.

    Mounts are not applied here: they are attached *per user* in `_user_vfs()`
    (see `_mount_specs`), so a `[mount.shared]` appears inside every user's
    filesystem rather than once at the process root.
    """
    config = config if config is not None else load_config()

    root_spec = config.get("root")
    if not isinstance(root_spec, dict):
        raise SystemExit("config error: a [root] section is required "
                         "(e.g. [root] type = \"fs\")")
    return _make_target(_backend_type(root_spec), dict(root_spec))


# One spec per mount: (name, target backend, read_only, on_shadow, per_user).
# `name` is the mount path inside each user's namespace; `target` is the raw
# backend (scoped per-user at request time when `per_user` is set).
_MountSpec = tuple[str, Backend, bool, str, bool]


def _mount_specs(config: dict[str, Any] | None = None) -> list[_MountSpec]:
    """Parse the [mount.NAME] tables once, without touching storage."""
    config = config if config is not None else load_config()
    mounts = config.get("mount", {})
    if not mounts:
        return []
    if not isinstance(mounts, dict):
        raise SystemExit("config error: [mount.NAME] must be a table of tables")

    out: list[_MountSpec] = []
    for name, spec in mounts.items():
        if not isinstance(spec, dict):
            raise SystemExit(f"config error: [mount.{name}] must be a table")
        params = dict(spec)
        read_only = bool(params.pop("read_only", False))
        on_shadow = str(params.pop("on_shadow", "allow"))
        per_user = bool(params.pop("per_user", False))
        target = _make_target(_backend_type(params), params)
        out.append((str(name), target, read_only, on_shadow, per_user))
    return out


def _make_target(kind: str, params: dict[str, Any]) -> Backend:
    """Build a single backend from its `type` + parameters.

    `type` and the mount-only `read_only`/`on_shadow`/`per_user` are not
    backend parameters and are ignored here. Shared by the root and each mount,
    so a mount can be a local directory, an in-process store, or an S3 bucket —
    the same choices the root has.
    """
    params = {k: v for k, v in params.items()
              if k not in ("type", "read_only", "on_shadow", "per_user")}
    if kind == "memory":
        return AsyncMemoryObjectStore()
    if kind == "s3":
        for key in ("bucket", "endpoint_url", "region",
                    "access_key", "secret_key", "prefix"):
            _env_override(params, key, f"VFS_S3_{key.upper()}")
        bucket = params.get("bucket")
        if not bucket:
            raise SystemExit("config error: an s3 backend needs a 'bucket'")
        from vfs.s3 import S3Backend      # optional extra: boto3
        return cast(Backend, S3Backend(
            str(bucket),
            prefix=str(params.get("prefix") or ""),
            endpoint_url=params.get("endpoint_url") or None,
            region_name=params.get("region") or None,
            access_key=params.get("access_key") or None,
            secret_key=params.get("secret_key") or None,
        ))
    # local disk (the only other backend)
    root = str(params.get("root") or "/tmp/vfs-store")
    return FileSystemBackend(root)


BACKEND = make_backend()
MOUNTS = _mount_specs()


# --------------------------------------------------------------- service layer
# Plain sync service functions. They are written against the SyncVFS facade, so
# a Flask route can call them directly, and no framework imports appear here.
def svc_list(fs: SyncVFS, path: str = "") -> dict[str, Any]:
    return {"path": "/" + path, "entries": fs.listdir(path)}


def svc_read(fs: SyncVFS, path: str) -> dict[str, Any]:
    return {"path": "/" + path, "content": fs.read_text(path),
            "size": fs.size(path)}


def svc_write(fs: SyncVFS, path: str, content: str) -> dict[str, Any]:
    fs.write_text(path, content)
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
from flask import Flask, Response, jsonify, request, stream_with_context

flask_app = Flask(__name__)


def _user_vfs(user: str) -> VFS:
    """Build the caller's VFS: one per user, rooted at their own prefix.

    Any `[mount.NAME]` mounts are attached inside this user's namespace. A
    shared mount (`per_user = false`, the default) is the same backend for
    everyone; a `per_user = true` mount is scoped to this user's own slice of
    that backend, using the same `users/<id>` convention as the root.
    """
    import vfs
    base = vfs.user_vfs(BACKEND, user)
    if not MOUNTS:
        return base
    cb = CompositeBackend(base.backend)
    for name, target, read_only, on_shadow, per_user in MOUNTS:
        t = (target.scope(f"{vfs.USER_PREFIX}/{user}", create=True)
             if per_user else target)
        asyncio.run(cb.mount(name, t, read_only=read_only, on_shadow=on_shadow))
    return VFS(cb)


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
    """Unbind the caller's filesystem exactly once per request.

    `teardown_request` runs on EVERY request-context pop. For a streamed
    response (`stream_with_context`) that is twice: once when the view
    returns, once when the body generator finishes. `.pop()` (not `.get()`)
    makes this idempotent — a ContextVar token may be reset only once, so
    the second pass must find nothing to do.
    """
    facade = request.environ.pop("vfs_facade", None)
    if facade is not None:
        facade.close()              # release the per-request event loop
    token = request.environ.pop("vfs_token", None)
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
            return Response(fs.read_text(rel), mimetype="text/plain")
        if request.method == "PUT":
            fs.write_text(rel, request.get_data(as_text=True))
            return jsonify({"written": rel}), 201
        fs.remove(rel)
        return jsonify({"deleted": rel})
    except InvalidPath as e:
        return jsonify({"error": str(e)}), 400
    except ReadOnly as e:
        return jsonify({"error": str(e)}), 403
    except NotFound as e:
        return jsonify({"error": str(e)}), 404


@flask_app.get("/whoami/<user>")
def flask_whoami(user: str) -> Response:
    """Proves the ambient binding works without passing the VFS around."""
    from vfs import sync_vfs as cur
    fs = cur()
    fs.write_text("last-seen.txt", f"hello {user}\n")
    return jsonify({"user": user, "files": fs.listdir("")})


@flask_app.get("/usage/<user>")
def flask_usage(user: str) -> Response:
    return jsonify({"bytes": sync_vfs().usage("")})


# ------------------------------------------------------------------ home page
# A small demo UI: pick a user, browse their VFS, upload / download / delete.
# The browser keeps its own `?user=` and `?dir=` query params; the routes below
# are thin helpers over the same VFS facade the shell examples use.

@flask_app.get("/")
def home() -> Response:
    """The demo UI. Reads `user`/`dir` from the query string client-side."""
    with open(os.path.join(os.path.dirname(__file__), "flask-app.html"),
              encoding="utf-8") as fh:
        return Response(fh.read(), mimetype="text/html")


@flask_app.get("/demo/browse/<user>")
def demo_browse(user: str) -> Response | tuple[Response, int]:
    """Directory listing with metadata for the home page, one level deep.

    Uses `listdir` + `info` on the ambient binding: `listdir` sorts and returns
    basenames; `info` classifies each entry so the UI can show size and mtime.
    Object stores have no real dirs, so a name that only appears as a key prefix
    still reports `type: directory` (the core's implied-dir handling).

    Each entry also carries the tri-state `read_only` and the `mount` marker
    from `info`, and the response reports the current directory's own
    `read_only` so the UI can hide edit/delete (and other mutations) where they
    would be refused. A read-only mount — and anything under it — reports
    `read_only: true`. A mount-point directory reports `mount: true` even when
    it is writable: it can never be renamed or deleted (that would disturb the
    mount), so the UI withholds those actions, while writes *inside* it remain
    available.
    """
    fs = sync_vfs()
    dir_ = request.args.get("dir", "")
    try:
        entries: list[dict[str, Any]] = []
        for name in fs.listdir(dir_):
            sub = f"{dir_}/{name}" if dir_ else name
            info = fs.info(sub)
            entries.append({**info, "is_dir": info["type"] == "directory"})
        # The root has no `info` of its own (and is never a read-only mount here).
        here_ro = fs.info(dir_)["read_only"] is True if dir_ else False
        return jsonify({"user": user, "dir": "/" + dir_, "entries": entries,
                        "read_only": here_ro})
    except (InvalidPath, NotADirectory) as e:
        return jsonify({"error": str(e)}), 400
    except NotFound as e:
        return jsonify({"error": str(e)}), 404


@flask_app.route("/demo/upload/<user>", methods=["POST"])
def demo_upload(user: str) -> Response | tuple[Response, int]:
    """Multipart upload from the home page form, streamed to storage.

    The request body is spooled through the sync `open()` in chunks, so the
    whole file is never buffered in process memory: it lands in a temp spool
    and is stored with one whole-object write when the stream closes.
    """
    fs = sync_vfs()
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"error": "no file provided"}), 400
    # `path` is the destination *directory* — the file keeps its own name
    # inside it. Empty means the user's root.
    dest = (request.form.get("path") or "").strip().strip("/")
    rel = f"{dest}/{f.filename}" if dest else f.filename
    try:
        with fs.open(rel, "wb") as out:
            f.stream.seek(0)
            while True:
                chunk = f.stream.read(1 << 20)     # 1 MiB at a time
                if not chunk:
                    break
                out.write(chunk)
        info = fs.info(rel)
        return jsonify({"path": info["path"], "size": info["size"]}), 201
    except InvalidPath as e:
        return jsonify({"error": str(e)}), 400
    except IsADirectory as e:
        return jsonify({"error": str(e)}), 400
    except ReadOnly as e:
        return jsonify({"error": str(e)}), 403


@flask_app.route("/demo/mkdir/<user>", methods=["POST"])
def demo_mkdir(user: str) -> Response | tuple[Response, int]:
    """Create a directory on any backend via the lenient ensure_dir().

    On local disk this is a real directory; on an object store it writes the
    zero-byte ``key + "/"`` marker object, so an empty folder shows up in
    listings there too. (The strict ``mkdir`` would raise Unsupported on an
    object store by design.) A file occupying the path is NotADirectory.
    """
    fs = sync_vfs()
    name = (request.form.get("name") or "").strip().strip("/")
    if not name:
        return jsonify({"error": "no directory name"}), 400
    dir_ = (request.form.get("dir") or "").strip().strip("/")
    rel = f"{dir_}/{name}" if dir_ else name
    try:
        fs.ensure_dir(rel)
        return jsonify({"created": "/" + rel}), 201
    except InvalidPath as e:
        return jsonify({"error": str(e)}), 400
    except NotADirectory as e:
        return jsonify({"error": str(e)}), 400
    except ReadOnly as e:
        return jsonify({"error": str(e)}), 403


@flask_app.route("/demo/delete/<user>", methods=["POST"])
def demo_delete(user: str) -> Response | tuple[Response, int]:
    """Delete a file or directory from the home page (rmtree for dirs)."""
    fs = sync_vfs()
    rel = (request.form.get("path") or "").strip().strip("/")
    if not rel:
        return jsonify({"error": "no path provided"}), 400
    try:
        if fs.isdir(rel):
            fs.rmtree(rel)
        else:
            fs.remove(rel)
        return jsonify({"deleted": "/" + rel})
    except InvalidPath as e:
        return jsonify({"error": str(e)}), 400
    except ReadOnly as e:
        return jsonify({"error": str(e)}), 403
    except MountConflict as e:
        # e.g. a mount point, which cannot be deleted (only unmounted)
        return jsonify({"error": str(e)}), 409
    except NotFound as e:
        return jsonify({"error": str(e)}), 404


@flask_app.route("/demo/move/<user>", methods=["POST"])
def demo_move(user: str) -> Response | tuple[Response, int]:
    """Rename/move within the user's VFS."""
    fs = sync_vfs()
    src = (request.form.get("src") or "").strip().strip("/")
    dst = (request.form.get("dst") or "").strip().strip("/")
    if not src or not dst:
        return jsonify({"error": "src and dst are required"}), 400
    try:
        fs.move(src, dst)
        return jsonify({"moved": "/" + src, "to": "/" + dst})
    except InvalidPath as e:
        return jsonify({"error": str(e)}), 400
    except ReadOnly as e:
        return jsonify({"error": str(e)}), 403
    except MountConflict as e:
        return jsonify({"error": str(e)}), 409
    except NotFound as e:
        return jsonify({"error": str(e)}), 404
    except Unsupported as e:
        return jsonify({"error": str(e)}), 501


@flask_app.get("/demo/raw/<user>/<path:rel>")
def demo_raw(user: str, rel: str) -> Response | tuple[Response, int]:
    """Byte-exact download, streamed from storage to the client.

    The response body is a generator reading 1 MiB chunks through the sync
    `open()`, so neither the storage fetch nor the HTTP response buffers the
    whole file in memory. `stream_with_context` keeps the request's bound VFS
    alive for the life of the generator.
    """
    fs = sync_vfs()
    try:
        info = fs.info(rel)
        if info["type"] == "directory":
            return jsonify({"error": "is a directory"}), 400
        mime = "application/octet-stream"
        if rel.endswith((".txt", ".md", ".py", ".toml", ".json", ".log")):
            mime = "text/plain"

        def generate() -> Iterator[bytes]:
            with fs.open(rel, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    yield chunk

        return Response(stream_with_context(generate()), mimetype=mime,
                        headers={"Content-Length": str(info["size"])})
    except InvalidPath as e:
        return jsonify({"error": str(e)}), 400
    except NotFound as e:
        return jsonify({"error": str(e)}), 404


@flask_app.get("/healthz")
def flask_health() -> Response:
    return jsonify({"ok": True, "backend": type(BACKEND).__name__,
                    "caps": dataclasses.asdict(BACKEND.caps)})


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
        # Streaming roundtrip through the sync open(): staged bytes in, then
        # seek + partial read back — exercises the spool on the demo backend.
        with a.open("stream.bin", "wb") as out:
            out.write(b"stream-" * 1000)
            out.write(b"end")
        with a.open("stream.bin", "rb") as src:
            src.seek(6)
            streamed = src.read(5)
        a.remove("stream.bin")

    return json.dumps({"backend": type(BACKEND).__name__,
                       "alice": {"read": a_read["content"],
                                 "list": listing["entries"],
                                 "usage": usage},
                       "stream_seek_read": streamed.decode()})


if __name__ == "__main__":
    # `python -m examples.flask-app` prints the self-test; add --serve to run
    # the HTTP server with the same TOML-configured backend instead.
    if "--serve" in sys.argv:
        from flask import Flask as _F
        port = int(os.environ.get("VFS_PORT") or
                   dict(load_config().get("server", {})).get("run_port", 5001))
        _F(__name__).run(port=port)
    else:
        print(_demo())   # not a server: safe to run directly
