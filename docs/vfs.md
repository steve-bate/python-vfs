# vfs — overview and API

`vfs` is a minimal multi-tenant virtual filesystem: an async-native core with a
synchronous facade, pluggable storage backends, and per-user containment that is
structural rather than advisory. **Zero runtime dependencies** — stdlib only.

See `README.md` for the design rationale; this document is the usage guide.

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

- `FileSystemBackend` (in `vfs.filesystem`; alias `LocalBackend`) — POSIX
  directories; blocking IO offloaded to worker threads; atomic writes (temp file
  + `os.replace`); symlink policy per §3.6.
- `AsyncMemoryObjectStore` — S3-shaped (flat keys, whole-object PUT, no rename,
  no empty directories), in-process so tests are instant.
- `vfs.s3.S3Backend` (optional `vfs[s3]` extra) — a real S3 backend over boto3
  (AWS, MinIO, R2).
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
  the basis for a quota). `Entry.read_only` / `info()["read_only"]` reports the
  per-path read-only attribute from both sources — a mode with no write bit on a
  writable backend, or a read-only mount — and mutating a read-only path raises
  `ReadOnly` (a subclass of `Unsupported`).
- *listing*: `listdir`, `iterdir` (optionally recursive), `walk`, `glob`
  (`*`/`?`/`[seq]` stop at `/`; `**` spans any depth)
- *read/write*: whole-object `read`/`write` (bytes), `read_text`/`write_text`,
  ranged `read(offset, length)` where supported, `append` (read-modify-write),
  `touch`
- *directories*: `mkdir(parents=True)` (strict), `ensure_dir` (idempotent, any
  backend), `removedir`, `rmtree`
- *move/copy*: `copy`, `copy_tree`, `move`, plus `subdir()` for a deeper rooted
  view with the same guarantees
- *file objects*: `vfs.open(path, "r" | "w" | "rb" | "wb")` — binary,
  seekable streaming context managers staging through a temp spool, with
  `read_text()`/`write_text()` convenience on top

**Known errors**

- One exception vocabulary (`errors.py`) raised by the core *and* all backends,
  so `except vfs.NotFound` works regardless of storage. No raw `OSError` leaks.

## 2. Installation

```bash
uv sync --extra examples --group dev   # in this repo: flask + uvicorn, pytest + mypy
uv run pytest
```

Elsewhere: `uv add vfs` or `pip install vfs` — the library itself has no
dependencies. The example apps need their extras: Flask is in the `examples`
extra; FastAPI is not a project dependency (`uv pip install fastapi` to run §4.5).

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

To pre-create a directory your app needs to exist (an upload target), use
`await vfs_obj.ensure_dir("uploads")` rather than `mkdir`: it is idempotent and
works on every backend (§3.6).

### 3.2 `VFS` — the async facade (all methods are coroutines)

| Method | Signature | Notes |
|---|---|---|
| `exists` | `(path) -> bool` | |
| `isfile` / `isdir` | `(path) -> bool` | `isdir` also recognises implied dirs on object stores |
| `info` | `(path) -> dict` | `{"name", "path", "type", "size", "mtime", "read_only", "mount"}`; `read_only` is tri-state (`True`/`False`/`None`), `mount` marks a mount-point directory |
| `size` | `(path) -> int` | |
| `usage` | `(path="") -> int` | recursive byte total under `path` |
| `listdir` | `(path="") -> list[str]` | direct children, basenames, sorted |
| `iterdir` | `(path="", *, recursive=False)` | async iterator of *root-relative* paths (`"/a/x.txt"`); non-recursive yields files and dirs, recursive yields files only |
| `walk` | `(path="")` | async iterator of `(path, dirs, files)` |
| `glob` | `(pattern) -> list[str]` | `*` stops at `/`, `**` spans depth; results have a leading `/` |
| `read` | `(path, offset=0, length=None) -> bytes` | ranged reads only where `caps.ranged_read` |
| `read_text` | `(path, encoding="utf-8", errors="strict") -> str` | |
| `open` | `(path, mode="r") -> Stream` | binary streaming; modes `r`, `w` (also `rb`, `wb`) |
| `write` | `(path, data: bytes) -> None` | whole object; overwrites |
| `write_text` | `(path, text, encoding="utf-8") -> None` | |
| `append` | `(path, data: bytes) -> None` | read-modify-write; **not atomic** on any backend |
| `touch` | `(path) -> None` | |
| `mkdir` | `(path, *, parents=False) -> None` | strict: `AlreadyExists` / `Unsupported` without real dirs |
| `ensure_dir` | `(path) -> None` | lenient idempotent "make sure this directory exists" on any backend |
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

