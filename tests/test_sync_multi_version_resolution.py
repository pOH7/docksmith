import importlib
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = str(REPO_ROOT / ".github/scripts")
sys.path.insert(0, SCRIPTS_DIR)
sys.modules.setdefault("requests", types.ModuleType("requests"))


def load_sync_multi():
    docker_operations = types.ModuleType("docker_operations")
    docker_operations.DockerOperations = object
    sys.modules["docker_operations"] = docker_operations

    pr_manager = types.ModuleType("pr_manager")
    pr_manager.PRManager = object
    sys.modules["pr_manager"] = pr_manager

    return importlib.import_module("sync_multi")


class SyncMultiVersionResolutionTests(unittest.TestCase):
    def test_dockerhub_sync_uses_configured_source_image_and_suffix(self):
        sync_multi = load_sync_multi()
        calls = []

        class FakeGitHubAPI:
            def get_latest_release(self, repo):
                raise AssertionError("GitHub releases should not be used")

            def get_latest_tag(self, repo):
                raise AssertionError("GitHub tags should not be used")

        class FakeDockerHubAPI:
            def get_latest_tag(self, image, tag_prefix=None, tag_suffix=None):
                calls.append((image, tag_prefix, tag_suffix))
                return "2.31.4-http-meta"

        config = {
            "sync_type": "dockerhub",
            "source_image": "xream/sub-store",
            "tag_suffix": "-http-meta",
        }

        version = sync_multi.get_new_version(
            config,
            gh_api=FakeGitHubAPI(),
            dockerhub_api=FakeDockerHubAPI(),
        )

        self.assertEqual(version, "2.31.4-http-meta")
        self.assertEqual(calls, [("xream/sub-store", None, "-http-meta")])


    def test_current_version_is_rebuilt_only_on_request(self):
        sync_multi = load_sync_multi()
        env = {
            "GITHUB_TOKEN": "test-token",
            "GITHUB_REPOSITORY": "test/docksmith",
            "DOCKER_REGISTRY": "registry.example",
            "DOCKER_REGISTRY_USER": "test-user",
            "DOCKER_REGISTRY_PASSWORD": "test-password",
            "DOCKER_REGISTRY_NAMESPACE": "mirror",
        }
        config = {
            "version_key": "linuxserver/docker-jellyfin",
            "source_repo": "linuxserver/docker-jellyfin",
            "components": [{
                "type": "dockerfile",
                "image_name": "jellyfin",
                "dockerfile": "FROM example/jellyfin:{VERSION}",
            }],
        }
        tag = "12.4ubu2604-ls63"
        for rebuild in (False, True):
            with self.subTest(rebuild=rebuild):
                config["rebuild_if_current"] = rebuild
                args = ["sync_multi.py", "--config", json.dumps(config)]
                with mock.patch.object(sys, "argv", args), \
                     mock.patch.dict(sync_multi.os.environ, env, clear=True), \
                     mock.patch.multiple(
                         sync_multi,
                         GitHubAPI=mock.DEFAULT,
                         DockerOperations=mock.DEFAULT,
                         VersionManager=mock.DEFAULT,
                         PRManager=mock.DEFAULT,
                     ) as clients, \
                     mock.patch.object(sync_multi, "get_new_version", return_value=tag):
                    versions = clients["VersionManager"].return_value
                    versions.read_version.return_value = tag
                    self.assertEqual(sync_multi.main(), 0)

                docker = clients["DockerOperations"].return_value
                if rebuild:
                    docker.build_image.assert_called_once_with(
                        f"FROM example/jellyfin:{tag}", f"registry.example/mirror/jellyfin:{tag}",
                    )
                    docker.push_image.assert_called_once_with("registry.example/mirror/jellyfin", tag)
                else:
                    docker.build_image.assert_not_called()
                    docker.push_image.assert_not_called()
                versions.write_version.assert_not_called()
                clients["PRManager"].return_value.create_and_merge_pr.assert_not_called()


if __name__ == "__main__":
    unittest.main()
