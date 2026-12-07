"""Cache release assets for the Windows GPO publisher on the public OCI runner."""

import hashlib
import os
import re
import subprocess
import sys
import time
from base64 import b64encode
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import requests
import urllib3
from minio import Minio
from minio.error import S3Error
from urllib3.util.retry import Retry

from sync_homebrew_casks import cache_is_fresh, upload_parts

BUCKET = "gpo-msi-candidates"
REPOS = {
    "7zip": "ip7z/7zip",
    "localsend": "localsend/localsend",
    "bitwarden": "bitwarden/clients",
    "freecad": "FreeCAD/FreeCAD",
    "stranslate": "STranslate/STranslate",
}
MAX_SIZE = 2 << 30


def version_key(version):
    parts = tuple(map(int, version.split(".")))
    return parts + (0,) * (4 - len(parts))


def filenames(app, version):
    if app == "7zip":
        return (f"7z{version.replace('.', '')}-x64.msi",)
    if app == "localsend":
        return (f"LocalSend-{version}-windows-x86-64.exe",)
    if app == "bitwarden":
        prefix = "oss-" if version_key(version) >= (2026, 11, 0, 0) else ""
        return (f"{prefix}Bitwarden-Installer-{version}.exe", f"{prefix}bitwarden-{version}-x64.nsis.7z")
    if app == "freecad":
        if not re.fullmatch(r"1\.1\.[0-9]+|26\.3", version):
            raise ValueError("Unreviewed FreeCAD release series")
        platform = "Windows-x86_64" if version == "26.3" else "Windows-x86_64-py311"
        return (f"FreeCAD_{version}-{platform}-installer.exe",)
    if not re.fullmatch(r"2\.0\.[0-9]+", version):
        raise ValueError("Unreviewed STranslate release series")
    return ("STranslate-win-Setup.exe", f"STranslate-{version}-full.nupkg")


def assets(session, app):
    repo = REPOS[app]
    listing = app == "bitwarden"
    suffix = "?per_page=30" if listing else "/latest"
    with session.get(f"https://api.github.com/repos/{repo}/releases{suffix}", timeout=(10, 25),
                     headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}"}, allow_redirects=False) as response:
        response.raise_for_status()
        feed = response.json()
    prefix = "desktop-v" if listing else "" if app in {"7zip", "freecad"} else "v"
    stable = []
    for row in feed if listing else [feed]:
        tag = row["tag_name"]
        version = tag.removeprefix("v" if app == "7zip" else prefix)
        if (not row["draft"] and not row["prerelease"] and tag.startswith(prefix)
                and re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,10}){1,3}", version)):
            stable.append((version, row))
    version, row = max(stable, key=lambda choice: version_key(choice[0]))
    for name in filenames(app, version):
        asset, = [entry for entry in row["assets"] if entry["name"] == name]
        url = f"https://github.com/{repo}/releases/download/{row['tag_name']}/{name}"
        digest = asset.get("digest") or ""
        size = asset["size"]
        if asset["browser_download_url"] != url or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
            raise ValueError(f"{app}: invalid official download URL or SHA-256 for {name}")
        if not 0 < size <= MAX_SIZE:
            raise ValueError(f"{app}: invalid official size for {name}")
        yield name, url, digest[7:], size