Mirrors every `VFS` method synchronously (`exists`, `read_text`, `write_text`,
`listdir`, `glob`, `mkdir`, `move`, ...) by driving the same coroutines on a
private event loop. Differences:

- `iterdir`/`walk` return plain iterators.
- `open()` returns a sync streaming file object (binary, seekable: `read`,
  `write`, `seek`, `tell`, `read_text`, `write_text`, `close`) usable as
  `with fs.open(p, "rb") as f:`.
- `close()` releases the facade's event loop; usable as a context manager
  (`with SyncVFS(v) as fs:`).
- Any call made from inside a running event loop raises `SyncInEventLoop` —
  use `await` on the async `VFS` there.

### 3.4 File objects (streaming)

```python
async with v.open("notes.txt", "wb") as f:   # Stream (async, binary)
    await f.write_text("hello")              # text convenience on the binary stream
async with v.open("video.mp4", "rb") as f:   # read mode: staged, seekable
    await f.seek(1 << 20)
    chunk = await f.read(1 << 20)            # 1 MiB window, no whole-file RAM
```

`v.open(path, mode)` returns a `Stream`: binary, seekable, staging through a
spooled temp file on every backend (memory up to 8 MiB, then spilled to the OS
temp dir).

- *read* (`"r"`/`"rb"`): the object is staged once on entry — via ranged reads
  where `caps.ranged_read` — then `read(size)`, `seek(offset, whence)`,
  `tell()` and `readline()` hit local storage, not the network. A missing path
  raises `NotFound` on entry; a directory raises `IsADirectory`.
- *write* (`"w"`/`"wb"`): `write(data)` stages bytes; on a clean `close()`
  (including normal `async with` exit) the spool is stored with one
  whole-object `write()` — the backend's atomic put. An exception unwinding
  through the block **discards** the staged bytes and stores nothing.
- *text*: `read_text(encoding, errors)` and `write_text(text, encoding)`
  decode/encode over the binary stream, replacing the old text-only object.
- the sync facade's `open()` returns the same surface, driven synchronously.

For whole-object transfers, `read`/`write` remain the direct route (and ranged
`read(offset, length)` where supported).

### 3.5 Request binding — `vfs.bind` / `vfs.sync_vfs`

Framework middleware binds the per-request VFS into a `ContextVar`:

```python
token = vfs.bind(v)      # bind for this request/task; also remembers thread-local
vfs.unbind(token)        # reset at teardown

vfs.current()            # the bound VFS; NoVFSBound if nothing bound
await vfs.open_vfs().read_text("f")   # async callers
vfs.sync_vfs().read_text("f")         # sync callers (facade cached per VFS)
```

This is what lets route handlers ignore how the VFS was constructed (§4.4).

### 3.6 Backends

```python
FileSystemBackend(root, *, symlinks="skip")   # POSIX directory (alias LocalBackend)
S3Backend(bucket, *, prefix="", endpoint_url=None, ...)   # optional vfs[s3] extra
AsyncMemoryObjectStore()                      # S3-shaped in-process store
CompositeBackend(root)                        # a namespace that mounts other backends (§3.9)
```

`FileSystemBackend.symlinks` selects the policy for links found *inside* the root —
`"skip"` (default: not listed, not addressable) or `"follow"` (an in-root link
behaves as the file/dir it points at; `delete` unlinks the link, not its target).
A link resolving outside the root is refused in both modes: containment is not
configurable. The object stores have no links, so they take no such option
(and their `scope()` says as much).

`ensure_dir` is how a directory is created on *any* backend, which is what makes
a backend swap config-only. `mkdir` stays the strict form — it cannot make an
empty directory where none can exist; `ensure_dir` writes a zero-byte `key + "/"`
marker object instead (the S3 convention), real `makedirs` on disk:

```python
await v.ensure_dir("uploads/2026")     # disk: a directory; object store: a marker
```

`Backend` is a `runtime_checkable` protocol. To add a backend, implement:

| Method | Contract |
|---|---|
| `list(prefix, *, recursive=False)` | async iterator of `Entry`; **never raises for a missing prefix** |
| `stat(key) -> Entry \| None` | `None` when absent; must not traverse symlinks out of the root |
| `read(key, offset=0, length=None) -> bytes` | `NotFound` for a missing key |
| `write(key, data) -> None` | whole-object put; intermediate structure implied |
| `delete(key) -> None` | `NotFound` for a missing key |
| `mkdir(key)`, `rmtree(key)`, `rename(src, dst)` | raise `Unsupported` if not native |
| `ensure_dir(key) -> None` | idempotent; real dir or `key + "/"` marker object; `NotADirectory` if a file is in the way |
| `scope(prefix, *, create=False) -> Backend` | a view rooted at `prefix`, sharing storage; containment anchored at *that* root |

`Entry` is `key, size, mtime, is_dir=False, read_only=None, mount=False`; keys
are backend-relative, no leading slash. `read_only` is tri-state: `True` known
read-only (a mode with no write bit, or under a read-only mount), `False` known
writable, `None` unknown (object stores carry no per-object permissions).
`mount` marks a mount-point directory in a composite: such a directory can never
be renamed or deleted (that would disturb the mount) even when the mount is
writable inside, so callers offering rename/delete should treat it as
protected. It is kept separate from `read_only` because a writable mount's
*contents* are still writable.

### 3.7 Capabilities

`Capabilities` (frozen dataclass, exposed as `vfs.caps`):

| Flag | Meaning |
|---|---|
| `real_dirs` | empty directories can exist (object stores: `False`) |
| `atomic_write` | single-object write is crash-safe |
| `native_rename` | rename without copy+delete |
| `ranged_read` | byte ranges without reading the whole object |
| `cheap_dir_stat` | directory existence testable without listing |

`FileSystemBackend` is `True` everywhere; the object stores are `True` only for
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
| `ReadOnly` | a mutating call targeted a read-only path: a mode with no write bit, or anything under a read-only mount (subclass of `Unsupported`) |
| `Conflict` | reserved for check-then-act races |
| `MountConflict` | mounting over/nested with an existing mount, or removing/renaming across a mount point (§3.9) |
| `SyncInEventLoop` | sync API called inside a running event loop |
| `NoVFSBound` | `current()`/`open_vfs()`/`sync_vfs()` with nothing bound |

### 3.9 Mounting — the composite filesystem

`CompositeBackend` puts a root backend and any number of *other* backends into
one namespace. Mount an S3 bucket at `/objects`, another VFS at `/shared`, and
read/write/glob across all of them through a single `VFS`:

```python
root = FileSystemBackend("/data")               # the root namespace
objects = S3Backend("my-bucket")                # an object store
shared = VFS(FileSystemBackend("/srv/shared"))  # a rooted VFS

cb = CompositeBackend(root)
await cb.mount("objects", objects)
await cb.mount("shared", shared, read_only=True)

v = VFS(cb)
await v.write("objects/key.json", b"...")       # routed to S3
await v.read_text("shared/notes.txt")            # read-only: writes raise ReadOnly
await v.write("local.txt", b"on the root")      # routed to the root backend
```

- `mount(path, target, *, read_only=False, on_shadow="allow")` takes a `Backend`
  *or* a `VFS` (whose scoped backend is used — the public `VFS.backend`
  property). `unmount(path)` removes a mount. The parameters:

  | Parameter | Type / default | Meaning |
  |---|---|---|
  | `path` | `str` | where the mount appears; normalised like any path, but the empty path, `..`, or control characters raise `InvalidPath` (no mount at the root) |
  | `target` | `Backend \| VFS` | a backend, or a VFS whose scoped backend is mounted (mounting a rooted VFS anchors at *that* root, not the storage root) |
  | `read_only` | `bool = False` | wrap so `write`/`delete`/`mkdir`/`rmtree`/`rename` raise `ReadOnly` (a subclass of `Unsupported`); reads/listing pass through, `Entry.read_only` is `True` for everything under it, and `subdir()` keeps the wrapper |
  | `on_shadow` | `"allow"` \| `"error"` | `"allow"` (default) silently shadows root keys under `path`; `"error"` raises `AlreadyExists` if the root holds anything there |

  `mount` raises `MountConflict` on a duplicate or nested mount, `InvalidPath`
  on a bad path or unknown `on_shadow`, and `AlreadyExists` only when
  `on_shadow="error"` finds root keys under `path`.
