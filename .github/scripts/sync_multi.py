#!/usr/bin/env python3
"""Multi-component sync orchestrator for complex sync scenarios."""

import sys
import os
import logging
import argparse
import json
import subprocess
from pathlib import Path
from typing import List, Dict, Optional

# Add scripts directory to path
sys.path.insert(0, str(Path(__file__).parent))

from github_api import GitHubAPI
from dockerhub_api import DockerHubAPI
from docker_operations import DockerOperations
from version_manager import VersionManager
from pr_manager import PRManager

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


def sync_image(docker_ops: DockerOperations, image: str, tag: str,
               target_registry: str, target_namespace: str,
               target_image_name: Optional[str] = None) -> None:
    """Sync a single image.

    Args:
        docker_ops: Docker operations instance
        image: Source image name
        tag: Image tag
        target_registry: Target registry URL
        target_namespace: Target namespace
        target_image_name: Optional override for target image repository name
    """
    image_name = target_image_name or image.split('/')[-1]
    target_repo = f"{target_registry}/{target_namespace}/{image_name}"
    docker_ops.pull_tag_push(image, tag, target_repo)


def build_and_push_image(docker_ops: DockerOperations, dockerfile: str,
                        image_name: str, tag: str,
                        target_registry: str, target_namespace: str) -> None:
    """Build and push a custom image.

    Args:
        docker_ops: Docker operations instance
        dockerfile: Dockerfile content with {VERSION} placeholder
        image_name: Target image name
        tag: Image tag
        target_registry: Target registry URL
        target_namespace: Target namespace
    """
    logger.info(f"Building custom image: {image_name}")
    dockerfile_content = dockerfile.replace('{VERSION}', tag)
    target_tag = f"{target_registry}/{target_namespace}/{image_name}:{tag}"
    docker_ops.build_image(dockerfile_content, target_tag)
    docker_ops.push_image(f"{target_registry}/{target_namespace}/{image_name}", tag)


def apply_version_transform(version: str, transform_script: str) -> str:
    """Apply version transformation using Python script.

    Args:
        version: Original version string
        transform_script: Python expression/script to transform version

    Returns:
        Transformed version string, or None if should skip

    Raises:
        ValueError: If script execution fails
    """
    # Default: no transformation
    if not transform_script or transform_script == 'none':
        return version

    try:
        # Create a safe namespace with common modules
        import re
        namespace = {
            'version': version,
            're': re,
        }
        # Execute the transformation script
        exec_statement = f"result = {transform_script}"
        logger.info(f"Executing transform: {repr(exec_statement)}")
        exec(exec_statement, namespace)
        result = namespace['result']

        if result is None:
            logger.info(f"Version {version} skipped by transform script")
        else:
            logger.info(f"Version transformed by script: {version} -> {result}")
        return result
    except Exception as e:
        raise ValueError(f"Failed to execute version transform script: {e}")


def get_default_image_source(config: Dict) -> Optional[str]:
    """Return the first configured image component as a DockerHub source."""
    for component in config.get('components', []):
        if component.get('type') != 'image':
            continue

        images = component.get('images', [])
        if images:
            return images[0]

    return None


def get_new_version(
    config: Dict,
    gh_api: GitHubAPI,
    dockerhub_api: DockerHubAPI
) -> Optional[str]:
    """Resolve the latest source version for a sync config."""
    source_repo = config.get('source_repo')
    sync_type = config.get('sync_type', 'release')

    if sync_type == 'release':
        if not source_repo:
            raise ValueError("release sync requires source_repo")
        return gh_api.get_latest_release(source_repo)
    if sync_type == 'tag':
        if not source_repo:
            raise ValueError("tag sync requires source_repo")
        return gh_api.get_latest_tag(source_repo)
    if sync_type == 'dockerhub':
        source_image = config.get('source_image') or get_default_image_source(config)
        if not source_image:
            raise ValueError("dockerhub sync requires source_image or an image component")
        return dockerhub_api.get_latest_tag(
            source_image,
            tag_prefix=config.get('tag_prefix'),
            tag_suffix=config.get('tag_suffix')
        )

    raise ValueError(f"Unknown sync type: {sync_type}")


def extract_images_from_command(command: str) -> List[str]:
    """Extract image list from a command output.

    Args:
        command: Shell command to execute

    Returns:
        List of image:tag strings
    """
    logger.info(f"Executing command to extract images: {command}")
    try:
        # Execute command and capture output
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            check=True
        )

        # Parse output to extract images from either:
        # 1) YAML lines that still contain "image:"
        # 2) Plain image refs (e.g. output after sed stripping "image:")
        images = []

        for raw_line in result.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue

            if 'image:' in line:
                candidate = line.split('image:', 1)[-1].strip()
            else:
                candidate = line

            candidate = candidate.strip("'\"")
            # Keep simple and permissive to support registry ports and diverse refs.
            if candidate and ' ' not in candidate and '/' in candidate:
                images.append(candidate)

        extracted = sorted(set(images))
        if not extracted:
            logger.warning("No images extracted from command output")
        else:
            logger.info(f"Extracted {len(extracted)} images from command output")
        return extracted
    except subprocess.CalledProcessError as e:
        logger.error(f"Command failed: {e}")
        if e.stdout:
            logger.error(f"Command stdout:\n{e.stdout}")
        if e.stderr:
            logger.error(f"Command stderr:\n{e.stderr}")
        raise


