import hashlib
import json
import lzma
import os
import runpy
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
OUTDATED = {
    "formulae": [
        {"name": "gh", "pinned": False},
        {"name": "fluxcd/tap/flux", "pinned": False},
        {"name": "hashicorp/tap/terraform", "pinned": False},
    ],
    "casks": [
        {"name": "codex", "pinned": False},
        {"name": "figma", "pinned": False},
        {"name": "google-chrome", "pinned": False},
        {"name": "shottr", "pinned": True},
    ],
}


class BrewMirrorUpgradeTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        self.upgrade = scripts / "brew-mirror-upgrade"
        shutil.copyfile(SCRIPTS / self.upgrade.name, self.upgrade)
        (self.root / ".github").mkdir()
        shutil.copyfile(
            SCRIPTS.parent / ".github" / "homebrew-mirror.json",
            self.root / ".github" / "homebrew-mirror.json",
        )
        (self.root / "outdated.json").write_text(json.dumps(OUTDATED))
        self.calls = self.root / "calls"
        self.environment = os.environ | {
            "PATH": f"{scripts}:{os.environ['PATH']}",
            "UPGRADE_TEST_ROOT": str(self.root),
        }
        self.write_mock(scripts / "brew", """
printf 'brew %s\n' "$*" >> "$UPGRADE_TEST_ROOT/calls"
if [ "$1" = outdated ]; then
  test "$HOMEBREW_NO_AUTO_UPDATE" = 1 && test "$HOMEBREW_FORCE_API_AUTO_UPDATE" = 1 || exit 2
  cat "$UPGRADE_TEST_ROOT/outdated.json"
fi
""")
        self.write_mock(scripts / "brew-package-cache", """
printf 'cache %s\n' "$*" >> "$UPGRADE_TEST_ROOT/calls"
case "$2" in
  figma|hashicorp/tap/terraform) exit 1 ;;
esac
""")

    def write_mock(self, path, commands):
        path.write_text("#!/bin/sh\n" + commands)
        path.chmod(0o700)

    def run_upgrade(self, *options):
        return subprocess.run(
            ["bash", self.upgrade, *options],
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_upgrades_ready_and_direct_packages_but_skips_pending_and_pinned(self):
        result = self.run_upgrade()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls.read_text().splitlines(), [
            "brew outdated --json=v2 --greedy-auto-updates",
            "cache --formula fluxcd/tap/flux",
            "cache --formula hashicorp/tap/terraform",
            "cache --cask codex",
            "cache --cask figma",
            "brew upgrade --formula gh fluxcd/tap/flux",
            "brew upgrade --cask --greedy-auto-updates codex google-chrome",
        ])
        self.assertIn("hashicorp/tap/terraform", result.stderr)
        self.assertIn("figma", result.stderr)
        self.assertIn("Pinned: shottr", result.stdout)

    def test_dry_run_lists_sources_without_caching_or_upgrading(self):
        result = self.run_upgrade("--dry-run", "--refresh-taps")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), [
            "brew outdated --json=v2 --greedy-auto-updates",
        ])
        self.assertIn("--cask codex via rustfs", result.stdout)
        self.assertIn("--formula gh via homebrew", result.stdout)

    def test_ghub_requires_both_cache_steps_before_upgrade(self):
        (self.root / "outdated.json").write_text(json.dumps({
            "formulae": [], "casks": [{"name": "logitech-g-hub", "pinned": False}],
        }))
        ghub_cache = self.upgrade.with_name("brew-ghub-cache")
        self.write_mock(ghub_cache, """
printf 'warm G HUB\n' >> "$UPGRADE_TEST_ROOT/calls"
exit 1
""")
        result = self.run_upgrade()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls.read_text().splitlines(), [
            "brew outdated --json=v2 --greedy-auto-updates",
            "cache --cask logitech-g-hub",
            "warm G HUB",
        ])

        self.calls.unlink()
        self.write_mock(ghub_cache, """
printf 'warm G HUB\n' >> "$UPGRADE_TEST_ROOT/calls"
""")
        result = self.run_upgrade()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines(), [
            "brew outdated --json=v2 --greedy-auto-updates",
            "cache --cask logitech-g-hub",
            "warm G HUB",
        ])


class GHubCacheTests(unittest.TestCase):
    def test_cache_log_distinguishes_hits_from_remote_fallback(self):
        verify_log = runpy.run_path(str(SCRIPTS / "brew-ghub-cache"))["cache_result_since"]
        with tempfile.TemporaryDirectory() as directory:
            logs = Path(directory)
            log = logs / "installer_today.log"
            log.write_text("We have a valid cache entry for core\n")
            original_size = log.stat().st_size
            with log.open("a") as installer:
                installer.write("We have a valid cache entry for core_assets\n")
                installer.write("Initiating download for url: 'https://example.com/core.depot.xz'\n")
            with patch.dict(verify_log.__globals__, {"LOGS": logs}):
                self.assertEqual(verify_log({log: original_size}), ({"core_assets"}, {"core"}))

    def test_depots_are_verified_while_staging(self):
        ghub = runpy.run_path(str(SCRIPTS / "brew-ghub-cache"))
        stage_depots = ghub["stage_depots"]
        first = b"core component"
        second = b"assets component"
        depots = []
        payload = {"core": first, "core_assets": second}
        for name, body in payload.items():
            depots.append({
                "name": name, "size": len(body), "sha256": hashlib.sha256(body).hexdigest(),
                "packed_sha256": hashlib.sha256(lzma.compress(body)).hexdigest(),
            })
        def run(args, *, check):
            self.assertNotEqual(args[0], "sudo")
            depot = Path(args[3])
            name = depot.name.split(".")[0]
            depot.write_bytes(lzma.compress(payload[name]))

        with tempfile.TemporaryDirectory() as directory:
            staging = Path(directory)
            with (
                patch.dict(stage_depots.__globals__, {"CACHE": staging / "cache", "load_depots": lambda *args: depots}),
                patch("subprocess.run", side_effect=run),
            ):
                payload["core_assets"] = b"incorrect content"
                with self.assertRaisesRegex(ValueError, "core_assets"):
                    stage_depots("fixture", "2026.8.1032159", staging)

                payload["core_assets"] = second
                stage_depots("fixture", "2026.8.1032159", staging)
                for depot in depots:
                    self.assertEqual((staging / depot["sha256"]).read_bytes(), payload[depot["name"]])

    def test_publisher_waits_for_the_installer_to_replace_the_data_directory(self):
        publish = runpy.run_path(str(SCRIPTS / "brew-ghub-cache"))["publish_after_cleanup"]
        ready = threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "LGHUB"
            parent.mkdir()
            sources = [root / (letter * 64) for letter in "ab"]
            for source in sources:
                source.write_bytes(source.name.encode())
            reader, writer = os.pipe()
            with os.fdopen(reader) as control, os.fdopen(writer, "w") as stop, (
                patch("os.geteuid", return_value=0)
            ), patch("builtins.print", side_effect=lambda *args, **kwargs: ready.set()):
                result = []
                worker = threading.Thread(target=lambda: result.append(publish(sources, parent, control)))
                worker.start()
                try:
                    self.assertTrue(ready.wait(timeout=3))
                    self.assertFalse((parent / "cache").exists())
                    parent.rename(root / "cleared")
                    worker.join(timeout=3)
                    self.assertEqual(result, [0])
                    for source in sources:
                        self.assertEqual((parent / "cache" / source.name).read_bytes(), source.read_bytes())
                finally:
                    stop.close()
                    worker.join(timeout=3)
