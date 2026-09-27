"""s3.py — the S3 backend: any S3 API endpoint (AWS, MinIO, R2, ...).

boto3 is an *optional* dependency (`pip install vfs[s3]`); importing this module
without it raises ImportError with instructions. boto3 is blocking, so every
call is offloaded with asyncio.to_thread — the same trick FileSystemBackend
uses for the OS. The store is S3-shaped like AsyncMemoryObjectStore: flat keys,
no real directories, whole-object PUT, no rename, ranged reads via the Range
header. `list()` never raises for a missing prefix — it is the existence probe,
because object stores have no directories to stat.
"""
from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

try:
    import boto3  # type: ignore[import-untyped]
    from botocore.config import Config  # type: ignore[import-untyped]
    from botocore.exceptions import ClientError  # type: ignore[import-untyped]
except ImportError as _e:                       # pragma: no cover - import guard
    raise ImportError(
        "the S3 backend needs the optional 's3' extra: pip install vfs[s3] "
        "(or uv add boto3)"
    ) from _e

from .backend import Capabilities, Entry
from .errors import NotADirectory, NotFound, Unsupported, VFSError


class S3Backend:
    """Backend protocol over one S3 bucket, rooted at an optional key prefix."""

    caps = Capabilities(real_dirs=False, atomic_write=True, native_rename=False,
                        ranged_read=True, cheap_dir_stat=False)

    MARKER_SUFFIX = "/"

    def __init__(self, bucket: str, *, prefix: str = "",
                 endpoint_url: str | None = None, region_name: str | None = None,
                 access_key: str | None = None, secret_key: str | None = None,
                 client: Any = None) -> None:
        self._bucket = bucket
        self._prefix = prefix.strip("/")
        self._client = client if client is not None else boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            # Custom endpoints (MinIO/R2/QuObjects) need a region to sign with;
            # AWS users leave [s3] region out and let botocore's chain decide.
            region_name=region_name or ("us-east-1" if endpoint_url else None),
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=self._client_config(),
        )

    @staticmethod
    def _client_config() -> Config:
        """botocore config tuned for S3-compatible servers.

        botocore >= 1.36 (boto3 1.36+, Jan 2025) computes a CRC32 checksum for
        every PutObject by default ("when_supported"). Several S3 clones — QNAP
        QuObjects, older Ceph RGW — reject that header with
        ``InvalidDigest: The Content-MD5 or checksum value that you specified
        is not valid``. "when_required" restores the pre-1.36 behaviour:
        checksums are only sent where the S3 protocol requires them
        (e.g. DeleteObjects' Content-MD5). Pre-1.36 botocore has no such option
        and already behaves that way, hence the TypeError fallback.
        """
        retries: dict[str, Any] = {"max_attempts": 3, "mode": "standard"}
        when_required: dict[str, str] = {
            "request_checksum_calculation": "when_required",
            "response_checksum_validation": "when_required",
        }
        try:
            return Config(retries=retries, **when_required)
        except TypeError:               # botocore < 1.36: options do not exist
            return Config(retries=retries)

    # ---------- containment: flat key space, a prefix is the boundary ----------
    def scope(self, prefix: str, *, create: bool = False) -> "S3Backend":
        """A prefix view sharing the same client. Object stores are flat, so a
        prefix is sufficient containment — there are no symlinks to escape."""
        if not prefix:
            return self
        return S3Backend(self._bucket, prefix=f"{self._prefix}/{prefix}".strip("/"),
                         client=self._client)

    def _k(self, key: str) -> str:
        k = key.strip("/")
        return f"{self._prefix}/{k}" if self._prefix and k else (self._prefix or k)

    @staticmethod
    def _norm(key: str) -> str:
        return key.strip("/")

    @classmethod
    def _is_marker(cls, key: str) -> bool:
        """A `key + "/"` object written by ensure_dir — a directory, not a file."""
        return key.endswith(cls.MARKER_SUFFIX)

    @staticmethod
    def _is_missing(e: ClientError) -> bool:
        code = str(e.response.get("Error", {}).get("Code", ""))
        status = int(e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        return code in ("404", "NoSuchKey", "NotFound") or status == 404

    # ---------- sync implementations (boto3 blocks; see the async wrappers) ----------
    def _find(self, key: str) -> Entry | None:
        """Exact-key lookup: list_objects_v2 with Prefix=key, no delimiter.

        S3 clones differ in how they resolve single-key lookups: some (QNAP
        QuObjects and friends) strip a trailing '/' when matching, so
        ``head_object("foo")`` returns 200 against the marker object ``foo/``
        — and a *file* stat for what is really a directory. Listing never
        lies: it returns the real stored keys verbatim, so an exact string
        match is authoritative on every server.

        One request, MaxKeys=2: S3 lists keys in ascending order, and the key
        `key` itself sorts before every key that merely starts with it, so an
        exact hit is always the first entry. (The second entry is headroom for
        servers with sloppy ordering.) This is also what keeps ensure_dir
        idempotent on those servers: the marker `foo/` no longer answers for
        the bare name `foo`.
        """
        r = self._client.list_objects_v2(Bucket=self._bucket, Prefix=key,
                                         MaxKeys=2)
        for obj in r.get("Contents", []):
            if str(obj["Key"]) == key:
                return Entry(key, int(obj["Size"]),
                             obj["LastModified"].timestamp())
        return None

    def _list(self, prefix: str, recursive: bool) -> list[Entry]:
        base = self._k(prefix)
        head = base + "/" if base else ""
        strip = len(self._prefix) + 1 if self._prefix else 0
        kwargs: dict[str, Any] = {"Bucket": self._bucket, "Prefix": head}
        if not recursive:
            kwargs["Delimiter"] = "/"     # server groups the implied directories
        out: list[Entry] = []
        pages = self._client.get_paginator("list_objects_v2").paginate(**kwargs)
        for page in pages:
            for common in page.get("CommonPrefixes", []):
                top = str(common["Prefix"])[len(head):-1]   # strip head and trailing '/'
                out.append(Entry((head + top)[strip:], 0, 0.0, is_dir=True))
            for obj in page.get("Contents", []):
                key = str(obj["Key"])
                if key[len(head):] == "":
                    continue              # the prefix itself is not an entry
                if self._is_marker(key):
                    continue              # a marker is the directory itself, not a file
                out.append(Entry(key[strip:], int(obj["Size"]),
                                 obj["LastModified"].timestamp()))
        return out

    def _stat(self, key: str) -> Entry | None:
        k = self._k(key)
        e = self._find(k)
        if e is not None:
            return Entry(self._norm(key), e.size, e.mtime)   # an exact key: a file
        probe = self._client.list_objects_v2(Bucket=self._bucket,
                                             Prefix=k + "/", MaxKeys=1)
        if probe.get("Contents") or probe.get("CommonPrefixes"):
            return Entry(self._norm(key), 0, 0.0, is_dir=True)   # implied directory
        return None

    def _read(self, key: str, offset: int, length: int | None) -> bytes:
        k = self._k(key)
        kwargs: dict[str, Any] = {"Bucket": self._bucket, "Key": k}
        if offset or length is not None:
            end = "" if length is None else str(offset + length - 1)
            kwargs["Range"] = f"bytes={offset}-{end}"
        try:
            r = self._client.get_object(**kwargs)
        except ClientError as e:
            if self._is_missing(e):
                raise NotFound(key) from e
            if self._is_range_miss(e):
                return b""            # range past EOF: same answer as a local seek
            raise VFSError(f"s3 read {key!r}: {e}") from e
        body = r["Body"]
        try:
            return bytes(body.read())
        finally:
            body.close()

    @staticmethod
    def _is_range_miss(e: ClientError) -> bool:
        code = str(e.response.get("Error", {}).get("Code", ""))
        status = int(e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        return code in ("InvalidRange", "InvalidArgument") or status == 416

    def _write(self, key: str, data: bytes) -> None:
        try:
            self._client.put_object(Bucket=self._bucket, Key=self._k(key),
                                    Body=bytes(data))
        except ClientError as e:
            raise VFSError(f"s3 write {key!r}: {e}") from e

    def _delete(self, key: str) -> None:
        k = self._k(key)
        if self._find(k) is None:
            raise NotFound(key)       # S3 DELETE is idempotent; this library is not
        try:
            self._client.delete_object(Bucket=self._bucket, Key=k)
        except ClientError as e:
            raise VFSError(f"s3 delete {key!r}: {e}") from e

    def _rmtree(self, key: str) -> None:
        k = self._k(key)
        if not k:
            raise Unsupported("refusing to rmtree the backend root")
        victims: list[str] = []
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self._bucket, Prefix=k)
        for page in pages:
            victims.extend(str(o["Key"]) for o in page.get("Contents", [])
                           if o["Key"] == k or str(o["Key"]).startswith(k + "/"))
        for i in range(0, len(victims), 1000):
            try:
                self._client.delete_objects(Bucket=self._bucket, Delete={
                    "Objects": [{"Key": v} for v in victims[i:i + 1000]],
                    "Quiet": True})
            except ClientError as e:
                raise VFSError(f"s3 rmtree {key!r}: {e}") from e

    # --- async surface: offload to a worker thread, same as FileSystemBackend ---
    async def list(self, prefix: str, *, recursive: bool = False) -> AsyncIterator[Entry]:
        for e in await asyncio.to_thread(self._list, prefix, recursive):
            yield e

    async def stat(self, key: str) -> Entry | None:
        return await asyncio.to_thread(self._stat, key)

    async def read(self, key: str, offset: int = 0, length: int | None = None) -> bytes:
        return await asyncio.to_thread(self._read, key, offset, length)

    async def write(self, key: str, data: bytes) -> None:
        await asyncio.to_thread(self._write, key, data)

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._delete, key)

    async def mkdir(self, key: str) -> None:
        raise Unsupported("object stores have no empty directories")

    async def ensure_dir(self, key: str) -> None:
        """Zero-byte `key + "/"` marker object: how S3 holds an empty directory.

        Idempotent; `list` skips markers, so a marker-only prefix lists as a
        directory and never surfaces as a stray file entry.
        """
        await asyncio.to_thread(self._ensure_dir, key)

    def _ensure_dir(self, key: str) -> None:
        k = self._k(key)
        if not k:
            return
        parts = k.split("/")
        start = len(self._prefix.split("/")) if self._prefix else 0
        for i in range(start, len(parts)):    # every level below this root
            prefix = "/".join(parts[:i + 1])
            if self._find(prefix) is not None:
                raise NotADirectory(key)      # a file occupies this key or a parent
        for i in range(start, len(parts)):
            # raw put: _write() strips the trailing '/' that makes this a marker
            self._put_raw("/".join(parts[:i + 1]) + self.MARKER_SUFFIX, b"")

    def _put_raw(self, key: str, data: bytes) -> None:
        """put_object on an exact key, with no normalisation (marker keys end in '/')."""
        try:
            self._client.put_object(Bucket=self._bucket, Key=key, Body=bytes(data))
        except ClientError as e:
            raise VFSError(f"s3 write {key!r}: {e}") from e

    async def rmtree(self, key: str) -> None:
        await asyncio.to_thread(self._rmtree, key)

    async def rename(self, src: str, dst: str) -> None:
        raise Unsupported("object stores have no rename")