- Routing is longest-prefix: a key at or under a mount delegates to that
  backend; everything else goes to the root. Mounts are **flat** — a mount under
  a mount (or over an existing one) raises `MountConflict`.
- **Shadowing**: root keys hidden beneath a mount become invisible but are left
  untouched. `on_shadow="error"` refuses the mount instead, raising
  `AlreadyExists`, if the root already holds keys there. `unmount()` makes them
  visible again.
- **Read-only mounts** wrap the target so `write`/`delete`/`mkdir`/`rmtree`/
  `rename` raise `ReadOnly`; reads and listing pass through, and every entry the
  mount reports carries `read_only=True`. `subdir()` into a read-only mount
  preserves the wrapper.
- **Protected mount points**: `rmtree`/`rename` at a mount point — or an
  `rmtree` that would reach *over* one — raise `MountConflict`, so shadowed root
  keys are never disturbed behind the caller's back.
- **Capabilities degrade** to the weakest link: with any mount present,
  `native_rename` is `False`, so `move()` falls back to copy+delete (which routes
  correctly per entry), and `mkdir()`/`real_dirs` reflect the least-capable
  mount. `subdir()` over a composite shifts mounts under the new root and drops
  the rest.

`CompositeBackend` implements the full `Backend` protocol, so everything in
§3.2 — `glob`, `walk`, `usage`, `copy_tree`, `subdir`, the `SyncVFS` facade —
works unchanged over a composite, and the conformance suite runs against it
(`composite-memory`, `composite-mixed`).

## 4. Usage examples

Storage roots persist between runs — point them at a fresh directory for a clean
slate. The complete, runnable service implementations live in `examples/`; the
snippets here isolate the patterns worth copying.

### 4.1 Getting started (async core on local disk)

```python
import asyncio

from vfs import FileSystemBackend, VFS

v = VFS(FileSystemBackend("/tmp/vfs-demo"))

async def main() -> None:
    await v.write_text("greeting.txt", "hello\n")

    print(await v.read_text("greeting.txt"))   # hello
    print(await v.listdir(""))                # ['greeting.txt']
    info = await v.info("greeting.txt")
    print(info["type"], info["size"])         # file 6
    print(await v.usage(""))                  # 6 — bytes under the root

    await v.mkdir("docs")                     # real dirs on disk; skip on object stores
    docs = await v.subdir("docs")             # deeper root, same guarantees
    await docs.write_text("readme.md", "# docs\n")
    print(await v.read_text("docs/readme.md")) # # docs

asyncio.run(main())
```

Paths are always root-relative and normalised: `v.read_text("/greeting.txt")`
and `v.read_text("./greeting.txt")` hit the same object; `v.read_text("../x")`
raises `InvalidPath`.

### 4.2 Multi-tenant roots

```python
import asyncio

from vfs import AsyncMemoryObjectStore, InvalidPath, user_vfs

backend = AsyncMemoryObjectStore()
alice = user_vfs(backend, "alice")
bob = user_vfs(backend, "bob")

async def main() -> None:
    await alice.write_text("notes.txt", "alice's notes")
    await bob.write_text("notes.txt", "bob's notes")

    print(await alice.read_text("notes.txt"))  # alice's notes
    print(await alice.listdir(""))            # ['notes.txt'] — bob's file invisible
    try:
        await alice.read_text("../bob/notes.txt")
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

from vfs import FileSystemBackend, VFS

v = VFS(FileSystemBackend("/tmp/vfs-demo"))

async def main() -> None:
    await v.write_text("a/x.txt", "1")
    await v.write_text("a/y.txt", "1")
    await v.write_text("b.txt", "1")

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

The service is written once against the sync facade; middleware binds the
caller's root for the duration of the request. The full runnable version is
`examples/flask-app.py`.

```python
from vfs import InvalidPath, NotFound, bind, sync_vfs, unbind, user_vfs

