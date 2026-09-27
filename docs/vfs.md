# vfs — overview and API

`vfs` is a minimal multi-tenant virtual filesystem: an async-native core with a
synchronous facade, pluggable storage backends, and per-user containment that is
structural rather than advisory. **Zero runtime dependencies** — stdlib only.

It answers: *"how difficult is it to write a minimalist custom library for this,
filesystem-only but with a pluggable backend like an object store?"* (~1,074
lines of library code.) See `README.md` for the design rationale; this document
is the usage guide.

## 1. Capabilities

**Multi-tenant by construction**

- `user_vfs(backend, user_id)` returns a VFS rooted at `users/<id>` inside the
  backend. The id is validated (no separators, no `.`/`..`, no control
  characters) and the root is created on first use.
- The backend is **scoped, not prefixed**: `scope()` builds a *new backend whose
  own root is the user's directory*, and containment is enforced against that
  root — a rooted view cannot reach a sibling even through a symlink.
- Two layers of defence: the core normalises and checks every path (one pure
  choke point, `_check_key()`); backends re-check with `realpath`.

**Async-native core, sync facade**

- All semantics live once in `core.py` (`VFS`, async methods).
- `SyncVFS` drives the same coroutines on a private event loop, so Flask and
  ASGI code cannot diverge. Calling the sync API *inside* a running event loop
  raises `SyncInEventLoop` instead of deadlocking.
- Per-request ambient binding (`bind`/`sync_vfs`) via a `ContextVar`, so
  framework middleware can root the request without threading a VFS through
  every function.

**Pluggable storage**

- `LocalBackend` — POSIX directories; blocking IO offloaded to worker threads;
  atomic writes (temp file + `os.replace`); symlink-resistant containment.
- `AsyncMemoryObjectStore` — S3-shaped (flat keys, whole-object PUT, no rename,
  no empty directories), in-process so tests are instant.
- A new backend implements 5 async methods plus `scope()`. `list()` must never
  raise for a missing prefix — it is the existence probe, because object stores
  have no directories to stat.

**Capabilities, not assumptions**

- `vfs.caps` reports `real_dirs`, `atomic_write`, `native_rename`,
  `ranged_read`, `cheap_dir_stat`. Callers adapt instead of guessing:
  `move()` is a native rename on disk and copy+delete on an object store;
  `mkdir()` raises `Unsupported` where empty directories cannot exist.

**Uniform filesystem semantics** (identical on every backend, proven by the
conformance suite `tests/test_conformance.py`, which runs against both backends)

