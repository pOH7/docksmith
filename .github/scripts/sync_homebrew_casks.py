"""Mirror the macOS packages described by Homebrew's official cask metadata."""

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import requests
from minio.error import S3Error
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from minio_operations import MinioOperations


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


def mirror_asset(session, storage, key, url, expected_sha256):
    try:
        existing = storage.stat_object(BUCKET, key)
    except S3Error as error:
        if error.code != "NoSuchKey":
            raise
    else:
        if datetime.now(timezone.utc) - existing.last_modified < REFRESH_AFTER:
            print(f"Already cached: {key}", flush=True)
            return

    with TemporaryDirectory() as tmp:
        archive = Path(tmp) / "archive"
        with session.get(url, stream=True, timeout=(15, 120)) as response:
            response.raise_for_status()
            with archive.open("wb") as output:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    output.write(chunk)
        with archive.open("rb") as source:
            actual_sha256 = hashlib.file_digest(source, "sha256").hexdigest()
        if actual_sha256 != expected_sha256:
            raise ValueError(f"SHA-256 mismatch for {url}: got {actual_sha256}")

        storage.fput_object(BUCKET, key, str(archive))
        print(f"Cached: {key}", flush=True)


def main():
    endpoint = os.environ["RUSTFS_ENDPOINT"]
    if urlsplit(endpoint).scheme != "https":
        raise ValueError("RUSTFS_ENDPOINT must be an HTTPS endpoint")
    storage = MinioOperations(
        endpoint, os.environ["RUSTFS_ACCESS_KEY"], os.environ["RUSTFS_SECRET_KEY"]
    ).client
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
                mirror_asset(session, storage, key, url, sha256)


if __name__ == "__main__":
    main()