@app.before_request
def bind_vfs() -> None:                      # one root per request
    user = (request.view_args or {}).get("user")
    if user:
        v = user_vfs(BACKEND, user)
        request.environ["vfs_token"] = bind(v)
        request.environ["vfs_facade"] = SyncVFS(v)   # own event loop

@app.teardown_request
def unbind_vfs(exc: BaseException | None = None) -> None:
    facade = request.environ.pop("vfs_facade", None)
    if facade is not None:
        facade.close()
    token = request.environ.pop("vfs_token", None)
    if token is not None:
        unbind(token)

@app.route("/files/<user>/<path:rel>", methods=["GET", "PUT", "DELETE"])
def files(user: str, rel: str):
    fs = sync_vfs()                          # the bound user's filesystem
    try:
        if request.method == "GET":
            return Response(fs.read_text(rel), mimetype="text/plain")
        if request.method == "PUT":
            fs.write_text(rel, request.get_data(as_text=True))
            return jsonify({"written": rel}), 201
        fs.remove(rel)
        return jsonify({"deleted": rel})
    except InvalidPath as e:
        return jsonify({"error": str(e)}), 400      # escapes / control chars
    except NotFound as e:
        return jsonify({"error": str(e)}), 404
```

`bind`/`unbind` keep no state between requests: each request gets its own VFS and
its own `SyncVFS` event loop. Verified live — `bob` listing `alice`'s area gets
`[]` and reading her file 404s.

### 4.5 FastAPI (async framework)

On ASGI there is no facade and no thread hop: routes await the core directly and
a dependency roots each request. This is the same shape as §4.4 with the coroutine
returned to the caller; the framework-specific part is only the binding.

```python
from vfs import InvalidPath, VFS, user_vfs

def get_vfs(user: str) -> VFS:
    return user_vfs(BACKEND, user)           # one VFS per user

VFSDep = Annotated[VFS, Depends(get_vfs)]

@app.exception_handler(InvalidPath)
async def _invalid_path(request: Request, exc: InvalidPath) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": str(exc)})

@app.put("/files/{user}/{path:path}", status_code=201)
async def write_file(path: str, request: Request, v: VFSDep) -> dict:
    body = await request.body()
    await v.write(path, body)                # bytes in, bytes out
    return {"path": "/" + path, "written": len(body)}
```

Requires `uv pip install fastapi`; it is deliberately not a project dependency.
Both frameworks drive the identical core, which is why `examples/flask-app.py`
can pick its storage backend from TOML without changing a single route.


### 4.6 Pluggable backends and capabilities

One backend per process; the application code never changes when you swap it:

```python
import os

from vfs import (AsyncMemoryObjectStore, Backend, FileSystemBackend,
                 Unsupported, VFS)

def make_backend() -> Backend:
    if os.environ.get("VFS_BACKEND") == "memory":
        return AsyncMemoryObjectStore()      # S3-shaped
    return FileSystemBackend("/tmp/vfs-store")   # POSIX disk

v = VFS(make_backend())
print(v.caps.native_rename)   # True on disk, False on the object store

try:
    await v.mkdir("empty-dir")                # only meaningful on real-dirs backends
except Unsupported:
    pass   # object stores have no empty directories; keys imply structure

await v.ensure_dir("uploads")                 # works on both: this is the seam
```

`ensure_dir` is the portable directory seam — real directory on disk, `uploads/`
marker object on an object store — so app code that must pre-create an upload
directory never branches on the backend.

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
    await v.write_text("f.txt", "created once")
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
- **Streaming stages through a temp spool.** `open(path, "rb"/"wb")` gives
  binary, seekable file objects whose bytes stage in a spooled temp file and
  transfer with one whole-object `write()` on close — never the whole file in
  RAM, but not an end-to-end pipe either; use `read(offset, length)` ranges
  when even the spool is too much.

The full rationale and trade-offs are in `README.md`; the behavioural contract
is executable: `tests/test_conformance.py` (run against both backends) and
`tests/test_security.py`.