def main():
    """Main entry point for multi-component sync."""
    parser = argparse.ArgumentParser(description='Sync multiple components')
    parser.add_argument('--config', required=True, help='JSON config for sync')
    parser.add_argument('--github-token', help='GitHub token')
    parser.add_argument('--docker-registry', help='Docker registry URL')
    parser.add_argument('--docker-username', help='Docker registry username')
    parser.add_argument('--docker-password', help='Docker registry password')
    parser.add_argument('--registry-namespace', help='Registry namespace')
    parser.add_argument('--base-branch', default='master', help='Base branch for PRs')

    args = parser.parse_args()

    # Parse config
    try:
        config = json.loads(args.config)
    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse config JSON: {e}")
        return 1

    # Get configuration from args or environment
    github_token = args.github_token or os.getenv('GITHUB_TOKEN')
    docker_registry = args.docker_registry or os.getenv('DOCKER_REGISTRY')
    docker_username = args.docker_username or os.getenv('DOCKER_REGISTRY_USER')
    docker_password = args.docker_password or os.getenv('DOCKER_REGISTRY_PASSWORD')
    registry_namespace = args.registry_namespace or os.getenv('DOCKER_REGISTRY_NAMESPACE')
    repo_fullname = os.getenv('GITHUB_REPOSITORY')

    # Validate required parameters
    if not all([github_token, docker_registry, docker_username, docker_password,
                registry_namespace, repo_fullname]):
        logger.error("Missing required configuration")
        return 1

    try:
        # Initialize clients
        gh_api = GitHubAPI(github_token)
        dockerhub_api = DockerHubAPI()
        version_mgr = VersionManager()
        docker_ops = DockerOperations(docker_registry, docker_username, docker_password)
        pr_mgr = PRManager(github_token, repo_fullname)

        # Get version tracking key and source repo
        version_key = config.get('version_key')
        source_name = config.get('source_repo') or config.get('source_image')

        # Get latest version
        logger.info(f"Checking for new version from {source_name}")
        new_version = get_new_version(config, gh_api, dockerhub_api)

        if new_version is None:
            logger.warning(f"No version found for {source_name}")
            return 0

        logger.info(f"Latest version: {new_version}")

        # Apply version transform if specified
        version_transform = config.get('version_transform', 'none')
        if version_transform and version_transform != 'none':
            new_version = apply_version_transform(new_version, version_transform)
            if new_version is None:
                logger.info("Version skipped by transform, skipping sync")
                return 0
            logger.info(f"Transformed version: {new_version}")

        # Check if version has changed
        old_version = version_mgr.read_version(version_key)
        logger.info(f"Stored version: {old_version}")

        version_changed = old_version != new_version
        if version_changed:
            logger.info(f"Version changed from {old_version} to {new_version}")
        elif config.get('rebuild_if_current'):
            logger.info(f"Rebuilding components for current version {new_version}")
        else:
            logger.info("No version change detected, skipping sync")
            return 0

        # Process each component
        components = config.get('components', [])
        synced_items = 0
        for component in components:
            comp_type = component.get('type')

            if comp_type == 'image':
                # Simple image sync
                images = component.get('images', [])
                target_image_name = component.get('target_image_name')
                target_image_names = component.get('target_image_names', [])
                for idx, image in enumerate(images):
                    if target_image_name:
                        image_name_override = target_image_name
                    elif isinstance(target_image_names, list) and idx < len(target_image_names):
                        image_name_override = target_image_names[idx]
                    else:
                        image_name_override = None
                    sync_image(docker_ops, image, new_version,
                             docker_registry, registry_namespace,
                             target_image_name=image_name_override)
                    synced_items += 1

            elif comp_type == 'dockerfile':
                # Build from Dockerfile
                dockerfile_path = component.get('dockerfile_path')
                dockerfile = Path(dockerfile_path).read_text(encoding='utf-8') if dockerfile_path else component['dockerfile']
                image_name = component.get('image_name')
                build_and_push_image(docker_ops, dockerfile, image_name,
                                   new_version, docker_registry, registry_namespace)
                synced_items += 1

            elif comp_type == 'command':
                # Extract images from command
                command = component.get('command').replace('{VERSION}', new_version)
                extracted_images = extract_images_from_command(command)
                if not extracted_images:
                    raise RuntimeError("Command component extracted no images")

                for full_image in extracted_images:
                    # Split image:tag
                    # Only treat ":" as a tag separator if it appears after the last "/".
                    # This avoids breaking refs with registry ports (e.g. registry:5000/repo/image).
                    if ':' in full_image and full_image.rfind(':') > full_image.rfind('/'):
                        image, tag = full_image.rsplit(':', 1)
                    else:
                        image, tag = full_image, new_version

                    sync_image(docker_ops, image, tag,
                             docker_registry, registry_namespace)
                    synced_items += 1

        if synced_items == 0:
            raise RuntimeError("No images were synced from configured components")

        if not version_changed:
            return 0

        # Update version file
        version_mgr.write_version(version_key, new_version)
        logger.info(f"Updated version file to {new_version}")

        # Create PR
        logger.info("Creating pull request")
        pr_url = pr_mgr.create_and_merge_pr(version_key, new_version, args.base_branch)

        if pr_url:
            logger.info(f"Pull request created: {pr_url}")
            print(f"::notice title=Version Update::Updated {version_key} to {new_version}. PR: {pr_url}")
        else:
            logger.info("No pull request created (no changes)")

        return 0

    except Exception as e:
        logger.error(f"Sync failed: {e}", exc_info=True)
        print(f"::error title=Sync Failed::Failed to sync: {e}")
        return 1


if __name__ == '__main__':
    sys.exit(main())
