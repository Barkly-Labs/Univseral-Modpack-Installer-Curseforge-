import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from installer.mod_inspection import (
    InspectionEvidenceCache,
    class_file_references,
    classify_unknown_cause,
    inspect_archive_supporting_evidence,
)
from installer.server_installer import (
    _inspect_mod_archive,
    _archive_target_incompatibility,
    _attach_compatibility_details,
    _ensure_mod_filter_report,
)


def write_archive(path, files):
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return path


def synthetic_class(internal_name):
    raw = internal_name.encode("utf-8")
    cp = b"\x01" + len(raw).to_bytes(2, "big") + raw
    cp += b"\x07\x00\x01"
    return b"\xca\xfe\xba\xbe\x00\x00\x00\x34\x00\x03" + cp


class ModInspectionEngineTests(unittest.TestCase):
    def test_class_parser_finds_client_api_reference(self):
        refs = class_file_references(synthetic_class("net/minecraft/client/Minecraft"))
        self.assertIn("net/minecraft/client/Minecraft", refs)

    def test_class_parser_rejects_invalid_bytes(self):
        with self.assertRaises(ValueError):
            class_file_references(b"not a class")

    def test_client_reference_is_warning_not_compatibility_verdict(self):
        with tempfile.TemporaryDirectory() as temporary:
            jar = write_archive(
                Path(temporary) / "sample.jar",
                {
                    "META-INF/mods.toml": (
                        'modLoader="javafml"\nloaderVersion="[47,)"\n'
                        '[[mods]]\nmodId="sample"\nversion="1.0"\n'
                    ),
                    "sample/ClientHooks.class": synthetic_class(
                        "net/minecraft/client/Minecraft"
                    ),
                },
            )
            details = inspect_archive_supporting_evidence(
                jar,
                {
                    "classification": "UNKNOWN",
                    "reason": "No authoritative distribution declaration.",
                    "loader": "forge",
                    "metadata_files": ["META-INF/mods.toml"],
                    "evidence": [],
                },
            )
            self.assertEqual(details["classification"], "UNKNOWN")
            self.assertTrue(
                details["class_analysis"]["client_references_are_not_a_verdict"]
            )
            self.assertIn(
                "ambiguous_client_class_references", details["unknown_reason_category"]
            )

    def test_manifest_and_service_declarations_are_collected(self):
        with tempfile.TemporaryDirectory() as temporary:
            jar = write_archive(
                Path(temporary) / "sample.jar",
                {
                    "META-INF/MANIFEST.MF": "Manifest-Version: 1.0\r\nMain-Class: example.Main\r\n",
                    "META-INF/services/example.Service": "example.Provider\n# ignored\n",
                },
            )
            details = inspect_archive_supporting_evidence(
                jar,
                {
                    "classification": "UNKNOWN",
                    "loader": "unknown",
                    "metadata_files": [],
                    "evidence": [],
                },
            )
            self.assertEqual(
                details["manifest_attributes"]["main-class"], "example.Main"
            )
            self.assertEqual(
                details["service_declarations"][0]["providers"], ["example.Provider"]
            )
            self.assertEqual(details["entrypoints"][0]["value"], "example.Main")

    def test_malformed_metadata_evidence_does_not_crash_supporting_inspection(self):
        with tempfile.TemporaryDirectory() as temporary:
            jar = write_archive(
                Path(temporary) / "sample.jar",
                {
                    "fabric.mod.json": "{broken",
                    "META-INF/services/example.Service": b"\xff",
                },
            )
            details = inspect_archive_supporting_evidence(
                jar,
                {
                    "classification": "UNKNOWN",
                    "loader": "unknown",
                    "metadata_files": [],
                    "evidence": [],
                },
            )
            self.assertEqual(details["classification"], "UNKNOWN")

    def test_report_defaults_keep_cache_and_group_fields_as_objects(self):
        report = _ensure_mod_filter_report({}, "exclude")
        self.assertEqual(report["inspection_cache"]["hits"], 0)
        self.assertEqual(report["unknown_reason_groups"], {})
        self.assertEqual(
            report["dependency_graph"], {"nodes": [], "edges": [], "cycles": []}
        )

    def test_unknown_report_explains_missing_curseforge_environment(self):
        entry = {
            "classification": "UNKNOWN",
            "action": "review",
            "project_id": 100,
            "file_id": 200,
        }
        details = {
            "classification": "UNKNOWN",
            "reason": "Forge metadata does not declare physical side.",
            "loader": "forge",
            "metadata_files": ["META-INF/mods.toml"],
            "evidence": [
                {"source": "META-INF/mods.toml", "detail": "Mod metadata only."}
            ],
            "unknown_reason_category": "no_authoritative_distribution_declaration",
        }
        result = _attach_compatibility_details(entry, details, curseforge_metadata={})
        self.assertEqual(result["decision"], "UNKNOWN_REQUIRES_REVIEW")
        self.assertEqual(
            result["unknown_reason_category"], "missing_curseforge_environment"
        )
        self.assertTrue(result["blocks_ready"])

    def test_unknown_cause_missing_loader(self):
        self.assertEqual(
            classify_unknown_cause(
                {
                    "loader": "unknown",
                    "metadata_files": [],
                }
            ),
            "missing_loader_metadata",
        )

    def test_unknown_cause_no_distribution_declaration(self):
        self.assertEqual(
            classify_unknown_cause(
                {
                    "loader": "forge",
                    "metadata_files": ["META-INF/mods.toml"],
                    "class_analysis": {},
                }
            ),
            "no_authoritative_distribution_declaration",
        )

    def test_cache_reuses_exact_hash_and_exact_curseforge_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            jar = write_archive(root / "sample.jar", {"data.txt": "same"})
            cache = InspectionEvidenceCache(root / "cache.json")
            calls = []

            def inspect():
                calls.append(1)
                return {"classification": "UNKNOWN"}

            first, first_hit = cache.inspect(jar, 10, 20, inspect)
            second, second_hit = cache.inspect(jar, 10, 20, inspect)
            self.assertFalse(first_hit)
            self.assertTrue(second_hit)
            self.assertEqual(len(calls), 1)
            self.assertEqual(first["archive_sha256"], second["archive_sha256"])

    def test_cache_does_not_reuse_different_curseforge_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            jar = write_archive(root / "sample.jar", {"data.txt": "same"})
            cache = InspectionEvidenceCache(root / "cache.json")
            calls = []
            inspector = lambda: calls.append(1) or {"classification": "UNKNOWN"}
            cache.inspect(jar, 10, 20, inspector)
            _, hit = cache.inspect(jar, 10, 21, inspector)
            self.assertFalse(hit)
            self.assertEqual(len(calls), 2)

    def test_cache_invalidates_changed_archive_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            jar = write_archive(root / "sample.jar", {"data.txt": "one"})
            cache = InspectionEvidenceCache(root / "cache.json")
            cache.inspect(jar, 10, 20, lambda: {"version": 1})
            write_archive(jar, {"data.txt": "two"})
            details, hit = cache.inspect(jar, 10, 20, lambda: {"version": 2})
            self.assertFalse(hit)
            self.assertEqual(details["version"], 2)
            self.assertEqual(cache.stats["misses"], 2)

    def test_cache_persists_late_external_compatibility_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            jar = write_archive(root / "sample.jar", {"data.txt": "same"})
            cache = InspectionEvidenceCache(root / "cache.json")
            details, hit = cache.inspect(
                jar, 1173950, 8204776, lambda: {"classification": "UNKNOWN"}
            )
            self.assertFalse(hit)
            details["curseforge_environment_evidence"] = {
                "file_page": {"environment": "Not Set"},
                "project_page": {"environment": "Client & Server", "scope": "project"},
            }
            self.assertTrue(
                cache.update_details(
                    1173950, 8204776, details["archive_sha256"], details
                )
            )
            reused, hit = cache.inspect(
                jar, 1173950, 8204776, lambda: self.fail("cache should be reused")
            )
            self.assertTrue(hit)
            self.assertEqual(
                reused["curseforge_environment_evidence"]["project_page"][
                    "environment"
                ],
                "Client & Server",
            )

    def test_cache_invalidates_inspection_engine_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            jar = write_archive(root / "sample.jar", {"data.txt": "same"})
            cache = InspectionEvidenceCache(root / "cache.json")
            cache.inspect(jar, 10, 20, lambda: {"version": 1})
            with patch(
                "installer.mod_inspection.INSPECTION_ENGINE_VERSION", "test-next"
            ):
                second_cache = InspectionEvidenceCache(root / "cache.json")
                details, hit = second_cache.inspect(jar, 10, 20, lambda: {"version": 2})
            self.assertFalse(hit)
            self.assertEqual(details["version"], 2)
            self.assertEqual(second_cache.stats["invalidated"], 1)

    def test_forge_mods_toml_records_dependency_range_without_parent_side_inference(
        self,
    ):
        with tempfile.TemporaryDirectory() as temporary:
            jar = write_archive(
                Path(temporary) / "forge.jar",
                {
                    "META-INF/mods.toml": (
                        'modLoader="javafml"\nloaderVersion="[47,)"\n'
                        '[[mods]]\nmodId="sample"\nversion="1.0"\n'
                        '[[dependencies.sample]]\nmodId="minecraft"\nmandatory=true\n'
                        'versionRange="[1.20.1,1.20.2)"\nside="BOTH"\n'
                    ),
                },
            )
            details = _inspect_mod_archive(jar)
            self.assertEqual(details["mod_ids"], ["sample"])
            self.assertEqual(details["loader_version_requirement"], "[47,)")
            self.assertEqual(details["declared_dependencies"][0]["mod_id"], "minecraft")
            self.assertEqual(details["declared_dependencies"][0]["side"], "BOTH")
            self.assertEqual(details["classification"], "UNKNOWN")

    def test_forge_loader_version_range_is_checked_against_target(self):
        self.assertEqual(
            _archive_target_incompatibility(
                {
                    "loader": "forge",
                    "loader_version_requirement": "[47.4.30,)",
                },
                "1.20.1",
                "forge-47.4.28",
            ).startswith("Loader version mismatch"),
            True,
        )
        self.assertEqual(
            _archive_target_incompatibility(
                {
                    "loader": "forge",
                    "loader_version_requirement": "[47,)",
                },
                "1.20.1",
                "forge-47.4.28",
            ),
            "",
        )

    def test_fabric_explicit_environment_is_authoritative(self):
        with tempfile.TemporaryDirectory() as temporary:
            jar = write_archive(
                Path(temporary) / "fabric.jar",
                {
                    "fabric.mod.json": json.dumps(
                        {
                            "schemaVersion": 1,
                            "id": "sample",
                            "version": "1.0",
                            "environment": "client",
                            "entrypoints": {"client": ["sample.ClientInit"]},
                            "depends": {
                                "minecraft": "1.20.1",
                                "fabricloader": ">=0.15",
                            },
                        }
                    ),
                },
            )
            details = _inspect_mod_archive(jar)
            self.assertEqual(details["classification"], "CLIENT_ONLY")
            self.assertEqual(details["minecraft_version_requirement"], "1.20.1")
            self.assertEqual(details["declared_dependencies"][0]["mod_id"], "minecraft")
            self.assertEqual(details["entrypoints"][0]["kind"], "entrypoints")

    def test_cache_persists_decision_rationale_and_provider_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            jar = write_archive(root / "sample.jar", {"data.txt": "same"})
            cache = InspectionEvidenceCache(root / "cache.json")
            details, _ = cache.inspect(
                jar, 123, 456, lambda: {"classification": "UNKNOWN"}
            )
            stored = cache.record_decision(
                123,
                456,
                details["archive_sha256"],
                "UNKNOWN_REQUIRES_REVIEW",
                "No authoritative distribution declaration.",
                [{"source": "META-INF/mods.toml", "detail": "Forge metadata only."}],
                {"embedded_dependencies": [{"artifact": "org.example:library"}]},
            )
            self.assertTrue(stored)
            record = next(
                iter(json.loads((root / "cache.json").read_text())["entries"].values())
            )
            self.assertEqual(
                record["compatibility_decision"], "UNKNOWN_REQUIRES_REVIEW"
            )
            self.assertIn(
                "No authoritative distribution declaration",
                record["decision_rationale"],
            )
            self.assertEqual(
                record["dependency_provider_information"]["embedded_dependencies"][0][
                    "artifact"
                ],
                "org.example:library",
            )

    def test_cache_persists_records_and_separates_identity_from_filename(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            jar = write_archive(root / "same-name.jar", {"data.txt": "same"})
            cache_path = root / "cache.json"
            cache = InspectionEvidenceCache(cache_path)
            cache.inspect(jar, 123, 456, lambda: {"mod_ids": ["example"]})
            data = json.loads(cache_path.read_text())
            entry = next(iter(data["entries"].values()))
            self.assertEqual(entry["project_id"], 123)
            self.assertEqual(entry["file_id"], 456)
            self.assertEqual(entry["archive_filename"], "same-name.jar")
            self.assertIn("archive_sha256", entry)
            self.assertIn("inspection_engine_version", entry)
            self.assertIn("metadata_parser_version", entry)


if __name__ == "__main__":
    unittest.main()
