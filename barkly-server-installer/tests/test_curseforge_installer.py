import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from installer.server_installer import (
    MissingModDownloads,
    _installed_forge_dependency_for_curseforge_project,
    _download_curseforge_zip,
    _install_overrides,
    extract_prebuilt_server_pack,
    inspect_server_pack,
    install_curseforge_server_pack,
    resolve_curseforge_mods,
    validate_server_pack,
    _inspect_mod_archive,
    _apply_known_mod_compatibility,
    _classify_curseforge_metadata,
    _classify_mod_archive,
    _merge_compatibility_signals,
    _combined_curseforge_metadata,
    _configured_mod_override,
    _curseforge_page_environment,
    _curseforge_project_page_environment,
    _required_version_ranges_for_project,
    _update_compatibility_report_summary,
    _copy_manual_mod_file,
    _archive_target_incompatibility,
    _attach_compatibility_details,
)
from installer.download_manager import DownloadManager, validate_download


def manifest(name="Barkly Chem Lab Server", files=None):
    return {
        "manifestType": "minecraftModpack",
        "manifestVersion": 1,
        "name": name,
        "version": "1.0.0",
        "minecraft": {
            "version": "1.20.1",
            "modLoaders": [{"id": "forge-47.4.28", "primary": True}],
        },
        "manifest": "https://minecraft.curseforge.com",
        "files": files or [],
        "overrides": "overrides",
    }


def write_zip(path, contents):
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in contents.items():
            archive.writestr(name, value)
    return path


def zip_bytes(contents):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, value in contents.items():
            archive.writestr(name, value)
    return output.getvalue()


class FakeResponse:
    def __init__(self, data=None, status=200, content=b"", hash_value=""):
        self.status_code = status
        self._data = data or {}
        self._content = content
        self.content = content
        self._hash_value = hash_value
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._data

    def iter_content(self, _size):
        yield self._content

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response

    def close(self):
        self.closed = True


class CurseForgeInstallerTests(unittest.TestCase):
    def test_internal_cached_staging_filename_is_accepted_for_exact_file_and_verified(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / ".79616-7092533.1cfc1fa44c6e482c8b645fc20995cb45.cached.jar"
            payload = zip_bytes(
                {
                    "META-INF/MANIFEST.MF": "Manifest-Version: 1.0\n",
                    "META-INF/mods.toml": 'modLoader="javafml"\nloaderVersion="[47,)"\n',
                }
            )
            source.write_bytes(payload)
            import hashlib

            destination = root / "mods"
            destination.mkdir()
            result = _copy_manual_mod_file(
                source,
                destination,
                "decocraft-3.0.4-1.20.1-slim.jar",
                79616,
                7092533,
                expected_sha256=hashlib.sha256(payload).hexdigest(),
                expected_size=len(payload),
                allow_generated_filename=True,
            )
            self.assertEqual(result.name, "decocraft-3.0.4-1.20.1-slim.jar")
            self.assertTrue(result.is_file())

    def test_internal_cached_staging_filename_cannot_be_reused_for_another_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / ".79616-7092533.1cfc1fa44c6e482c8b645fc20995cb45.cached.jar"
            payload = zip_bytes({"META-INF/MANIFEST.MF": "Manifest-Version: 1.0\n"})
            source.write_bytes(payload)
            with self.assertRaises(ValueError):
                _copy_manual_mod_file(
                    source,
                    root,
                    "other.jar",
                    79616,
                    7092534,
                    expected_size=len(payload),
                    allow_generated_filename=True,
                )

    def test_seasonal_integration_style_forge_metadata_accepts_minecraft_1201_range(
        self,
    ):
        details = {
            "loader": "forge",
            "minecraft_version": "",
            "minecraft_version_requirement": "[1.20,1.20.6]",
        }
        self.assertEqual(
            _archive_target_incompatibility(details, "1.20.1", "forge-47.4.28"), ""
        )

    def test_journeymap_style_forge_metadata_accepts_exact_minecraft_1201_range(self):
        details = {
            "loader": "forge",
            "minecraft_version": "",
            "minecraft_version_requirement": "[1.20.1,1.20.1]",
        }
        self.assertEqual(
            _archive_target_incompatibility(details, "1.20.1", "forge-47.4.28"), ""
        )

    def test_forge_loader_mismatch_remains_incompatible(self):
        details = {
            "loader": "fabric",
            "minecraft_version": "",
            "minecraft_version_requirement": "[1.20,1.20.6]",
        }
        self.assertIn(
            "loader mismatch",
            _archive_target_incompatibility(details, "1.20.1", "forge-47.4.28"),
        )

    def test_existing_forge_mod_id_suppresses_curseforge_project_download_mapping(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            write_zip(
                mods / "geckolib-forge-1.20.1-4.8.5.jar",
                {"META-INF/mods.toml": """
modLoader=\"javafml\"
loaderVersion=\"[47,)\"
license=\"MIT\"
[[mods]]
modId=\"geckolib\"
version=\"4.8.5\"
displayName=\"GeckoLib\"
"""},
            )
            matches = _installed_forge_dependency_for_curseforge_project(
                mods,
                [{"modId": "geckolib", "mandatory": True, "side": "BOTH"}],
                {"slug": "geckolib", "name": "GeckoLib"},
                {"modId": 388172},
                "GeckoLib",
            )
            self.assertIn("geckolib", matches)
            self.assertEqual(matches["geckolib"]["version"], "4.8.5")

    def test_curseforge_project_mapping_does_not_match_client_only_or_unrelated_mod(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            write_zip(
                mods / "geckolib.jar",
                {"META-INF/mods.toml": """
modLoader=\"javafml\"
loaderVersion=\"[47,)\"
license=\"MIT\"
[[mods]]
modId=\"geckolib\"
version=\"4.8.5\"
"""},
            )
            client_only = _installed_forge_dependency_for_curseforge_project(
                mods,
                [{"modId": "geckolib", "mandatory": True, "side": "CLIENT"}],
                {"slug": "geckolib"},
                {},
            )
            unrelated = _installed_forge_dependency_for_curseforge_project(
                mods,
                [{"modId": "some_other_mod", "mandatory": True, "side": "BOTH"}],
                {"slug": "geckolib"},
                {},
            )
            self.assertEqual(client_only, {})
            self.assertEqual(unrelated, {})

    def test_detects_manifest_and_overrides_server_export_without_launch_script(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "export.zip"
            write_zip(
                archive,
                {
                    "manifest.json": json.dumps(manifest()),
                    "modlist.html": "<html></html>",
                    "overrides/config/server.toml": "enabled=true",
                },
            )

            result = inspect_server_pack(archive)

            self.assertEqual(result.kind, "curseforge_server_export")
            self.assertEqual(result.minecraft_version, "1.20.1")
            self.assertEqual(result.loader_id, "forge-47.4.28")
            self.assertIn("overrides", " ".join(result.diagnostics))
            validate_server_pack(archive)

    def test_detects_prebuilt_server_pack(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "prebuilt.zip"
            write_zip(
                archive,
                {
                    "forge-1.20.1-47.4.28-server.jar": "server",
                },
            )
            self.assertEqual(inspect_server_pack(archive).kind, "prebuilt_server")
            validate_server_pack(archive)

    def test_classifies_client_export_and_rejects_it(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "client.zip"
            write_zip(
                archive,
                {
                    "manifest.json": json.dumps(manifest(name="Barkly Chem Lab")),
                    "overrides/options.txt": "client setting",
                },
            )
            self.assertEqual(inspect_server_pack(archive).kind, "curseforge_modpack")
            validate_server_pack(archive)

    def test_identifies_unsupported_fabric_server_export(self):
        data = manifest()
        data["minecraft"]["modLoaders"] = [{"id": "fabric-0.15.0", "primary": True}]
        with tempfile.TemporaryDirectory() as temp:
            archive = write_zip(
                Path(temp) / "fabric.zip",
                {
                    "manifest.json": json.dumps(data),
                    "overrides/config/server.toml": "enabled=true",
                },
            )
            self.assertEqual(
                inspect_server_pack(archive).kind, "curseforge_server_export"
            )
            validate_server_pack(archive)

    def test_reports_missing_manifest_and_corrupted_zip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            no_manifest = write_zip(
                root / "unknown.zip", {"readme.txt": "not a server"}
            )
            self.assertEqual(inspect_server_pack(no_manifest).kind, "unsupported")
            with self.assertRaisesRegex(ValueError, "Detected: unsupported"):
                validate_server_pack(no_manifest)
            corrupted = root / "corrupted.zip"
            corrupted.write_bytes(b"not a zip")
            with self.assertRaisesRegex(ValueError, "valid ZIP"):
                validate_server_pack(corrupted)

    def test_missing_mod_downloads_are_reported(self):
        session = FakeSession(
            FakeResponse({"data": {"fileName": "missing.jar", "downloadUrl": None}})
        )
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads) as error:
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp),
                    "test-key",
                    session=session,
                )
        self.assertIn("needs manual download", str(error.exception))
        self.assertIn(
            "No verified official file page is available", str(error.exception)
        )
        self.assertNotIn(
            "https://www.curseforge.com/projects/123/files/456", str(error.exception)
        )
        self.assertNotIn("test-key", str(error.exception))

    def test_radium_re_reforged_is_both_sides_despite_guarded_client_references(self):
        radium = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="*"
[[mods]]
modId="radium"
version="0.15.0+git.626588c"
displayName="Radium Re-Reforged"
""",
                # A client class reference is not a side declaration and must not trigger exclusion.
                "example/GuardedClientReference.class": b"net/minecraft/client/gui/screens/Screen",
            }
        )
        details = _inspect_mod_archive(radium)
        self.assertEqual(details["mod_ids"], ["radium"])
        self.assertEqual(details["loader"], "forge")
        # Exact release evidence applies only when the exact CF file is known.
        exact = _apply_known_mod_compatibility(
            dict(details), project_id=1649038, file_id=9434151
        )
        self.assertEqual(exact["classification"], "BOTH_SIDES")
        self.assertIn("9434151", exact["reason"])
        wrong_file = _apply_known_mod_compatibility(
            dict(details), project_id=1649038, file_id=9434152
        )
        self.assertEqual(wrong_file["classification"], "UNKNOWN")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pack = write_zip(
                root / "radium-server.zip",
                {
                    "server/run.bat": "@echo off",
                    "server/mods/radium.jar": radium,
                },
            )
            report = {}
            extract_prebuilt_server_pack(pack, root / "out", filter_report=report)
            self.assertFalse((root / "out/server/mods/radium.jar").exists())
            self.assertEqual(
                report["unknown_compatibility_files"][0]["classification"], "UNKNOWN"
            )

    def test_power_grid_062_is_both_sides_from_exact_curseforge_file_metadata(self):
        mixinextras = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47,)"
[[mods]]
modId="mixinextras"
version="0.3.5"
""",
            }
        )
        powergrid = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47,)"
[[mods]]
modId="powergrid"
version="0.6.2"
displayName="Create: Power Grid"
""",
                "META-INF/jarjar/metadata.json": json.dumps(
                    {
                        "jars": [
                            {
                                "identifier": {
                                    "group": "io.github.llamalad7",
                                    "artifact": "mixinextras-forge",
                                },
                                "version": {
                                    "range": "[0.3.5,)",
                                    "artifactVersion": "0.3.5",
                                },
                                "path": "META-INF/jars/mixinextras-forge-0.3.5.jar",
                            }
                        ]
                    }
                ),
                "META-INF/jars/mixinextras-forge-0.3.5.jar": mixinextras,
            }
        )
        details = _inspect_mod_archive(powergrid)
        exact = _apply_known_mod_compatibility(
            dict(details), project_id=1321420, file_id=8880703
        )
        self.assertEqual(exact["classification"], "BOTH_SIDES")
        self.assertIn("8880703", exact["reason"])
        wrong_file = _apply_known_mod_compatibility(
            dict(details), project_id=1321420, file_id=8880704
        )
        self.assertEqual(wrong_file["classification"], "UNKNOWN")
        self.assertTrue(
            any(
                provider["artifact"] == "io.github.llamalad7:mixinextras-forge"
                and provider["artifact_version"] == "0.3.5"
                for provider in details["embedded_dependencies"]
            )
        )

    def test_oculus_client_rendering_mod_is_excluded(self):
        oculus = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47,)"
[[mods]]
modId="oculus"
version="1.7.0"
displayName="Oculus"
""",
            }
        )
        details = _inspect_mod_archive(oculus)
        self.assertEqual(details["classification"], "UNKNOWN")
        exact = _apply_known_mod_compatibility(
            dict(details), project_id=581495, file_id=5299671
        )
        self.assertEqual(exact["classification"], "CLIENT_ONLY")
        self.assertIn("Environment=Client", exact["reason"])
        wrong_file = _apply_known_mod_compatibility(
            dict(details), project_id=581495, file_id=5299672
        )
        self.assertEqual(wrong_file["classification"], "UNKNOWN")

    def test_cached_client_only_jar_is_counted_cached_and_inspected_not_installed(self):
        client_jar = zip_bytes(
            {
                "META-INF/mods.toml": 'modLoader="javafml"\nloaderVersion="[47,)"\n[[mods]]\nmodId="visual_helper"\nversion="1.0"\n'
            }
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = DownloadManager(root / "Downloads")
            cache = root / "Downloads" / ".barkly-cache" / "123-456.jar"
            cache.parent.mkdir(parents=True)
            cache.write_bytes(client_jar)
            session = FakeSession(
                FakeResponse(
                    {
                        "data": {
                            "fileName": "visual-helper.jar",
                            "downloadUrl": "https://cdn.example/visual-helper.jar",
                            "isClientSideOnly": True,
                            "fileLength": len(client_jar),
                        }
                    }
                )
            )
            report = {}
            try:
                installed = resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    root / "server" / "mods",
                    "test-key",
                    session=session,
                    download_manager=manager,
                    filter_report=report,
                )
            finally:
                manager.close(wait=True)
            self.assertEqual(installed, [])
            self.assertTrue(cache.is_file())
            self.assertEqual(report["summary"]["files_found_in_cache"], 1)
            self.assertEqual(report["summary"]["files_downloaded"], 0)
            self.assertEqual(report["summary"]["files_inspected"], 1)
            self.assertEqual(report["summary"]["files_discovered"], 1)
            self.assertEqual(
                report["mod_compatibility_decisions"][0][
                    "compatibility_classification"
                ],
                "CLIENT_ONLY",
            )
            self.assertTrue(
                report["mod_compatibility_decisions"][0]["archive_inspected"]
            )
            self.assertEqual(
                report["mod_compatibility_decisions"][0]["installation_decision"],
                "skipped",
            )

    def test_curseforge_exact_file_page_environment_values_are_parsed(self):
        self.assertEqual(
            _curseforge_page_environment(
                "<div>Environment</div><div>Client &amp; Server</div>"
            ),
            "client & server",
        )
        self.assertEqual(
            _curseforge_page_environment("<div>Environment</div><div>Client</div>"),
            "client",
        )
        self.assertEqual(
            _curseforge_page_environment("<div>Environment</div><div>Not Set</div>"),
            "not set",
        )
        self.assertEqual(
            _curseforge_page_environment('<script>{"environment":"Server"}</script>'),
            "server",
        )
        self.assertEqual(
            _curseforge_page_environment("<div>Client &amp; Server</div>"), ""
        )
        # CurseForge has also emitted the label and value in one text node,
        # and with nested markup/colon separators. These are explicit fields,
        # not general project-description keyword matches.
        self.assertEqual(
            _curseforge_page_environment("<div>Environment Client &amp; Server</div>"),
            "client & server",
        )
        self.assertEqual(
            _curseforge_page_environment("<div>Environment: <span>Server</span></div>"),
            "server",
        )
        self.assertEqual(
            _curseforge_page_environment("<div>Environment - Client-side</div>"),
            "client",
        )
        self.assertEqual(
            _curseforge_page_environment(
                "<p>Description</p><p>This mod has a client and server environment.</p>"
            ),
            "",
        )

    def test_legacy_mcmod_info_side_is_read_even_when_mods_toml_exists(self):
        archive = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47,)"