- *paths*: `.` segments dropped, inner `..` resolved, escaping `..` rejected,
  control characters rejected, `\` treated as a separator, non-`str` rejected
- *metadata*: `exists`, `isfile`, `isdir`, `info`, `size`, `usage` (byte total,
  the basis for a quota)
- *listing*: `listdir`, `iterdir` (optionally recursive), `walk`, `glob`
  (`*`/`?`/`[seq]` stop at `/`; `**` spans any depth)
- *read/write*: whole-object `read`/`write` (bytes), `readtext`/`writetext`,
  ranged `read(offset, length)` where supported, `append` (read-modify-write),
  `touch`
- *directories*: `mkdir(parents=True)`, `removedir`, `rmtree`
- *move/copy*: `copy`, `copy_tree`, `move`, plus `subdir()` for a deeper rooted
  view with the same guarantees
- *file objects*: `vfs.open(path, "r" | "w")` context managers (text-oriented,
  buffer whole files)

**Honest errors**

- One exception vocabulary (`errors.py`) raised by the core *and* all backends,
  so `except vfs.NotFound` works regardless of storage. No raw `OSError` leaks.

## 2. Installation

```bash
uv sync --extra examples --group dev   # in this repo: flask + uvicorn, pytest + mypy
uv run pytest                          # 148 passed, 2 skipped
```

Elsewhere: `uv add vfs` or `pip install vfs` — the library itself has no
dependencies. The Flask/FastAPI examples in §4 need their frameworks installed
separately (`flask` and `uvicorn` are in the `examples` extra; `fastapi` is
not a project dependency — `uv pip install fastapi` to run §4.5).

## 3. API reference

Everything public is exported from the package root:

```python
import vfs
vfs.VFS, vfs.SyncVFS, vfs.user_vfs, vfs.bind, ...
```

### 3.1 Constructing a filesystem

```python
VFS(backend, root="")                    # async core, rooted at a backend prefix
SyncVFS(vfs)                             # sync facade over an async VFS
user_vfs(backend, user_id, *, create=True)  # VFS rooted at users/<id>
```

`user_vfs` is the one place that decides what "the current user's root" means.
It raises `InvalidPath` for a malformed id. With `create=False` the root must
already exist (`NotFound` otherwise) — meaningful only for backends with real
directories; the object store ignores it.

### 3.2 `VFS` — the async facade (all methods are coroutines)

| Method | Signature | Notes |
|---|---|---|
| `exists` | `(path) -> bool` | |
| `isfile` / `isdir` | `(path) -> bool` | `isdir` also recognises implied dirs on object stores |
| `info` | `(path) -> dict` | `{"name", "path", "type", "size", "mtime"}` |
| `size` | `(path) -> int` | |
| `usage` | `(path="") -> int` | recursive byte total under `path` |
| `listdir` | `(path="") -> list[str]` | direct children, basenames, sorted |
| `iterdir` | `(path="", *, recursive=False)` | async iterator of *root-relative* paths (`"/a/x.txt"`); non-recursive yields files and dirs, recursive yields files only |
| `walk` | `(path="")` | async iterator of `(path, dirs, files)` |
| `glob` | `(pattern) -> list[str]` | `*` stops at `/`, `**` spans depth; results have a leading `/` |
| `read` | `(path, offset=0, length=None) -> bytes` | ranged reads only where `caps.ranged_read` |
| `readtext` | `(path, encoding="utf-8", errors="strict") -> str` | |
| `open` | `(path, mode="r") -> AFile` | modes `r`, `w` (also `rb`, `wb`) |
| `write` | `(path, data: bytes) -> None` | whole object; overwrites |
| `writetext` | `(path, text, encoding="utf-8") -> None` | |
| `append` | `(path, data: bytes) -> None` | read-modify-write; **not atomic** on any backend |
| `touch` | `(path) -> None` | |
| `mkdir` | `(path, *, parents=False) -> None` | `Unsupported` without real dirs |
| `remove` | `(path) -> None` | files only (`IsADirectory` otherwise) |
| `removedir` | `(path) -> None` | empty dirs only (`DirectoryNotEmpty`) |
| `rmtree` | `(path) -> None` | refuses to remove the root |
| `copy` / `copy_tree` | `(src, dst) -> None` | `copy_tree` recurses, no rename needed |
| `move` | `(src, dst) -> None` | native rename per `caps`, else copy+delete |
| `subdir` | `(path) -> VFS` | a separate VFS rooted deeper, same containment |
| `close` | `() -> None` | no-op by design — there is no closed state to get stuck in |

Attribute: `caps` — the backend's `Capabilities`.

Errors are raised as `vfs.*` exceptions (§3.8); every path is normalised before
use, and anything that could escape the root raises `InvalidPath`.

### 3.3 `SyncVFS` — the sync facade

Mirrors every `VFS` method synchronously (`exists`, `readtext`, `writetext`,
`listdir`, `glob`, `mkdir`, `move`, ...) by driving the same coroutines on a
private event loop. Differences:

- `iterdir`/`walk` return plain iterators.
- `open()` returns a sync file object (`read`, `readline`, `write`, `close`,
  iterable by line) usable as `with fs.open(p) as f:`.
- `close()` releases the facade's event loop; usable as a context manager
  (`with SyncVFS(v) as fs:`).
- Any call made from inside a running event loop raises `SyncInEventLoop` —
  use `await` on the async `VFS` there.

### 3.4 File objects

```python
async with v.open("notes.txt", "w") as f:   # AFile (async)
    await f.write("hello")
async with v.open("notes.txt") as f:        # reads whole file into memory
    text = await f.read()
```

Text-oriented; the whole file is buffered on `close()` (write) or on entering
the block (read). For binary or large data use `read`/`write` (and ranged
`read(offset, length)` where supported).

### 3.5 Request binding — `vfs.bind` / `vfs.sync_vfs`

Framework middleware binds the per-request VFS into a `ContextVar`:

```python
token = vfs.bind(v)      # bind for this request/task; also remembers thread-local
vfs.unbind(token)        # reset at teardown

