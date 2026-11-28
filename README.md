# vfs — a minimal multi-tenant VFS

Answer to: *"how difficult is it to write a minimalist custom library for this,
filesystem-only but with a pluggable backend like an object store?"*

The core is small enough to read in one sitting and fully testable: a single
containment choke point, an async-native core with a sync facade, and two
backends behind one protocol.

## Install / develop

```bash
uv sync --all-extras     # installs vfs + dev + example deps
uv run pytest
uv run mypy              # strict, clean
```

The library itself has **zero runtime dependencies** — stdlib only. `flask` and
`uvicorn` are an optional `examples` extra; `pytest`/`mypy` live in the `dev`
dependency group. All tool config (pytest, mypy) is in `pyproject.toml`.

## Why it exists

`fs` (PyFilesystem2) and `fsspec` both leak their root through symlinks, and
fsspec shares one cached filesystem instance and one transaction flag across all
users. Neither treats "the current user's root" as a first-class thing. This
library does, and it is testable in full.

## Design rules

1. **The backend is scoped, not prefixed.** `VFS(backend, "users/alice")` calls
   `backend.scope("users/alice")`, which builds a *new backend object whose own
   root is that directory*. Containment is then enforced against the user's root,
   not the storage root — so a rooted view cannot reach a sibling even through a
   symlink (`test_symlink_to_other_user_cannot_be_read`). This is the single
   design decision that makes the rest simple; `fs`' `SubFS` and fsspec's
   `DirFileSystem` both skip it, which is why both leak.
2. **One containment choke point.** `_check_key()` is a pure function that
   normalises a public path into a backend key and rejects escapes and control
   characters. Every method goes through it. The backend re-checks with
   `realpath` — defence in depth.
3. **Symlink policy is configurable; containment is not.** `FileSystemBackend`
   takes `symlinks="skip"` (default) or `"follow"`. The knob decides only whether
   symlinks *inside* the root are invisible or usable as the file/dir they point
   at; a link resolving outside the root is refused in both modes, and in
   `"follow"` mode `delete` removes the link itself rather than its target. The
   exception vocabulary is deliberate: traversal and absolute-path attempts raise
   `InvalidPath` from the core gate, while a symlink *scope* escape raises
   `Unsupported` from the backend.
4. **No process-global mutable state.** No instance cache, no shared transaction
   flag, no closed state to get stuck in. Two VFS objects cannot affect each
   other; two `SyncVFS` facades each own their event loop.
5. **Async-native core, sync facade.** The semantics live once in `core.py`.
   `SyncVFS` drives the same coroutines, so Flask and ASGI cannot diverge.
6. **Capabilities, not assumptions.** `caps` says whether the backend has real
   directories, atomic writes, rename, ranged reads. Callers adapt instead of
   guessing; `move()` becomes rename on disk and copy+delete on an object store.
7. **Uniform errors.** One exception vocabulary, raised by core *and* backends,
   so `except vfs.NotFound` works regardless of storage. No raw `OSError` leaks.
8. **A portable directory seam.** `mkdir` is strict (impossible where empty
   directories cannot exist); `ensure_dir` is the idempotent companion that works
   on every backend — `makedirs` on disk, a zero-byte `key + "/"` marker object
   on an object store. A marker is a directory placeholder, never a file: it is
   excluded from `listdir`, `iterdir`, `usage()` and `copy_tree`, so app code
   pre-creating an upload directory never branches on the backend.

## Layout

```
src/vfs/          the package (src layout)
tests/            conformance (memory | local | s3), security, facade
examples/         flask-app.py (per-user roots; backend from TOML)
```

| File | Role |
|---|---|
| `errors.py` | one exception vocabulary, shared by core and backends |
| `backend.py` | `Backend` protocol, `Capabilities`, `AsyncMemoryObjectStore` |
| `filesystem.py` | `FileSystemBackend` — POSIX directories (alias: `LocalBackend`) |
| `s3.py` | `S3Backend` — any S3 API endpoint (optional `vfs[s3]` extra: boto3) |
| `core.py` | `VFS`: paths, metadata, listing, read/write, dirs, move, subdir |
| `sync.py` | `SyncVFS` facade + sync file objects |
| `context.py` | per-request binding via `ContextVar` |
| `__init__.py` | public surface + `user_vfs()` helper |

## Implementing a new backend

