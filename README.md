# vfs — a minimal multi-tenant VFS

Answer to: *"how difficult is it to write a minimalist custom library for this,
filesystem-only but with a pluggable backend like an object store?"*

Measured result: **~1,074 lines of library code** across 6 modules, of which the
core is 423 and the backend interface + two backends are 334. Tests: 772 lines.

## Install / develop

```bash
uv sync --all-extras     # installs vfs + dev + example deps
uv run pytest            # 148 passed, 2 skipped
uv run mypy              # strict, clean
```

The library itself has **zero runtime dependencies** — stdlib only. `flask` and
`uvicorn` are an optional `examples` extra; `pytest`/`mypy` live in the `dev`
dependency group. All tool config (pytest, mypy) is in `pyproject.toml`.

## Why it exists

`fs` (PyFilesystem2) and `fsspec` both leak their root through symlinks, and
fsspec shares one cached filesystem instance and one transaction flag across all
users. Neither treats "the current user's root" as a first-class thing. This
library does, in ~1000 lines, and it is testable in full.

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
3. **Symlink policy is configurable; containment is not.** `LocalBackend` takes
   `symlinks="skip"` (default) or `"follow"`. The knob decides only whether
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
7. **Honest errors.** One exception vocabulary, raised by core *and* backends, so
   `except vfs.NotFound` works regardless of storage. No raw `OSError` leaking.

## Layout

```
src/vfs/          the package (src layout)
tests/             conformance (x2 backends), security, facade
examples/app.py    the same service mounted in Flask AND ASGI
```

| File | Lines | Role |
|---|---|---|
| `errors.py` | 39 | one exception vocabulary, shared by core and backends |
| `backend.py` | 334 | `Backend` protocol, `Capabilities`, `LocalBackend`, `AsyncMemoryObjectStore` |
| `core.py` | 423 | `VFS`: paths, metadata, listing, read/write, dirs, move, subdir |
| `sync.py` | 184 | `SyncVFS` facade + sync file objects |
| `context.py` | 58 | per-request binding via `ContextVar` |
| `__init__.py` | 36 | public surface + `user_vfs()` helper |

## Implementing a new backend

Five methods and one capability flag set: `list`, `stat`, `read`, `write`,
`delete`, plus `scope` (trivial for flat key spaces). `list()` must never raise
for a missing prefix — it is the existence probe, because object stores have no
directories to stat. That is the whole contract; it is why the object-store
backend is 90 lines.

## Usage

```python
# ASGI
async def handler(vfs: VFS) -> str:
    await vfs.writetext("notes.txt", "hello")
    return await vfs.readtext("notes.txt")

# Flask (sync, same semantics)
@app.get("/files/<user>")
def listing(user: str):
    vfs = sync_vfs()                 # bound by middleware
    return jsonify(vfs.listdir(""))
```

Middleware binds the per-request root:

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

- `uv run pytest`: every conformance test runs against **both** backends (local
  disk and object-store-shaped), plus the security suite.
- `uv run mypy`: strict, clean across all modules.
- Real HTTP: Flask dev server on local disk and uvicorn on the object store both
  serve GET/PUT/DELETE/list, return 400 for `../` and `%2e%2e` traversal, 404 for
  missing files, and keep two users' files separate.

### Symlink policy

`LocalBackend(root, symlinks="skip" | "follow")` — default `"skip"`:

| Policy | In-root symlink | Out-of-root symlink |
|---|---|---|
| `"skip"` | invisible to list, refuses traversal | refused |
| `"follow"` | lists as the file/dir it points at; `read`/`stat` resolve it; `delete` unlinks the link | refused |

Containment does not vary by mode: nothing under the root ever reads, writes or
deletes through a link that resolves outside it.

### Running the example

```bash
uv run flask --app examples.app:flask_app run --port 5001   # sync, local disk
uv run python -m uvicorn examples.app:asgi_app --port 5002  # async, object store
uv run python -m examples.app                               # both facades, in-process
```

`VFS_BACKEND=memory` switches to the object-store backend;
`VFS_ROOT=/path` sets the local storage root.

## Honest limits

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
- **`append()` is read-modify-write** on every backend — honest, not atomic.
- **Text file objects buffer whole files.** Fine for notes and config; not for
  multi-GB streaming, which should use `read(offset, length)` ranges.