vfs.current()            # the bound VFS; NoVFSBound if nothing bound
await vfs.open_vfs().readtext("f")   # async callers
vfs.sync_vfs().readtext("f")         # sync callers (facade cached per VFS)
```

This is what lets route handlers ignore how the VFS was constructed (§4.4).

### 3.6 Backends

```python
LocalBackend(root: str, *, symlinks: str = "skip")   # POSIX directory
AsyncMemoryObjectStore()                             # S3-shaped in-process store
```

`LocalBackend.symlinks` selects the policy for links found *inside* the root —
`"skip"` (default: not listed, not addressable) or `"follow"` (an in-root link
behaves as the file/dir it points at; `delete` unlinks the link, not its target).
A link resolving outside the root is refused in both modes: containment is not
configurable. `AsyncMemoryObjectStore` has no links, so it takes no such option
(and its `scope()` says as much).

`Backend` is a `runtime_checkable` protocol. To add a backend, implement:

| Method | Contract |
|---|---|
| `list(prefix, *, recursive=False)` | async iterator of `Entry`; **never raises for a missing prefix** |
| `stat(key) -> Entry \| None` | `None` when absent; must not traverse symlinks out of the root |
| `read(key, offset=0, length=None) -> bytes` | `NotFound` for a missing key |
| `write(key, data) -> None` | whole-object put; intermediate structure implied |
| `delete(key) -> None` | `NotFound` for a missing key |
| `mkdir(key)`, `rmtree(key)`, `rename(src, dst)` | raise `Unsupported` if not native |
| `scope(prefix, *, create=False) -> Backend` | a view rooted at `prefix`, sharing storage; containment anchored at *that* root |

`Entry` is `key, size, mtime, is_dir=False`; keys are backend-relative, no
leading slash.

### 3.7 Capabilities

`Capabilities` (frozen dataclass, exposed as `vfs.caps`):

| Flag | Meaning |
|---|---|
| `real_dirs` | empty directories can exist (object stores: `False`) |
| `atomic_write` | single-object write is crash-safe |
| `native_rename` | rename without copy+delete |
| `ranged_read` | byte ranges without reading the whole object |
| `cheap_dir_stat` | directory existence testable without listing |

`LocalBackend` is `True` everywhere; the object store is `True` only for
`atomic_write` and `ranged_read`.

### 3.8 Errors

All subclass `VFSError`. Core and backends raise the same vocabulary.

| Exception | Raised when |
|---|---|
| `NotFound` | path (or backend key) does not exist |
| `NotADirectory` | a directory was required but the path is a file |
| `IsADirectory` | a file operation targeted a directory |
| `AlreadyExists` | `mkdir` on an existing path |
| `DirectoryNotEmpty` | `removedir` with children |
| `InvalidPath` | escaping path, control characters, non-`str` path, bad user id, writing the root |
| `Unsupported` | the backend cannot do this natively (no rename, no empty dirs) |
| `Conflict` | reserved for check-then-act races |
| `SyncInEventLoop` | sync API called inside a running event loop |
| `NoVFSBound` | `current()`/`open_vfs()`/`sync_vfs()` with nothing bound |

## 4. Usage examples

The examples below are verified against this repo's test suite; each is a
complete, runnable file. Storage roots persist between runs — point them at a
fresh directory for a clean slate.

### 4.1 Getting started (async core on local disk)

```python
import asyncio

from vfs import LocalBackend, VFS

v = VFS(LocalBackend("/tmp/vfs-demo"))

async def main() -> None:
    await v.writetext("greeting.txt", "hello\n")

    print(await v.readtext("greeting.txt"))   # hello
    print(await v.listdir(""))                # ['greeting.txt']
    info = await v.info("greeting.txt")
    print(info["type"], info["size"])         # file 6
    print(await v.usage(""))                  # 6 — bytes under the root

    await v.mkdir("docs")                     # real dirs on disk; skip on object stores
    docs = await v.subdir("docs")             # deeper root, same guarantees
    await docs.writetext("readme.md", "# docs\n")
    print(await v.readtext("docs/readme.md")) # # docs

asyncio.run(main())
```

Paths are always root-relative and normalised: `v.readtext("/greeting.txt")`
and `v.readtext("./greeting.txt")` hit the same object; `v.readtext("../x")`
raises `InvalidPath`.

### 4.2 Multi-tenant roots

```python
import asyncio

from vfs import AsyncMemoryObjectStore, InvalidPath, user_vfs

backend = AsyncMemoryObjectStore()
alice = user_vfs(backend, "alice")
bob = user_vfs(backend, "bob")

