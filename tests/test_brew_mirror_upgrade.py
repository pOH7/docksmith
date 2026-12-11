import hashlib
import json
import lzma
import os
import runpy
import shutil
import subprocess
import tempfile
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
        self.assertIn("logitech-g-hub", result.stderr)

        self.calls.unlink()
        self.write_mock(ghub_cache, """
printf 'warm G HUB\n' >> "$UPGRADE_TEST_ROOT/calls"
""")
        result = self.run_upgrade()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.calls.read_text().splitlines()[-2:], [
            "warm G HUB",
            "brew upgrade --cask --greedy-auto-updates logitech-g-hub",
        ])


class GHubCacheTests(unittest.TestCase):
    def test_depots_are_verified_before_any_privileged_install(self):
        ghub = runpy.run_path(str(SCRIPTS / "brew-ghub-cache"))
        warm_cache = ghub["warm_cache"]
        first = b"core component"
        second = b"assets component"
        depots = []
        payload = {"core": first, "core_assets": second}
        for name, body in payload.items():
            depots.append({
                "name": name, "size": len(body), "sha256": hashlib.sha256(body).hexdigest(),
                "packed_sha256": hashlib.sha256(lzma.compress(body)).hexdigest(),
            })
        commands = []

        def run(args, *, check):
            commands.append(args)
            if args[0] != "sudo":
                depot = Path(args[3])
                name = depot.name.split(".")[0]
                depot.write_bytes(lzma.compress(payload[name]))

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            with (
                patch.dict(warm_cache.__globals__, {"CACHE": cache, "load_depots": lambda *args: depots}),
                patch("subprocess.run", side_effect=run),
            ):
                # Even an already staged and verified core must wait for core_assets.
                payload["core_assets"] = b"incorrect content"
                with self.assertRaisesRegex(ValueError, "core_assets"):
                    warm_cache("fixture", "2026.8.1032159")
                self.assertFalse(any(command[0] == "sudo" for command in commands))

                commands.clear()
                payload["core_assets"] = second
                warm_cache("fixture", "2026.8.1032159")
                self.assertEqual([command[0] for command in commands[-2:]], ["sudo", "sudo"])
                self.assertEqual([Path(command[-1]).name for command in commands[-2:]], [
                    depot["sha256"] for depot in depots
                ])
