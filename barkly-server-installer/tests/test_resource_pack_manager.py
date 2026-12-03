import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from installer.resource_pack_manager import (
    ResourcePackError,
    ShaderPackError,
    configure_resource_pack_distribution,
    inspect_resource_pack,
    install_resource_pack,
    list_resource_packs,
    remove_resource_pack,
)


def write_resource_pack(path: Path, contents=None):
    entries = {
        "pack.mcmeta": json.dumps(
            {
                "pack": {
                    "pack_format": 15,
                    "description": "Test resource pack",
                },
            }
        ),
        "assets/minecraft/textures/block/test.png": b"texture",
    }
    if contents is not None:
        entries = contents
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in entries.items():
            archive.writestr(name, value)
    return path


class ResourcePackManagerTests(unittest.TestCase):
    def test_valid_resource_pack_and_wrapped_directory_are_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pack = write_resource_pack(root / "textures.zip")
            info = inspect_resource_pack(pack)

            self.assertTrue(info.valid_zip)
            self.assertFalse(info.is_shader_pack)
            self.assertEqual(info.pack_format, 15)
            self.assertEqual(info.description, "Test resource pack")
            self.assertEqual(info.sha1, hashlib.sha1(pack.read_bytes()).hexdigest())

            wrapped = write_resource_pack(
                root / "wrapped.zip",
                {
                    "My Pack/pack.mcmeta": json.dumps(
                        {
                            "pack": {"pack_format": 15, "description": "Wrapped"},
                        }
                    ),
                    "My Pack/assets/minecraft/textures/block/test.png": b"texture",
                    "README.txt": b"Pack information",
                },
            )
            self.assertTrue(inspect_resource_pack(wrapped).valid_zip)

    def test_missing_metadata_and_corrupted_zip_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            no_metadata = write_resource_pack(
                root / "missing.zip",
                {
                    "assets/minecraft/textures/test.png": b"texture",
                },
            )
            with self.assertRaisesRegex(ResourcePackError, "pack.mcmeta"):
                inspect_resource_pack(no_metadata)

            corrupted = root / "corrupted.zip"
            corrupted.write_bytes(b"not a zip")
            with self.assertRaisesRegex(ResourcePackError, "Invalid or incomplete"):
                inspect_resource_pack(corrupted)

    def test_shader_pack_is_excluded_but_ordinary_texture_pack_is_not(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shader = root / "shader.zip"
            with zipfile.ZipFile(shader, "w") as archive:
                archive.writestr("shaders/shaders.properties", "profile=high")
                archive.writestr("shaders/composite.fsh", "void main() {}")
            shader_info = inspect_resource_pack(shader)
            self.assertTrue(shader_info.is_shader_pack)
            self.assertFalse(shader_info.valid_zip)
            with self.assertRaises(ShaderPackError):
                install_resource_pack(shader, root / "library")

            textures = write_resource_pack(root / "ordinary-textures.zip")
            texture_info = inspect_resource_pack(textures)
            self.assertTrue(texture_info.valid_zip)
            self.assertFalse(texture_info.is_shader_pack)

            shader_asset = write_resource_pack(
                root / "texture-assets.zip",
                {
                    "pack.mcmeta": json.dumps({"pack": {"pack_format": 15}}),
                    "assets/example/shaders/texture.png": b"not a shader pack",
                },
            )
            self.assertTrue(inspect_resource_pack(shader_asset).valid_zip)

    def test_known_shader_identifier_matches_normalized_filename(self):
        with tempfile.TemporaryDirectory() as temp:
            shader = Path(temp) / "Sildur_s Enhanced Default v1.16 Fast.zip"
            with zipfile.ZipFile(shader, "w") as archive:
                archive.writestr("README.txt", "shader pack")

            info = inspect_resource_pack(shader)

            self.assertTrue(info.is_shader_pack)
            self.assertIn("sildurs", info.reason.casefold())

    def test_configured_shader_exclusion_rules_are_applied(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pack = write_resource_pack(root / "visual-pack.zip")
            with self.assertRaises(ShaderPackError):
                install_resource_pack(
                    pack,
                    root / "library",
                    exclusion_rules=["visual-pack"],
                )
            events = json.loads(
                (root / "library" / "resource_pack_report.json").read_text()
            )["events"]
            self.assertEqual(events[-1]["status"], "shader_excluded")

    def test_only_zip_extensions_are_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for extension in (".mcpack", ".7z", ".rar", ".jar", ".exe", ".txt"):
                with self.subTest(extension=extension):
                    candidate = root / f"pack{extension}"
                    candidate.write_bytes(b"not a zip")
                    with self.assertRaisesRegex(ResourcePackError, "only ZIP archives"):
                        inspect_resource_pack(candidate)

    def test_unsafe_zip_paths_are_rejected_without_extraction(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = write_resource_pack(
                root / "unsafe.zip",
                {
                    "pack.mcmeta": json.dumps({"pack": {"pack_format": 15}}),
                    "assets/minecraft/textures/test.png": b"texture",
                    "../outside.txt": b"unsafe",
                },
            )
            with self.assertRaisesRegex(ResourcePackError, "Unsafe"):
                inspect_resource_pack(archive)
            self.assertFalse((root.parent / "outside.txt").exists())

    def test_duplicate_pack_is_not_installed_twice_and_overwrite_needs_confirmation(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            library = root / "server" / "resource-pack-library"
            first = write_resource_pack(root / "first.zip")
            installed = install_resource_pack(first, library)
            duplicate_source = root / "renamed.zip"
            duplicate_source.write_bytes(first.read_bytes())
            duplicate = install_resource_pack(duplicate_source, library)

            self.assertEqual(installed.status, "installed")
            self.assertEqual(duplicate.status, "duplicate")
            self.assertEqual(len(list(library.glob("*.zip"))), 1)

            replacement = write_resource_pack(
                root / "replacement.zip",
                {
                    "pack.mcmeta": json.dumps(
                        {
                            "pack": {"pack_format": 15, "description": "Replacement"},
                        }
                    ),
                    "assets/minecraft/textures/block/other.png": b"other texture",
                },
            )
            with self.assertRaises(FileExistsError):
                install_resource_pack(
                    replacement, library, replace_filename="first.zip"
                )
            self.assertEqual(
                inspect_resource_pack(library / "first.zip").description,
                "Test resource pack",
            )

            replaced = install_resource_pack(
                replacement,
                library,
                replace_filename="first.zip",
                overwrite_confirmed=True,
            )
            self.assertEqual(replaced.status, "replaced")
            self.assertEqual(replaced.info.description, "Replacement")

    def test_dashboard_listing_and_removal_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            library = root / "library"
            pack = write_resource_pack(root / "pack.zip")
            installed = install_resource_pack(pack, library)
            listed = list_resource_packs(library)
            self.assertEqual([item.filename for item in listed], ["pack.zip"])
            self.assertEqual(listed[0].size_bytes, pack.stat().st_size)
            self.assertTrue(listed[0].valid_zip)

            removed = remove_resource_pack(library, installed.info.filename)
            self.assertFalse(removed.exists())
            report = json.loads((library / "resource_pack_report.json").read_text())
            self.assertEqual(
                [event["status"] for event in report["events"]],
                ["installed", "removed"],
            )

    def test_distribution_sets_and_clears_properties_with_resource_pack_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server = root / "server"
            server.mkdir()
            (server / "server.properties").write_text(
                "server-port=25565\nmotd=Barkly\nresource-pack=old\n",
                encoding="utf-8",
            )
            pack = write_resource_pack(root / "pack.zip")

            result = configure_resource_pack_distribution(
                server,
                True,
                "https://cdn.example.org/packs/pack.zip",
                pack,
            )
            properties = (server / "server.properties").read_text(encoding="utf-8")
            expected_hash = hashlib.sha1(pack.read_bytes()).hexdigest()
            self.assertTrue(result["enabled"])
            self.assertEqual(result["sha1"], expected_hash)
            self.assertIn(
                "resource-pack=https://cdn.example.org/packs/pack.zip", properties
            )
            self.assertIn(f"resource-pack-sha1={expected_hash}", properties)
            self.assertIn("server-port=25565", properties)
            self.assertIn("motd=Barkly", properties)

            disabled = configure_resource_pack_distribution(server, False)
            properties = (server / "server.properties").read_text(encoding="utf-8")
            self.assertFalse(disabled["enabled"])
            self.assertIn("resource-pack=\n", properties)
            self.assertIn("resource-pack-sha1=\n", properties)

    def test_distribution_rejects_non_https_and_private_hosts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server = root / "server"
            server.mkdir()
            (server / "server.properties").write_text("server-port=25565\n")
            pack = write_resource_pack(root / "pack.zip")
            for url in (
                "http://cdn.example.org/pack.zip",
                "https://localhost/pack.zip",
                "https://192.168.1.10/pack.zip",
                "https://user:password@cdn.example.org/pack.zip",
                "https://cdn.example.org/pack.zip\nmotd=injected",
            ):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    configure_resource_pack_distribution(server, True, url, pack)


if __name__ == "__main__":
    unittest.main()