async def main() -> None:
    await alice.writetext("notes.txt", "alice's notes")
    await bob.writetext("notes.txt", "bob's notes")

    print(await alice.readtext("notes.txt"))  # alice's notes
    print(await alice.listdir(""))            # ['notes.txt'] — bob's file invisible
    try:
        await alice.readtext("../bob/notes.txt")
    except InvalidPath as e:
        print("blocked:", e)                  # blocked: path escapes root: '../bob/notes.txt'

    try:
        user_vfs(backend, "../bob")           # traversal inside a user id
    except InvalidPath as e:
        print("blocked:", e)                  # blocked: invalid user id: '../bob'

asyncio.run(main())
```

`alice` and `bob` are views over the same backend, each rooted at
`users/<name>`. Containment is enforced by the scoped backend — a symlink
planted inside a user's root cannot lead a read outside it
(`tests/test_security.py`).

### 4.3 Listing, walking, globbing

```python
import asyncio

from vfs import LocalBackend, VFS

v = VFS(LocalBackend("/tmp/vfs-demo"))

async def main() -> None:
    await v.writetext("a/x.txt", "1")
    await v.writetext("a/y.txt", "1")
    await v.writetext("b.txt", "1")

    print(await v.listdir(""))                        # ['a', 'b.txt']
    print([p async for p in v.iterdir()])             # ['/a', '/b.txt']
    print([p async for p in v.iterdir(recursive=True)])  # ['/a/x.txt', '/a/y.txt', '/b.txt']

    async for path, dirs, files in v.walk():
        print(path, dirs, files)
    # / ['a'] ['b.txt']
    # /a [] ['x.txt', 'y.txt']

    print(await v.glob("*.txt"))        # ['/b.txt']      — '*' does not cross '/'
    print(await v.glob("**/*.txt"))     # ['/a/x.txt', '/a/y.txt', '/b.txt']

    print(await v.usage("a"))           # 2

asyncio.run(main())
```

`iterdir`/`walk`/`glob` results are root-relative with a leading `/`, so they
can be fed straight back into any `VFS` method.

### 4.4 Flask (sync framework)

The service is written once against the async core; Flask routes call the sync
facade. Middleware binds the caller's root for the duration of the request.

```python
"""flask_service.py — sync facade, one root per request."""
import os

from flask import Flask, Response, jsonify, request

from vfs import (AsyncMemoryObjectStore, Backend, InvalidPath, LocalBackend,
                 NotFound, bind, sync_vfs, unbind, user_vfs)

BACKEND: Backend = (
    AsyncMemoryObjectStore() if os.environ.get("VFS_BACKEND") == "memory"
    else LocalBackend(os.environ.get("VFS_ROOT", "/tmp/vfs-store"))
)

app = Flask(__name__)


@app.before_request
def bind_vfs() -> None:
    """Root this request in the caller's own directory."""
    user = (request.view_args or {}).get("user")
    if user:
        request.environ["vfs_token"] = bind(user_vfs(BACKEND, user))
        request.environ["vfs_facade"] = sync_vfs()   # created here, closed below


@app.teardown_request
def unbind_vfs(exc: BaseException | None = None) -> None:
    facade = request.environ.pop("vfs_facade", None)
    if facade is not None:
        facade.close()               # release the per-request event loop
    token = request.environ.pop("vfs_token", None)
    if token is not None:
        unbind(token)


@app.get("/files/<user>")
def list_files(user: str) -> Response:
    return jsonify(sync_vfs().listdir(""))


@app.route("/files/<user>/<path:rel>", methods=["GET", "PUT", "DELETE"])
def files(user: str, rel: str) -> Response | tuple[Response, int]:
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
```

Run and exercise it:

```bash
uv run flask --app flask_service:app run --port 5001

curl -X PUT localhost:5001/files/alice/notes.txt -d 'hello'   # {"written":"notes.txt"} 201
curl localhost:5001/files/alice/notes.txt                     # hello
curl localhost:5001/files/alice                               # ["notes.txt"]
curl localhost:5001/files/bob                                 # [] — alice's files invisible
curl localhost:5001/files/bob/notes.txt                       # {"error": "..."} 404
```

`bind`/`unbind` keep no state between requests: each request gets its own VFS
and its own `SyncVFS` event loop.

### 4.5 FastAPI (async framework)

On ASGI there is no facade and no thread hop: routes await the core directly,
and a dependency roots each request. Requires `uv pip install fastapi` (and
`httpx` only for the TestClient shown below).

```python
"""fastapi_service.py — async routes, one root per user via a dependency."""
import os
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from vfs import (AsyncMemoryObjectStore, Backend, InvalidPath, LocalBackend,
                 NotFound, VFS, user_vfs)

