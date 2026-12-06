"""Mirror the macOS packages described by Homebrew's official cask metadata."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import urlsplit

import requests
import urllib3
from minio import Minio
from minio.error import S3Error
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BUCKET = "homebrew-cask-cache"
CATALOG = Path(__file__).resolve().parents[1] / "homebrew-casks.json"
REFRESH_AFTER = timedelta(days=6)
# Keep a single PUT below the initial HTTP/2 stream window. Larger PUTs
# intermittently stalled at 65,535 bytes on the public RustFS ingress.
PART_SIZE = 60 * 1024
UPLOAD_WORKERS = 4
UPLOAD_BUDGET = 20 * 60


class UploadPending(Exception):
    """A transient error left an object ready to retry."""


def macos_assets(cask, repository, metadata):
    assets = {}
    variants = [metadata]
    variants.extend(
        metadata | variation
        for platform, variation in metadata["variations"].items()
        if not platform.endswith("_linux")
    )
    for variant in variants:
        url = variant["url"]
        sha256 = variant["sha256"]
        filename = urlsplit(url).path.rsplit("/", 1)[-1]
        if not url.startswith(f"https://github.com/{repository}/releases/download/"):
            raise ValueError(f"{cask} does not use the configured GitHub release source")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", filename):
            raise ValueError(f"{cask} has an unsupported archive filename")
        if not re.fullmatch(r"[a-f0-9]{64}", sha256):
            raise ValueError(f"{cask} does not provide a SHA-256 checksum")
        assets[f"casks/{cask}/{sha256}/{filename}"] = (url, sha256)
    return assets


def cache_is_fresh(storage, key, rebuild_parts):
    now = datetime.now(timezone.utc)
    if not rebuild_parts:
        try:
            whole_archive = storage.stat_object(BUCKET, key)
            if whole_archive.last_modified + REFRESH_AFTER > now:
                return True
        except S3Error as error:
            if error.code != "NoSuchKey":
                raise

    try:
        response = storage.get_object(BUCKET, f"{key}.parts.json")
    except S3Error as error:
        if error.code != "NoSuchKey":
            raise
        return False
    try:
        manifest = json.loads(response.read(4096))
    finally:
        response.close()
        response.release_conn()
    return datetime.fromisoformat(manifest["refresh_at"]) > now


def download_archive(session, url, archive, expected_sha256):
    print(f"Downloading {archive.name}", flush=True)
    with session.get(url, stream=True, timeout=(15, 120)) as response:
        response.raise_for_status()
        with archive.open("wb") as output:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                output.write(chunk)
    with archive.open("rb") as source:
        actual_sha256 = hashlib.file_digest(source, "sha256").hexdigest()
    if actual_sha256 != expected_sha256:
        raise ValueError(f"SHA-256 mismatch for {archive.name}: got {actual_sha256}")


def put_object(storage, key, data):
    md5 = hashlib.md5(data, usedforsecurity=False).digest()
    checksum = b64encode(md5).decode("ascii")
    url = storage.presigned_put_object(BUCKET, key, expires=timedelta(minutes=15))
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


def upload_parts(storage, key, archive, expected_sha256, deadline):
    size = archive.stat().st_size
    part_count = (size + PART_SIZE - 1) // PART_SIZE
    prefix = f"{key}.parts/{PART_SIZE}/"
    existing = {
        item.object_name: item
        for item in storage.list_objects(BUCKET, prefix=prefix, recursive=True)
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
            return put_object(storage, part_key, data)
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
        return
    manifest = {
        "schema": 1,
        "size": size,
        "part_size": PART_SIZE,
        "sha256": expected_sha256,
        "refresh_at": (earliest + REFRESH_AFTER).isoformat(),
    }
    try:
        put_object(storage, f"{key}.parts.json", json.dumps(manifest).encode())
    except UploadPending as error:
        print(f"::notice::{error}. The next run will retry the manifest.", flush=True)
        return
    print(f"Cached: {key}", flush=True)


def sync(storage, rebuild_parts):
    deadline = time.monotonic() + UPLOAD_BUDGET
    with requests.Session() as session:
        session.mount(
            "https://",
            HTTPAdapter(max_retries=Retry(
                total=3, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504)
            )),
        )
        for cask, repository in json.loads(CATALOG.read_text()).items():
            with session.get(
                f"https://formulae.brew.sh/api/cask/{cask}.json", timeout=(15, 60)
            ) as response:
                response.raise_for_status()
                metadata = response.json()
            print(f"Checking {cask} {metadata['version']}", flush=True)
            for key, (url, sha256) in macos_assets(cask, repository, metadata).items():
                if time.monotonic() >= deadline:
                    print("::notice::The next run will check the remaining packages.", flush=True)
                    return
                if cache_is_fresh(storage, key, rebuild_parts):
                    print(f"Already cached: {key}", flush=True)
                    continue
                with TemporaryDirectory() as directory:
                    archive = Path(directory) / key.rsplit("/", 1)[-1]
                    download_archive(session, url, archive, sha256)
                    upload_parts(storage, key, archive, sha256, deadline)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rebuild-parts", action="store_true")
    args = parser.parse_args()
    endpoint = urlsplit(os.environ["RUSTFS_ENDPOINT"])
    if endpoint.scheme != "https" or not endpoint.hostname:
        raise ValueError("RUSTFS_ENDPOINT must be an HTTPS endpoint")
    storage = Minio(
        endpoint.netloc,
        access_key=os.environ["RUSTFS_ACCESS_KEY"],
        secret_key=os.environ["RUSTFS_SECRET_KEY"],
        region="us-east-1",
        http_client=urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=10, read=40),
            retries=Retry(total=2, status_forcelist=(502, 503, 504)),
        ),
    )
    sync(storage, args.rebuild_parts)


if __name__ == "__main__":
    main()
