# Workflow System Documentation

This directory contains a flexible, modular workflow system for syncing container images from various sources to your private registry.

## Architecture Overview

The system consists of three main components:

### 1. Composite Actions (`sync-setup`)

**Location**: `.github/actions/sync-setup/`

Jobs run on the `docksmith-oci` self-hosted Linux x86-64 runner. The host
provides Python 3.11, GitHub CLI, and rootless Docker. The setup action prepares:

- A Python virtual environment per job
- Docker registry login using a per-job configuration directory

### 2. Workflow Templates

#### Multi-Component Template (`sync-multi-template.yml`)
For complex scenarios with multiple components.

### 3. Sync Scripts

#### `sync_multi.py` - Multi-component orchestrator

## Quick Start Examples

### Multi-Component Sync
```yaml
jobs:
  sync:
    uses: ./.github/workflows/sync-multi-template.yml
    with:
      config: |
        {
          "version_key": "apache/guacamole",
          "source_repo": "apache/guacamole-server",
          "sync_type": "tag",
          "components": [
            {"type": "image", "images": ["guacamole/guacamole"]},
            {"type": "dockerfile", "image_name": "guacd", "dockerfile": "..."}
          ]
        }
    secrets: inherit
```

See individual workflow files for more examples.

## Homebrew package archives

The Tokyo Lightsail runner dispatches the Homebrew cache workflow hourly and
checks the catalog in `.github/homebrew-mirror.json`. It covers proxy-routed
casks and tap formula archives on the Apple Silicon Mac. The Mac's core
bottles use the Tsinghua mirror. The runner verifies Homebrew's published
SHA-256 values and uploads to the private RustFS `homebrew-cask-cache` bucket
in 60 KiB parts.
Logitech G HUB uses a digest computed from its HTTPS download because its cask
declares `no_check`. Its RustFS index binds the digest to the cask's URL and version.

Each catalog run rotates the starting package and gives each archive a
five-minute window to start uploads within the run's 20-minute window. A
rerun reuses verified part keys already present in RustFS and publishes the
manifest after every part is present. An incomplete run immediately dispatches
its successor. A sync refreshes parts that reach six days of age.

Configure the Mac's `brew-cache` alias in `mc` for path-style S3 with
read-only credentials. The helper caches archives
for the versions described by the Mac's current Homebrew metadata.

```sh
./scripts/brew-package-cache --cask codex
./scripts/brew-package-cache --formula fluxcd/tap/flux
./scripts/brew-package-cache --outdated
HOMEBREW_NO_AUTO_UPDATE=1 brew upgrade --cask codex
```

The helper downloads a whole archive when available or uses Python 3 to
verify and assemble the parts. It checks the archive before writing to
Homebrew's download cache. The Mac still obtains tap definitions through
Homebrew. A missing archive and manifest means that package version is
pending in the mirror.

`./scripts/brew-mirror-upgrade` stages the G HUB installer and both components
from RustFS. It uses `sudo` to populate the G HUB cache after the installer
clears its data directory and checks the installer log for a hit on both
`core` and `core_assets`. The installer still gets its signed manifests from
Logitech through the existing network route. To retry the same version, first
run `./scripts/brew-package-cache --cask logitech-g-hub`, then
`./scripts/brew-ghub-cache --reinstall`.

## Security maintenance images

`sync-pinned-images.yml` publishes the immutable source references in
`.github/pinned-images.json` when that manifest or its helper changes. It also
accepts an `images` JSON input on manual dispatch. The helper validates the
whole batch before publishing amd64 images and retries transient registry
failures. Use this for vendor rebuilds that retain an application version tag.

`sync-nextcloud.yml` tracks the stable Nextcloud 35 Apache images. Its version
record is `nextcloud/apache-stable`; the obsolete release-candidate tracker was
removed.

`build-immich-postgres.yml` builds the PG18 database security image from the
immutable official Immich amd64 image. It applies PostgreSQL and OS package
updates and pgvector fixes. Build guards require PostgreSQL 18.6 or later in
major 18 and pgvector 0.8.7. VectorChord is 1.1.1. A disposable database verifies
initialization, extension loading and vector operations before publication.
The homelab deployment pins the published image digest; major upgrades require
a logical restore into a fresh data directory.
