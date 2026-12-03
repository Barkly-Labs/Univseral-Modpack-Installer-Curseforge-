import io
import json
import zipfile
from pathlib import Path

from installer.loader_support import (
    LoaderTarget,
    dependency_required_on_server,
    inspect_loader_metadata,
    loader_archive_matches_target,
    parse_loader_id,
    target_from_manifest,
)


def jar_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, value in entries.items():
            zf.writestr(name, value)
    return buf.getvalue()


def manifest(loader_id):
    return {
        "manifestType": "minecraftModpack",
        "manifestVersion": 1,
        "minecraft": {
            "version": "1.20.1",
            "modLoaders": [{"id": loader_id, "primary": True}],
        },
        "files": [],
    }


def test_parse_loader_id_preserves_exact_version():
    assert parse_loader_id("forge-47.4.28") == ("forge", "47.4.28")
    assert parse_loader_id("fabric-0.16.9") == ("fabric", "0.16.9")
    assert parse_loader_id("neoforge-20.4.237") == ("neoforge", "20.4.237")
    assert parse_loader_id("quilt-0.26.4") == ("quilt", "0.26.4")


def test_manifest_target_detects_all_supported_loaders():
    for loader in (
        "forge-47.4.28",
        "fabric-0.16.9",
        "neoforge-20.4.237",
        "quilt-0.26.4",
    ):
        target = target_from_manifest(manifest(loader))
        assert target.id == loader
        assert target.minecraft == "1.20.1"


def test_fabric_client_only_is_authoritative():
    details = inspect_loader_metadata(
        jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "map-ui",
                        "version": "1.0",
                        "environment": "client",
                        "depends": {"minecraft": "1.20.1"},
                    }
                )
            }
        )
    )
    assert details["loader"] == "fabric"
    assert details["classification"] == "CLIENT_ONLY"


def test_fabric_server_environment_is_retained():
    details = inspect_loader_metadata(
        jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "server-tools",
                        "version": "1.0",
                        "environment": "server",
                        "depends": {"minecraft": "1.20.1"},
                    }
                )
            }
        )
    )
    assert details["classification"] == "SERVER_ONLY"


def test_fabric_universal_environment_is_both_sides():
    details = inspect_loader_metadata(
        jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "common",
                        "version": "1.0",
                        "environment": "*",
                    }
                )
            }
        )
    )
    assert details["classification"] == "BOTH_SIDES"


def test_fabric_omitted_environment_is_unknown_not_guessed():
    details = inspect_loader_metadata(
        jar_bytes({"fabric.mod.json": json.dumps({"id": "unknown", "version": "1.0"})})
    )
    assert details["classification"] == "UNKNOWN"


def test_fabric_required_and_optional_dependencies_are_normalized():
    details = inspect_loader_metadata(
        jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "parent",
                        "version": "1.0",
                        "environment": "*",
                        "depends": {"fabric-api": ">=0.90", "minecraft": "1.20.1"},
                        "recommends": {"cloth-config": ">=11"},
                    }
                )
            }
        )
    )
    deps = {d["mod_id"]: d for d in details["declared_dependencies"]}
    assert deps["fabric-api"]["relation"] == "required"
    assert deps["cloth-config"]["relation"] == "optional"


def test_quilt_loader_metadata_is_supported():
    details = inspect_loader_metadata(
        jar_bytes(
            {
                "quilt.mod.json": json.dumps(
                    {
                        "quilt_loader": {
                            "id": "quiltmod",
                            "version": "1.0",
                            "environment": "*",
                            "depends": {"minecraft": "1.20.1"},
                        }
                    }
                )
            }
        )
    )
    assert details["loader"] == "quilt"
    assert details["classification"] == "BOTH_SIDES"


def test_neoforge_metadata_is_supported_without_inheriting_dependency_side():
    details = inspect_loader_metadata(
        jar_bytes(
            {
                "META-INF/neoforge.mods.toml": """loaderVersion="[20.4,)"\n[[mods]]\nmodId="parent"\nversion="1.0"\n[[dependencies.parent]]\nmodId="minecraft"\nmandatory=true\nversionRange="[1.20.1,)"\nside="BOTH"\n"""
            }
        )
    )
    assert details["loader"] == "neoforge"
    assert details["classification"] == "UNKNOWN"
    assert details["dependency_side_declarations"][0]["side"] == "BOTH"


def test_forge_dependency_client_side_is_not_server_required():
    details = inspect_loader_metadata(
        jar_bytes(
            {
                "META-INF/mods.toml": """modLoader="javafml"\nloaderVersion="[47,)"\n[[mods]]\nmodId="parent"\nversion="1.0"\n[[dependencies.parent]]\nmodId="clientlib"\nmandatory=true\nversionRange="[1,)"\nside="CLIENT"\n"""
            }
        )
    )
    dep = details["declared_dependencies"][0]
    assert dep["side"] == "CLIENT"
    assert dependency_required_on_server(dep) is False


def test_unknown_loader_metadata_does_not_become_server_compatible():
    details = inspect_loader_metadata(jar_bytes({"META-INF/random.txt": "hello"}))
    assert details["loader"] == "unknown"
    assert details["classification"] == "UNKNOWN"


def test_archive_loader_mismatch_is_rejected():
    details = inspect_loader_metadata(
        jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {"id": "fabricmod", "version": "1.0", "environment": "*"}
                )
            }
        )
    )
    ok, reason = loader_archive_matches_target(
        details, LoaderTarget("forge", "47.4.28", "1.20.1")
    )
    assert not ok
    assert "loader mismatch" in reason.casefold()
