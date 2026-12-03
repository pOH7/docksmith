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