Five methods and one capability flag set: `list`, `stat`, `read`, `write`,
`delete`, plus `ensure_dir` and `scope` (trivial for flat key spaces). `list()`
must never raise for a missing prefix — it is the existence probe, because object
stores have no directories to stat. That is the whole contract; it is why the
object-store backend is tiny.

`ensure_dir(key)` is where the two storage shapes meet: implement it as
`makedirs(exist_ok=True)` when the backend has real directories, and as a
zero-byte `key + "/"` marker object when it does not. Markers must be skipped
when listing, so they never surface as files (they would otherwise inflate
`usage()` and get copied by `copy_tree`).

## Usage

```python
import vfs

# Per-user root (the usual entry point for a service)
backend = vfs.FileSystemBackend("/srv/vfs-store")
user_fs = vfs.user_vfs(backend, "alice")     # rooted at users/alice

async def handler() -> str:
    await user_fs.write_text("notes.txt", "hello")
    return await user_fs.read_text("notes.txt")
```

Ambient binding lets middleware root a request without threading the VFS through
every call — `bind()` in middleware, `vfs.sync_vfs()` in the handler (see
`examples/flask-app.py`):

```python
import vfs

@app.before_request
def bind_vfs():
    request.environ["vfs_token"] = vfs.bind(vfs.user_vfs(BACKEND, user))

@app.teardown_request
def unbind_vfs(exc=None):
    vfs.unbind(request.environ.pop("vfs_token"))
```

## Verified

- `uv run pytest`: every conformance test runs against all three backends (local
  disk, in-memory object store, and S3 via moto), plus the security and facade
  suites.
- `uv run mypy`: strict, clean across all modules.
- Real HTTP: `examples/flask-app.py` served live against both the filesystem and
  an S3 endpoint. It keeps two users' files separate (bob listing alice's area
  returns `[]`, reading her file 404s) and rejects a traversal that reaches it
  with `400 InvalidPath` — note a client like curl pre-normalises `../`, so only
  an un-normalised request (`curl --path-as-is`) hits the gate; the normalised
  one is a 404 from routing.

### Symlink policy

`FileSystemBackend(root, symlinks="skip" | "follow")` — default `"skip"`:

| Policy | In-root symlink | Out-of-root symlink |
|---|---|---|
| `"skip"` | invisible to list, refuses traversal | refused |
| `"follow"` | lists as the file/dir it points at; `read`/`stat` resolve it; `delete` unlinks the link | refused |

Containment does not vary by mode: nothing under the root ever reads, writes or
deletes through a link that resolves outside it.

### Running the examples

```bash
# Per-user roots, Flask + the sync facade; storage from examples/flask-app.toml
uv run flask --app examples.flask-app:flask_app run --port 5001
uv run python -m examples.flask-app        # in-process demo, no server
```

`examples/flask-app.toml` holds the storage parameters: a `[root]` section plus
optional `[mount.NAME]` sections, each naming its backend with a `type` key
(`fs` | `memory` | `s3`). `vfs.s3.S3Backend` in the package is a complete
`Backend` implementation over boto3 (any S3 endpoint: AWS, MinIO, R2) — install
with the `vfs[s3]` extra.

## Known Limitations

- **Not a sandbox for hostile in-process code.** Python cannot stop someone
  calling `os.open()` on a path they guessed. This library enforces containment
  for code that uses its interface, which is the same guarantee `fs` and fsspec
  give — and it is the useful one for multi-tenant *service* code. Real isolation
  still means per-user processes or per-user OS uids.
- **Hard links cannot be detected from a path.** A hard link planted inside a
  user's root is, by definition, inside their root (`test_hard_link_inside_root_is_just_a_file`
  documents this). Symlinks are blocked; hard links are a storage-admin concern.
- **No quota enforcement.** `usage()` gives the number; raising `InsufficientStorage`
  on write is yours to add (about 5 lines).
- **No per-user locking.** `usage()`-then-`write()` is racy under concurrency;
  add a lock if you enforce quotas.
- **`append()` is read-modify-write** on every backend — not atomic.
- **Streaming stages through a temp spool.** `vfs.open(path, "rb"/"wb")` gives
  binary, seekable file objects whose bytes stage in a
  `tempfile.SpooledTemporaryFile` (in memory up to 8 MiB, then spilled to the
  OS temp dir) and transfer with one whole-object `write()` on close. Reads are
  ranged and writes never buffer the whole file in RAM, but a truly
  incrementally-consumed upload/download (bytes flowing end-to-end without a
  full local stage) is not provided; use `read(offset, length)` ranges when
  even the spool is too much.
