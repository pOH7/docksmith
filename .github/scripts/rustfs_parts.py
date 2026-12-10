"""Check and publish resumable RustFS archives for the GPO MSI cache."""

import hashlib
import json
import subprocess
import time
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from tempfile import NamedTemporaryFile

from minio.error import S3Error

REFRESH_AFTER = timedelta(days=6)
# Keep a single PUT below the initial HTTP/2 stream window. Larger PUTs
# intermittently stalled at 65,535 bytes on the public RustFS ingress.
PART_SIZE = 60 * 1024
UPLOAD_WORKERS = 4


class UploadPending(Exception):
    """A transient error left an object ready to retry."""


def read_json_object(storage, key, *, bucket):
    try:
        response = storage.get_object(bucket, key)
    except S3Error as error:
        if error.code == "NoSuchKey":
            return None
        raise
    try:
        return json.loads(response.read(4096))
    finally:
        response.close()
        response.release_conn()


def cache_is_fresh(storage, key, rebuild_parts, *, bucket):
    now = datetime.now(timezone.utc)
    if not rebuild_parts:
        try:
            whole_archive = storage.stat_object(bucket, key)
            if whole_archive.last_modified + REFRESH_AFTER > now:
                return True
        except S3Error as error:
            if error.code != "NoSuchKey":
                raise

    manifest = read_json_object(storage, f"{key}.parts.json", bucket=bucket)
    return manifest is not None and datetime.fromisoformat(manifest["refresh_at"]) > now


def put_object(storage, key, data, *, bucket):
    md5 = hashlib.md5(data, usedforsecurity=False).digest()
    checksum = b64encode(md5).decode("ascii")
    url = storage.presigned_put_object(bucket, key, expires=timedelta(minutes=15))
    with NamedTemporaryFile() as part:
        part.write(data)
        part.flush()
        command = [
            "curl", "--http2", "--silent", "--noproxy", "*",
            "--connect-timeout", "8", "--max-time", "35",
            "--upload-file", part.name, "--header", f"Content-MD5: {checksum}",
            "--write-out", "\n%{http_code}", "--config", "-",
        ]
        for attempt in range(3):
            response = subprocess.run(
                command, input=f'url = "{url}"\n', text=True, capture_output=True,
            )
            body, _, status = response.stdout.rpartition("\n")
            if response.returncode == 0 and status.startswith("2"):
                return datetime.now(timezone.utc)
            result = f"HTTP {status} (curl {response.returncode})"
            network_error = response.returncode in (6, 7, 18, 28, 35, 52, 55, 56, 92)
            retryable_status = status in ("408", "429", "500", "502", "503", "504")
            if not (network_error or retryable_status or "<Code>RequestTimeout</Code>" in body):
                raise RuntimeError(f"Could not upload {key}: {result}")
            if attempt < 2:
                time.sleep(2 ** attempt)
    raise UploadPending(f"Could not upload {key}: {result}")


def upload_parts(storage, key, archive, expected_sha256, deadline, *, bucket):
    size = archive.stat().st_size
    part_count = (size + PART_SIZE - 1) // PART_SIZE
    prefix = f"{key}.parts/{PART_SIZE}/"
    existing = {
        item.object_name: item
        for item in storage.list_objects(bucket, prefix=prefix, recursive=True)
    }
    cutoff = datetime.now(timezone.utc) - REFRESH_AFTER

    def transfer(index):
        offset = index * PART_SIZE
        with archive.open("rb") as source:
            source.seek(offset)
            data = source.read(PART_SIZE)
        sha256 = hashlib.sha256(data).hexdigest()
        part_key = f"{prefix}{index:08d}-{sha256}"
        remote = existing.get(part_key)
        if remote and remote.size == len(data) and remote.last_modified > cutoff:
            return remote.last_modified
        if time.monotonic() >= deadline:
            return None
        try:
            return put_object(storage, part_key, data, bucket=bucket)
        except UploadPending as error:
            print(error, flush=True)
            return None

    print(f"Uploading {archive.name} in {part_count} parts", flush=True)
    earliest = datetime.now(timezone.utc)
    present = 0
    workers = ThreadPoolExecutor(UPLOAD_WORKERS)
    try:
        for completed, modified in enumerate(workers.map(transfer, range(part_count)), start=1):
            if modified is not None:
                earliest = min(earliest, modified)
                present += 1
            if completed % 64 == 0 or completed == part_count:
                print(f"{archive.name}: {present}/{part_count} parts present", flush=True)
    finally:
        workers.shutdown(cancel_futures=True)
    if present != part_count:
        print(f"::notice::{archive.name}: {part_count - present} parts pending for the next run", flush=True)
        return False
    manifest = {
        "schema": 1,
        "size": size,
        "part_size": PART_SIZE,
        "sha256": expected_sha256,
        "refresh_at": (earliest + REFRESH_AFTER).isoformat(),
    }
    try:
        put_object(storage, f"{key}.parts.json", json.dumps(manifest).encode(), bucket=bucket)
    except UploadPending as error:
        print(f"::notice::{error}. The next run will retry the manifest.", flush=True)
        return False
    print(f"Cached: {key}", flush=True)
    return True
