"""Mirror the macOS packages described by Homebrew's official cask metadata."""

import argparse
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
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


def needs_refresh(storage, key):
    try:
        existing = storage.stat_object(BUCKET, key)
    except S3Error as error:
        if error.code != "NoSuchKey":
            raise
        return True
    return datetime.now(timezone.utc) - existing.last_modified >= REFRESH_AFTER


def verify_archive(archive, expected_sha256):
    with archive.open("rb") as source:
        actual_sha256 = hashlib.file_digest(source, "sha256").hexdigest()
    if actual_sha256 != expected_sha256:
        raise ValueError(f"SHA-256 mismatch for {archive.name}: got {actual_sha256}")


def stage_archives(storage, staging):
    staging.mkdir(parents=True, exist_ok=True)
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
                if not needs_refresh(storage, key):
                    print(f"Already cached: {key}", flush=True)
                    continue
                archive = staging / key
                archive.parent.mkdir(parents=True, exist_ok=True)
                print(f"Downloading {archive.name}", flush=True)
                with session.get(url, stream=True, timeout=(15, 120)) as response:
                    response.raise_for_status()
                    with archive.open("wb") as output:
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            output.write(chunk)
                verify_archive(archive, sha256)


def publish_archives(storage, staging):
    for archive in sorted(staging.glob("casks/*/*/*")):
        key = archive.relative_to(staging).as_posix()
        verify_archive(archive, archive.parent.name)
        # The runner may have lost the response after RustFS committed the upload.
        if needs_refresh(storage, key):
            print(f"Uploading {archive.name}", flush=True)
            storage.fput_object(BUCKET, key, str(archive), num_parallel_uploads=1)
            print(f"Cached: {key}", flush=True)
        archive.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("stage", "publish"))
    parser.add_argument("staging", type=Path)
    args = parser.parse_args()
    endpoint = urlsplit(os.environ["RUSTFS_ENDPOINT"])
    if endpoint.scheme != "https" or not endpoint.hostname:
        raise ValueError("RUSTFS_ENDPOINT must be an HTTPS endpoint")
    storage = Minio(
        endpoint.netloc,
        access_key=os.environ["RUSTFS_ACCESS_KEY"],
        secret_key=os.environ["RUSTFS_SECRET_KEY"],
        http_client=urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=10, read=40),
            retries=Retry(total=1, status_forcelist=(502, 503, 504)),
        ),
    )
    if args.phase == "stage":
        stage_archives(storage, args.staging)
    else:
        publish_archives(storage, args.staging)


if __name__ == "__main__":
    main()
