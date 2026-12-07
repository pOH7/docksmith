"""Mirror the Apple Silicon Homebrew archives that use the proxy."""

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

from homebrew_catalog import CATALOG, cask_archives, formula_archive

BUCKET = "homebrew-cask-cache"
REFRESH_AFTER = timedelta(days=6)
# Keep a single PUT below the initial HTTP/2 stream window. Larger PUTs
# intermittently stalled at 65,535 bytes on the public RustFS ingress.
PART_SIZE = 60 * 1024
UPLOAD_WORKERS = 4
UPLOAD_BUDGET = 20 * 60
CATALOG_ARCHIVE_BUDGET = 5 * 60


class UploadPending(Exception):
    """A transient error left an object ready to retry."""


def read_json_object(storage, key, *, bucket=BUCKET):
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


def cache_is_fresh(storage, key, rebuild_parts, *, bucket=BUCKET):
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


def download_archive(session, url, archive, expected_sha256):
    print(f"Downloading {archive.name}", flush=True)
    with session.get(url, stream=True, timeout=(15, 120)) as response:
        response.raise_for_status()
        if any(urlsplit(item.url).scheme != "https" for item in (*response.history, response)):
            raise ValueError(f"{archive.name} uses an insecure download redirect")
        with archive.open("wb") as output:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                output.write(chunk)
    if archive.stat().st_size == 0:
        raise ValueError(f"{archive.name} is empty")
    with archive.open("rb") as source:
        actual_sha256 = hashlib.file_digest(source, "sha256").hexdigest()
    if expected_sha256 and actual_sha256 != expected_sha256:
        raise ValueError(f"SHA-256 mismatch for {archive.name}: got {actual_sha256}")
    return actual_sha256


def put_object(storage, key, data, *, bucket=BUCKET):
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


def upload_parts(storage, key, archive, expected_sha256, deadline, *, bucket=BUCKET):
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


def configured_archives(session, group, package, config):
    if group == "casks":
        url = f"https://formulae.brew.sh/api/cask/{package}.json"
    else:
        url = config["definition"]
    with session.get(url, timeout=(15, 60)) as response:
        response.raise_for_status()
        if group == "casks":
            return cask_archives(package, config, response.json())
        return [formula_archive(package, config, response.text)]


def sync_archive(storage, session, archive, rebuild_parts, deadline, upload_budget):
    checksum = archive.checksum
    if checksum is None:
        index = read_json_object(storage, archive.index_key)
        if index:
            checksum = index["sha256"]
            if not re.fullmatch(r"[a-f0-9]{64}", checksum):
                raise ValueError(f"{archive.package} has an invalid RustFS checksum index")
    if checksum and cache_is_fresh(storage, archive.key(checksum), rebuild_parts):
        print(f"Already cached: {archive.key(checksum)}", flush=True)
        return

    with TemporaryDirectory() as directory:
        local = Path(directory) / archive.filename
        checksum = download_archive(session, archive.url, local, archive.checksum)
        key = archive.key(checksum)
        if archive.checksum is None and cache_is_fresh(storage, key, rebuild_parts):
            available = True
        else:
            upload_deadline = min(deadline, time.monotonic() + upload_budget)
            available = upload_parts(storage, key, local, checksum, upload_deadline)
    if available and archive.checksum is None:
        index = {"version": archive.version, "url": archive.url, "sha256": checksum}
        try:
            put_object(storage, archive.index_key, json.dumps(index).encode())
        except UploadPending as error:
            print(f"::notice::{error}. The next run will retry the archive index.", flush=True)


def sync(storage, rebuild_parts, selected_package):
    deadline = time.monotonic() + UPLOAD_BUDGET
    upload_budget = UPLOAD_BUDGET if selected_package else CATALOG_ARCHIVE_BUDGET
    catalog = json.loads(CATALOG.read_text())
    packages = [
        (group, name, config)
        for group, section in catalog.items()
        for name, config in section.items()
        if not selected_package or name == selected_package
    ]
    if not packages:
        raise ValueError(f"{selected_package} is not in the Homebrew mirror catalog")
    start = (int(os.environ.get("GITHUB_RUN_NUMBER", "1")) - 1) % len(packages)
    errors = []
    with requests.Session() as session:
        session.mount(
            "https://",
            HTTPAdapter(max_retries=Retry(
                total=3, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504)
            )),
        )
        for group, name, config in packages[start:] + packages[:start]:
            if time.monotonic() >= deadline:
                print("::notice::The next run will check the remaining packages.", flush=True)
                break
            print(f"Checking {name}", flush=True)
            try:
                for archive in configured_archives(session, group, name, config):
                    if time.monotonic() < deadline:
                        sync_archive(storage, session, archive, rebuild_parts, deadline, upload_budget)
            except requests.RequestException as error:
                reason = type(error).__name__
                if error.response is not None:
                    reason = f"HTTP {error.response.status_code}"
                print(f"::warning::{name}: upstream download failed ({reason}); retry on a later run", flush=True)
            except (RuntimeError, ValueError) as error:
                errors.append(name)
                print(f"::error::{error}", flush=True)
    if errors:
        raise RuntimeError(f"Could not verify or publish: {', '.join(errors)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rebuild-parts", action="store_true")
    parser.add_argument("--package")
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
    sync(storage, args.rebuild_parts, args.package)


if __name__ == "__main__":
    main()