[[mods]]
modId="legacy_side_mod"
version="1.0.0"
""",
                "mcmod.info": json.dumps(
                    [
                        {
                            "modid": "legacy_side_mod",
                            "name": "Legacy Side Mod",
                            "version": "1.0.0",
                            "modSide": "BOTH",
                        }
                    ]
                ),
            }
        )
        details = _inspect_mod_archive(archive)
        self.assertEqual(details["classification"], "BOTH_SIDES")
        self.assertTrue(
            any(
                evidence["source"] == "mcmod.info"
                and "modSide=both" in evidence["detail"]
                for evidence in details["evidence"]
            )
        )

    def test_legacy_mcmod_info_conflicting_with_fabric_side_remains_unknown(self):
        archive = zip_bytes(
            {
                "META-INF/mods.toml": 'modLoader="javafml"\nloaderVersion="[47,)"\n[[mods]]\nmodId="legacy_side_mod"\nversion="1.0.0"\n',
                "fabric.mod.json": json.dumps(
                    {
                        "id": "legacy_side_mod",
                        "version": "1.0.0",
                        "environment": "client",
                    }
                ),
                "mcmod.info": json.dumps(
                    [
                        {
                            "modid": "legacy_side_mod",
                            "modSide": "BOTH",
                        }
                    ]
                ),
            }
        )
        details = _inspect_mod_archive(archive)
        self.assertEqual(details["classification"], "UNKNOWN")
        self.assertIn("conflicting", details["reason"].casefold())

    def test_legacy_mcmod_info_conflict_remains_unknown(self):
        archive = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47,)"
[[mods]]
modId="legacy_side_mod"
version="1.0.0"
""",
                "mcmod.info": json.dumps(
                    [
                        {
                            "modid": "legacy_side_mod",
                            "modSide": "BOTH",
                        },
                        {
                            "modid": "legacy_side_mod",
                            "modSide": "CLIENT",
                        },
                    ]
                ),
            }
        )
        details = _inspect_mod_archive(archive)
        self.assertEqual(details["classification"], "UNKNOWN")
        self.assertIn("conflicting", details["reason"].casefold())

    def test_project_environment_fallback_resolves_cached_guide_me_dependency(self):
        parent_jar = zip_bytes({"META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47.1.3,)"

[[mods]]
modId="ae2"
version="15.4.12"

[[dependencies.ae2]]
modId="forge"
mandatory=true
versionRange="[47.1.3,)"
side="BOTH"

[[dependencies.ae2]]
modId="minecraft"
mandatory=true
versionRange="[1.20.1,1.20.2)"
side="BOTH"

[[dependencies.ae2]]
modId="guideme"
mandatory=true
versionRange="[20.1.7,20.2.0)"
ordering="AFTER"
side="BOTH"
"""})
        guideme_jar = zip_bytes({"META-INF/mods.toml": """modLoader="javafml"
loaderVersion="*"

[[mods]]
modId="guideme"
version="20.1.15"
displayName="GuideME"

[[dependencies.guideme]]
modId="forge"
mandatory=true
versionRange="[47.1.0,)"
side="BOTH"

[[dependencies.guideme]]
modId="minecraft"
mandatory=true
versionRange="[1.20.1]"
side="BOTH"
"""})
        import hashlib

        parent_sha1 = hashlib.sha1(parent_jar).hexdigest()
        guideme_sha1 = hashlib.sha1(guideme_jar).hexdigest()

        class GuideMESession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    raise AssertionError(
                        "A valid cached dependency must not be downloaded again"
                    )
                if url.endswith("/mods/223794/files/9357405"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "appliedenergistics2-forge-15.4.12.jar",
                                "downloadUrl": "https://cdn.example/ae2.jar",
                                "fileLength": len(parent_jar),
                                "hashes": {"sha1": parent_sha1},
                                "gameVersions": ["1.20.1", "Forge"],
                                "modLoaderType": 1,
                                "clientSide": "required",
                                "serverSide": "required",
                                "dependencies": [
                                    {
                                        "modId": 1173950,
                                        "fileId": 8204776,
                                        "relationType": 3,
                                    }
                                ],
                            }
                        }
                    )
                if url.endswith("/mods/1173950/files/8204776"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "guideme-20.1.15.jar",
                                "displayName": "GuideME 20.1.15",
                                "downloadUrl": "https://cdn.example/guideme.jar",
                                "fileLength": len(guideme_jar),
                                "hashes": {"sha1": guideme_sha1},
                                "gameVersions": ["1.20.1", "Forge"],
                                "modLoaderType": 1,
                            }
                        }
                    )
                if url.endswith("/mods/1173950"):
                    return FakeResponse(
                        {
                            "data": {
                                "id": 1173950,
                                "slug": "guideme",
                                "name": "GuideME",
                            }
                        }
                    )
                if url.endswith("/mods/223794"):
                    return FakeResponse(
                        {
                            "data": {
                                "id": 223794,
                                "slug": "applied-energistics-2",
                                "name": "Applied Energistics 2",
                            }
                        }
                    )
                if (
                    url
                    == "https://www.curseforge.com/minecraft/mc-mods/guideme/files/8204776"
                ):
                    return FakeResponse(
                        content=b"<div>Environment</div><div>Not Set</div>"
                    )
                if url == "https://www.curseforge.com/minecraft/mc-mods/guideme":
                    return FakeResponse(
                        content=b"<div>Environment</div><div>Client &amp; Server</div>"
                    )
                raise AssertionError(f"Unexpected request: {url}")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manager = DownloadManager(root / "Downloads")
            cache = root / "Downloads" / ".barkly-cache"
            cache.mkdir(parents=True)
            (cache / "223794-9357405.jar").write_bytes(parent_jar)
            (cache / "1173950-8204776.jar").write_bytes(guideme_jar)
            report = {}
            try:
                installed = resolve_curseforge_mods(
                    manifest(files=[{"projectID": 223794, "fileID": 9357405}]),
                    root / "server" / "mods",
                    "test-key",
                    session=GuideMESession(None),
                    download_manager=manager,
                    filter_report=report,
                    expected_minecraft_version="1.20.1",
                    expected_loader_id="forge-47.4.28",
                )
            finally:
                manager.close(wait=True)

            self.assertEqual(len(installed), 2)
            self.assertTrue(
                (root / "server" / "mods" / "guideme-20.1.15.jar").is_file()
            )
            self.assertEqual(report["summary"]["files_found_in_cache"], 2)
            self.assertEqual(report["summary"]["files_downloaded"], 0)
            decision = next(
                item
                for item in report["mod_compatibility_decisions"]
                if item.get("project_id") == 1173950 and item.get("file_id") == 8204776
            )
            self.assertEqual(decision["decision"], "SERVER_COMPATIBLE")
            self.assertEqual(decision["mod_id"], "guideme")
            self.assertEqual(decision["mod_versions"]["guideme"], "20.1.15")
            self.assertTrue(
                any(
                    evidence.get("source", "").endswith("/guideme")
                    and "project-level environment=client & server"
                    in evidence.get("detail", "").casefold()
                    for evidence in decision["evidence"]
                )
            )
            environment_evidence = decision["curseforge_environment_evidence"]
            self.assertEqual(
                environment_evidence["file_page"]["environment"], "not set"
            )
            self.assertEqual(
                environment_evidence["project_page"]["environment"], "client & server"
            )
            self.assertEqual(environment_evidence["project_page"]["scope"], "project")
            self.assertFalse(report.get("dependency_issues"))

        ranges = _required_version_ranges_for_project(
            [
                {
                    "modId": "guideme",
                    "mandatory": True,
                    "side": "BOTH",
                    "versionRange": "[20.1.7,20.2.0)",
                }
            ],
            {"id": 1173950, "slug": "guideme", "name": "GuideME"},
            {"modId": 1173950},
            "GuideME",
        )
        self.assertEqual(ranges, ["[20.1.7,20.2.0)"])
        from installer.forge_metadata import version_satisfies

        self.assertIs(version_satisfies("20.1.15", ranges[0]), True)

    def test_project_environment_fallback_still_runs_when_exact_file_page_is_forbidden(
        self,
    ):
        parent_jar = zip_bytes({"META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47.1.3,)"

[[mods]]
modId="ae2"
version="15.4.12"

[[dependencies.ae2]]
modId="forge"
mandatory=true
versionRange="[47.1.3,)"
side="BOTH"

[[dependencies.ae2]]
modId="minecraft"
mandatory=true
versionRange="[1.20.1,1.20.2)"
side="BOTH"

[[dependencies.ae2]]
modId="guideme"
mandatory=true
versionRange="[20.1.7,20.2.0)"
ordering="AFTER"
side="BOTH"
"""})
        guideme_jar = zip_bytes({"META-INF/mods.toml": """modLoader="javafml"
loaderVersion="*"

[[mods]]
modId="guideme"
version="20.1.15"
displayName="GuideME"

[[dependencies.guideme]]
modId="forge"
mandatory=true
versionRange="[47.1.0,)"
side="BOTH"

[[dependencies.guideme]]
modId="minecraft"
mandatory=true
versionRange="[1.20.1]"
side="BOTH"
"""})
        import hashlib

        parent_sha1 = hashlib.sha1(parent_jar).hexdigest()
        guideme_sha1 = hashlib.sha1(guideme_jar).hexdigest()

        class GuideMESession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    raise AssertionError(
                        "A valid cached dependency must not be downloaded again"
                    )
                if url.endswith("/mods/223794/files/9357405"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "appliedenergistics2-forge-15.4.12.jar",
                                "downloadUrl": "https://cdn.example/ae2.jar",
                                "fileLength": len(parent_jar),
                                "hashes": {"sha1": parent_sha1},
                                "gameVersions": ["1.20.1", "Forge"],
                                "modLoaderType": 1,
                                "clientSide": "required",
                                "serverSide": "required",
                                "dependencies": [
                                    {
                                        "modId": 1173950,
                                        "fileId": 8204776,
                                        "relationType": 3,
                                    }
                                ],
                            }
                        }
                    )
                if url.endswith("/mods/1173950/files/8204776"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "guideme-20.1.15.jar",
                                "displayName": "GuideME 20.1.15",
                                "downloadUrl": "https://cdn.example/guideme.jar",
                                "fileLength": len(guideme_jar),
                                "hashes": {"sha1": guideme_sha1},
                                "gameVersions": ["1.20.1", "Forge"],
                                "modLoaderType": 1,
                            }
                        }
                    )
                if url.endswith("/mods/1173950"):
                    return FakeResponse(
                        {
                            "data": {
                                "id": 1173950,
                                "slug": "guideme",
                                "name": "GuideME",
                            }
                        }
                    )
                if url.endswith("/mods/223794"):
                    return FakeResponse(
                        {
                            "data": {
                                "id": 223794,
                                "slug": "applied-energistics-2",
                                "name": "Applied Energistics 2",
                            }
                        }
                    )
                if (
                    url
                    == "https://www.curseforge.com/minecraft/mc-mods/guideme/files/8204776"
                ):
                    return FakeResponse(status=403)
                if url == "https://www.curseforge.com/minecraft/mc-mods/guideme":
                    return FakeResponse(
                        content=b"<div>Environment</div><div>Client &amp; Server</div>"
                    )
                raise AssertionError(f"Unexpected request: {url}")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manager = DownloadManager(root / "Downloads")
            cache = root / "Downloads" / ".barkly-cache"
            cache.mkdir(parents=True)
            (cache / "223794-9357405.jar").write_bytes(parent_jar)
            (cache / "1173950-8204776.jar").write_bytes(guideme_jar)
            report = {}
            try:
                installed = resolve_curseforge_mods(
                    manifest(files=[{"projectID": 223794, "fileID": 9357405}]),
                    root / "server" / "mods",
                    "test-key",
                    session=GuideMESession(None),
                    download_manager=manager,
                    filter_report=report,
                    expected_minecraft_version="1.20.1",
                    expected_loader_id="forge-47.4.28",
                )
            finally:
                manager.close(wait=True)

            self.assertEqual(len(installed), 2)
            self.assertTrue(
                (root / "server" / "mods" / "guideme-20.1.15.jar").is_file()
            )
            self.assertEqual(report["summary"]["files_found_in_cache"], 2)
            self.assertEqual(report["summary"]["files_downloaded"], 0)
            decision = next(
                item
                for item in report["mod_compatibility_decisions"]
                if item.get("project_id") == 1173950 and item.get("file_id") == 8204776
            )
            self.assertEqual(decision["decision"], "SERVER_COMPATIBLE")
            self.assertEqual(decision["mod_id"], "guideme")
            self.assertEqual(decision["mod_versions"]["guideme"], "20.1.15")
            self.assertTrue(
                any(
                    evidence.get("source", "").endswith("/guideme")
                    and "project-level environment=client & server"
                    in evidence.get("detail", "").casefold()
                    for evidence in decision["evidence"]
                )
            )
            environment_evidence = decision["curseforge_environment_evidence"]
            self.assertEqual(
                environment_evidence["file_page"]["lookup_status"], "unavailable"
            )
            self.assertIn("HTTP 403", environment_evidence["file_page"]["lookup_error"])
            self.assertEqual(
                environment_evidence["project_page"]["environment"], "client & server"
            )
            self.assertEqual(environment_evidence["project_page"]["scope"], "project")
            self.assertTrue(
                any(
                    "could not be retrieved" in item.get("detail", "").casefold()
                    for item in decision["evidence"]
                )
            )
            self.assertFalse(report.get("dependency_issues"))

        ranges = _required_version_ranges_for_project(
            [
                {
                    "modId": "guideme",
                    "mandatory": True,
                    "side": "BOTH",
                    "versionRange": "[20.1.7,20.2.0)",
                }
            ],
            {"id": 1173950, "slug": "guideme", "name": "GuideME"},
            {"modId": 1173950},
            "GuideME",
        )
        self.assertEqual(ranges, ["[20.1.7,20.2.0)"])
        from installer.forge_metadata import version_satisfies

        self.assertIs(version_satisfies("20.1.15", ranges[0]), True)

    def test_exact_curseforge_file_page_environment_can_resolve_unknown_forge_jar(self):
        jar_bytes = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47,)"
