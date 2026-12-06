import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))

from homebrew_catalog import cask_archives, formula_archive


class HomebrewMirrorTests(unittest.TestCase):
    def test_cask_without_platform_variations(self):
        asset, = cask_archives(
            "wireshark-app",
            {"prefix": "https://www.wireshark.org/"},
            {
                "url": "https://www.wireshark.org/Wireshark%205.0.0.dmg",
                "sha256": "a" * 64,
                "version": "5.0.0",
            },
        )
        self.assertEqual(asset.filename, "Wireshark_205.0.0.dmg")

    def test_unpinned_archive_index_is_bound_to_the_cask_version(self):
        config = {"prefix": "https://download01.logi.com/", "allow_unpinned": True}
        metadata = {
            "url": "https://download01.logi.com/lghub_installer.zip",
            "sha256": "no_check",
            "version": "1",
        }
        first, = cask_archives("logitech-g-hub", config, metadata)
        second, = cask_archives("logitech-g-hub", config, metadata | {"version": "2"})
        self.assertIsNone(first.checksum)
        self.assertNotEqual(first.index_key, second.index_key)

    def test_formula_selects_only_the_matching_macos_archive(self):
        definition = (
            'url "https://example.com/flux_darwin_amd64.tar.gz"\n'
            f'sha256 "{"a" * 64}"\n'
            'url "https://example.com/flux_darwin_arm64.tar.gz"\n'
            f'sha256 "{"b" * 64}"\n'
        )
        asset = formula_archive(
            "fluxcd/tap/flux",
            {"prefix": "https://example.com/", "archive_suffix": "_darwin_arm64.tar.gz"},
            definition,
        )
        self.assertEqual(asset.checksum, "b" * 64)
        self.assertEqual(asset.key(asset.checksum), f"formulae/fluxcd/tap/flux/{'b' * 64}/flux_darwin_arm64.tar.gz")
