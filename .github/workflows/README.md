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

## Homebrew cask archives

`sync-homebrew-casks.yml` checks for updates hourly and can be dispatched
manually. It mirrors the macOS assets for the casks in `.github/homebrew-casks.json`.
Each cask maps to its upstream GitHub release
repository. The Tokyo OCI runner verifies the archives against Homebrew's
SHA-256 values and uploads them to the private RustFS `homebrew-cask-cache`
bucket as 60 KiB objects. A rerun reuses verified part keys already present in
RustFS and publishes the manifest after every part is present. Each run allows
up to 20 minutes to start transfers and reports any parts that still need to be
uploaded. A sync refreshes parts that reach six days of age.

Set the Actions variable `RUSTFS_HOMEBREW_ENDPOINT` to the HTTPS S3 endpoint.
Set `RUSTFS_HOMEBREW_ACCESS_KEY` and `RUSTFS_HOMEBREW_SECRET_KEY` to the
bucket-scoped writer credentials. Configure the Mac's `brew-cache` alias in
`mc` for path-style S3 with read-only credentials. On the Mac, cache the
archive before upgrading.

```sh
./scripts/brew-cask-cache codex
HOMEBREW_NO_AUTO_UPDATE=1 brew upgrade --cask codex
```

The first command downloads a whole archive when one is available or uses
Python 3 to verify and assemble the parts. It checks the result against the
Mac's Homebrew cask metadata before writing to Homebrew's download cache. A
missing archive and manifest means the current cask version has yet to be mirrored.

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
