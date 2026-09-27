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

The backend and its parameters come from a TOML file — `examples/flask-app.toml`
by default, override with the `VFS_CONFIG` environment variable. Only the section
matching the chosen backend is read; everything else is ignored, so one file can
hold all environments.

Which backend runs is chosen with `VFS_BACKEND`:

    fs      (default)  local disk; the root comes from [fs] root
    memory             in-process S3-shaped store, [fs] ignored — instant tests
    s3                 any S3 API endpoint; parameters come from [s3]

For the filesystem backend, put the storage root in `[fs]`:

    [fs]
    root = "/tmp/vfs-store"

For S3, put the endpoint and credentials in `[s3]` (the S3 backend is
`vfs.s3.S3Backend`, optional extra `vfs[s3]`):

    [s3]
    bucket = "vfs"
    endpoint_url = "http://127.0.0.1:9000"   # omit for real AWS S3
    region = "us-east-1"                     # omit to let botocore's chain decide
    # Leave access_key/secret_key out to use boto3's normal credential chain
    # (env, ~/.aws/credentials, IAM role). The values below are MinIO's defaults.
    access_key = "minioadmin"
    secret_key = "minioadmin"
    prefix = ""                              # optional root prefix in the bucket

A single `VFS_S3_*` environment variable may override any `[s3]` key (handy for
secrets you do not want on disk): `VFS_S3_ACCESS_KEY`, `VFS_S3_SECRET_KEY`,
`VFS_S3_ENDPOINT_URL`, `VFS_S3_REGION`, `VFS_S3_BUCKET`, `VFS_S3_PREFIX`.

The environment variables `VFS_CONFIG` (config path) and `VFS_BACKEND` also
override the TOML-driven defaults of `[server] run_port` for `python -m`.
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
from pathlib import Path
from typing import Any, cast

from vfs import (
    AsyncMemoryObjectStore, Backend, FileSystemBackend,
    InvalidPath, IsADirectory, NotADirectory, NotFound, SyncVFS, Unsupported,
    VFS, bind, sync_vfs, unbind,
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
# point VFS_CONFIG at your own file to change anything. `VFS_BACKEND` picks the
# section to read; proving the application code does not care which it is.
DEFAULT_CONFIG = str(Path(__file__).with_name("flask-app.toml"))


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


def make_backend(config: dict[str, Any] | None = None) -> Backend:
    """Build the backend named by VFS_BACKEND from the matching TOML section."""
    config = config if config is not None else load_config()
    kind = os.environ.get("VFS_BACKEND", "fs")
    if kind not in ("fs", "memory", "s3"):
        raise SystemExit(f"config error: unknown VFS_BACKEND {kind!r} "
                         "(expected fs, memory, or s3)")

    if kind == "memory":
        return AsyncMemoryObjectStore()

    if kind == "s3":
        s3 = dict(config.get("s3", {}))
        for key in ("bucket", "endpoint_url", "region",
                    "access_key", "secret_key", "prefix"):
            _env_override(s3, key, f"VFS_S3_{key.upper()}")
        bucket = s3.get("bucket")
        if not bucket:
            raise SystemExit("config error: [s3] bucket is required for "
                             "VFS_BACKEND=s3 (TOML [s3] or VFS_S3_BUCKET)")
        from vfs.s3 import S3Backend      # optional extra: boto3
        return cast(Backend, S3Backend(
            str(bucket),
            prefix=str(s3.get("prefix") or ""),
            endpoint_url=s3.get("endpoint_url") or None,
            region_name=s3.get("region") or None,
            access_key=s3.get("access_key") or None,
            secret_key=s3.get("secret_key") or None,
        ))

    # local disk: the root may live in [fs] root or the VFS_ROOT env var
    fs = dict(config.get("fs", {}))
    root = os.environ.get("VFS_ROOT") or str(fs.get("root", "/tmp/vfs-store"))
    return FileSystemBackend(root)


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
    """
    fs = sync_vfs()
    dir_ = request.args.get("dir", "")
    try:
        entries: list[dict[str, Any]] = []
        for name in fs.listdir(dir_):
            sub = f"{dir_}/{name}" if dir_ else name
            info = fs.info(sub)
            entries.append({**info, "is_dir": info["type"] == "directory"})
        return jsonify({"user": user, "dir": "/" + dir_, "entries": entries})
    except (InvalidPath, NotADirectory) as e:
        return jsonify({"error": str(e)}), 400
    except NotFound as e:
        return jsonify({"error": str(e)}), 404


@flask_app.route("/demo/upload/<user>", methods=["POST"])
def demo_upload(user: str) -> Response | tuple[Response, int]:
    """Multipart upload from the home page form: writes the file's bytes."""
    fs = sync_vfs()
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"error": "no file provided"}), 400
    # `path` is the destination: trailing slash = folder (keep the file's own
    # name inside it); any other non-empty value = the full target path
    # (rename on upload); empty = the user's root, keeping the name.
    raw = (request.form.get("path") or "").strip()
    dest = raw.strip("/")
    as_folder = raw.endswith("/")
    rel = f"{dest}/{f.filename}" if as_folder and dest else (dest or f.filename)
    try:
        fs.write(rel, f.stream.read())
        info = fs.info(rel)
        return jsonify({"path": info["path"], "size": info["size"]}), 201
    except InvalidPath as e:
        return jsonify({"error": str(e)}), 400
    except IsADirectory as e:
        return jsonify({"error": str(e)}), 400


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
    except NotFound as e:
        return jsonify({"error": str(e)}), 404
    except Unsupported as e:
        return jsonify({"error": str(e)}), 501


@flask_app.get("/demo/raw/<user>/<path:rel>")
def demo_raw(user: str, rel: str) -> Response | tuple[Response, int]:
    """Byte-exact read for downloads (raw bytes, not readtext)."""
    fs = sync_vfs()
    try:
        data = fs.read(rel)
        info = fs.info(rel)
        mime = "application/octet-stream"
        if info["type"] == "directory":
            return jsonify({"error": "is a directory"}), 400
        if rel.endswith((".txt", ".md", ".py", ".toml", ".json", ".log")):
            mime = "text/plain"
        return Response(data, mimetype=mime)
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

    return json.dumps({"backend": type(BACKEND).__name__,
                       "alice": {"read": a_read["content"],
                                 "list": listing["entries"],
                                 "usage": usage}})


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