license="MIT"
[[mods]]
modId="examplemod"
version="1.0.0"
displayName="Example Mod"
""",
            }
        )
        page_html = b"<html><body><div>Environment</div><div>Client &amp; Server</div></body></html>"

        class FilePageSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=jar_bytes)
                if url.endswith("/mods/123/files/456"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "examplemod-forge-1.20.1.jar",
                                "displayName": "Example Mod 1.0.0",
                                "slug": "example-mod",
                                "downloadUrl": "https://cdn.example/examplemod.jar",
                                "gameVersions": ["1.20.1", "Forge"],
                            }
                        }
                    )
                if url.endswith("/mods/123"):
                    return FakeResponse(
                        {
                            "data": {
                                "id": 123,
                                "slug": "example-mod",
                                "name": "Example Mod",
                            }
                        }
                    )
                if (
                    url
                    == "https://www.curseforge.com/minecraft/mc-mods/example-mod/files/456"
                ):
                    return FakeResponse(content=page_html)
                raise AssertionError(f"Unexpected request: {url}")

        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest(files=[{"projectID": 123, "fileID": 456}]),
                Path(temp),
                "test-key",
                session=FilePageSession(None),
                filter_report=report,
                expected_minecraft_version="1.20.1",
                expected_loader_id="forge-47.4.28",
            )
            self.assertEqual(len(installed), 1)
            self.assertTrue(installed[0].exists())
        self.assertEqual(report["installed_mods"][0]["classification"], "BOTH_SIDES")
        self.assertEqual(
            report["installed_mods"][0]["compatibility_classification"],
            "CLIENT_AND_SERVER",
        )
        self.assertEqual(report["summary"]["files_discovered"], 1)
        self.assertEqual(report["summary"]["files_downloaded"], 1)
        self.assertEqual(report["summary"]["files_inspected"], 1)
        decision = report["mod_compatibility_decisions"][0]
        self.assertTrue(
            any(
                evidence.get("source", "").endswith("/files/456")
                and "client & server" in evidence.get("detail", "").casefold()
                for evidence in decision.get("evidence", [])
            )
        )

    def test_forge_loader_version_requirement_is_parsed_and_enforced(self):
        archive = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47.4.0,48)"
[[mods]]
modId="loader_range_mod"
version="1.0.0"
""",
            }
        )
        details = _inspect_mod_archive(archive)
        self.assertEqual(details["loader"], "forge")
        self.assertEqual(details["loader_version_requirement"], "[47.4.0,48)")
        self.assertEqual(
            _archive_target_incompatibility(details, "1.20.1", "forge-47.4.28"),
            "",
        )
        self.assertIn(
            "Loader version mismatch",
            _archive_target_incompatibility(details, "1.20.1", "forge-47.3.0"),
        )

    def test_forge_1_20_backport_minecraft_range_and_loader_range_are_independent(self):
        archive = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47,)"