BACKEND: Backend = (
    AsyncMemoryObjectStore() if os.environ.get("VFS_BACKEND") == "memory"
    else LocalBackend(os.environ.get("VFS_ROOT", "/tmp/vfs-store"))
)

app = FastAPI()


def get_vfs(user: str) -> VFS:
    """One VFS per user, resolved from the path."""
    return user_vfs(BACKEND, user)


VFSDep = Annotated[VFS, Depends(get_vfs)]


@app.exception_handler(InvalidPath)
async def _invalid_path(request: Request, exc: InvalidPath) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.exception_handler(NotFound)
async def _not_found(request: Request, exc: NotFound) -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": str(exc)})


@app.get("/files/{user}")
async def list_files(v: VFSDep) -> dict:
    return {"entries": await v.listdir("")}


@app.get("/files/{user}/{path:path}")
async def read_file(path: str, v: VFSDep) -> dict:
    return {"path": "/" + path, "content": await v.readtext(path),
            "size": await v.size(path)}


@app.put("/files/{user}/{path:path}", status_code=201)
async def write_file(path: str, request: Request, v: VFSDep) -> dict:
    body = await request.body()
    await v.write(path, body)        # bytes in, bytes out — any content type
    return {"path": "/" + path, "written": len(body)}


@app.delete("/files/{user}/{path:path}")
async def delete_file(path: str, v: VFSDep) -> dict:
    await v.remove(path)
    return {"deleted": "/" + path}
```

Run and exercise it:

```bash
uv run uvicorn fastapi_service:app --port 5002

curl -X PUT localhost:5002/files/alice/notes.txt -d 'hello'   # {"path":"/notes.txt","written":5} 201
curl localhost:5002/files/alice/notes.txt                     # {"path":"/notes.txt","content":"hello","size":5}
curl localhost:5002/files/bob                                 # {"entries":[]}
curl localhost:5002/files/bob/notes.txt                       # {"error":"..."} 404
```

The same service functions work under either framework unchanged: Flask gets
the sync facade, FastAPI awaits the core, and neither knows which backend is
behind it (`examples/app.py` proves this by mounting both).

### 4.6 Pluggable backends and capabilities

One backend per process; the application code never changes when you swap it:

```python
import os

from vfs import (AsyncMemoryObjectStore, Backend, LocalBackend, Unsupported,
                 VFS)

def make_backend() -> Backend:
    if os.environ.get("VFS_BACKEND") == "memory":
        return AsyncMemoryObjectStore()      # S3-shaped
    return LocalBackend("/tmp/vfs-store")    # POSIX disk

v = VFS(make_backend())
print(v.caps.native_rename)   # True on disk, False on the object store

try:
    await v.mkdir("empty-dir")                # only meaningful on real-dirs backends
except Unsupported:
    pass   # object stores have no empty directories; keys imply structure
```

`move()` needs no branching by the caller: it renames where the backend can and
falls back to `copy_tree` + `rmtree` where it cannot. Branch on `caps` only when
the distinction matters to *your* policy (e.g. don't advertise folder creation
on an object store).

### 4.7 Common patterns

```python
# Quota: usage() is the number; the policy is yours.
LIMIT = 10 * 1024 * 1024
if await v.usage("") + len(data) > LIMIT:
    raise QuotaExceeded               # your own error; see README on locking

# Ranged read (backends with ranged_read; the core degrades gracefully otherwise):
head = await v.read("big.bin", 0, 1024)

# Check-then-act semantics you can rely on:
if not await v.exists("f.txt"):
    await v.writetext("f.txt", "created once")
```

Inside async code, never call the `SyncVFS` facade — it raises
`SyncInEventLoop` rather than deadlocking; use `await v.*` there.

## 5. Scope and limits

- **Not a sandbox for hostile in-process code.** Containment is enforced for
  code that uses this interface — the same guarantee `fs`/fsspec give, and the
  useful one for multi-tenant *service* code. Real isolation means per-user
  processes or OS uids.
- **Hard links** planted inside a user's root are inside their root by
  definition; symlinks are blocked, hard links are a storage-admin concern.
- **No quota enforcement, no per-user locking** — `usage()`-then-`write()` is
  racy; add a lock if you enforce quotas.
- **`append()` is read-modify-write** on every backend.
- **File objects buffer whole files**; stream large data with ranged reads.

The full rationale and trade-offs are in `README.md`; the behavioural contract
is executable: `tests/test_conformance.py` (run against both backends) and
`tests/test_security.py`.