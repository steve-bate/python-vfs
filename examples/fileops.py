"""fileops.py — file operations over HTTP, Flask-only, on the filesystem or S3.

The backend is chosen on the command line; its parameters come from a TOML file
(examples/fileops.toml by default). The Flask layer talks to SyncVFS only and
never knows what storage is behind it — switching --backend fs to --backend s3
changes nothing but the configuration.

    uv run python -m examples.fileops --backend fs   # local disk, [fs] in the TOML
    uv run python -m examples.fileops --backend s3   # any S3 API endpoint, [s3]

Routes (paths relative to the configured root):

    GET    /files/<path>      read a file as text
    PUT    /files/<path>      write/overwrite (request body)
    DELETE /files/<path>      remove one file
    DELETE /tree/<path>       remove a directory tree (object-store friendly)
    GET    /list[/<path>]     one level of entries, JSON
    GET    /info/<path>       type/size/mtime, JSON
    GET    /usage             bytes under the root, JSON
    GET    /healthz           liveness + backend name + capabilities
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, cast

from flask import Flask, Response, jsonify, request

from vfs import (Backend, InvalidPath, IsADirectory, LocalBackend, NotFound,
                 NotADirectory, SyncVFS, Unsupported, VFSError, VFS)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from .s3_backend import S3Backend  # type: ignore[import-not-found]  # noqa: E402

BACKENDS = ("fs", "s3")


def make_backend(name: str, config: dict[str, Any]) -> Backend:
    """Build the chosen backend from the TOML sections [fs] / [s3]."""
    if name == "fs":
        fs = dict(config.get("fs", {}))
        local = LocalBackend(str(fs.get("root", "/tmp/vfs-store")))
        return cast(Backend, local)
    if name == "s3":
        s3 = dict(config.get("s3", {}))
        bucket = s3.get("bucket")
        if not bucket:
            raise SystemExit("config error: [s3] bucket is required for --backend s3")
        s3backend = S3Backend(
            str(bucket),
            prefix=str(s3.get("prefix") or ""),
            endpoint_url=s3.get("endpoint_url"),
            region_name=s3.get("region"),
            access_key=s3.get("access_key"),
            secret_key=s3.get("secret_key"),
        )
        return cast(Backend, s3backend)
    raise SystemExit(f"unknown backend: {name!r}")   # argparse choices make this unreachable


def create_app(backend: Backend) -> Flask:
    """One VFS over the chosen backend; a SyncVFS per request (its own event
    loop), closed in teardown — the same per-request pattern as examples/app.py."""
    app = Flask(__name__)
    root = VFS(backend)

    @app.before_request
    def _open_fs() -> None:
        request.environ["vfs_fs"] = SyncVFS(root)

    @app.teardown_request
    def _close_fs(exc: BaseException | None = None) -> None:
        fs = request.environ.pop("vfs_fs", None)
        if isinstance(fs, SyncVFS):
            fs.close()

    def _fs() -> SyncVFS:
        return cast(SyncVFS, request.environ["vfs_fs"])

    def _fail(e: VFSError) -> tuple[Response, int]:
        if isinstance(e, (InvalidPath, IsADirectory, NotADirectory, Unsupported)):
            status = 400
        elif isinstance(e, NotFound):
            status = 404
        else:
            status = 500
        return jsonify({"error": str(e)}), status

    @app.get("/files/<path:rel>")
    def read_file(rel: str) -> Response | tuple[Response, int]:
        try:
            return Response(_fs().readtext(rel), mimetype="text/plain")
        except VFSError as e:
            return _fail(e)

    @app.put("/files/<path:rel>")
    def write_file(rel: str) -> tuple[Response, int]:
        try:
            text = request.get_data(as_text=True)
            _fs().writetext(rel, text)
            return jsonify({"path": "/" + rel, "written": len(text.encode())}), 201
        except VFSError as e:
            return _fail(e)

    @app.delete("/files/<path:rel>")
    def delete_file(rel: str) -> Response | tuple[Response, int]:
        try:
            _fs().remove(rel)
            return jsonify({"deleted": "/" + rel})
        except VFSError as e:
            return _fail(e)

    @app.delete("/tree/<path:rel>")
    def delete_tree(rel: str) -> Response | tuple[Response, int]:
        try:
            _fs().rmtree(rel)
            return jsonify({"deleted-tree": "/" + rel})
        except VFSError as e:
            return _fail(e)

    @app.get("/list")
    @app.get("/list/<path:rel>")
    def list_dir(rel: str = "") -> Response | tuple[Response, int]:
        try:
            return jsonify({"path": "/" + rel, "entries": _fs().listdir(rel)})
        except VFSError as e:
            return _fail(e)

    @app.get("/info/<path:rel>")
    def info(rel: str) -> Response | tuple[Response, int]:
        try:
            return jsonify(_fs().info(rel))
        except VFSError as e:
            return _fail(e)

    @app.get("/usage")
    def usage() -> Response | tuple[Response, int]:
        try:
            return jsonify({"bytes": _fs().usage("")})
        except VFSError as e:
            return _fail(e)

    @app.get("/healthz")
    def health() -> Response:
        return jsonify({"ok": True, "backend": type(backend).__name__,
                        "real_dirs": backend.caps.real_dirs,
                        "native_rename": backend.caps.native_rename})

    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="File operations over HTTP on the filesystem or S3; "
                    "the backend is this argument, the parameters are TOML.")
    parser.add_argument("--backend", required=True, choices=BACKENDS,
                        help="fs = local disk ([fs] in the TOML), "
                             "s3 = any S3 API endpoint ([s3] in the TOML)")
    parser.add_argument("--config", default=str(Path(__file__).with_name("fileops.toml")),
                        help="TOML config path (default: examples/fileops.toml)")
    args = parser.parse_args(argv)
    with open(args.config, "rb") as f:
        config = tomllib.load(f)
    server = dict(config.get("server", {}))
    app = create_app(make_backend(args.backend, config))
    app.run(host=str(server.get("host", "127.0.0.1")),
            port=int(server.get("port", 5005)))


if __name__ == "__main__":
    main()