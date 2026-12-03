import json
import tempfile
import unittest
import zipfile
import importlib
from pathlib import Path
from unittest.mock import patch

import sys

ROOT = Path(__file__).resolve().parents[1]

from installer.logging_setup import color_tag_for_message
from installer.modpack_downloader import safe_extract
from installer.server_installer import configure_server
from installer.world_manager import find_world_root
from installer.backup_manager import (
    BackupError,
    backup_directory,
    rollback,
    verify_backup,
)
from installer.upnp_manager import add_tcp_mapping
from installer.system_detection import lan_ipv4


class CoreTests(unittest.TestCase):
    def test_log_lines_receive_semantic_colors(self):
        cases = {
            "ERROR: download failed": "error",
            "WARNING: optional dependency skipped": "warning",
            "Server installation completed successfully": "success",
            "Downloading CurseForge file": "download",
            "Resolving Forge dependency": "dependency",
            "Starting server process": "server",
            "Scanning selected folder": "normal",
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                self.assertEqual(color_tag_for_message(message), expected)

    def test_all_installer_modules_import_as_package(self):
        modules = (
            "backup_manager",
            "browser_download",
            "java_manager",
            "logging_setup",
            "modpack_downloader",
            "main",
            "namecheap_ddns",
            "network_manager",
            "server_controller",
            "server_installer",
            "system_detection",
            "upnp_manager",
            "version_manager",
            "world_manager",
        )
        for module_name in modules:
            with self.subTest(module=module_name):
                importlib.import_module(f"installer.{module_name}")

    def test_safe_extract_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "bad.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("../escape.txt", "bad")
            with self.assertRaises(ValueError):
                safe_extract(archive, root / "out")

    def test_safe_extract_normal_and_nested_archive(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "pack.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("mods/example.jar", b"mod-data")
                zf.writestr("config/server/settings.txt", b"config-data")

            destination = safe_extract(archive, root / "new" / "server")

            self.assertEqual(destination, (root / "new" / "server").resolve())
            self.assertEqual(
                (destination / "mods" / "example.jar").read_bytes(), b"mod-data"
            )
            self.assertEqual(
                (destination / "config" / "server" / "settings.txt").read_bytes(),
                b"config-data",
            )

    def test_safe_extract_rejects_backslash_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "backslash.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr(r"..\escape.txt", b"bad")

            with self.assertRaises(ValueError):
                safe_extract(archive, root / "out")
            self.assertFalse((root / "escape.txt").exists())

    def test_safe_extract_reports_corrupted_archive(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "corrupt.zip"
            archive.write_bytes(b"not a zip file")

            with self.assertRaisesRegex(ValueError, "corrupted ZIP archive"):
                safe_extract(archive, root / "out")

    def test_safe_extract_preserves_existing_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "pack.zip"
            destination = root / "out"
            destination.mkdir()
            existing = destination / "settings.txt"
            existing.write_text("keep this")
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("settings.txt", "replace this")

            with self.assertRaises(FileExistsError):
                safe_extract(archive, destination)
            self.assertEqual(existing.read_text(), "keep this")

    def test_server_properties(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            configure_server(root, 25565, True, "BarklyWorld")
            props = (root / "server.properties").read_text()
            self.assertIn("server-port=25565", props)
            self.assertIn("server-ip=", props)
            self.assertIn("level-name=BarklyWorld", props)
            self.assertIn("max-players=20", props)
            self.assertIn("online-mode=true", props)
            self.assertEqual((root / "eula.txt").read_text(), "eula=true\n")

    def test_world_directory_detection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            world = root / "nested" / "world"
            world.mkdir(parents=True)
            (world / "level.dat").write_bytes(b"test")
            self.assertEqual(find_world_root(root), world)

    def test_backup_and_roll_back(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "world"
            source.mkdir()
            (source / "level.dat").write_text("old")
            backup = backup_directory(source, root / "backups", label="world")
            (source / "level.dat").write_text("new")
            rollback(backup, source)
            self.assertEqual((source / "level.dat").read_text(), "old")

    def test_create_backup_preserves_minecraft_world_and_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "server"
            world = source / "world"
            world.mkdir(parents=True)
            (world / "level.dat").write_bytes(b"world-data")
            (world / "region").mkdir()
            (world / "region" / "r.0.0.mca").write_bytes(b"region-data")
            (source / "server.properties").write_text("server-port=25565\n")
            (source / "eula.txt").write_text("eula=true\n")

            backup = backup_directory(source, root / "backups")

            self.assertTrue(verify_backup(backup))
            self.assertTrue((backup / "world" / "level.dat").is_file())
            self.assertEqual(
                (backup / "server.properties").read_text(), "server-port=25565\n"
            )
            self.assertEqual((backup / "eula.txt").read_text(), "eula=true\n")

    def test_missing_source_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(FileNotFoundError):
                backup_directory(root / "missing", root / "backups")

    def test_existing_backups_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "world"
            source.mkdir()
            (source / "level.dat").write_bytes(b"data")

            first = backup_directory(source, root / "backups", label="world")
            second = backup_directory(source, root / "backups", label="world")

            self.assertNotEqual(first, second)
            self.assertTrue(first.is_dir())
            self.assertTrue(second.is_dir())
            self.assertTrue(verify_backup(first))
            self.assertTrue(verify_backup(second))

    def test_failed_copy_removes_partial_backup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "world"
            source.mkdir()
            (source / "level.dat").write_bytes(b"data")

            with patch(
                "installer.backup_manager.shutil.copytree",
                side_effect=OSError("simulated inaccessible file"),
            ):
                with self.assertRaises(BackupError):
                    backup_directory(source, root / "backups")

            self.assertEqual(list((root / "backups").iterdir()), [])

    def test_backup_integrity_detects_modified_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "world"
            source.mkdir()
            (source / "level.dat").write_bytes(b"original")
            backup = backup_directory(source, root / "backups")
            (backup / "level.dat").write_bytes(b"tampered")

            with self.assertRaises(BackupError):
                verify_backup(backup)

    def test_upnp_unavailable_is_graceful(self):
        with patch("installer.upnp_manager.miniupnpc", None), patch(
            "installer.upnp_manager._discover_gateway", return_value=None
        ):
            result = add_tcp_mapping(25565, "192.168.1.10")
        self.assertEqual(result["status"], "unsupported")

    def test_lan_ipv4_is_string(self):
        value = lan_ipv4()
        self.assertIsInstance(value, str)


if __name__ == "__main__":
    unittest.main()