def download(session, url, file, expected, size, deadline):
    with session.get(url, allow_redirects=False, stream=True, timeout=(10, 45)) as response:
        target = urlsplit(response.headers.get("Location", ""))
        if (response.status_code not in (301, 302, 303, 307, 308)
                or target.scheme != "https" or target.netloc != "release-assets.githubusercontent.com"
                or target.fragment or not re.fullmatch(
                    r"/github-production-release-asset(?:-[a-z0-9-]+)?/[0-9]+/[0-9a-f-]+", target.path)):
            raise ValueError(f"{file.name}: invalid GitHub Releases redirect")
    checksum = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    received = 0
    with session.get(target.geturl(), allow_redirects=False, stream=True, timeout=(10, 45)) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError(f"{file.name}: unexpected GitHub asset status")
        with file.open("xb") as output:
            for data in response.iter_content(chunk_size=1 << 20):
                received += len(data)
                if received > size or time.monotonic() > deadline:
                    raise ValueError(f"{file.name}: download exceeded its size or time limit")
                checksum.update(data)
                md5.update(data)
                output.write(data)
    if received != size or checksum.hexdigest() != expected:
        raise ValueError(f"{file.name}: download differs from the official SHA-256 or size")
    return b64encode(md5.digest()).decode("ascii")


def upload_whole(storage, key, file, checksum, deadline):
    timeout = min(360, int(deadline - time.monotonic()))
    if timeout <= 0:
        return False
    url = storage.presigned_put_object(BUCKET, key, expires=timedelta(minutes=15))
    result = subprocess.run(
        ["curl", "--http1.1", "--silent", "--noproxy", "*",
         "--connect-timeout", "8", "--max-time", str(timeout), "--speed-limit", "2048", "--speed-time", "15",
         # Start the body immediately so the public reverse proxies never have to relay 100 Continue.
         "--upload-file", str(file), "--header", "Expect:", "--header", f"Content-MD5: {checksum}",
         "--output", os.devnull, "--write-out", "%{http_code} %{size_upload}", "--config", "-"],
        input=f'url = "{url}"\n', text=True, capture_output=True, check=False,
    )
    status, _, sent = result.stdout.partition(" ")
    if result.returncode == 0 and status in ("200", "201", "204") and sent == str(file.stat().st_size):
        print(f"Cached whole object: {key}", flush=True)
        return True
    print(f"{file.name}: whole upload did not complete (HTTP {status}, {sent} bytes sent, curl {result.returncode})",
          flush=True)
    return False


def sync(storage, selected):
    packages = list(REPOS) if selected == "all" else [selected]
    overall = time.monotonic() + 27 * 60
    start = (int(os.environ.get("GITHUB_RUN_NUMBER", "1")) - 1) % len(packages)
    failures = []
    with requests.Session() as session:
        for app in packages[start:] + packages[:start]:
            if time.monotonic() >= overall:
                break
            try:
                for name, url, checksum, size in assets(session, app):
                    key = f"github/{checksum}/{name}"
                    if cache_is_fresh(storage, key, False, bucket=BUCKET):
                        print(f"Already cached: {key}", flush=True)
                        continue
                    budget = 22 * 60 if selected != "all" else 5 * 60
                    deadline = min(overall, time.monotonic() + budget)
                    with TemporaryDirectory() as directory:
                        file = Path(directory) / name
                        print(f"Downloading {name} ({size} bytes)", flush=True)
                        md5 = download(session, url, file, checksum, size, deadline)
                        complete = upload_whole(storage, key, file, md5, deadline)
                        if not complete:
                            complete = upload_parts(storage, key, file, checksum, deadline, bucket=BUCKET)
                        if not complete:
                            failures.append(app)
            except (ValueError, KeyError, OSError, S3Error, requests.RequestException,
                    urllib3.exceptions.HTTPError) as error:
                print(f"::warning::{app}: failed ({type(error).__name__}); the next run will retry", flush=True)
                failures.append(app)
    return bool(failures)


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in (*REPOS, "all"):
        raise SystemExit("Select all or one reviewed GPO application")
    storage = Minio(
        "msi-cache.fullydo.com",
        access_key=os.environ["RUSTFS_ACCESS_KEY"],
        secret_key=os.environ["RUSTFS_SECRET_KEY"],
        region="us-east-1",
        http_client=urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=8, read=15),
            retries=Retry(total=1, status_forcelist=(502, 503, 504)),
        ),
    )
    return sync(storage, sys.argv[1])


if __name__ == "__main__":
    sys.exit(main())
