"""Mirror the macOS packages described by Homebrew's official cask metadata."""

import argparse
import hashlib
import json
import os
import re
import time
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
import requests
import urllib3
from minio import Minio
from minio.error import S3Error
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BUCKET = "homebrew-cask-cache"
CATALOG = Path(__file__).resolve().parents[1] / "homebrew-casks.json"
REFRESH_AFTER = timedelta(days=6)
PART_SIZE = 256 * 1024
UPLOAD_WORKERS = 8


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


def put_object(storage, upload_client, key, data):
    md5 = hashlib.md5(data, usedforsecurity=False).digest()
    headers = {"Content-MD5": b64encode(md5).decode("ascii")}
    url = storage.presigned_put_object(BUCKET, key, expires=timedelta(minutes=15))
    for attempt in range(5):
        try:
            response = upload_client.put(url, content=data, headers=headers)
        except httpx.TransportError as error:
            result = type(error).__name__
        else:
            if response.is_success:
                return datetime.now(timezone.utc)
            result = f"HTTP {response.status_code}"
            retryable = response.status_code in (408, 429, 500, 502, 503, 504)
            if not retryable and b"<Code>RequestTimeout</Code>" not in response.content:
                break
        if attempt < 4:
            time.sleep(2 ** attempt)
    raise RuntimeError(f"Could not upload {key}: {result}")


def upload_parts(storage, upload_client, key, archive, expected_sha256):
    size = archive.stat().st_size
    part_count = (size + PART_SIZE - 1) // PART_SIZE
    prefix = f"{key}.parts/{PART_SIZE}/"
    existing = {
        item.object_name: item
        for item in storage.list_objects(BUCKET, prefix=prefix, recursive=True)
    }
    cutoff = datetime.now(timezone.utc) - REFRESH_AFTER

    def transfer(part):
        index, data = part
        sha256 = hashlib.sha256(data).hexdigest()
        part_key = f"{prefix}{index:08d}-{sha256}"
        remote = existing.get(part_key)
        if remote and remote.size == len(data) and remote.last_modified > cutoff:
            return remote.last_modified
        return put_object(storage, upload_client, part_key, data)

    print(f"Uploading {archive.name} in {part_count} parts", flush=True)
    earliest = datetime.now(timezone.utc)
    transferred = 0
    with archive.open("rb") as source, ThreadPoolExecutor(UPLOAD_WORKERS) as workers:
        parts = enumerate(iter(lambda: source.read(PART_SIZE), b""))
        while batch := list(islice(parts, UPLOAD_WORKERS)):
            earliest = min(earliest, *workers.map(transfer, batch))
            transferred += len(batch)
            if transferred % 64 == 0 or transferred == part_count:
                print(f"{archive.name}: {transferred}/{part_count} parts present", flush=True)
    manifest = {
        "schema": 1,
        "size": size,
        "part_size": PART_SIZE,
        "sha256": expected_sha256,
        "refresh_at": (earliest + REFRESH_AFTER).isoformat(),
    }
    put_object(storage, upload_client, f"{key}.parts.json", json.dumps(manifest).encode())
    print(f"Cached: {key}", flush=True)


def sync(storage, upload_client, rebuild_parts):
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
                if cache_is_fresh(storage, key, rebuild_parts):
                    print(f"Already cached: {key}", flush=True)
                    continue
                with TemporaryDirectory() as directory:
                    archive = Path(directory) / key.rsplit("/", 1)[-1]
                    download_archive(session, url, archive, sha256)
                    upload_parts(storage, upload_client, key, archive, sha256)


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
    with httpx.Client(http2=True, timeout=httpx.Timeout(25, connect=10), trust_env=False) as upload_client:
        sync(storage, upload_client, args.rebuild_parts)


if __name__ == "__main__":
    main()