[[mods]]
modId="seasonal_range_mod"
version="1.0.0"
[[dependencies.seasonal_range_mod]]
modId="minecraft"
mandatory=true
versionRange="[1.20,1.20.6]"
ordering="NONE"
side="BOTH"
""",
            }
        )
        details = _inspect_mod_archive(archive)
        self.assertEqual(details["minecraft_version_requirement"], "[1.20,1.20.6]")
        self.assertEqual(details["loader_version_requirement"], "[47,)")
        self.assertEqual(
            _archive_target_incompatibility(details, "1.20.1", "forge-47.4.28"),
            "",
        )
        self.assertIn(
            "Loader version mismatch",
            _archive_target_incompatibility(details, "1.20.1", "forge-46.2.0"),
        )

    def test_report_exposes_four_standardized_compatibility_decisions(self):
        cases = (
            ("SERVER_REQUIRED", "SERVER_COMPATIBLE", "installed", False),
            ("BOTH_SIDES", "SERVER_COMPATIBLE", "installed", False),
            ("CLIENT_ONLY", "CLIENT_ONLY", "skipped", False),
            ("INCOMPATIBLE", "INCOMPATIBLE", "skipped", False),
            ("UNKNOWN", "UNKNOWN_REQUIRES_REVIEW", "review", True),
        )
        for raw, expected, action, blocks_ready in cases:
            with self.subTest(raw=raw):
                entry = {
                    "project_id": 123,
                    "file_id": 456,
                    "filename": "example.jar",
                    "classification": raw,
                    "action": action,
                }
                details = {
                    "classification": raw,
                    "reason": "evidence-based test decision",
                    "mod_ids": ["examplemod"],
                    "mod_names": ["Example Mod"],
                    "mod_versions": {"examplemod": "1.0.0"},
                    "loader": "forge",
                    "minecraft_version": "1.20.1",
                    "minecraft_version_requirement": "[1.20.1,1.20.2)",
                    "loader_version_requirement": "[47,)",
                    "archive_sha256": "abc123",
                    "evidence": [{"source": "META-INF/mods.toml", "detail": "parsed"}],
                }
                result = _attach_compatibility_details(entry, details, decision=action)
                self.assertEqual(result["decision"], expected)
                self.assertEqual(result["installation_action"], action)
                self.assertEqual(result["blocks_ready"], blocks_ready)
                self.assertEqual(result["project_id"], 123)
                self.assertEqual(result["file_id"], 456)
                self.assertEqual(result["mod_id"], "examplemod")
                self.assertEqual(
                    result["minecraft_version_requirement"], "[1.20.1,1.20.2)"
                )
                self.assertEqual(result["loader"], "forge")
                self.assertEqual(result["loader_version_requirement"], "[47,)")
                self.assertEqual(result["evidence_sources"], ["META-INF/mods.toml"])

        failed = _attach_compatibility_details(
            {
                "project_id": 1,
                "file_id": 2,
                "filename": "x.jar",
                "classification": "BOTH_SIDES",
                "action": "failed",
            },
            {"classification": "BOTH_SIDES", "evidence": [], "archive_sha256": "abc"},
            decision="failed",
        )
        self.assertTrue(failed["blocks_ready"])

    def test_reviewed_file_environment_records_are_pinned_to_exact_project_file_and_mod_id(
        self,
    ):
        records = (
            (581495, 5299671, "oculus", "CLIENT_ONLY"),
            (790626, 9791665, "modernfix", "BOTH_SIDES"),
            (324717, 8479276, "jade", "BOTH_SIDES"),
            (618298, 9806985, "sophisticatedcore", "BOTH_SIDES"),
            (74924, 9446748, "mantle", "BOTH_SIDES"),
            (74072, 8944121, "tconstruct", "BOTH_SIDES"),
            (353928, 7612402, "botanypots", "BOTH_SIDES"),
            (635042, 8833730, "ad_astra", "BOTH_SIDES"),
            (228525, 7612389, "bookshelf", "BOTH_SIDES"),
            (714059, 6231176, "resourcefulconfig", "BOTH_SIDES"),
            (582327, 9255094, "smoothchunk", "SERVER_REQUIRED"),
            (79616, 7092533, "decocraft", "BOTH_SIDES"),
            (351264, 9695363, "kotlinforforge", "BOTH_SIDES"),
            (388800, 8854504, "polymorph", "BOTH_SIDES"),
            (223794, 9357405, "ae2", "BOTH_SIDES"),
            (223852, 8997897, "storagedrawers", "BOTH_SIDES"),
            (69162, 5374122, "cofh_core", "BOTH_SIDES"),
            (398521, 8765179, "farmersdelight", "BOTH_SIDES"),
            (415438, 8066550, "croptopia", "BOTH_SIDES"),
            (222880, 5443583, "thermal_foundation", "BOTH_SIDES"),
            (69163, 5372749, "thermal", "BOTH_SIDES"),
            (245755, 8849482, "waystones", "BOTH_SIDES"),
            (388172, 9730442, "geckolib", "BOTH_SIDES"),
            (714958, 9106214, "ad_astra_giselle_addon", "BOTH_SIDES"),
            (495693, 9360945, "farsight", "BOTH_SIDES"),
            (363363, 7469697, "extremesoundmuffler", "CLIENT_ONLY"),
            (1691517, 9309367, "modmenu", "CLIENT_ONLY"),
            (1735620, 9612866, "kinetic_ears_tails", "BOTH_SIDES"),
            (709416, 9230312, "tinkerslevellingaddon", "BOTH_SIDES"),
            (1641192, 8864477, "deep_lucky_block", "BOTH_SIDES"),
            (1784365, 9448428, "create_wind_generator", "BOTH_SIDES"),
            (983234, 7488626, "create_ratatouille", "BOTH_SIDES"),
            (610492, 7131795, "another_furniture", "BOTH_SIDES"),
            (1083780, 9340491, "extralib", "BOTH_SIDES"),
            (1751172, 9376958, "gottschbooks", "BOTH_SIDES"),
            (1704376, 8940234, "nightlib", "BOTH_SIDES"),
            (1689768, 9527933, "mezzconfig", "BOTH_SIDES"),
            (289412, 8078538, "ftbquests", "BOTH_SIDES"),
            (404468, 7499810, "ftbteams", "BOTH_SIDES"),
            (372534, 5097798, "pamhc2foodcore", "BOTH_SIDES"),
            (404465, 8226927, "ftblibrary", "BOTH_SIDES"),
            (354339, 7613218, "openloader", "BOTH_SIDES"),
            (570073, 5659871, "resourcefullib", "BOTH_SIDES"),
            (291874, 8246702, "sereneseasons", "BOTH_SIDES"),
            (531761, 8969708, "balm", "BOTH_SIDES"),
            (367706, 9764716, "fancymenu", "BOTH_SIDES"),
            (422301, 9758729, "sophisticatedbackpacks", "BOTH_SIDES"),
            (238222, 9749863, "jei", "BOTH_SIDES"),
            (850410, 7531004, "estrogen", "BOTH_SIDES"),
            (1794186, 9627355, "croptopia_serene_seasons", "BOTH_SIDES"),
            (964194, 9704009, "extraquests", "BOTH_SIDES"),
            (231951, 6206989, "immersiveengineering", "BOTH_SIDES"),
            (368825, 8697044, "inventoryessentials", "BOTH_SIDES"),
            (509285, 6373226, "createdeco", "BOTH_SIDES"),
            (1259952, 7894327, "cynosure", "BOTH_SIDES"),
            (885449, 4889101, "epherolib", "BOTH_SIDES"),
            (1700252, 9307455, "powergen", "BOTH_SIDES"),
            (429235, 4810975, "ferritecore", "BOTH_SIDES"),
            (704113, 5486070, "botarium", "BOTH_SIDES"),
            (1318310, 8954729, "northstar", "BOTH_SIDES"),
            (1490903, 7785033, "cqtzs_drugs_mod", "SERVER_REQUIRED"),
            (1600514, 9307053, "create_quarry", "BOTH_SIDES"),
            (1604200, 8599645, "civ", "BOTH_SIDES"),
            (326652, 8889041, "cupboard", "BOTH_SIDES"),
            (1486450, 8065080, "unife", "BOTH_SIDES"),
            (1303234, 6748857, "deadout", "BOTH_SIDES"),
            (1253742, 8109844, "integrated_lucky_blocks", "BOTH_SIDES"),
            (1305832, 7377484, "simple_drugs", "SERVER_REQUIRED"),
            (1088354, 9271588, "tleveling", "BOTH_SIDES"),
            (1474436, 9565357, "addictives", "BOTH_SIDES"),
        )
        for project_id, file_id, mod_id, expected in records:
            with self.subTest(project_id=project_id, file_id=file_id):
                details = {
                    "classification": "UNKNOWN",
                    "mod_ids": [mod_id],
                    "mod_versions": {},
                    "loader": "forge",
                    "evidence": [],
                }
                exact = _apply_known_mod_compatibility(
                    dict(details), project_id=project_id, file_id=file_id
                )
                self.assertEqual(exact["classification"], expected)
                wrong_file = _apply_known_mod_compatibility(
                    dict(details), project_id=project_id, file_id=file_id + 1
                )
                self.assertEqual(wrong_file["classification"], "UNKNOWN")

    def test_exact_file_environment_records_without_known_mod_id_still_require_an_inspected_mod_archive(
        self,
    ):
        for project_id, file_id, expected in (
            (223794, 9357405, "BOTH_SIDES"),
            (363363, 7469697, "CLIENT_ONLY"),
        ):
            with self.subTest(project_id=project_id, file_id=file_id):
                details = {
                    "classification": "UNKNOWN",
                    "mod_ids": ["archive_mod_id"],
                    "mod_versions": {},
                    "loader": "forge",
                    "evidence": [],
                }
                exact = _apply_known_mod_compatibility(
                    dict(details), project_id=project_id, file_id=file_id
                )
                self.assertEqual(exact["classification"], expected)
                no_mod_metadata = _apply_known_mod_compatibility(
                    {**details, "mod_ids": []}, project_id=project_id, file_id=file_id
                )
                self.assertEqual(no_mod_metadata["classification"], "UNKNOWN")

    def test_exact_kotlin_for_forge_file_is_classified_without_embedded_mod_id_and_supports_forge(
        self,
    ):
        details = {
            "classification": "UNKNOWN",
            "mod_ids": [],
            "mod_versions": {},
            "loader": "neoforge",
            "evidence": [],
        }
        exact = _apply_known_mod_compatibility(
            details, project_id=351264, file_id=9695363
        )
        self.assertEqual(exact["classification"], "BOTH_SIDES")
        self.assertIn("forge", exact["supported_loaders"])
        self.assertEqual(
            _archive_target_incompatibility(exact, "1.20.1", "forge-47.4.28"), ""
        )

    def test_canonical_compatibility_override_labels_are_accepted(self):
        self.assertEqual(
            _configured_mod_override({"123:456": "SERVER_ONLY"}, 123, 456),
            "SERVER_REQUIRED",
        )
        self.assertEqual(
            _configured_mod_override({"123:456": "CLIENT_AND_SERVER"}, 123, 456),
            "BOTH_SIDES",
        )
        self.assertEqual(
            _configured_mod_override({"123:456": "CLIENT_ONLY"}, 123, 456),
            "CLIENT_ONLY",
        )

    def test_client_unsupported_without_server_support_remains_unknown(self):
        classification, reason = _classify_curseforge_metadata(
            {"clientSide": "unsupported"}
        )
        self.assertEqual(classification, "UNKNOWN")
        self.assertIn("does not confirm", reason)
        classification, _ = _classify_curseforge_metadata(
            {
                "clientSide": "unsupported",
                "serverSide": "required",
            }
        )
        self.assertEqual(classification, "SERVER_REQUIRED")

    def test_server_side_required_metadata_does_not_conflict_with_exact_both_side_evidence(
        self,
    ):
        classification, _ = _classify_curseforge_metadata({"serverSide": "required"})
        self.assertEqual(classification, "SERVER_REQUIRED")
        archive = {
            "classification": "BOTH_SIDES",
            "reason": "Exact file Environment says Client & Server.",
        }
        merged, reason = _merge_compatibility_signals(
            classification, "Server is required.", archive
        )
        self.assertEqual(merged, "BOTH_SIDES")
        self.assertIn("both client and server", reason)

    def test_project_environment_is_not_reused_as_a_file_version_decision(self):
        combined = _combined_curseforge_metadata(
            {"fileName": "example.jar", "gameVersions": ["1.20.1", "Forge"]},
            {
                "id": 123,
                "slug": "example",
                "name": "Example",
                "environment": "Client & Server",
            },
        )
        classification, _ = _classify_curseforge_metadata(combined)
        self.assertEqual(classification, "UNKNOWN")
        self.assertEqual(combined["slug"], "example")

    def test_forge_metadata_with_only_dependency_side_is_unknown_and_excluded(self):
        unknown = zip_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47,)"
[[mods]]
modId="metadata_only"
version="1.0"
[[dependencies.metadata_only]]
modId="minecraft"
mandatory=true
versionRange="[1.20.1,)"
side="BOTH"
""",
            }
        )
        classification, reason = _classify_mod_archive(unknown)
        self.assertEqual(classification, "UNKNOWN")
        self.assertIn("does not declare the mod's own physical side", reason)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = write_zip(
                root / "pack.zip",
                {
                    "server/run.bat": "@echo off",
                    "server/mods/unknown.jar": unknown,
                },
            )
            report = {}
            extract_prebuilt_server_pack(archive, root / "out", filter_report=report)
            self.assertFalse((root / "out/server/mods/unknown.jar").exists())
            decision = report["unknown_compatibility_files"][0]
            self.assertEqual(decision["mod_id"], "metadata_only")
            self.assertEqual(decision["installation_decision"], "skipped")
            self.assertEqual(report["summary"]["unknown_mods_awaiting_review"], 1)

    def test_prebuilt_fabric_mod_is_excluded_from_forge_target(self):
        fabric = zip_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "fabric_test",
                        "version": "1.0",
                        "environment": "*",
                    }
                )
            }
        )
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = write_zip(
                root / "pack.zip",
                {
                    "server/run.bat": "@echo off",
                    "server/mods/fabric.jar": fabric,
                },
            )
            report = {}
            extract_prebuilt_server_pack(
                archive,
                root / "out",
                filter_report=report,
                expected_minecraft_version="1.20.1",
                expected_loader_id="forge-47.4.28",
            )
            self.assertFalse((root / "out/server/mods/fabric.jar").exists())
            self.assertEqual(
                report["skipped_incompatible_files"][0]["classification"],
                "INCOMPATIBLE",
            )

    def test_explicit_client_only_mod_metadata_is_skipped_after_exact_jar_inspection(
        self,
    ):
        client_jar = zip_bytes(
            {
                "META-INF/mods.toml": 'modLoader="javafml"\nloaderVersion="[47,)"\n[[mods]]\nmodId="visual_helper"\nversion="1.0"\n'
            }
        )
        response = FakeResponse(
            {
                "data": {
                    "fileName": "visual-helper.jar",
                    "downloadUrl": "https://cdn.example/visual-helper.jar",
                    "isClientSideOnly": True,
                }
            }
        )

        class ClientSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=client_jar)
                return response

        session = ClientSession(response)
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            result = resolve_curseforge_mods(
                manifest(files=[{"projectID": 123, "fileID": 456}]),
                Path(temp),
                "test-key",
                session=session,
                filter_report=report,
            )
            self.assertEqual(result, [])
            self.assertEqual(list(Path(temp).iterdir()), [])
        self.assertEqual(
            sum(bool(kwargs.get("stream")) for _, kwargs in session.calls), 1
        )
        self.assertEqual(
            report["skipped_client_only_mods"][0]["classification"], "CLIENT_ONLY"
        )
        self.assertTrue(report["mod_compatibility_decisions"][0]["archive_sha256"])
        self.assertIn(
            "explicitly marks", report["skipped_client_only_mods"][0]["reason"]
        )

    def test_gui_client_only_override_excludes_file_even_when_curseforge_says_both_sides(
        self,
    ):
        mod_jar = zip_bytes({"META-INF/mods.toml": """modLoader="javafml"
loaderVersion="[47,)"
[[mods]]
modId="sample_dual_side"
version="1.0"
"""})

        class BothSidesSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=mod_jar)
                return FakeResponse(
                    {
                        "data": {
                            "fileName": "sample-dual-side.jar",
                            "downloadUrl": "https://cdn.example/sample-dual-side.jar",
                            "clientSide": "required",
                            "serverSide": "required",
                        }
                    }
                )

        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest(files=[{"projectID": 321, "fileID": 654}]),
                Path(temp),
                "test-key",
                session=BothSidesSession(None),
                compatibility_overrides={"321:654": "CLIENT_ONLY"},
                filter_report=report,
            )
            self.assertEqual(installed, [])
            self.assertEqual(list(Path(temp).iterdir()), [])
        self.assertEqual(len(report["skipped_client_only_mods"]), 1)
        self.assertEqual(
            report["skipped_client_only_mods"][0]["classification"], "CLIENT_ONLY"
        )
        self.assertEqual(report["skipped_client_only_mods"][0]["action"], "skipped")

    def test_confirmed_client_only_metadata_cannot_be_overridden_into_server(self):
        client_jar = zip_bytes(
            {
                "META-INF/mods.toml": 'modLoader="javafml"\nloaderVersion="[47,)"\n[[mods]]\nmodId="oculus"\nversion="1.7.0"\n'
            }
        )

        class ClientSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=client_jar)
                return FakeResponse(
                    {
                        "data": {
                            "fileName": "oculus.jar",
                            "downloadUrl": "https://cdn.example/oculus.jar",
                            "isClientSideOnly": True,
                        }
                    }
                )

        session = ClientSession(None)
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest(files=[{"projectID": 123, "fileID": 456}]),
                Path(temp),
                "test-key",
                session=session,
                compatibility_overrides={"123:456": "BOTH_SIDES"},
                filter_report=report,
            )
            self.assertEqual(installed, [])
        self.assertEqual(
            report["skipped_client_only_mods"][0]["classification"], "CLIENT_ONLY"
        )
        self.assertEqual(
            report["mod_compatibility_decisions"][0]["installation_decision"], "skipped"
        )

    def test_forge_client_only_dependency_edge_is_not_downloaded_for_server(self):
        parent_jar = zip_bytes(
            {
                "META-INF/mods.toml": (
                    'modLoader="javafml"\nloaderVersion="[47,)"\n'
                    '[[mods]]\nmodId="parent"\nversion="1.0"\n'
                    '[[dependencies.parent]]\nmodId="melody"\nmandatory=true\n'
                    'versionRange="[1.0,)"\nside="CLIENT"\n'
                ),
            }
        )
        dependency_jar = zip_bytes(
            {
                "META-INF/mods.toml": (
                    'modLoader="javafml"\nloaderVersion="[47,)"\n'
                    '[[mods]]\nmodId="melody"\nversion="1.0"\n'
                ),
            }
        )

        class ClientEdgeSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    if "parent.jar" in url:
                        return FakeResponse(content=parent_jar)
                    if "melody.jar" in url:
                        return FakeResponse(content=dependency_jar)
                    raise AssertionError(f"Unexpected streamed request: {url}")
                if url.endswith("/mods/123/files/456"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "parent.jar",
                                "downloadUrl": "https://cdn.example/parent.jar",
                                "serverSide": "required",
                                "dependencies": [
                                    {"modId": 789, "fileId": 987, "relationType": 3}
                                ],
                            }
                        }
                    )
                if url.endswith("/mods/789/files/987"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "melody.jar",
                                "downloadUrl": "https://cdn.example/melody.jar",
                                "serverSide": "required",
                            }
                        }
                    )
                if url.endswith("/mods/789"):
                    return FakeResponse(
                        {"data": {"id": 789, "name": "Melody", "slug": "melody"}}
                    )
                raise AssertionError(f"Unexpected request: {url}")

        report = {}
        session = ClientEdgeSession(None)
        with tempfile.TemporaryDirectory() as temp:
            resolve_curseforge_mods(
                manifest(files=[{"projectID": 123, "fileID": 456}]),
                Path(temp),
                "test-key",
                session=session,
                filter_report=report,
            )
            self.assertTrue((Path(temp) / "parent.jar").exists())
            self.assertFalse((Path(temp) / "melody.jar").exists())

        self.assertFalse(
            any(
                kwargs.get("stream") and "melody.jar" in url
                for url, kwargs in session.calls
            )
        )
        self.assertEqual(report["client_only_dependencies"][0]["project_id"], 789)
        self.assertEqual(
            report["client_only_dependencies"][0]["status"],
            "not_installed_on_dedicated_server",
        )

    def test_client_only_required_dependency_is_downloaded_inspected_then_excluded(
        self,
    ):
        parent_jar = zip_bytes({"META-INF/MANIFEST.MF": "parent"})
        client_jar = zip_bytes(
            {
                "META-INF/mods.toml": 'modLoader="javafml"\nloaderVersion="[47,)"\n[[mods]]\nmodId="client_library"\nversion="1.0"\n'
            }
        )

        class DependencySession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(
                        content=client_jar if "client-library" in url else parent_jar
                    )
                if url.endswith("/mods/123/files/456"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "parent.jar",
                                "downloadUrl": "https://cdn.example/parent.jar",
                                "serverSide": "required",
                                "dependencies": [
                                    {"modId": 789, "fileId": 987, "relationType": 3}
                                ],
                            }
                        }
                    )
                if url.endswith("/mods/789/files/987"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "client-library.jar",
                                "downloadUrl": "https://cdn.example/client-library.jar",
                                "isClientSideOnly": True,
                            }
                        }
                    )
                if url.endswith("/mods/789"):
                    return FakeResponse({"data": {"id": 789, "name": "Client Library"}})
                raise AssertionError(f"Unexpected request: {url}")

        report = {}
        session = DependencySession(None)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp),
                    "test-key",
                    session=session,
                    filter_report=report,
                )
            self.assertFalse((Path(temp) / "client-library.jar").exists())
        self.assertTrue(
            any(
                kwargs.get("stream") and "client-library" in url
                for url, kwargs in session.calls
            )
        )
        self.assertTrue(
            any(
                item.get("project_id") == 789
                and item.get("classification") == "CLIENT_ONLY"
                and item.get("archive_sha256")
                for item in report["mod_compatibility_decisions"]
            )
        )
        self.assertTrue(
            any(
                item.get("project_id") == 789 and item.get("status") == "unresolved"
                for item in report["dependency_issues"]
            )
        )

    def test_description_and_required_dependency_metadata_can_mark_client_only(self):
        metadata_sources = (
            {"description": "A client-side only visual utility."},
            {
                "dependencies": [
                    {
                        "required": True,
                        "serverSide": "unsupported",
                    }
                ],
            },
        )
        client_jar = zip_bytes(
            {
                "META-INF/mods.toml": 'modLoader="javafml"\nloaderVersion="[47,)"\n[[mods]]\nmodId="unnamed_mod"\nversion="1.0"\n'
            }
        )
        for metadata in metadata_sources:
            with self.subTest(metadata=metadata), tempfile.TemporaryDirectory() as temp:

                class MetadataSession(FakeSession):
                    def get(self, url, **kwargs):
                        self.calls.append((url, kwargs))
                        if kwargs.get("stream"):
                            return FakeResponse(content=client_jar)
                        return FakeResponse(
                            {
                                "data": {
                                    "fileName": "unnamed-mod.jar",
                                    "downloadUrl": "https://cdn.example/unnamed-mod.jar",
                                    **metadata,
                                }
                            }
                        )

                session = MetadataSession(None)
                report = {}
                if "description" in metadata:
                    result = resolve_curseforge_mods(
                        manifest(files=[{"projectID": 123, "fileID": 456}]),
                        Path(temp),
                        "test-key",
                        session=session,
                        filter_report=report,
                    )
                    self.assertEqual(result, [])
                else:
                    with self.assertRaises(MissingModDownloads):
                        resolve_curseforge_mods(
                            manifest(files=[{"projectID": 123, "fileID": 456}]),
                            Path(temp),
                            "test-key",
                            session=session,
                            filter_report=report,
                        )
                self.assertEqual(
                    sum(bool(kwargs.get("stream")) for _, kwargs in session.calls), 1
                )
                if "description" in metadata:
                    self.assertEqual(
                        report["skipped_client_only_mods"][0]["classification"],
                        "CLIENT_ONLY",
                    )
                else:
                    # A dependency's serverSide=unsupported describes that
                    # dependency, not the containing mod's own environment.
                    self.assertEqual(
                        report["unknown_compatibility_files"][0]["classification"],
                        "UNKNOWN",
                    )

    def test_api_metadata_server_required_mod_is_installed(self):
        jar = write_zip(
            Path(tempfile.gettempdir()) / "server-required-mod-test.jar",
            {"META-INF/MANIFEST.MF": "valid"},
        )
        jar_bytes = jar.read_bytes()

        class DownloadSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=jar_bytes)
                return FakeResponse(
                    {
                        "data": {
                            "fileName": "dedicated-mod.jar",
                            "downloadUrl": "https://cdn.example/dedicated-mod.jar",
                            "serverSide": "required",
                        }
                    }
                )

        try:
            report = {}
            with tempfile.TemporaryDirectory() as temp:
                installed = resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp),
                    "test-key",
                    session=DownloadSession(None),
                    filter_report=report,
                )
                self.assertEqual(len(installed), 1)
            self.assertEqual(
                report["installed_mods"][0]["classification"], "SERVER_REQUIRED"
            )
        finally:
            jar.unlink(missing_ok=True)

    def test_resource_pack_is_installed_and_metadata_shader_is_skipped(self):
        resource_bytes = zip_bytes(
            {
                "pack.mcmeta": json.dumps(
                    {
                        "pack": {"pack_format": 15, "description": "verified pack"},
                    }
                ),
                "assets/minecraft/textures/block/test.png": b"texture",
            }
        )

        class ResourceSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=resource_bytes)
                return FakeResponse(
                    {
                        "data": {
                            "classId": 12,
                            "fileName": "Stay_True_1.20.zip",
                            "downloadUrl": "https://download.curseforge.com/assets.zip",
                            "fileLength": len(resource_bytes),
                            "hashes": [
                                {
                                    "algo": 1,
                                    "value": hashlib.sha1(resource_bytes).hexdigest(),
                                }
                            ],
                        }
                    }
                )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            report = {}
            result = resolve_curseforge_mods(
                manifest(files=[{"projectID": 123, "fileID": 456}]),
                root / "mods",
                "test-key",
                session=ResourceSession(None),
                filter_report=report,
                resource_pack_library=root / "resource-pack-library",
            )
            self.assertEqual(result, [])
            installed = root / "resource-pack-library" / "Stay_True_1.20.zip"
            self.assertTrue(installed.is_file())
            self.assertEqual(
                report["installed_resource_packs"][0]["filename"],
                "Stay_True_1.20.zip",
            )
            self.assertEqual(
                report["installed_resource_packs"][0]["sha1"],
                hashlib.sha1(resource_bytes).hexdigest(),
            )

        with tempfile.TemporaryDirectory() as temp:
            session = FakeSession(
                FakeResponse(
                    {
                        "data": {
                            "classId": 6552,
                            "fileName": "visuals.zip",
                            "downloadUrl": "https://download.curseforge.com/visuals.zip",
                        }
                    }
                )
            )
            report = {}
            result = resolve_curseforge_mods(
                manifest(files=[{"projectID": 123, "fileID": 456}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
            self.assertEqual(result, [])
            self.assertEqual(len(session.calls), 1)
            self.assertEqual(
                report["skipped_shader_packs"][0]["filename"], "visuals.zip"
            )

    def test_shader_archive_contents_are_detected_without_resource_pack_metadata(self):
        shader_bytes = zip_bytes(
            {
                "shaders/shaders.properties": "shaderPack.name=sample",
                "shaders/program/test.fsh": "void main() {}",
            }
        )

        class ShaderSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=shader_bytes)
                return FakeResponse(
                    {
                        "data": {
                            "classId": 6,
                            "fileName": "Sildur_s Enhanced Default v1.16 Fast.zip",
                            "downloadUrl": "https://download.curseforge.com/visuals.zip",
                            "serverSide": "unsupported",
                        }
                    }
                )

        with tempfile.TemporaryDirectory() as temp:
            report = {}
            result = resolve_curseforge_mods(
                manifest(files=[{"projectID": 123, "fileID": 456}]),
                Path(temp) / "mods",
                "test-key",
                session=ShaderSession(None),
                filter_report=report,
            )
            self.assertEqual(result, [])
            self.assertEqual(
                report["skipped_shader_packs"][0]["filename"],
                "Sildur_s Enhanced Default v1.16 Fast.zip",
            )
            self.assertEqual(report["failed_mods"], [])

    def test_curseforge_zip_with_java_archive_contents_is_installed_as_mod(self):
        java_archive = zip_bytes(
            {
                "META-INF/MANIFEST.MF": "Manifest-Version: 1.0",
                "META-INF/mods.toml": 'modLoader="javafml"',
                "com/example/ExampleMod.class": b"\xca\xfe\xba\xbe",
            }
        )

        class JavaArchiveSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=java_archive)
                return FakeResponse(
                    {
                        "data": {
                            "classId": 6,
                            "fileName": "synthetic-mod-container.zip",
                            "downloadUrl": "https://download.curseforge.com/synthetic-mod.zip",
                            "serverSide": "required",
                            "fileLength": len(java_archive),
                            "hashes": [
                                {
                                    "algo": 1,
                                    "value": hashlib.sha1(java_archive).hexdigest(),
                                }
                            ],
                        }
                    }
                )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            report = {}
            installed = resolve_curseforge_mods(
                manifest(files=[{"projectID": 123, "fileID": 456}]),
                root / "mods",
                "test-key",
                session=JavaArchiveSession(None),
                filter_report=report,
            )
            self.assertEqual(
                [path.name for path in installed],
                ["synthetic-mod-container.jar"],
            )
            self.assertTrue((root / "mods" / "synthetic-mod-container.jar").is_file())
            self.assertEqual(
                report["installed_mods"][0]["classification"], "SERVER_REQUIRED"
            )
            self.assertNotIn(
                "synthetic-mod-container.zip",
                [path.name for path in (root / "mods").iterdir()],
            )

    def test_unknown_zip_is_retained_for_review_and_blocks_completion(self):
        unknown_bytes = zip_bytes({"README.txt": "not a resource pack or Java archive"})

        class UnknownSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=unknown_bytes)
                return FakeResponse(
                    {
                        "data": {
                            "classId": 6,
                            "fileName": "unknown-asset.zip",
                            "downloadUrl": "https://download.curseforge.com/unknown.zip",
                            "serverSide": "required",
                            "fileLength": len(unknown_bytes),
                        }
                    }
                )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            report = {}
            with self.assertRaises(MissingModDownloads) as error:
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 789, "fileID": 1011}]),
                    root / "mods",
                    "test-key",
                    session=UnknownSession(None),
                    filter_report=report,
                    pending_asset_directory=root / "pending-assets",
                )
            retained = root / "pending-assets" / "unknown-asset.zip"
            self.assertTrue(retained.is_file())
            self.assertTrue(
                (root / "pending-assets" / "mod_filter_report.json").is_file()
            )
            self.assertEqual(report["pending_assets"][0]["path"], str(retained))
            self.assertEqual(report["failed_mods"], [])
            self.assertIn("retained for review", str(error.exception))

    def test_curseforge_zip_manager_result_is_canonicalized_after_validation(self):
        contents = zip_bytes({"README.txt": "verified archive"})
        generated_name = (
            "0cf79028b69b49189dd1c510ee223bc9-" "827f716d99654f22b7fc840be400d92a.zip"
        )

        class GeneratedNameManager:
            def download_http(self, request, session=None):
                result = Path(request.destination) / generated_name
                result.write_bytes(contents)
                return result

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            temporary, result = _download_curseforge_zip(
                FakeSession(None),
                "https://download.curseforge.com/generated.zip",
                "authoritative-file.zip",
                72,
                95,
                "1.20.1",
                hashlib.sha1(contents).hexdigest(),
                "",
                len(contents),
                root / "mods",
                GeneratedNameManager(),
                "CurseForge API",
            )
            try:
                self.assertEqual(result.name, "authoritative-file.zip")
                self.assertEqual(result.read_bytes(), contents)
                self.assertEqual(len(list(Path(temporary.name).iterdir())), 1)
            finally:
                temporary.cleanup()

    def test_generated_uuid_downloads_for_verified_curseforge_files_use_metadata_filenames(
        self,
    ):
        jar_bytes = zip_bytes(
            {
                "META-INF/MANIFEST.MF": "Manifest-Version: 1.0",
                "com/example/Mod.class": b"\xca\xfe\xba\xbe",
            }
        )
        expected = (
            (79616, 7092533, "decocraft-3.0.4-1.20.1-slim.jar"),
            (1700252, 9307455, "Power Generators-1.0.1-1.20.1-forge.jar"),
            (1600514, 9307053, "create_quarry-1.20.1-1.1.0.jar"),
            (1303234, 6748857, "deadout_medical-1.0.1-forge-1.20.1.jar"),
        )

        filenames_by_id = {
            file_id: filename for _project_id, file_id, filename in expected
        }

        class MetadataSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                file_id = int(url.rsplit("/", 1)[-1])
                return FakeResponse(
                    {
                        "data": {
                            "fileName": filenames_by_id[file_id],
                            "downloadUrl": None,
                            "serverSide": "required",
                            "fileLength": len(jar_bytes),
                            "hashes": [
                                {
                                    "algo": 1,
                                    "value": hashlib.sha1(jar_bytes).hexdigest(),
                                },
                                {
                                    "algorithm": "sha256",
                                    "value": hashlib.sha256(jar_bytes).hexdigest(),
                                },
                            ],
                        }
                    }
                )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            requests_seen = []

            def fake_capture(
                request, _job, temp_directory, commit, _selection, _timeout, _emit
            ):
                requests_seen.append(request)
                temp_directory.mkdir(parents=True, exist_ok=True)
                actual = (
                    "0cf79028b69b49189dd1c510ee223bc9-"
                    "827f716d99654f22b7fc840be400d92a.jar"
                )
                staged = temp_directory / actual
                staged.write_bytes(jar_bytes)
                validate_download(staged, request, actual)
                return commit(staged)

            browser = DownloadManager(
                root / "Downloads",
                browser_capture=fake_capture,
                retries=0,
            )
            report = {}
            try:
                with patch(
                    "installer.download_manager.playwright_status",
                    return_value=(True, "ready"),
                ):
                    installed = resolve_curseforge_mods(
                        manifest(
                            files=[
                                {"projectID": project_id, "fileID": file_id}
                                for project_id, file_id, _filename in expected
                            ]
                        ),
                        root / "mods",
                        "test-key",
                        session=MetadataSession(None),
                        filter_report=report,
                        download_manager=browser,
                    )
            finally:
                browser.close()
            self.assertEqual(
                [path.name for path in installed],
                [filename for _project_id, _file_id, filename in expected],
            )
            self.assertEqual(len(requests_seen), 4)
            self.assertTrue(
                all(request.allow_generated_filename for request in requests_seen)
            )
            self.assertTrue(all(request.expected_sha1 for request in requests_seen))
            self.assertTrue(all(request.expected_sha256 for request in requests_seen))
            self.assertEqual(
                [request.url for request in requests_seen],
                [
                    "https://www.curseforge.com/minecraft/mc-mods/decocraft/files/7092533",
                    "https://www.curseforge.com/minecraft/mc-mods/power-generators/files/9307455",
                    "https://www.curseforge.com/minecraft/mc-mods/create-quarry/files/9307053",
                    "https://www.curseforge.com/minecraft/mc-mods/deadout-medical-supplies/files/6748857",
                ],
            )
            for path in installed:
                self.assertEqual(path.read_bytes(), jar_bytes)

    def test_generic_include_override_is_rejected_for_strict_server_builds(self):
        jar = write_zip(
            Path(tempfile.gettempdir()) / "user-included-client-mod-test.jar",
            {"META-INF/MANIFEST.MF": "valid"},
        )
        jar_bytes = jar.read_bytes()

        class DownloadSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=jar_bytes)
                return FakeResponse(
                    {
                        "data": {
                            "fileName": "user-included.jar",
                            "downloadUrl": "https://cdn.example/user-included.jar",
                            "isClientSideOnly": True,
                        }
                    }
                )

        try:
            with tempfile.TemporaryDirectory() as temp:
                with self.assertRaisesRegex(
                    ValueError, "Unsupported mod compatibility override"
                ):
                    resolve_curseforge_mods(
                        manifest(files=[{"projectID": 123, "fileID": 456}]),
                        Path(temp),
                        "test-key",
                        session=DownloadSession(None),
                        compatibility_overrides={"123:456": "include"},
                    )
        finally:
            jar.unlink(missing_ok=True)

    def test_unknown_natures_compass_is_excluded_pending_review(self):
        jar = write_zip(
            Path(tempfile.gettempdir()) / "natures-compass-test.jar",
            {"META-INF/MANIFEST.MF": "valid"},
        )
        jar_bytes = jar.read_bytes()

        class DownloadSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=jar_bytes)
                return FakeResponse(
                    {
                        "data": {
                            "fileName": "NaturesCompass.jar",
                            "downloadUrl": "https://cdn.example/natures-compass.jar",
                        }
                    }
                )

        try:
            session = DownloadSession(None)
            report = {}
            with tempfile.TemporaryDirectory() as temp:
                with self.assertRaises(MissingModDownloads):
                    resolve_curseforge_mods(
                        manifest(files=[{"projectID": 123, "fileID": 456}]),
                        Path(temp),
                        "test-key",
                        session=session,
                        filter_report=report,
                    )
                review_dir = Path(temp) / "pending-compatibility-review"
                self.assertTrue(review_dir.is_dir())
                self.assertTrue(any(review_dir.glob("123-456-*.jar")))
            self.assertEqual(
                report["unknown_compatibility_files"][0]["classification"], "UNKNOWN"
            )
            self.assertEqual(
                report["unknown_compatibility_files"][0]["action"], "skipped"
            )

            session = DownloadSession(None)
            report = {}
            with tempfile.TemporaryDirectory() as temp:
                with self.assertRaises(MissingModDownloads):
                    resolve_curseforge_mods(
                        manifest(files=[{"projectID": 123, "fileID": 456}]),
                        Path(temp),
                        "test-key",
                        session=session,
                        unknown_mod_policy="exclude",
                        filter_report=report,
                    )
                self.assertTrue((Path(temp) / "pending-compatibility-review").is_dir())
            self.assertEqual(
                report["unknown_compatibility_files"][0]["action"], "skipped"
            )
        finally:
            jar.unlink(missing_ok=True)

    def test_unknown_manifest_selected_mod_is_excluded_by_strict_default(self):
        jar_bytes = zip_bytes({"META-INF/MANIFEST.MF": "unknown but valid"})

        class UnknownSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=jar_bytes)
                return FakeResponse(
                    {
                        "data": {
                            "fileName": "unknown-selected.jar",
                            "downloadUrl": "https://cdn.example/unknown-selected.jar",
                        }
                    }
                )

        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp),
                    "test-key",
                    session=UnknownSession(None),
                    unknown_mod_policy="include_with_warning",
                    filter_report=report,
                )
            self.assertTrue((Path(temp) / "pending-compatibility-review").is_dir())
        self.assertEqual(report["unknown_compatibility_files"][0]["action"], "skipped")
        self.assertEqual(report["unknown_compatibility_files"][0]["project_id"], 123)
        self.assertEqual(report["unknown_compatibility_files"][0]["file_id"], 456)
        self.assertEqual(report["summary"]["manifest_selected_mods_installed"], 0)
        self.assertEqual(report["summary"]["unknown_compatibility_mods_installed"], 0)
        self.assertEqual(report["summary"]["unknown_mods_awaiting_review"], 1)

    def test_unknown_selected_manifest_mod_without_download_url_is_skipped_for_review(
        self,
    ):
        class MetadataOnlySession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if url.endswith("/mods/123/files/456"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "unclassified.jar",
                                "downloadUrl": None,
                            }
                        }
                    )
                if url.endswith("/mods/123"):
                    return FakeResponse(
                        {
                            "data": {
                                "id": 123,
                                "name": "Unclassified Mod",
                                "slug": "unclassified",
                            }
                        }
                    )
                raise AssertionError(f"Unexpected request: {url}")

        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp),
                    "test-key",
                    session=MetadataOnlySession(None),
                    filter_report=report,
                )
            self.assertFalse((Path(temp) / "mods").exists())
        decision = report["mod_compatibility_decisions"][0]
        self.assertEqual(decision["mod_name"], "Unclassified Mod")
        self.assertEqual(decision["curseforge_project_id"], 123)
        self.assertEqual(decision["curseforge_file_id"], 456)
        self.assertEqual(decision["installation_decision"], "pending")
        self.assertEqual(report["summary"]["unknown_mods_awaiting_review"], 1)

    def test_legacy_ask_policy_cannot_approve_unknown_mod_for_installation(self):
        jar_bytes = zip_bytes({"META-INF/MANIFEST.MF": "unknown but valid"})

        class UnknownSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    return FakeResponse(content=jar_bytes)
                return FakeResponse(
                    {
                        "data": {
                            "fileName": "unknown-ask.jar",
                            "downloadUrl": "https://cdn.example/unknown-ask.jar",
                        }
                    }
                )

        decisions = []
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 321, "fileID": 654}]),
                    Path(temp),
                    "test-key",
                    session=UnknownSession(None),
                    unknown_mod_policy="ask",
                    unknown_required_dependency_callback=lambda details: decisions.append(
                        details
                    )
                    or True,
                    filter_report=report,
                )
        self.assertEqual(decisions, [])
        self.assertEqual(report["unknown_compatibility_files"][0]["action"], "skipped")

    def test_manifest_pinned_file_with_explicit_wrong_minecraft_or_loader_is_skipped(
        self,
    ):
        class IncompatibleSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return FakeResponse(
                    {
                        "data": {
                            "fileName": "wrong-target.jar",
                            "downloadUrl": "https://cdn.example/wrong-target.jar",
                            "gameVersions": ["1.19.4", "Forge"],
                            "modLoaderType": 1,
                        }
                    }
                )

        session = IncompatibleSession(None)
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 998, "fileID": 7766}]),
                    Path(temp),
                    "test-key",
                    session=session,
                    unknown_mod_policy="include_with_warning",
                    filter_report=report,
                )
        self.assertEqual(report["skipped_incompatible_files"][0]["project_id"], 998)
        self.assertEqual(report["skipped_incompatible_files"][0]["file_id"], 7766)
        self.assertFalse(any(kwargs.get("stream") for _, kwargs in session.calls))

    def test_unknown_required_dependency_can_be_approved_individually(self):
        parent_jar = zip_bytes({"META-INF/MANIFEST.MF": "parent"})
        dependency_jar = zip_bytes({"META-INF/MANIFEST.MF": "dependency"})

        class DependencySession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    content = dependency_jar if "dependency.jar" in url else parent_jar
                    return FakeResponse(content=content)
                if url.endswith("/mods/123/files/456"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "parent.jar",
                                "downloadUrl": "https://cdn.example/parent.jar",
                                "serverSide": "required",
                                "dependencies": [
                                    {"modId": 789, "fileId": 987, "relationType": 3}
                                ],
                            }
                        }
                    )
                if url.endswith("/mods/789/files/987"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "dependency.jar",
                                "downloadUrl": "https://cdn.example/dependency.jar",
                            }
                        }
                    )
                if url.endswith("/mods/789"):
                    return FakeResponse(
                        {"data": {"id": 789, "name": "Required Library"}}
                    )
                raise AssertionError(f"Unexpected request: {url}")

        decisions = []
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp),
                    "test-key",
                    session=DependencySession(None),
                    unknown_mod_policy="exclude",
                    unknown_required_dependency_callback=lambda dependency: decisions.append(
                        dependency
                    )
                    or True,
                    filter_report=report,
                )
            self.assertFalse((Path(temp) / "dependency.jar").exists())
        self.assertEqual(decisions, [])
        self.assertTrue(
            any(
                item["project_id"] == 789 and item["status"] == "unresolved"
                for item in report["dependency_issues"]
            )
        )
        self.assertTrue(
            any(
                item["filename"] == "dependency.jar" and item["action"] == "skipped"
                for item in report["unknown_compatibility_files"]
            )
        )

    def test_power_grid_required_architectury_and_create_dependencies_install_matching_forge_files(
        self,
    ):
        parent_jar = zip_bytes({"META-INF/mods.toml": """
modLoader="javafml"
loaderVersion="[47,)"
license="Apache-2.0"
[[mods]]
modId="powergrid"
version="0.6.2"
displayName="Create: Power Grid"
[[dependencies.powergrid]]
modId="minecraft"
mandatory=true
versionRange="[1.20.1,)"
side="BOTH"
[[dependencies.powergrid]]
modId="architectury"
mandatory=true
versionRange="[9.2.14,)"
side="BOTH"
[[dependencies.powergrid]]
modId="create"
mandatory=true
versionRange="[6.0.7,6.1.0)"
side="BOTH"
"""})
        architectury_jar = zip_bytes({"META-INF/mods.toml": """
modLoader="javafml"
loaderVersion="[47,)"
license="LGPL-3.0"
[[mods]]
modId="architectury"
version="9.2.14"
displayName="Architectury"
"""})
        create_jar = zip_bytes({"META-INF/mods.toml": """
modLoader="javafml"
loaderVersion="[47,)"
license="Custom"
[[mods]]
modId="create"
version="6.0.8"
displayName="Create"
"""})

        class PowerGridDependencySession(FakeSession):
            files = {
                419699: [
                    {
                        "id": 5137938,
                        "fileName": "architectury-9.2.14-forge.jar",
                        "displayName": "Forge 1.20(.1) v9.2.14",
                        "gameVersions": ["1.20.1", "Forge"],
                        "modLoaderType": 1,
                        "downloadUrl": "https://cdn.example/architectury-9.2.14-forge.jar",
                    },
                    {
                        "id": 5130000,
                        "fileName": "architectury-9.2.13-forge.jar",
                        "displayName": "Forge 1.20(.1) v9.2.13",
                        "gameVersions": ["1.20.1", "Forge"],
                        "modLoaderType": 1,
                        "downloadUrl": "https://cdn.example/architectury-9.2.13-forge.jar",
                    },
                ],
                328085: [
                    {
                        "id": 7178761,
                        "fileName": "create-1.20.1-6.0.8.jar",
                        "displayName": "Create 6.0.8 for mc1.20.1",
                        "gameVersions": ["1.20.1", "Forge", "NeoForge"],
                        "modLoaderType": 1,
                        "downloadUrl": "https://cdn.example/create-1.20.1-6.0.8.jar",
                    },
                    {
                        "id": 7180000,
                        "fileName": "create-1.20.1-6.1.0.jar",
                        "displayName": "Create 6.1.0 for mc1.20.1",
                        "gameVersions": ["1.20.1", "Forge"],
                        "modLoaderType": 1,
                        "downloadUrl": "https://cdn.example/create-1.20.1-6.1.0.jar",
                    },
                ],
            }

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    if "architectury-" in url:
                        return FakeResponse(content=architectury_jar)
                    if "create-" in url:
                        return FakeResponse(content=create_jar)
                    return FakeResponse(content=parent_jar)
                if url.endswith("/mods/1321420/files/8880703"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "powergrid-mc1.20.1-0.6.2.jar",
                                "displayName": "Power Grid 0.6.2",
                                "downloadUrl": "https://cdn.example/powergrid.jar",
                                "clientSide": "required",
                                "serverSide": "required",
                                "dependencies": [
                                    {"modId": 419699, "relationType": 3},
                                    {"modId": 328085, "relationType": 3},
                                ],
                            }
                        }
                    )
                if url.endswith("/mods/419699"):
                    return FakeResponse(
                        {
                            "data": {
                                "id": 419699,
                                "slug": "architectury-api",
                                "name": "Architectury API",
                                "environment": "Client & Server",
                            }
                        }
                    )
                if url.endswith("/mods/328085"):
                    return FakeResponse(
                        {
                            "data": {
                                "id": 328085,
                                "slug": "create",
                                "name": "Create",
                                "environment": "Not Set",
                            }
                        }
                    )
                for project_id in (419699, 328085):
                    if url.endswith(f"/mods/{project_id}/files"):
                        return FakeResponse({"data": self.files[project_id]})
                if url.endswith("/mods/419699/files/5137938"):
                    return FakeResponse({"data": self.files[419699][0]})
                if url.endswith("/mods/328085/files/7178761"):
                    return FakeResponse({"data": self.files[328085][0]})
                raise AssertionError(f"Unexpected request: {url}")

        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest(files=[{"projectID": 1321420, "fileID": 8880703}]),
                Path(temp),
                "test-key",
                session=PowerGridDependencySession(None),
                filter_report=report,
                expected_minecraft_version="1.20.1",
                expected_loader_id="forge-47.4.28",
            )
            names = {path.name for path in installed}
            self.assertIn("architectury-9.2.14-forge.jar", names)
            self.assertIn("create-1.20.1-6.0.8.jar", names)
            self.assertNotIn("architectury-9.2.13-forge.jar", names)
            self.assertNotIn("create-1.20.1-6.1.0.jar", names)
        installed_dependencies = {
            (item.get("project_id"), item.get("file_id"))
            for item in report.get("installed_mods", [])
        }
        self.assertIn((419699, 5137938), installed_dependencies)
        self.assertIn((328085, 7178761), installed_dependencies)
        self.assertEqual(report["summary"]["unresolved_required_dependencies"], 0)
        decisions = report["mod_compatibility_decisions"]
        self.assertTrue(
            any(
                item.get("project_id") == 419699
                and item.get("classification") == "BOTH_SIDES"
                for item in decisions
            )
        )
        self.assertTrue(
            any(
                item.get("project_id") == 328085
                and item.get("classification") == "BOTH_SIDES"
                for item in decisions
            )
        )

    def test_create_dependency_file_selection_respects_declared_version_range(self):
        from installer.server_installer import _find_compatible_curseforge_file

        class FileListSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return FakeResponse(
                    {
                        "data": [
                            {
                                "id": 7178761,
                                "fileName": "create-1.20.1-6.0.8.jar",
                                "gameVersions": ["1.20.1", "Forge"],
                                "modLoaderType": 1,
                            },
                            {
                                "id": 7180000,
                                "fileName": "create-1.20.1-6.1.0.jar",
                                "gameVersions": ["1.20.1", "Forge"],
                                "modLoaderType": 1,
                            },
                        ]
                    }
                )

        candidate, _ = _find_compatible_curseforge_file(
            FileListSession(None),
            328085,
            "test-key",
            "1.20.1",
            "forge-47.4.28",
            required_version_ranges=["[6.0.7,6.1.0)"],
        )
        self.assertEqual(candidate["id"], 7178761)

    def test_architectury_project_environment_is_positive_both_sides_evidence(self):
        from installer.server_installer import _classify_curseforge_metadata

        classification, reason = _classify_curseforge_metadata(
            {
                "id": 419699,
                "environment": "Client & Server",
            }
        )
        self.assertEqual(classification, "BOTH_SIDES")
        self.assertIn("both sides", reason.casefold())

    def test_unknown_required_dependency_is_unresolved_by_default(self):
        parent_jar = zip_bytes({"META-INF/MANIFEST.MF": "parent"})
        dependency_jar = zip_bytes({"META-INF/MANIFEST.MF": "dependency"})

        class DependencySession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if kwargs.get("stream"):
                    content = dependency_jar if "dependency.jar" in url else parent_jar
                    return FakeResponse(content=content)
                if url.endswith("/mods/123/files/456"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "parent.jar",
                                "downloadUrl": "https://cdn.example/parent.jar",
                                "serverSide": "required",
                                "dependencies": [
                                    {"modId": 789, "fileId": 987, "relationType": 3}
                                ],
                            }
                        }
                    )
                if url.endswith("/mods/789/files/987"):
                    return FakeResponse(
                        {
                            "data": {
                                "fileName": "dependency.jar",
                                "downloadUrl": "https://cdn.example/dependency.jar",
                            }
                        }
                    )
                if url.endswith("/mods/789"):
                    return FakeResponse(
                        {"data": {"id": 789, "name": "Required Library"}}
                    )
                raise AssertionError(f"Unexpected request: {url}")

        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp),
                    "test-key",
                    session=DependencySession(None),
                    unknown_mod_policy="include_with_warning",
                    filter_report=report,
                )
            self.assertFalse((Path(temp) / "dependency.jar").exists())
        self.assertTrue(
            any(
                item.get("project_id") == 789 and item.get("action") == "skipped"
                for item in report["unknown_compatibility_files"]
            )
        )
        self.assertEqual(report["summary"]["required_dependencies_installed"], 0)
        self.assertEqual(report["summary"]["unknown_compatibility_mods_installed"], 0)
        self.assertGreaterEqual(
            report["summary"]["unresolved_required_dependencies"], 1
        )

    def test_loader_metadata_filters_client_mod_and_retains_both_sides_mod(self):
        for environment, expected_classification, should_install, policy in (
            ("client", "CLIENT_ONLY", False, "include"),
            ("*", "BOTH_SIDES", True, "include"),
            ("server", "SERVER_REQUIRED", True, "exclude"),
        ):
            with self.subTest(
                environment=environment
            ), tempfile.TemporaryDirectory() as temp:
                jar = write_zip(
                    Path(temp) / "download.jar",
                    {
                        "fabric.mod.json": json.dumps(
                            {"id": "testmod", "environment": environment}
                        )
                    },
                )
                jar_bytes = jar.read_bytes()

                class DownloadSession(FakeSession):
                    def get(self, url, **kwargs):
                        self.calls.append((url, kwargs))
                        if kwargs.get("stream"):
                            return FakeResponse(content=jar_bytes)
                        return FakeResponse(
                            {
                                "data": {
                                    "fileName": f"{environment.strip('*') or 'both'}.jar",
                                    "downloadUrl": "https://cdn.example/testmod.jar",
                                }
                            }
                        )

                report = {}
                installed = resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp) / "mods",
                    "test-key",
                    session=DownloadSession(None),
                    unknown_mod_policy=policy,
                    filter_report=report,
                )
                if should_install:
                    self.assertEqual(len(installed), 1)
                    self.assertEqual(
                        report["installed_mods"][0]["classification"],
                        expected_classification,
                    )
                else:
                    self.assertEqual(installed, [])
                    self.assertEqual(list((Path(temp) / "mods").iterdir()), [])
                    self.assertEqual(
                        report["skipped_client_only_mods"][0]["classification"],
                        expected_classification,
                    )

    def test_user_compatibility_override_excludes_individual_mod(self):
        session = FakeSession(
            FakeResponse(
                {
                    "data": {
                        "fileName": "server-mod.jar",
                        "downloadUrl": "https://cdn.example/server-mod.jar",
                        "serverSide": "required",
                    }
                }
            )
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            result = resolve_curseforge_mods(
                manifest(files=[{"projectID": 123, "fileID": 456}]),
                Path(temp),
                "test-key",
                session=session,
                compatibility_overrides={"123:456": "exclude"},
                filter_report=report,
            )
            self.assertEqual(result, [])
            self.assertEqual(list(Path(temp).iterdir()), [])
        self.assertEqual(report["skipped_user_excluded_mods"][0]["action"], "skipped")

    def test_override_assets_and_client_configuration_are_reported_and_filtered(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            resource_zip = write_zip(
                root / "resource-pack.zip",
                {
                    "pack.mcmeta": '{"pack":{"pack_format":15,"description":"test"}}',
                },
            )
            shader_zip = write_zip(
                root / "shader-pack.zip",
                {
                    "shaders/example.fsh": "void main() {}",
                },
            )
            archive = write_zip(
                root / "assets.zip",
                {
                    "manifest.json": json.dumps(manifest()),
                    "overrides/resourcepacks/texture-pack.zip": "resource",
                    "overrides/shaderpacks/shader-pack.zip": "shader",
                    "overrides/imported-textures.zip": resource_zip.read_bytes(),
                    "overrides/imported-shaders.zip": shader_zip.read_bytes(),
                    "overrides/config/client/video.json": '{"quality":"high"}',
                    "overrides/config/server.toml": "dedicated=true",
                    "overrides/mods/client-helper.jar": write_zip(
                        root / "client-helper.jar",
                        {"fabric.mod.json": json.dumps({"environment": "client"})},
                    ).read_bytes(),
                    "overrides/mods/both-sides.jar": write_zip(
                        root / "both-sides.jar",
                        {
                            "mcmod.info": json.dumps(
                                [
                                    {
                                        "modid": "both_sides_legacy",
                                        "name": "Both Sides Legacy",
                                        "modSide": "both",
                                    }
                                ]
                            )
                        },
                    ).read_bytes(),
                },
            )
            inspection = inspect_server_pack(archive)
            staging = root / "staging"
            staging.mkdir()
            report = {}

            _install_overrides(
                archive,
                inspection,
                staging,
                filter_report=report,
                unknown_mod_policy="include",
            )

            self.assertTrue((staging / "config" / "server.toml").is_file())
            self.assertFalse((staging / "config" / "client" / "video.json").exists())
            self.assertFalse((staging / "resourcepacks").exists())
            self.assertFalse((staging / "shaderpacks").exists())
            self.assertFalse((staging / "imported-textures.zip").exists())
            self.assertFalse((staging / "imported-shaders.zip").exists())
            self.assertFalse((staging / "mods" / "client-helper.jar").exists())
            self.assertTrue((staging / "mods" / "both-sides.jar").is_file())
            self.assertEqual(len(report["skipped_resource_packs"]), 2)
            self.assertEqual(len(report["skipped_shader_packs"]), 2)
            self.assertEqual(len(report["skipped_client_files"]), 1)
            self.assertIn(
                "mods/both-sides.jar",
                [item["filename"] for item in report["installed_mods"]],
            )
            with zipfile.ZipFile(archive) as original:
                self.assertIn(
                    "overrides/resourcepacks/texture-pack.zip", original.namelist()
                )
                self.assertIn("overrides/mods/client-helper.jar", original.namelist())

    def test_prebuilt_pack_filters_assets_and_loader_marked_client_mods(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client_mod = write_zip(
                root / "client.jar",
                {"fabric.mod.json": json.dumps({"environment": "client"})},
            )
            server_mod = write_zip(
                root / "server.jar",
                {"fabric.mod.json": json.dumps({"environment": "server"})},
            )
            unknown_mod = write_zip(
                root / "unknown.jar", {"META-INF/MANIFEST.MF": "valid"}
            )
            archive = write_zip(
                root / "prebuilt.zip",
                {
                    "server/run.bat": "@echo off",
                    "server/resourcepacks/texture.zip": b"resource",
                    "server/mods/client.jar": client_mod.read_bytes(),
                    "server/mods/server.jar": server_mod.read_bytes(),
                    "server/mods/unknown.jar": unknown_mod.read_bytes(),
                },
            )
            report = {}
            destination = root / "installed"

            extract_prebuilt_server_pack(
                archive,
                destination,
                unknown_mod_policy="exclude",
                filter_report=report,
            )

            self.assertTrue((destination / "server" / "run.bat").is_file())
            self.assertFalse((destination / "server" / "resourcepacks").exists())
            self.assertFalse((destination / "server" / "mods" / "client.jar").exists())
            self.assertTrue((destination / "server" / "mods" / "server.jar").is_file())
            self.assertFalse((destination / "server" / "mods" / "unknown.jar").exists())
            self.assertEqual(len(report["skipped_resource_packs"]), 1)
            self.assertEqual(len(report["skipped_client_only_mods"]), 1)
            self.assertEqual(
                report["installed_mods"][0]["classification"], "SERVER_REQUIRED"
            )
            self.assertEqual(
                report["unknown_compatibility_files"][0]["action"], "skipped"
            )
            self.assertIn("generated_at", report)

    def test_api_null_url_uses_manual_callback_and_preserves_file_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manual_jar = write_zip(
                root / "decocraft.jar",
                {"META-INF/MANIFEST.MF": "manual file"},
            )
            session = FakeSession(
                FakeResponse(
                    {
                        "data": {
                            "fileName": "decocraft.jar",
                            "downloadUrl": None,
                        }
                    }
                )
            )
            callback = Mock(return_value=manual_jar)

            report = {}
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 79616, "fileID": 7092533}]),
                    root / "mods",
                    "test-key",
                    session=session,
                    manual_download_callback=callback,
                    filter_report=report,
                )

            callback.assert_called_once_with(
                79616,
                7092533,
                "decocraft.jar",
                "https://www.curseforge.com/minecraft/mc-mods/decocraft/files/7092533",
            )
            self.assertFalse((root / "mods" / "decocraft.jar").exists())
            review_archive = (
                root / "pending-compatibility-review" / "79616-7092533-decocraft.jar"
            )
            self.assertTrue(review_archive.is_file())
            self.assertEqual(
                report["unknown_compatibility_files"][0]["action"], "skipped"
            )

    def test_multiple_missing_files_are_reported_after_each_fallback_attempt(self):
        session = FakeSession(
            FakeResponse(
                {
                    "data": {
                        "fileName": "expected.jar",
                        "downloadUrl": None,
                    }
                }
            )
        )
        callback = Mock(side_effect=InterruptedError("download cancelled"))
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads) as error:
                resolve_curseforge_mods(
                    manifest(
                        files=[
                            {"projectID": 1700252, "fileID": 9307455},
                            {"projectID": 1600514, "fileID": 9307053},
                        ]
                    ),
                    Path(temp),
                    "test-key",
                    session=session,
                    manual_download_callback=callback,
                )
        self.assertEqual(callback.call_count, 2)
        self.assertIn("1700252, file 9307455", str(error.exception))
        self.assertIn("1600514, file 9307053", str(error.exception))
        self.assertIn("download cancelled", str(error.exception))

    def test_incorrect_filename_and_invalid_manual_jar_are_not_installed(self):
        for manual_name, manual_content, expected_message in (
            (
                "wrong-version.jar",
                {"META-INF/MANIFEST.MF": "valid"},
                "does not match expected",
            ),
            ("expected.jar", None, "Invalid or incomplete JAR"),
        ):
            with self.subTest(
                manual_name=manual_name
            ), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                manual_path = root / manual_name
                if manual_content is None:
                    manual_path.write_bytes(b"not a jar")
                else:
                    write_zip(manual_path, manual_content)
                session = FakeSession(
                    FakeResponse(
                        {
                            "data": {
                                "fileName": "expected.jar",
                                "downloadUrl": None,
                            }
                        }
                    )
                )
                with self.assertRaises(MissingModDownloads) as error:
                    resolve_curseforge_mods(
                        manifest(files=[{"projectID": 1, "fileID": 2}]),
                        root / "mods",
                        "test-key",
                        session=session,
                        manual_download_callback=lambda *_args: manual_path,
                        verified_file_pages={
                            "1:2": "https://www.curseforge.com/minecraft/mc-mods/example-mod/files/2"
                        },
                    )
                self.assertIn(expected_message, str(error.exception))
                self.assertEqual(list((root / "mods").iterdir()), [])

    def test_unknown_project_uses_slug_from_curseforge_project_metadata(self):
        class SequenceSession(FakeSession):
            def __init__(self):
                super().__init__(None)
                self.responses = [
                    FakeResponse(
                        {"data": {"fileName": "verified-mod.jar", "downloadUrl": None}}
                    ),
                    FakeResponse({"data": {"slug": "verified-mod"}}),
                ]

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return self.responses.pop(0)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manual_jar = write_zip(
                root / "verified-mod.jar",
                {"META-INF/MANIFEST.MF": "valid"},
            )
            session = SequenceSession()
            callback = Mock(return_value=manual_jar)

            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    root / "mods",
                    "test-key",
                    session=session,
                    manual_download_callback=callback,
                )

        self.assertEqual(
            callback.call_args.args[3],
            "https://www.curseforge.com/minecraft/mc-mods/verified-mod/files/456",
        )
        self.assertEqual(
            session.calls[1][0],
            "https://api.curseforge.com/v1/mods/123",
        )

    def test_project_metadata_authentication_failure_does_not_open_browser(self):
        class SequenceSession(FakeSession):
            def __init__(self):
                super().__init__(None)
                self.responses = [
                    FakeResponse(
                        {"data": {"fileName": "unknown.jar", "downloadUrl": None}}
                    ),
                    FakeResponse(status=403),
                ]

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return self.responses.pop(0)

        callback = Mock()
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError, "rejected the API key"):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp),
                    "test-key",
                    session=SequenceSession(),
                    manual_download_callback=callback,
                )
        callback.assert_not_called()

    def test_configured_verified_file_page_is_used_for_manual_fallback(self):
        session = FakeSession(
            FakeResponse(
                {
                    "data": {
                        "fileName": "configured-mod.jar",
                        "downloadUrl": None,
                    }
                }
            )
        )
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads) as error:
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 123, "fileID": 456}]),
                    Path(temp),
                    "test-key",
                    session=session,
                    verified_file_pages={
                        "123:456": "https://www.curseforge.com/minecraft/mc-mods/configured-mod/files/456"
                    },
                )
        self.assertIn(
            "https://www.curseforge.com/minecraft/mc-mods/configured-mod/files/456",
            str(error.exception),
        )

    def test_configured_official_direct_url_is_used_when_api_url_is_null(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jar = write_zip(root / "payload.jar", {"META-INF/MANIFEST.MF": "valid"})
            jar_bytes = jar.read_bytes()

            class SequenceSession(FakeSession):
                def __init__(self):
                    super().__init__(None)
                    self.responses = [
                        FakeResponse(
                            {
                                "data": {
                                    "fileName": "power-generators.jar",
                                    "downloadUrl": None,
                                    "serverSide": "required",
                                }
                            }
                        ),
                        FakeResponse(content=jar_bytes),
                    ]

                def get(self, url, **kwargs):
                    self.calls.append((url, kwargs))
                    return self.responses.pop(0)

            session = SequenceSession()
            result = resolve_curseforge_mods(
                manifest(files=[{"projectID": 1700252, "fileID": 9307455}]),
                root / "mods",
                "test-key",
                session=session,
                direct_download_urls={
                    "1700252:9307455": "https://edge.forgecdn.net/files/power-generators.jar"
                },
            )

            self.assertEqual(result[0].name, "power-generators.jar")
            self.assertEqual(
                session.calls[1][0],
                "https://edge.forgecdn.net/files/power-generators.jar",
            )

    def test_api_authentication_failures_do_not_fall_back_around_access_controls(self):
        session = FakeSession(FakeResponse(status=403))
        callback = Mock()
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError, "rejected the API key"):
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 1, "fileID": 2}]),
                    Path(temp),
                    "test-key",
                    session=session,
                    manual_download_callback=callback,
                )
        callback.assert_not_called()

    def test_configured_direct_url_must_be_official_https(self):
        session = FakeSession(
            FakeResponse(
                {
                    "data": {
                        "fileName": "mod.jar",
                        "downloadUrl": None,
                    }
                }
            )
        )
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads) as error:
                resolve_curseforge_mods(
                    manifest(files=[{"projectID": 1, "fileID": 2}]),
                    Path(temp),
                    "test-key",
                    session=session,
                    direct_download_urls={"1:2": "http://example.test/mod.jar"},
                )
        self.assertIn("official HTTPS", str(error.exception))
        self.assertIn("needs manual download", str(error.exception))

    def test_duplicate_filenames_do_not_overwrite_different_mod_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = write_zip(root / "first.jar", {"META-INF/MANIFEST.MF": "first"})
            second = write_zip(root / "second.jar", {"META-INF/MANIFEST.MF": "second"})

            class SequenceSession(FakeSession):
                def __init__(self):
                    super().__init__(None)
                    self.responses = [
                        FakeResponse(
                            {
                                "data": {
                                    "fileName": "same.jar",
                                    "downloadUrl": "https://cdn.test/1",
                                    "serverSide": "required",
                                }
                            }
                        ),
                        FakeResponse(content=first.read_bytes()),
                        FakeResponse(
                            {
                                "data": {
                                    "fileName": "same.jar",
                                    "downloadUrl": "https://cdn.test/2",
                                    "serverSide": "required",
                                }
                            }
                        ),
                        FakeResponse(content=second.read_bytes()),
                    ]

                def get(self, url, **kwargs):
                    self.calls.append((url, kwargs))
                    return self.responses.pop(0)

            result = resolve_curseforge_mods(
                manifest(
                    files=[
                        {"projectID": 11, "fileID": 21},
                        {"projectID": 12, "fileID": 22},
                    ]
                ),
                root / "mods",
                "test-key",
                session=SequenceSession(),
            )

            self.assertEqual(
                [path.name for path in result], ["same.jar", "12-22-same.jar"]
            )
            self.assertNotEqual(result[0].read_bytes(), result[1].read_bytes())

    def test_curseforge_downloads_are_hash_checked_and_api_key_is_only_a_header(self):
        jar_bytes = b"PK\x03\x04minimal"
        # A valid JAR is a ZIP, so produce a small ZIP byte string for the download.
        with tempfile.TemporaryDirectory() as temp:
            jar = Path(temp) / "payload.jar"
            write_zip(jar, {"META-INF/MANIFEST.MF": "Manifest-Version: 1.0"})
            jar_bytes = jar.read_bytes()
            digest = hashlib.sha1(jar_bytes).hexdigest()

            class SequenceSession(FakeSession):
                def __init__(self):
                    super().__init__(None)
                    self.responses = [
                        FakeResponse(
                            {
                                "data": {
                                    "fileName": "example.jar",
                                    "downloadUrl": "https://download.example/mod.jar",
                                    "serverSide": "required",
                                    "hashes": [{"algo": 1, "value": digest}],
                                }
                            }
                        ),
                        FakeResponse(content=jar_bytes),
                    ]

                def get(self, url, **kwargs):
                    self.calls.append((url, kwargs))
                    return self.responses.pop(0)

            session = SequenceSession()
            result = resolve_curseforge_mods(
                manifest(files=[{"projectID": 12, "fileID": 34}]),
                Path(temp) / "mods",
                "secret-api-key",
                session=session,
            )

            self.assertEqual(result[0].name, "example.jar")
            self.assertEqual(result[0].read_bytes(), jar_bytes)
            self.assertEqual(
                session.calls[0][1]["headers"]["x-api-key"], "secret-api-key"
            )
            self.assertNotIn("secret-api-key", session.calls[0][0])

    def test_install_builds_in_staging_and_preserves_existing_world_and_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = write_zip(
                root / "export.zip",
                {
                    "manifest.json": json.dumps(manifest()),
                    "overrides/config/new-server.toml": "new=true",
                },
            )
            destination = root / "server"
            (destination / "world").mkdir(parents=True)
            (destination / "world" / "level.dat").write_bytes(b"world")
            (destination / "config").mkdir()
            (destination / "config" / "existing.toml").write_text("keep=true")
            (destination / "resource-pack-library").mkdir()
            (destination / "resource-pack-library" / "existing-pack.zip").write_bytes(
                b"preserve resource-pack library"
            )
            with patch("installer.server_installer.resolve_curseforge_mods"), patch(
                "installer.server_installer.install_forge",
                side_effect=lambda server_dir, *_args: (
                    (server_dir / "run.bat").write_text("@echo off") and server_dir
                ),
            ):
                installed = install_curseforge_server_pack(
                    archive,
                    destination,
                    "java.exe",
                    "test-key",
                    accept_eula=True,
                    memory_mb=4096,
                    replace_existing=True,
                )

            self.assertEqual(installed, destination.resolve())
            self.assertEqual((installed / "world" / "level.dat").read_bytes(), b"world")
            self.assertEqual(
                (installed / "config" / "existing.toml").read_text(), "keep=true"
            )
            self.assertEqual(
                (
                    installed / "resource-pack-library" / "existing-pack.zip"
                ).read_bytes(),
                b"preserve resource-pack library",
            )
            self.assertEqual(
                (installed / "config" / "new-server.toml").read_text(), "new=true"
            )
            self.assertEqual((installed / "eula.txt").read_text(), "eula=true\n")
            report = json.loads((installed / "mod_filter_report.json").read_text())
            self.assertIn("installed_mods", report)
            self.assertIn("unknown_compatibility_files", report)
            self.assertTrue(list((root / "backups").iterdir()))

    def test_manifest_backed_prebuilt_server_replaces_bundled_mods_with_exact_pins(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            selected = manifest(files=[{"projectID": 123, "fileID": 456}])
            bundled_unknown = zip_bytes({"META-INF/mods.toml": """modLoader="javafml"
loaderVersion="*"
[[mods]]
modId="bundled_unpinned"
version="1.0"
"""})
            archive = write_zip(
                root / "prebuilt.zip",
                {
                    "manifest.json": json.dumps(selected),
                    "run.bat": "@echo off",
                    "mods/bundled-unpinned.jar": bundled_unknown,
                    "overrides/config/server-extra.toml": "enabled=true",
                },
            )
            destination = root / "server"
            downloaded_jar = zip_bytes({"META-INF/MANIFEST.MF": "pinned"})

            def resolve_manifest(manifest_data, mods_directory, *_args, **kwargs):
                self.assertEqual(
                    manifest_data["files"], [{"projectID": 123, "fileID": 456}]
                )
                mods_directory.mkdir(parents=True, exist_ok=True)
                pinned = mods_directory / "manifest-pinned.jar"
                pinned.write_bytes(downloaded_jar)
                return [pinned]

            with patch(
                "installer.server_installer.resolve_curseforge_mods",
                side_effect=resolve_manifest,
            ) as resolver, patch(
                "installer.server_installer.resolve_missing_forge_dependencies",
                return_value={
                    "forge_validation": {"errors": [], "warnings": []},
                    "unresolved": [],
                },
            ):
                installed = install_curseforge_server_pack(
                    archive,
                    destination,
                    "java.exe",
                    "test-key",
                    accept_eula=True,
                    memory_mb=4096,
                )

            resolver.assert_called_once()
            self.assertTrue((installed / "mods/manifest-pinned.jar").is_file())
            self.assertFalse((installed / "mods/bundled-unpinned.jar").exists())
            self.assertEqual(
                (installed / "config/server-extra.toml").read_text(), "enabled=true"
            )
            report = json.loads(
                (installed / "mod_filter_report.json").read_text(encoding="utf-8")
            )
            replaced = report["prebuilt_mods_replaced_by_manifest"]
            self.assertEqual(replaced[0]["filename"], "mods/bundled-unpinned.jar")
            self.assertEqual(replaced[0]["mod_id"], "bundled_unpinned")
            self.assertEqual(
                replaced[0]["installation_decision"], "replaced_by_manifest"
            )

    def test_unresolved_required_mod_prevents_server_install_completion(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = write_zip(
                root / "export.zip",
                {
                    "manifest.json": json.dumps(manifest()),
                },
            )
            destination = root / "server"
            unresolved = MissingModDownloads(
                ["project 123, file 456 (required-mod.jar): checksum mismatch"]
            )
            with patch(
                "installer.server_installer.resolve_curseforge_mods",
                side_effect=unresolved,
            ), patch("installer.server_installer.install_forge") as forge_install:
                with self.assertRaises(MissingModDownloads):
                    install_curseforge_server_pack(
                        archive,
                        destination,
                        "java.exe",
                        "test-key",
                        accept_eula=True,
                    )

            forge_install.assert_not_called()
            self.assertFalse(destination.exists())

    def test_full_install_completes_after_browser_assisted_mod_download(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = manifest(files=[{"projectID": 1303234, "fileID": 6748857}])
            archive = write_zip(
                root / "export.zip",
                {
                    "manifest.json": json.dumps(data),
                    "overrides/config/server.toml": "enabled=true",
                },
            )
            manual_jar = write_zip(
                root / "deadout_medical-1.0.1-forge-1.20.1.jar",
                {"META-INF/MANIFEST.MF": "mod"},
            )

            class ApiSession(FakeSession):
                def __init__(self):
                    super().__init__(
                        FakeResponse(
                            {
                                "data": {
                                    "fileName": manual_jar.name,
                                    "downloadUrl": None,
                                }
                            }
                        )
                    )

            with patch(
                "installer.server_installer.requests.Session", ApiSession
            ), patch("installer.server_installer.install_forge") as forge_install:
                with self.assertRaises(MissingModDownloads) as error:
                    install_curseforge_server_pack(
                        archive,
                        root / "server",
                        "java.exe",
                        "test-key",
                        accept_eula=True,
                        memory_mb=4096,
                        manual_download_callback=lambda *_args: manual_jar,
                    )
                forge_install.assert_not_called()

            self.assertFalse((root / "server").exists())
            pending_builds = list(root.glob("server-pending-build-*"))
            self.assertEqual(len(pending_builds), 1)
            pending = pending_builds[0]
            report = json.loads(
                (pending / "mod_filter_report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["installation_state"], "PENDING_REVIEW")
            self.assertEqual(
                report["unknown_compatibility_files"][0]["action"], "skipped"
            )
            self.assertTrue(
                (
                    pending
                    / "pending-compatibility-review"
                    / f"1303234-6748857-{manual_jar.name}"
                ).is_file()
            )
            self.assertIn("NOT READY", str(error.exception))

    def test_rejects_traversal_in_curseforge_overrides(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = write_zip(
                root / "traversal.zip",
                {
                    "manifest.json": json.dumps(manifest()),
                    "overrides/../../escape.txt": "unsafe",
                },
            )
            with patch("installer.server_installer.resolve_curseforge_mods"), patch(
                "installer.server_installer.install_forge"
            ):
                with self.assertRaises(ValueError):
                    install_curseforge_server_pack(
                        archive,
                        root / "server",
                        "java.exe",
                        "test-key",
                        accept_eula=True,
                    )
            self.assertFalse((root / "escape.txt").exists())

    def test_existing_install_requires_explicit_replacement(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = write_zip(
                root / "export.zip",
                {
                    "manifest.json": json.dumps(manifest()),
                },
            )
            destination = root / "server"
            destination.mkdir()
            sentinel = destination / "server.properties"
            sentinel.write_text("keep=true")
            with self.assertRaisesRegex(FileExistsError, "not empty"):
                install_curseforge_server_pack(
                    archive,
                    destination,
                    "java.exe",
                    "",
                    accept_eula=True,
                )
            self.assertEqual(sentinel.read_text(), "keep=true")


if __name__ == "__main__":
    unittest.main()
