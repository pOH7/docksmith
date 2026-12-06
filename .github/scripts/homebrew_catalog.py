"""Select the upstream archives from Homebrew and tap metadata."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


CATALOG = Path(__file__).resolve().parents[1] / "homebrew-mirror.json"


@dataclass(frozen=True)
class Archive:
    group: str
    package: str
    url: str
    checksum: str | None
    version: str = ""

    @property
    def filename(self):
        last_segment = urlsplit(self.url).path.rsplit("/", 1)[-1]
        filename = re.sub(r"[^a-zA-Z0-9._+-]", "_", last_segment)
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", filename):
            raise ValueError(f"{self.package} has an unsupported archive filename")
        return filename

    def key(self, checksum):
        return f"{self.group}/{self.package}/{checksum}/{self.filename}"

    @property
    def index_key(self):
        source = hashlib.sha256(f"{self.version}\n{self.url}".encode()).hexdigest()
        return f"{self.group}/{self.package}/catalog/{source}.json"


def cask_archives(package, config, metadata):
    result = []
    variations = metadata.get("variations", {})
    for platform in config.get("platforms", ["arm64_golden_gate"]):
        variant = metadata | variations.get(platform, {})
        url = variant["url"]
        if not url.startswith(config["prefix"]):
            raise ValueError(f"{package} changed its configured download source")
        checksum = variant["sha256"]
        if checksum == "no_check" and config.get("allow_unpinned"):
            checksum = None
        elif not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum):
            raise ValueError(f"{package} does not provide a supported SHA-256 checksum")
        archive = Archive("casks", package, url, checksum, variant["version"])
        if archive not in result:
            result.append(archive)
    return result


def formula_archive(package, config, definition):
    pairs = re.findall(
        r'^\s*url\s+"(https://[^"\n]+)"[^\n]*\n\s*sha256\s+"([a-f0-9]{64})"',
        definition,
        re.MULTILINE,
    )
    matching = [
        (url, sha256)
        for url, sha256 in pairs
        if url.startswith(config["prefix"]) and url.endswith(config.get("archive_suffix", ""))
    ]
    if len(matching) != 1:
        raise ValueError(f"{package} did not publish one supported archive for this Mac")
    url, checksum = matching[0]
    return Archive("formulae", package, url, checksum)
