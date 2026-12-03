import hashlib
import html
import io
import json
import logging
import os
import re
import shutil
import tempfile
import uuid
import zipfile

try:
    import tomllib
except ImportError:  # Python 3.10 compatibility
    import tomli as tomllib
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from pathlib import PurePosixPath
import subprocess
from urllib.parse import urlparse
import requests

from .backup_manager import backup_directory
from .browser_download import (
    VERIFIED_CURSEFORGE_FILE_PAGES,
    curseforge_file_page_url,
    validate_jar_archive,
)
from .download_manager import (
    DownloadManager,
    DownloadRequest,
    is_generated_browser_filename,
    is_internal_cached_filename,
    validate_download,
)
from .mod_inspection import InspectionEvidenceCache, inspect_archive_supporting_evidence
from .loader_support import (
    LoaderTarget,
    install_loader_server,
    parse_loader_id,
    target_from_manifest,
    inspect_loader_metadata,
    dependency_required_on_server,
    loader_archive_matches_target,
)
from .forge_metadata import (
    _embedded_providers_compatible,
    build_provider_index,
    read_jarjar_libraries,
    read_mod_metadata,
    _jarjar_library_conflicts,
    validate_mod_dependencies,
    version_satisfies,
)
from .modpack_downloader import safe_extract
from .resource_pack_manager import (
    ResourcePackError,
    inspect_resource_pack,
    install_resource_pack,
)

LOGGER = logging.getLogger("barkly")
CURSEFORGE_API = "https://api.curseforge.com/v1"
PREBUILT_MARKERS = {
    "run.bat",
    "run.sh",
    "start.bat",
    "start.sh",
    "startserver.bat",
    "startserver.sh",
    "start-server.bat",
    "server-start.bat",
    "launch.bat",
    "server.jar",
    "forge-server.jar",
}
PRESERVED_SERVER_PATHS = (
    "world",
    "world_nether",
    "world_the_end",
    "config",
    "defaultconfigs",
    "server.properties",
    "whitelist.json",
    "ops.json",
    "banned-players.json",
    "banned-ips.json",
    "user_jvm_args.txt",
    "resource-pack-library",
)
MOD_CLASSIFICATIONS = {
    "SERVER_REQUIRED",
    "BOTH_SIDES",
    "CLIENT_ONLY",
    "UNKNOWN",
}
UNKNOWN_MOD_POLICIES = {"exclude"}


@dataclass(frozen=True)
class PackInspection:
    kind: str
    diagnostics: tuple[str, ...]
    manifest_path: str = ""
    manifest: dict | None = None
    minecraft_version: str = ""
    loader_id: str = ""
    overrides_path: str = ""


class InstallationConflictError(ValueError):
    """A structurally valid archive rejected by deterministic install policy."""


class MissingModDownloads(RuntimeError):
    def __init__(self, missing: list[str], filter_report: dict | None = None):
        self.missing = missing
        self.filter_report = filter_report
        detail = "\n".join(f"- {item}" for item in missing)
        super().__init__(
            f"Could not resolve {len(missing)} required CurseForge file(s):\n{detail}"
        )


def _new_mod_filter_report(unknown_mod_policy: str) -> dict:
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "unknown_mod_policy": unknown_mod_policy,
        "installed_mods": [],
        "mod_compatibility_decisions": [],
        "prebuilt_mods_replaced_by_manifest": [],
        "skipped_client_only_mods": [],
        "skipped_user_excluded_mods": [],
        "skipped_resource_packs": [],
        "installed_resource_packs": [],
        "skipped_shader_packs": [],
        "skipped_client_files": [],
        "skipped_overrides": [],
        "failed_mods": [],
        "pending_assets": [],
        "unknown_compatibility_files": [],
        "skipped_incompatible_files": [],
        "dependency_graph": {"nodes": [], "edges": [], "cycles": []},
        "dependency_issues": [],
        "installation_conflicts": [],
        "embedded_dependency_providers": [],
        "required_dependency_decisions": [],
        "optional_dependencies": [],
        "metadata_warnings": [],
        "cached_files": [],
        "downloaded_files": [],
        "inspected_files": [],
        "pending_review_archives": [],
        "readiness_blockers": [],
        "installation_state": "BUILDING",
        "inspection_cache": {"path": "", "hits": 0, "misses": 0, "invalidated": 0},
        "unknown_reason_groups": {},
        "target": {"minecraft": "", "loader": "", "loader_version": ""},
        "compatibility_evidence": [],
        "wrong_loader_files": [],
        "wrong_minecraft_version_files": [],
        "missing_dependencies": [],
        "version_conflicts": [],
    }


def _ensure_mod_filter_report(
    filter_report: dict | None, unknown_mod_policy: str
) -> dict:
    if filter_report is None:
        return _new_mod_filter_report(unknown_mod_policy)
    if not isinstance(filter_report, dict):
        raise ValueError("filter_report must be a dictionary.")
    defaults = _new_mod_filter_report(unknown_mod_policy)
    filter_report.setdefault("generated_at", defaults["generated_at"])
    filter_report.setdefault("unknown_mod_policy", unknown_mod_policy)
    for key, value in defaults.items():
        if isinstance(value, list):
            filter_report.setdefault(key, [])
        elif isinstance(value, dict):
            filter_report.setdefault(
                key,
                (
                    {"nodes": [], "edges": [], "cycles": []}
                    if key == "dependency_graph"
                    else dict(value)
                ),
            )
    return filter_report


def _update_compatibility_report_summary(report: dict) -> dict:
    installed = report.get("installed_mods", [])
    unknown = report.get("unknown_compatibility_files", [])
    decisions = report.get("mod_compatibility_decisions", [])
    discovered_keys = set()
    inspected_keys = set()
    for entry in decisions:
        if entry.get("project_id") is not None and entry.get("file_id") is not None:
            key = f"{entry['project_id']}:{entry['file_id']}"
        else:
            key = str(entry.get("filename") or entry.get("mod_id") or "")
        if key:
            discovered_keys.add(key)
            if entry.get("archive_inspected"):
                inspected_keys.add(key)
    for node in report.get("dependency_graph", {}).get("nodes", []):
        if isinstance(node, dict) and node.get("id"):
            discovered_keys.add(str(node["id"]))
    incompatible_reason_groups = {}
    for entry in decisions:
        if entry.get("decision") != "INCOMPATIBLE":
            continue
        reason = str(entry.get("reason", "")).casefold()
        if reason.startswith("minecraft version mismatch"):
            group = "minecraft_version_mismatch"
        elif reason.startswith("loader version mismatch"):
            group = "loader_version_mismatch"
        elif reason.startswith("mod loader mismatch"):
            group = "loader_mismatch"
        else:
            group = "other_incompatibility"
        incompatible_reason_groups[group] = incompatible_reason_groups.get(group, 0) + 1
    unresolved_dependency_groups = {}
    for issue in report.get("dependency_issues", []):
        if (
            not isinstance(issue, dict)
            or issue.get("status", "unresolved") == "resolved"
        ):
            continue
        group = str(issue.get("status") or "unresolved")
        unresolved_dependency_groups[group] = (
            unresolved_dependency_groups.get(group, 0) + 1
        )
    report["summary"] = {
        "files_discovered": len(discovered_keys),
        "server_compatible_files": sum(
            entry.get("decision") == "SERVER_COMPATIBLE" for entry in decisions
        ),
        "client_only_files": sum(
            entry.get("decision") == "CLIENT_ONLY" for entry in decisions
        ),
        "incompatible_files": sum(
            entry.get("decision") == "INCOMPATIBLE" for entry in decisions
        ),
        "manual_review_files": sum(
            entry.get("decision") == "UNKNOWN_REQUIRES_REVIEW" for entry in decisions
        ),
        "incompatible_reason_groups": incompatible_reason_groups,
        "unresolved_dependency_groups": unresolved_dependency_groups,
        "files_found_in_cache": len(set(report.get("cached_files", []))),
        "files_downloaded": len(set(report.get("downloaded_files", []))),
        "files_inspected": max(
            len(inspected_keys), len(set(report.get("inspected_files", [])))
        ),
        "inspection_cache_hits": int(report.get("inspection_cache", {}).get("hits", 0)),
        "inspection_cache_misses": int(
            report.get("inspection_cache", {}).get("misses", 0)
        ),
        "inspection_cache_invalidated": int(
            report.get("inspection_cache", {}).get("invalidated", 0)
        ),
        "cached_files_are_not_necessarily_installed": True,
        "manifest_selected_mods_installed": sum(
            e.get("source") == "manifest_selected" for e in installed
        ),
        "required_dependencies_installed": sum(
            e.get("source") == "required_dependency" for e in installed
        ),
        "server_compatible_mods_installed": sum(
            e.get("classification") == "SERVER_REQUIRED" for e in installed
        ),
        "both_side_mods_installed": sum(
            e.get("classification") == "BOTH_SIDES" for e in installed
        ),
        "server_only_mods_installed": sum(
            e.get("classification") == "SERVER_REQUIRED" for e in installed
        ),
        "client_and_server_mods_installed": sum(
            e.get("classification") == "BOTH_SIDES" for e in installed
        ),
        "unknown_mods_awaiting_review": len(unknown),
        "prebuilt_mods_replaced_by_manifest": len(
            report.get("prebuilt_mods_replaced_by_manifest", [])
        ),
        "unknown_compatibility_mods_installed": 0,
        "client_only_mods_excluded": len(report.get("skipped_client_only_mods", [])),
        "client_only_mods_skipped": len(report.get("skipped_client_only_mods", [])),
        "incompatible_mods_excluded": len(report.get("skipped_incompatible_files", [])),
        "confirmed_incompatible_mods_skipped": len(
            report.get("skipped_incompatible_files", [])
        ),
        "optional_dependencies_skipped": len(report.get("optional_dependencies", [])),
        "failed_downloads": len(report.get("failed_mods", [])),
        "duplicate_standalone_mod_conflicts": sum(
            "duplicate mod ID" in str(e.get("detail", "")).casefold()
            for e in report.get("installation_conflicts", [])
        ),
        "dependencies_satisfied_by_standalone_providers": sum(
            edge.get("resolution") == "manifest_provider_found"
            for edge in report.get("dependency_graph", {}).get("edges", [])
        ),
        "dependencies_satisfied_by_embedded_providers": sum(
            e.get("status") == "satisfied"
            for e in report.get("embedded_dependency_providers", [])
        ),
        "dependencies_satisfied_by_manifest_providers": sum(
            edge.get("resolution") == "manifest_provider_found"
            for edge in report.get("dependency_graph", {}).get("edges", [])
        ),
        "unresolved_required_dependencies": sum(
            e.get("relation", "required") == "required"
            and e.get("status", "unresolved") != "resolved"
            for e in report.get("dependency_issues", [])
        ),
    }
    return report["summary"]


def _record_mod_filter_event(
    report: dict,
    category: str,
    filename: str,
    classification: str,
    action: str,
    reason: str,
    project_id: int | None = None,
    file_id: int | None = None,
) -> dict:
    entry = {
        "filename": filename,
        "classification": classification,
        "action": action,
        "reason": reason,
    }
    if project_id is not None:
        entry["project_id"] = project_id
    if file_id is not None:
        entry["file_id"] = file_id
    report.setdefault(category, []).append(entry)
    return entry


def _configured_mod_override(
    overrides: dict,
    project_id: int | None = None,
    file_id: int | None = None,
    filename: str = "",
) -> str | None:
    value = None
    if project_id is not None and file_id is not None:
        value = overrides.get(f"{project_id}:{file_id}")
    if value is None and filename:
        normalized_filename = filename.replace("\\", "/")
        value = overrides.get(f"file:{normalized_filename}")
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(
            "Mod compatibility overrides must map IDs or file paths to string policies."
        )
    normalized = value.strip().upper()
    normalized = {
        "SERVER_ONLY": "SERVER_REQUIRED",
        "CLIENT_AND_SERVER": "BOTH_SIDES",
    }.get(normalized, normalized)
    if normalized in {"INCLUDE", "INCLUDE_WITH_WARNING"}:
        return "UNKNOWN"
    if normalized == "EXCLUDE":
        return "EXCLUDE"
    if normalized not in MOD_CLASSIFICATIONS:
        raise ValueError(
            f"Unsupported mod compatibility override '{value}'. Use SERVER_REQUIRED, BOTH_SIDES, "
            "CLIENT_ONLY, UNKNOWN, or EXCLUDE. Generic INCLUDE is not a compatibility classification."
        )
    return normalized


def _curseforge_asset_kind(metadata: dict) -> tuple[str, str] | None:
    sources = [metadata]
    project_data = metadata.get("_project_metadata")
    if isinstance(project_data, dict):
        sources.append(project_data)
    mod_data = metadata.get("mod")
    if isinstance(mod_data, dict):
        sources.append(mod_data)
    for source in sources:
        try:
            class_id = int(source.get("classId"))
        except (TypeError, ValueError):
            class_id = None
        if class_id == 12:
            return "resource", "CurseForge metadata identifies this as a resource pack."
        if class_id == 6552:
            return "shader", "CurseForge metadata identifies this as a shader pack."
        categories = source.get("categories", [])
        if not isinstance(categories, list):
            continue
        names = {
            re.sub(
                r"[\s_-]+",
                " ",
                str(
                    category.get("name", "") if isinstance(category, dict) else category
                ),
            )
            .strip()
            .casefold()
            for category in categories
        }
        if names.intersection({"resource pack", "resource packs"}):
            return "resource", "CurseForge category identifies this as a resource pack."
        if names.intersection({"shader", "shaders", "shader pack", "shader packs"}):
            return "shader", "CurseForge category identifies this as a shader pack."
    return None


class _CurseForgePageTextParser(HTMLParser):
    """Collect visible text nodes from an official CurseForge page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        value = re.sub(r"\s+", " ", html.unescape(data)).strip()
        if value:
            self.parts.append(value)


def _normalize_curseforge_environment(value: str) -> str:
    """Normalize an explicit CurseForge Environment label without guessing."""
    normalized = html.unescape(str(value or ""))
    normalized = normalized.replace(r"\u0026", "&").replace(r"\x26", "&")
    normalized = re.sub(r"\s+", " ", normalized).strip().casefold()
    normalized = normalized.replace(" and ", " & ")
    aliases = {
        "client & server": "client & server",
        "server & client": "client & server",
        "client": "client",
        "client only": "client",
        "client-side": "client",
        "client side": "client",
        "server": "server",
        "server only": "server",
        "server-side": "server",
        "server side": "server",
        "not set": "not set",
        "not specified": "not set",
        "unknown": "unknown",
    }
    return aliases.get(normalized, "")


def _curseforge_page_environment(page_html: str) -> str:
    """Read the explicit Environment field from an exact CurseForge file page.

    CurseForge has rendered this field in several shapes over time: a JSON
    property, adjacent label/value nodes, and a single text node containing
    both the label and value. Parse those shapes, but never infer a side from
    unrelated page prose or from the project name/description.
    """
    if not isinstance(page_html, str) or not page_html:
        return ""
    decoded = html.unescape(page_html)
    decoded = decoded.replace(r"\u0026", "&").replace(r"\x26", "&")
    candidates: list[str] = []

    # Structured page state (including escaped JSON strings).
    for match in re.finditer(
        r"[\"']environment[\"']\s*:\s*[\"']([^\"']+)[\"']",
        decoded,
        re.IGNORECASE,
    ):
        candidates.append(match.group(1))

    parser = _CurseForgePageTextParser()
    try:
        parser.feed(decoded)
    except Exception:
        pass
    parts = parser.parts
    label_pattern = (
        r"\benvironment\b\s*[:：-]?\s*"
        r"(client\s*(?:&|and)\s*server|server\s*(?:&|and)\s*client|"
        r"client(?:\s+only)?|server(?:\s+only)?|not\s+set|not\s+specified|unknown)"
    )
    for index, part in enumerate(parts):
        # Some templates put label and value in one text node.
        label_match = re.search(label_pattern, part, re.IGNORECASE)
        if label_match:
            candidates.append(label_match.group(1))
        if re.fullmatch(r"environment\s*:?", part.strip(), re.IGNORECASE):
            candidates.extend(parts[index + 1 : index + 5])

    # Last-resort visible-text extraction handles nested markup between the
    # Environment label and its value. It remains label-anchored.
    visible = re.sub(r"<[^>]*>", " ", decoded)
    visible = re.sub(r"\s+", " ", html.unescape(visible))
    label_match = re.search(label_pattern, visible, re.IGNORECASE)
    if label_match:
        candidates.append(label_match.group(1))

    for candidate in candidates:
        normalized = _normalize_curseforge_environment(candidate)
        if normalized:
            return normalized
    return ""


def _curseforge_file_page_environment(
    client, project_id: int, file_id: int, slug: str
) -> dict:
    """Fetch environment metadata from the exact official CurseForge file page."""
    normalized_slug = str(slug or "").strip().casefold()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", normalized_slug):
        return {}
    url = f"https://www.curseforge.com/minecraft/mc-mods/{normalized_slug}/files/{int(file_id)}"
    response = client.get(
        url,
        headers={"User-Agent": "Barkly-Server-Installer/2026.12"},
        timeout=20,
    )
    if getattr(response, "status_code", 200) == 404:
        return {}
    response.raise_for_status()
    page_html = getattr(response, "text", "")
    if not page_html:
        content = getattr(response, "content", b"")
        page_html = (
            content.decode("utf-8", errors="replace")
            if isinstance(content, bytes)
            else str(content)
        )
    environment = _curseforge_page_environment(page_html)
    if not environment:
        return {"compatibility_page_url": url, "environment": "Not Set"}
    return {
        "compatibility_page_url": url,
        "environment": environment,
    }


def _curseforge_project_page_environment(client, project_id: int, slug: str) -> dict:
    """Fetch the project's explicit Environment field as lower-priority evidence.

    This is used only when the exact file page explicitly says Not Set. An
    explicit file-level environment always takes precedence. The report keeps
    the project-level scope visible so it cannot be mistaken for file metadata.
    """
    normalized_slug = str(slug or "").strip().casefold()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", normalized_slug):
        return {}
    url = f"https://www.curseforge.com/minecraft/mc-mods/{normalized_slug}"
    response = client.get(
        url,
        headers={"User-Agent": "Barkly-Server-Installer/2026.12"},
        timeout=20,
    )
    if getattr(response, "status_code", 200) == 404:
        return {}
    response.raise_for_status()
    page_html = getattr(response, "text", "")
    if not page_html:
        content = getattr(response, "content", b"")
        page_html = (
            content.decode("utf-8", errors="replace")
            if isinstance(content, bytes)
            else str(content)
        )
    environment = _curseforge_page_environment(page_html)
    if not environment:
        return {
            "compatibility_page_url": url,
            "environment": "Not Set",
            "scope": "project",
            "project_id": int(project_id),
        }
    return {
        "compatibility_page_url": url,
        "environment": environment,
        "scope": "project",
        "project_id": int(project_id),
    }


def _classify_curseforge_metadata(metadata: dict) -> tuple[str, str]:
    sources = [metadata]
    mod_data = metadata.get("mod")
    if isinstance(mod_data, dict):
        sources.insert(0, mod_data)

    explicit_sides = set()
    for source in sources:
        if source.get("isClientSideOnly") is True or source.get("clientOnly") is True:
            explicit_sides.add("CLIENT_ONLY")
        if source.get("isServerSideOnly") is True or source.get("serverOnly") is True:
            explicit_sides.add("SERVER_REQUIRED")
        # Some project metadata providers expose these as booleans instead of
        # CurseForge's clientSide/serverSide enum strings.
        if source.get("isClientSide") is False and source.get("isServerSide") is True:
            explicit_sides.add("SERVER_REQUIRED")
        elif source.get("isClientSide") is True and source.get("isServerSide") is False:
            explicit_sides.add("CLIENT_ONLY")
        elif source.get("isClientSide") is True and source.get("isServerSide") is True:
            explicit_sides.add("BOTH_SIDES")
        side = str(source.get("side", "")).strip().casefold()
        if side in {"client", "client-only", "client only"}:
            explicit_sides.add("CLIENT_ONLY")
        elif side in {"server", "server-only", "server only"}:
            explicit_sides.add("SERVER_REQUIRED")
        elif side in {"both", "client and server", "server and client"}:
            explicit_sides.add("BOTH_SIDES")
        # CurseForge's project page/API can expose an Environment field rather
        # than the per-file clientSide/serverSide fields. Treat an explicit
        # Client & Server declaration as positive evidence; "Not Set" remains
        # UNKNOWN and is never promoted to server compatibility.
        environment = _normalize_curseforge_environment(
            str(source.get("environment", ""))
        )
        if environment == "client & server":
            explicit_sides.add("BOTH_SIDES")
        elif environment == "client":
            explicit_sides.add("CLIENT_ONLY")
        elif environment == "server":
            explicit_sides.add("SERVER_REQUIRED")

    if len(explicit_sides) > 1:
        return (
            "UNKNOWN",
            "CurseForge metadata contains conflicting client/server compatibility signals.",
        )
    if explicit_sides:
        classification = explicit_sides.pop()
        reason = {
            "CLIENT_ONLY": "CurseForge metadata explicitly marks the mod as client-only.",
            "SERVER_REQUIRED": "CurseForge metadata explicitly marks the mod as server-side.",
            "BOTH_SIDES": "CurseForge metadata explicitly supports both sides.",
        }[classification]
        return classification, reason

    client_side = None
    server_side = None
    for source in sources:
        client_side = client_side or source.get("clientSide")
        server_side = server_side or source.get("serverSide")

    client_value = str(client_side or "").strip().casefold()
    server_value = str(server_side or "").strip().casefold()
    if client_value == "unsupported" and server_value == "unsupported":
        return "UNKNOWN", "CurseForge metadata does not support either side."
    if server_value == "unsupported" and client_value in {"required", "optional"}:
        return "CLIENT_ONLY", "CurseForge metadata says the server side is unsupported."
    if server_value == "unsupported":
        return "CLIENT_ONLY", "CurseForge metadata says the server side is unsupported."
    if server_value in {"required", "optional"}:
        if client_value in {"required", "optional"}:
            return "BOTH_SIDES", "CurseForge metadata supports both client and server."
        return "SERVER_REQUIRED", "CurseForge metadata confirms server-side support."
    if client_value == "unsupported":
        return "UNKNOWN", (
            "CurseForge metadata says the client side is unsupported but does not confirm "
            "that the server side is supported."
        )

    for source in sources:
        categories = source.get("categories", [])
        if isinstance(categories, list):
            names = {
                re.sub(
                    r"[\s_-]+",
                    " ",
                    str(
                        category.get("name", "")
                        if isinstance(category, dict)
                        else category
                    ),
                )
                .strip()
                .casefold()
                for category in categories
            }
            if names.intersection({"client only", "client side only", "client-only"}):
                return (
                    "CLIENT_ONLY",
                    "CurseForge category explicitly marks this mod as client-only.",
                )

    description = " ".join(
        str(source.get(key, ""))
        for source in sources
        for key in ("summary", "description")
        if source.get(key)
    )
    description = re.sub(r"<[^>]*>", " ", description).casefold()
    if re.search(
        r"\b(client[- ]side[- ]only|client[- ]only|only (?:runs|works|functions) on (?:the )?client)\b",
        description,
    ):
        return (
            "CLIENT_ONLY",
            "CurseForge description explicitly says this mod is client-only.",
        )
    if re.search(
        r"\b(server[- ]side[- ]only|only (?:runs|works|functions) on (?:the )?server)\b",
        description,
    ):
        return (
            "SERVER_REQUIRED",
            "CurseForge description explicitly says this mod is server-side only.",
        )
    if re.search(
        r"\b(?:works|runs|is supported) on both (?:the )?client and (?:the )?server\b",
        description,
    ):
        return (
            "BOTH_SIDES",
            "CurseForge description explicitly supports both client and server.",
        )
    return "UNKNOWN", "CurseForge metadata does not establish server compatibility."


# Curated compatibility evidence for exact, reviewed Barkly-relevant mod identities.
# These records supplement loader metadata; they never inspect or infer from class references.
_KNOWN_MOD_COMPATIBILITY = {
    ("radium", "0.15.0+git.626588c"): {
        "classification": "BOTH_SIDES",
        "reason": "CurseForge file 9434151 explicitly declares Client & Server for Minecraft 1.20.1 Forge.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/radium-re-reforged/files/9434151",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 1649038,
        "file_id": 9434151,
        "sha256": "8e9388101a7323efe3d4e43f985c9da2609edc28590193b20a2c416e9191e5b8",
    },
    ("powergrid", "0.6.2"): {
        "classification": "BOTH_SIDES",
        "reason": "CurseForge file 8880703 explicitly declares Client & Server for Minecraft 1.20.1 Forge.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/power-grid/files/8880703",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 1321420,
        "file_id": 8880703,
        "sha256": "9a0a0cdb6b60d42bfaa8898d606e4a1a084e09335a62ce0853549a3bf6027991",
    },
    ("architectury", "9.2.14"): {
        "classification": "BOTH_SIDES",
        "reason": "Architectury API project 419699 explicitly declares Client & Server; CurseForge file 5137938 is Forge 1.20.1 v9.2.14.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/architectury-api/files/5137938",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 419699,
        "file_id": 5137938,
    },
    ("create", "6.0.8"): {
        "classification": "BOTH_SIDES",
        "reason": "The exact Create 6.0.8 release for Minecraft 1.20.1 is listed as Forge/NeoForge and Client and server on its Modrinth version record; CurseForge file 7178761 is the matching Forge/NeoForge 1.20.1 release.",
        "source": "https://modrinth.com/mod/create/version/mc1.20.1-6.0.8",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 328085,
        "file_id": 7178761,
    },
    ("sophisticatedcore", "1.5.41.2500"): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9806985 (Sophisticated Core 1.5.41.2500, Forge/NeoForge 1.20.1) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/sophisticated-core/files/9806985",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 618298,
        "file_id": 9806985,
    },
    ("mantle", "1.11.128"): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9446748 (Mantle 1.11.128 for Minecraft 1.20.1 Forge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/mantle/files/9446748",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 74924,
        "file_id": 9446748,
    },
    ("tconstruct", "3.12.1.231"): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8944121 (Tinkers' Construct 3.12.1.231 for Minecraft 1.20.1 Forge/NeoForge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/tinkers-construct/files/8944121",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 74072,
        "file_id": 8944121,
    },
    ("botanypots", "13.0.43"): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 7612402 (Botany Pots 13.0.43 for Minecraft 1.20.1 Forge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/botany-pots/files/7612402",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 353928,
        "file_id": 7612402,
    },
    ("ad_astra", "1.15.21"): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8833730 (Ad Astra 1.15.21 for Minecraft 1.20.1 Forge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/ad-astra/files/8833730",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 635042,
        "file_id": 8833730,
    },
    ("oculus", "1.7.0"): {
        "classification": "CLIENT_ONLY",
        "reason": "Exact CurseForge file 5299671 (Oculus 1.7.0 for Minecraft 1.20.1 Forge) declares Environment=Client.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/oculus/files/5299671",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 581495,
        "file_id": 5299671,
    },
    ("modernfix", "5.28.8"): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9791665 (ModernFix 5.28.8, Forge 1.20.1) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/modernfix/files/9791665",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 790626,
        "file_id": 9791665,
    },
    ("jade", "11.13.3"): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8479276 (Jade 11.13.3, Forge/NeoForge 1.20.1) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/jade/files/8479276",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 324717,
        "file_id": 8479276,
    },
    ("createestrogen", "1.0.1+1.20.1"): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 7715989 (Create: Estrogen 1.0.1+1.20.1 Forge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/create-estrogen/files/7715989",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "project_id": 1272015,
        "file_id": 7715989,
    },
}


# Reviewed exact CurseForge file-page environment records. These are keyed by
# project/file ID and the embedded mod ID, never by project name alone or by a
# different release's mod version.
_KNOWN_FILE_COMPATIBILITY = {
    (581495, 5299671): {
        "mod_ids": ["oculus"],
        "classification": "CLIENT_ONLY",
        "reason": "Exact CurseForge file 5299671 (Oculus mc1.20.1-1.7.0, Forge/NeoForge) declares Environment=Client.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/oculus/files/5299671",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (790626, 9791665): {
        "mod_ids": ["modernfix"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9791665 (ModernFix 5.28.8 for Minecraft 1.20.1 Forge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/modernfix/files/9791665",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (324717, 8479276): {
        "mod_ids": ["jade"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8479276 (Jade 11.13.3 for Minecraft 1.20.1 Forge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/jade/files/8479276",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (618298, 9806985): {
        "mod_ids": ["sophisticatedcore"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9806985 (Sophisticated Core 1.5.41.2500 for Minecraft 1.20.1 Forge/NeoForge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/sophisticated-core/files/9806985",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (74924, 9446748): {
        "mod_ids": ["mantle"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9446748 (Mantle 1.11.128 for Minecraft 1.20.1 Forge/NeoForge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/mantle/files/9446748",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (74072, 8944121): {
        "mod_ids": ["tconstruct"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8944121 (Tinkers' Construct 3.12.1.231 for Minecraft 1.20.1 Forge/NeoForge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/tinkers-construct/files/8944121",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (353928, 7612402): {
        "mod_ids": ["botanypots"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 7612402 (Botany Pots 13.0.43 for Minecraft 1.20.1 Forge/NeoForge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/botany-pots/files/7612402",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (635042, 8833730): {
        "mod_ids": ["ad_astra"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8833730 (Ad Astra 1.15.21 for Minecraft 1.20.1 Forge) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/ad-astra/files/8833730",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (228525, 7612389): {
        "mod_ids": ["bookshelf"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 7612389 (Bookshelf 20.2.15, Forge/NeoForge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/bookshelf/files/7612389",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (714059, 6231176): {
        "mod_ids": ["resourcefulconfig"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 6231176 (Resourceful Config 2.1.3, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/resourceful-config/files/6231176",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (582327, 9255094): {
        "mod_ids": ["smoothchunk"],
        "classification": "SERVER_REQUIRED",
        "reason": "Exact CurseForge file 9255094 (Smooth Chunk Save 4.4, Forge/NeoForge 1.20.1) page declares Environment=Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/smooth-chunk-save/files/9255094",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (79616, 7092533): {
        "mod_ids": ["decocraft"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 7092533 (Decocraft 3.0.4 slim, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/decocraft/files/7092533",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (351264, 9695363): {
        # This language-provider JAR has no conventional embedded mod ID.
        # Exact project+file identity is the intended pin for this record.
        "mod_ids": [],
        "allow_missing_mod_id": True,
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9695363 (Kotlin for Forge 4.13.0, Forge/NeoForge; includes Minecraft 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/kotlin-for-forge/files/9695363",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "supported_loaders": ["forge", "neoforge"],
    },
    (388800, 8854504): {
        "mod_ids": ["polymorph"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8854504 (Polymorph 0.49.11 for Minecraft 1.20.1 Forge) is listed under a project whose exact-file detail page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/polymorph/files/8854504/dependencies",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (223794, 9357405): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9357405 (Applied Energistics 2 15.4.12, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/applied-energistics-2/files/9357405",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (223852, 8997897): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8997897 (Storage Drawers 12.15.1, Forge/NeoForge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/storage-drawers/files/8997897",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (69162, 5374122): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 5374122 (CoFH Core 11.0.2.56, Forge/NeoForge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/cofh-core/files/5374122",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (398521, 8765179): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8765179 (Farmer's Delight 1.3.4, Forge/NeoForge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/farmers-delight/files/8765179",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (415438, 8066550): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8066550 (Croptopia 4.0.1, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/croptopia/files/8066550",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (222880, 5443583): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 5443583 (Thermal Foundation 11.0.6.70, Forge/NeoForge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/thermal-foundation/files/5443583",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (69163, 5372749): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 5372749 (Thermal Expansion 11.0.1.29, Forge/NeoForge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/thermal-expansion/files/5372749",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (245755, 8849482): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8849482 (Waystones 14.1.21, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/waystones/files/8849482",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (388172, 9730442): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9730442 (GeckoLib 4.8.5, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/geckolib/files/9730442",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (714958, 9106214): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9106214 (Ad Astra: Giselle Addon 6.27, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/ad-astra-giselle-addon/files/9106214",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (495693, 9360945): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9360945 (Farsight 5.8, Forge/NeoForge 1.20.1) page declares Environment=Client & Server; its release notes also explicitly fix loading a client-side class on the server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/farsight/files/9360945",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (363363, 7469697): {
        "classification": "CLIENT_ONLY",
        "reason": "Exact CurseForge file 7469697 (Extreme Sound Muffler 3.51, Forge 1.20.1) page declares Environment=Client.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/extreme-sound-muffler/files/7469697",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1691517, 9309367): {
        "classification": "CLIENT_ONLY",
        "reason": "Exact CurseForge file 9309367 (Mod Menu Forge 1.5.1, Forge 1.20.1) page declares Environment=Client.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/mod-menu-forge-by-bogdan-tokarev/files/9309367",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1735620, 9612866): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9612866 (Kinetic Ears & Tails 2.1.4, Forge 1.20.1) page declares Environment=Client & Server; release notes describe multiplayer synchronization.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/kinetic-ears-tails/files/9612866",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (709416, 9230312): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9230312 (Tinkers' Levelling Addon 1.5.0, Forge/NeoForge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/tinkers-levelling-addon/files/9230312",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1641192, 8864477): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8864477 (Deep's Lucky Block 2.4, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/deeps-lucky-block/files/8864477",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1784365, 9448428): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9448428 (Create Wind Generators 1.0.0, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/create-wind-generators/files/9448428",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (983234, 7488626): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 7488626 (Create: Ratatouille 1.3.8, Forge 1.20.1) is covered by project documentation stating server support since version 1.1.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/create-ratatouille/files/7488626",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (610492, 7131795): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 7131795 (Another Furniture 3.0.4, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/another-furniture/files/7131795",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1083780, 9340491): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9340491 (ExtraLib 3.3.1, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/extralib/files/9340491",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1751172, 9376958): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9376958 (Gottsch Books 1.3.0, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/gottsch-books/files/9376958",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1704376, 8940234): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8940234 (NightLib 1.3.0, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/nightlib/files/8940234",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1689768, 9527933): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9527933 (MezzConfig 0.7.1, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/mezzconfig/files/9527933",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (289412, 8078538): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8078538 (FTB Quests 2001.4.22, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/ftb-quests-forge/files/8078538",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (404468, 7499810): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 7499810 (FTB Teams 2001.3.2, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/ftb-teams-forge/files/7499810",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (372534, 5097798): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 5097798 (Pam's HarvestCraft 2 Food Core 1.0.5) page declares Environment=Client & Server and explicitly lists Minecraft 1.20.1 among its supported versions.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/pams-harvestcraft-2-food-core/files/5097798",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (404465, 8226927): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8226927 (FTB Library 2001.2.13, Forge 1.20.1) project/file detail page declares Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/ftb-library-forge/files/8226927",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (354339, 7613218): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 7613218 (Open Loader 19.0.5, Forge/NeoForge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/open-loader/files/7613218",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (570073, 5659871): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 5659871 (Resourceful Lib 2.1.29, Forge 1.20.1) page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/resourceful-lib/files/5659871/dependencies",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (291874, 8246702): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8246702 (Serene Seasons 9.1.0.3, Forge 1.20.1) is covered by the project's Client & Server environment declaration and the 1.20.1 Forge file listing.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/serene-seasons/files/8246702",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (531761, 8969708): {
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 8969708 (Balm 7.3.44, Forge 1.20.1) detail page declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/balm/files/8969708/additional-files",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    # These exact 1.20.1 Forge releases were reviewed against their CurseForge
    # project Environment declarations. The exact file IDs and loader/game
    # version are pinned so a different release cannot inherit this verdict.
    (367706, 9764716): {
        "mod_ids": ["fancymenu"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 9764716 belongs to FancyMenu, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/fancymenu",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (422301, 9758729): {
        "mod_ids": ["sophisticatedbackpacks"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 9758729 belongs to Sophisticated Backpacks, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/sophisticated-backpacks",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (238222, 9749863): {
        "mod_ids": ["jei"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 9749863 belongs to Just Enough Items, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/jei",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (850410, 7531004): {
        "mod_ids": ["estrogen"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 7531004 belongs to Estrogen, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/estrogen",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1794186, 9627355): {
        "mod_ids": ["croptopia_serene_seasons"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 9627355 declares Environment=Client & Server on its CurseForge file page.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/croptopia-x-serene-seasons/files/9627355",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (938643, 5109692): {
        "mod_ids": ["melody"],
        "classification": "CLIENT_ONLY",
        "reason": "Exact CurseForge file 5109692 (Melody 1.0.3 for Forge 1.20.1-1.20.4) is a client-only library and its exact file page declares Environment=Client.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/melody/files/5109692",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (410295, 5028413): {
        "mod_ids": ["konkrete"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 5028413 (Konkrete 1.8.0 for Forge 1.20-1.20.1) declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/konkrete/files/5028413",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (955399, 5770232): {
        "mod_ids": ["glitchcore"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 5770232 (GlitchCore Forge 1.20.1-1.0.0.60) is a Forge 1.20.1 release under the Client & Server project environment.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/glitchcore/files/5770232",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1064999, 6522473): {
        "mod_ids": ["sillyism"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 6522473 (Sillyism 1.0.1 for Minecraft 1.20.1 Forge) is covered by the exact file page's Client & Server environment.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/sillyism/files/6522473",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (309927, 6406027): {
        "mod_ids": ["curios"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 6406027 (Curios API 5.14.0+1.20.1 for Forge/NeoForge) is covered by the exact file page's Client & Server environment.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/curios/files/6406027",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "supported_loaders": ["forge", "neoforge"],
    },
    (1370540, 7800837): {
        "mod_ids": ["seasonal_integration"],
        "classification": "SERVER_REQUIRED",
        "reason": "Exact CurseForge file 7800837 (Seasonal Integration 1.5.0 for Minecraft 1.20-1.20.6) is a server-environment Forge/NeoForge/Fabric release and includes Minecraft 1.20.1.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/seasonal-integration/files/7800837",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "supported_loaders": ["forge", "neoforge", "fabric"],
    },
    (32274, 9743452): {
        "mod_ids": ["journeymap"],
        "classification": "BOTH_SIDES",
        "reason": "Exact CurseForge file 9743452 (JourneyMap 6.0.8 for Minecraft 1.20.1 Forge) is covered by the exact file page's Client & Server environment.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/journeymap/files/9743452",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (964194, 9704009): {
        "mod_ids": ["extraquests"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 9704009 belongs to ExtraQuests, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/extraquests",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (231951, 6206989): {
        "mod_ids": ["immersiveengineering"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 6206989 belongs to Immersive Engineering, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/immersive-engineering",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (368825, 8697044): {
        "mod_ids": ["inventoryessentials"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 8697044 declares Environment=Client & Server on its CurseForge file page.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/inventory-essentials/files/8697044",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (509285, 6373226): {
        "mod_ids": ["createdeco"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 6373226 belongs to Create Deco, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/create-deco/files/6373226",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1259952, 7894327): {
        "mod_ids": ["cynosure"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 7894327 belongs to Cynosure, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/cynosure",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (885449, 4889101): {
        "mod_ids": ["epherolib"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 4889101 belongs to EpheroLib, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/epherolib",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1700252, 9307455): {
        "mod_ids": ["powergen"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 9307455 declares Environment=Client & Server; its description says to install on the server and every client.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/power-generators/files/9307455",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (429235, 4810975): {
        "mod_ids": ["ferritecore"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 4810975 declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/ferritecore/files/4810975",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "supported_loaders": ["forge", "neoforge"],
    },
    (704113, 5486070): {
        "mod_ids": ["botarium"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 5486070 belongs to Botarium, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/botarium",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "supported_loaders": ["forge", "neoforge"],
    },
    (1318310, 8954729): {
        "mod_ids": ["northstar"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 8954729 belongs to Create: Northstar - Redux, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/northstar-redux/files/8954729",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "supported_loaders": ["forge", "neoforge"],
    },
    (1490903, 7785033): {
        "mod_ids": ["cqtzs_drugs_mod"],
        "classification": "SERVER_REQUIRED",
        "reason": "Exact 1.20.1 Forge file 7785033 declares Environment=Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/cqtzs-medicine-mod/files/7785033",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1600514, 9307053): {
        "mod_ids": ["create_quarry"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 9307053 belongs to Create: Quarry, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/create-quarry/files/9307053",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1604200, 8599645): {
        "mod_ids": ["civ"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 8599645 belongs to Salami's Substances: Illicit, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/salamis-substances-illicit",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (326652, 8889041): {
        "mod_ids": ["cupboard"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 8889041 belongs to Cupboard, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/cupboard/files/8889041",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "supported_loaders": ["forge", "neoforge"],
    },
    (1486450, 8065080): {
        "mod_ids": ["unife"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 8065080 belongs to Create: UniFE, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/unife",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "supported_loaders": ["forge", "neoforge"],
    },
    (1303234, 6748857): {
        "mod_ids": ["deadout"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 6748857 declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/deadout-medical-supplies/files/6748857",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1253742, 8109844): {
        "mod_ids": ["integrated_lucky_blocks"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 8109844 belongs to Integrated Lucky Blocks, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/integrated-lucky-blocks",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1305832, 7377484): {
        "mod_ids": ["simple_drugs"],
        "classification": "SERVER_REQUIRED",
        "reason": "Exact 1.20.1 Forge file 7377484 declares Environment=Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/simple-substances-forge/files/7377484",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1088354, 9271588): {
        "mod_ids": ["tleveling"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 9271588 declares Environment=Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/tinkers-tool-leveling-2/files/9271588",
        "minecraft_version": "1.20.1",
        "loader": "forge",
    },
    (1474436, 9565357): {
        "mod_ids": ["addictives"],
        "classification": "BOTH_SIDES",
        "reason": "Exact 1.20.1 Forge file 9565357 belongs to Create: Addictives, whose CurseForge Environment is Client & Server.",
        "source": "https://www.curseforge.com/minecraft/mc-mods/create-addictives/files/9565357",
        "minecraft_version": "1.20.1",
        "loader": "forge",
        "supported_loaders": ["forge", "neoforge"],
    },
}


def _inspect_mod_archive(path: Path | bytes) -> dict:
    """Inspect loader metadata and Jar-in-Jar metadata without scanning class references."""
    result = {
        "classification": "UNKNOWN",
        "reason": "No authoritative metadata established dedicated-server compatibility.",
        "mod_ids": [],
        "mod_names": [],
        "mod_versions": {},
        "minecraft_version": "",
        "minecraft_version_requirement": "",
        "loader": "unknown",
        "loader_version_requirement": "",
        "metadata_files": [],
        "evidence": [],
        "embedded_mods": [],
        "embedded_dependencies": [],
        "dependency_side_declarations": [],
        "declared_dependencies": [],
        "entrypoints": [],
    }
    try:
        # The shared loader adapter is the first compatibility pass. The
        # existing Forge-specific inspector remains responsible for richer
        # legacy/Jar-in-Jar evidence, so this does not replace it.
        generic_details = inspect_loader_metadata(path)
        if generic_details.get("loader") in {"fabric", "quilt"}:
            result.update(
                {
                    k: v
                    for k, v in generic_details.items()
                    if k
                    in {
                        "classification",
                        "reason",
                        "loader",
                        "loader_version_requirement",
                        "mod_ids",
                        "mod_versions",
                        "mod_names",
                        "minecraft_version_requirement",
                        "metadata_files",
                        "declared_dependencies",
                        "dependency_side_declarations",
                        "entrypoints",
                        "archive_sha256",
                    }
                }
            )
            result["evidence"] = list(generic_details.get("evidence", []))
            result["shared_loader_inspection"] = True
        if isinstance(path, bytes):
            result["archive_sha256"] = hashlib.sha256(path).hexdigest()
            source = io.BytesIO(path)
        else:
            digest = hashlib.sha256()
            with Path(path).open("rb") as raw_archive:
                for chunk in iter(lambda: raw_archive.read(1024 * 1024), b""):
                    digest.update(chunk)
            result["archive_sha256"] = digest.hexdigest()
            source = Path(path)
        with zipfile.ZipFile(source) as archive:
            names = {
                name.replace("\\", "/").casefold(): name for name in archive.namelist()
            }
            # Fabric and Quilt explicitly define the runtime environment.
            for key, loader_name in (
                ("fabric.mod.json", "fabric"),
                ("quilt.mod.json", "quilt"),
            ):
                actual = names.get(key)
                if not actual:
                    continue
                data = json.loads(archive.read(actual).decode("utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError(f"{actual} is not a JSON object")
                loader_data = (
                    data.get("quilt_loader", {}) if loader_name == "quilt" else data
                )
                if not isinstance(loader_data, dict):
                    loader_data = {}
                mod_id = (
                    str(loader_data.get("id", data.get("id", ""))).strip().casefold()
                )
                version = str(
                    loader_data.get("version", data.get("version", ""))
                ).strip()
                name = str(loader_data.get("name", data.get("name", mod_id))).strip()
                env = (
                    str(loader_data.get("environment", data.get("environment", "")))
                    .strip()
                    .casefold()
                )
                result["loader"] = loader_name
                result["metadata_files"].append(actual)
                if mod_id:
                    result["mod_ids"].append(mod_id)
                    result["mod_versions"][mod_id] = version
                    result["mod_names"].append(name or mod_id)
                depends = loader_data.get("depends", data.get("depends", {}))
                if isinstance(depends, dict) and depends.get("minecraft") is not None:
                    result["minecraft_version_requirement"] = str(depends["minecraft"])
                elif isinstance(depends, list):
                    minecraft_dep = next(
                        (
                            dep
                            for dep in depends
                            if isinstance(dep, dict)
                            and str(dep.get("id", dep.get("modId", ""))).casefold()
                            == "minecraft"
                        ),
                        None,
                    )
                    if minecraft_dep:
                        result["minecraft_version_requirement"] = str(
                            minecraft_dep.get(
                                "versions", minecraft_dep.get("version", "")
                            )
                        )
                if isinstance(loader_data.get("entrypoints"), dict):
                    result["entrypoints"].append(
                        {
                            "source": actual,
                            "kind": "entrypoints",
                            "value": loader_data.get("entrypoints"),
                        }
                    )
                dependency_groups = (
                    ("depends", "required"),
                    ("recommends", "optional"),
                    ("suggests", "optional"),
                    ("breaks", "incompatible"),
                    ("conflicts", "incompatible"),
                )
                for field_name, relation in dependency_groups:
                    values = loader_data.get(field_name, {})
                    if not isinstance(values, dict):
                        continue
                    for dependency_id, version_range in values.items():
                        result["declared_dependencies"].append(
                            {
                                "parent_mod_id": mod_id,
                                "mod_id": str(dependency_id).casefold(),
                                "version_range": str(version_range),
                                "relation": relation,
                                "source": actual,
                            }
                        )
                env_map = {
                    "client": (
                        "CLIENT_ONLY",
                        "Loader metadata declares client environment.",
                    ),
                    "server": (
                        "SERVER_REQUIRED",
                        "Loader metadata declares server environment.",
                    ),
                    "*": (
                        "BOTH_SIDES",
                        "Loader metadata declares support for both environments.",
                    ),
                    "both": (
                        "BOTH_SIDES",
                        "Loader metadata declares support for both environments.",
                    ),
                }
                if env in env_map:
                    result["classification"], result["reason"] = env_map[env]
                    result["evidence"].append(
                        {"source": actual, "detail": f"environment={env}"}
                    )
                else:
                    result["evidence"].append(
                        {
                            "source": actual,
                            "detail": "No recognized environment declaration.",
                        }
                    )
                break

            # Forge and NeoForge metadata identify mods/loader/dependency requirements,
            # but dependency side=BOTH is NOT a declaration that the mod itself is both-side.
            if not result["mod_ids"]:
                for key, loader_name in (
                    ("meta-inf/mods.toml", "forge"),
                    ("meta-inf/neoforge.mods.toml", "neoforge"),
                ):
                    actual = names.get(key)
                    if not actual:
                        continue
                    data = tomllib.loads(archive.read(actual).decode("utf-8-sig"))
                    result["loader"] = loader_name
                    result["loader_version_requirement"] = str(
                        data.get("loaderVersion", "")
                    ).strip()
                    result["metadata_files"].append(actual)
                    mods = data.get("mods", [])
                    dependencies = data.get("dependencies", {})
                    if isinstance(mods, list):
                        for mod in mods:
                            if not isinstance(mod, dict):
                                continue
                            mod_id = str(mod.get("modId", "")).strip().casefold()
                            if not mod_id:
                                continue
                            version = str(mod.get("version", "")).strip()
                            if version.startswith("${"):
                                version = ""
                            display_name = str(mod.get("displayName", mod_id)).strip()
                            result["mod_ids"].append(mod_id)
                            result["mod_versions"][mod_id] = version
                            result["mod_names"].append(display_name or mod_id)
                            dep_entries = (
                                dependencies.get(mod_id, [])
                                if isinstance(dependencies, dict)
                                else []
                            )
                            if isinstance(dep_entries, list):
                                for dep in dep_entries:
                                    if (
                                        isinstance(dep, dict)
                                        and str(dep.get("modId", "")).casefold()
                                        == "minecraft"
                                    ):
                                        result["minecraft_version_requirement"] = str(
                                            dep.get("versionRange", "")
                                        )
                                        break
                    # Forge's dependency.side values declare where a
                    # dependency is needed, not where the containing mod runs.
                    # displayTest is a network-listing handshake, not a side
                    # declaration. Forge 1.20.1 has no general mod-side field.
                    dependency_sides = []
                    if isinstance(dependencies, dict):
                        for parent_mod_id, dep_entries in dependencies.items():
                            if not isinstance(dep_entries, list):
                                continue
                            for dep in dep_entries:
                                if not isinstance(dep, dict) or not dep.get("modId"):
                                    continue
                                result["declared_dependencies"].append(
                                    {
                                        "parent_mod_id": str(parent_mod_id).casefold(),
                                        "mod_id": str(dep.get("modId", "")).casefold(),
                                        "version_range": str(
                                            dep.get("versionRange", "")
                                        ),
                                        "relation": (
                                            "required"
                                            if dep.get("mandatory", True) is not False
                                            else "optional"
                                        ),
                                        "mandatory": dep.get("mandatory", True),
                                        "side": str(dep.get("side", "BOTH")).upper(),
                                        "ordering": str(dep.get("ordering", "")),
                                        "source": actual,
                                    }
                                )
                                if dep.get("side"):
                                    dependency_sides.append(
                                        {
                                            "parent_mod_id": str(parent_mod_id),
                                            "dependency_mod_id": str(
                                                dep.get("modId", "")
                                            ),
                                            "side": str(dep.get("side", "")).upper(),
                                            "mandatory": dep.get("mandatory"),
                                        }
                                    )
                    result["dependency_side_declarations"] = dependency_sides
                    result["reason"] = (
                        "Forge/NeoForge metadata identifies the mod and loader but does not declare "
                        "the mod's own physical side. Dependency side declarations are recorded "
                        "separately and are not misapplied to the parent mod."
                    )
                    result["evidence"].append(
                        {
                            "source": actual,
                            "detail": (
                                "Forge/NeoForge mod identity and loader metadata found; "
                                f"dependency-side declarations={dependency_sides!r}; displayTest is not a side declaration."
                            ),
                        }
                    )
                    break

            # Legacy Forge metadata has a direct modSide declaration. Some
            # transitional archives contain both mods.toml and mcmod.info, so
            # inspect it even when modern metadata already supplied mod IDs.
            if "mcmod.info" in names:
                actual = names["mcmod.info"]
                legacy = json.loads(archive.read(actual).decode("utf-8-sig"))
                entries = legacy if isinstance(legacy, list) else [legacy]
                side_records = []
                modern_ids = set(result["mod_ids"])
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    mod_id = (
                        str(entry.get("modid", entry.get("modId", "")))
                        .strip()
                        .casefold()
                    )
                    if mod_id:
                        if mod_id not in result["mod_ids"]:
                            result["mod_ids"].append(mod_id)
                            result["mod_versions"][mod_id] = str(
                                entry.get("version", "")
                            )
                            result["mod_names"].append(str(entry.get("name", mod_id)))
                    side = str(entry.get("modSide", "")).strip().casefold()
                    mapping = {
                        "client": (
                            "CLIENT_ONLY",
                            "Legacy Forge metadata declares client-only mod side.",
                        ),
                        "server": (
                            "SERVER_REQUIRED",
                            "Legacy Forge metadata declares server-only mod side.",
                        ),
                        "both": (
                            "BOTH_SIDES",
                            "Legacy Forge metadata supports both sides.",
                        ),
                    }
                    if side in mapping and (
                        not modern_ids or not mod_id or mod_id in modern_ids
                    ):
                        side_records.append((mapping[side][0], side, mod_id))
                distinct_sides = {record[0] for record in side_records}
                if len(distinct_sides) == 1:
                    legacy_classification = next(iter(distinct_sides))
                    existing_classification = result.get("classification", "UNKNOWN")
                    if existing_classification not in {
                        "UNKNOWN",
                        legacy_classification,
                    }:
                        if {existing_classification, legacy_classification} == {
                            "SERVER_REQUIRED",
                            "BOTH_SIDES",
                        }:
                            classification = "BOTH_SIDES"
                        else:
                            classification = "UNKNOWN"
                            result["reason"] = (
                                "Modern loader metadata and legacy mcmod.info declare conflicting side compatibility."
                            )
                    else:
                        classification = legacy_classification
                    result["classification"] = classification
                    if classification != "UNKNOWN":
                        result["reason"] = {
                            "CLIENT_ONLY": "Legacy Forge mcmod.info explicitly declares modSide=CLIENT.",
                            "SERVER_REQUIRED": "Legacy Forge mcmod.info explicitly declares modSide=SERVER.",
                            "BOTH_SIDES": "Legacy Forge mcmod.info explicitly declares modSide=BOTH.",
                        }[classification]
                    result["evidence"].append(
                        {
                            "source": actual,
                            "detail": "; ".join(
                                f"modId={mod_id or '(unspecified)'} modSide={side}"
                                for _, side, mod_id in side_records
                            ),
                        }
                    )
                elif len(distinct_sides) > 1:
                    result["classification"] = "UNKNOWN"
                    result["reason"] = (
                        "Legacy mcmod.info contains conflicting modSide declarations."
                    )
                    result["evidence"].append(
                        {
                            "source": actual,
                            "detail": f"Conflicting modSide declarations: {side_records!r}",
                        }
                    )
                elif entries:
                    result["evidence"].append(
                        {
                            "source": actual,
                            "detail": "Legacy metadata was inspected; no matching explicit modSide declaration was found.",
                        }
                    )
                if actual not in result["metadata_files"]:
                    result["metadata_files"].append(actual)

            # Inspect Jar-in-Jar nested mod metadata for reporting and reviewed identity matching.
            jarjar_name = names.get("meta-inf/jarjar/metadata.json")
            if jarjar_name:
                result["metadata_files"].append(jarjar_name)
                try:
                    payload = json.loads(archive.read(jarjar_name).decode("utf-8-sig"))
                    for item in (
                        payload.get("jars", []) if isinstance(payload, dict) else []
                    ):
                        if not isinstance(item, dict):
                            continue
                        nested_path = (
                            str(item.get("path", "")).replace("\\", "/").lstrip("/")
                        )
                        nested_name = names.get(nested_path.casefold())
                        identifier = (
                            item.get("identifier", {})
                            if isinstance(item.get("identifier"), dict)
                            else {}
                        )
                        version_info = (
                            item.get("version", {})
                            if isinstance(item.get("version"), dict)
                            else {}
                        )
                        provider = {
                            "artifact": ":".join(
                                str(identifier.get(key, ""))
                                for key in ("group", "artifact")
                            ).strip(":"),
                            "artifact_version": str(
                                version_info.get("artifactVersion", "")
                            ),
                            "version_range": str(version_info.get("range", "")),
                            "path": nested_name or nested_path,
                            "mod_ids": [],
                        }
                        result["embedded_dependencies"].append(provider)
                        if not nested_name or not nested_name.casefold().endswith(
                            ".jar"
                        ):
                            continue
                        info = archive.getinfo(nested_name)
                        if info.file_size > 64 * 1024 * 1024:
                            continue
                        with zipfile.ZipFile(
                            io.BytesIO(archive.read(nested_name))
                        ) as nested:
                            nested_names = {n.casefold(): n for n in nested.namelist()}
                            nested_meta = next(
                                (
                                    nested_names[k]
                                    for k in (
                                        "meta-inf/mods.toml",
                                        "meta-inf/neoforge.mods.toml",
                                    )
                                    if k in nested_names
                                ),
                                None,
                            )
                            if nested_meta:
                                nested_data = tomllib.loads(
                                    nested.read(nested_meta).decode("utf-8-sig")
                                )
                                for mod in nested_data.get("mods", []):
                                    if isinstance(mod, dict) and mod.get("modId"):
                                        mod_id = str(mod["modId"]).casefold()
                                        provider["mod_ids"].append(mod_id)
                                        result["embedded_mods"].append(
                                            {
                                                "mod_id": mod_id,
                                                "name": str(
                                                    mod.get("displayName", mod["modId"])
                                                ),
                                                "version": str(mod.get("version", "")),
                                                "path": nested_name,
                                            }
                                        )
                            else:
                                nested_fabric = nested_names.get("fabric.mod.json")
                                nested_quilt = nested_names.get("quilt.mod.json")
                                nested_json = (
                                    nested.read(nested_fabric or nested_quilt).decode(
                                        "utf-8-sig"
                                    )
                                    if (nested_fabric or nested_quilt)
                                    else ""
                                )
                                if nested_json:
                                    nested_data = json.loads(nested_json)
                                    nested_loader = (
                                        nested_data.get("quilt_loader", {})
                                        if nested_quilt
                                        else nested_data
                                    )
                                    if not isinstance(nested_loader, dict):
                                        nested_loader = {}
                                    mod_id = str(
                                        nested_loader.get(
                                            "id", nested_data.get("id", "")
                                        )
                                    ).casefold()
                                    if mod_id:
                                        provider["mod_ids"].append(mod_id)
                                        result["embedded_mods"].append(
                                            {
                                                "mod_id": mod_id,
                                                "name": str(
                                                    nested_loader.get(
                                                        "name",
                                                        nested_data.get("name", mod_id),
                                                    )
                                                ),
                                                "version": str(
                                                    nested_loader.get(
                                                        "version",
                                                        nested_data.get("version", ""),
                                                    )
                                                ),
                                                "path": nested_name,
                                            }
                                        )
                except (
                    KeyError,
                    TypeError,
                    ValueError,
                    zipfile.BadZipFile,
                    UnicodeDecodeError,
                ):
                    result["evidence"].append(
                        {
                            "source": jarjar_name,
                            "detail": "Jar-in-Jar metadata was present but could not be fully inspected.",
                        }
                    )
    except (
        OSError,
        zipfile.BadZipFile,
        EOFError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        tomllib.TOMLDecodeError,
    ) as exc:
        result["reason"] = f"Mod metadata could not be parsed: {exc}"
        result["evidence"].append({"source": "archive", "detail": result["reason"]})
    return result


def _apply_known_mod_compatibility(
    details: dict,
    *,
    project_id: int | None = None,
    file_id: int | None = None,
) -> dict:
    """Apply reviewed evidence only to the exact CurseForge file or exact binary."""
    if details.get("classification") != "UNKNOWN":
        return details
    exact_record = _KNOWN_FILE_COMPATIBILITY.get((project_id, file_id))
    candidates = list(details.get("mod_ids", []))
    # Some legitimate Forge libraries (notably Kotlin for Forge) expose no
    # ordinary mod ID in their JAR metadata. An exact, reviewed CurseForge
    # project+file match is still authoritative when the archive has no IDs;
    # if IDs are present, they must agree with the reviewed record.
    if exact_record and not candidates:
        candidates = [""]
    for mod_id in candidates:
        version = str(details.get("mod_versions", {}).get(mod_id, "")).strip()
        record = None
        if exact_record:
            expected_mod_ids = exact_record.get("mod_ids", [])
            observed_ids = set(details.get("mod_ids", []))
            if (
                observed_ids.intersection(expected_mod_ids)
                if expected_mod_ids
                else bool(observed_ids)
                or exact_record.get("allow_missing_mod_id", False)
            ):
                record = exact_record
        elif mod_id:
            record = _KNOWN_MOD_COMPATIBILITY.get(
                (mod_id, version)
            ) or _KNOWN_MOD_COMPATIBILITY.get((mod_id, "*"))
        if not record:
            continue
        expected_project = record.get("project_id")
        expected_file = record.get("file_id")
        if expected_project is not None or expected_file is not None:
            exact_file_match = (
                project_id is not None
                and file_id is not None
                and project_id == expected_project
                and file_id == expected_file
            )
            exact_binary_match = bool(
                record.get("sha256")
                and details.get("archive_sha256")
                and details.get("archive_sha256").casefold()
                == record["sha256"].casefold()
            )
            if not exact_file_match and not exact_binary_match:
                continue
        supported_loaders = record.get(
            "supported_loaders", [record.get("loader", "unknown")]
        )
        if details.get("loader") not in {"unknown", *supported_loaders}:
            continue
        details["classification"] = record["classification"]
        details["reason"] = record["reason"]
        details.setdefault("evidence", []).append(
            {"source": record["source"], "detail": record["reason"]}
        )
        details["minecraft_version"] = details.get("minecraft_version") or record.get(
            "minecraft_version", ""
        )
        details["loader"] = (
            details.get("loader")
            if details.get("loader") != "unknown"
            else record.get("loader", "unknown")
        )
        if record.get("supported_loaders"):
            details["supported_loaders"] = list(record["supported_loaders"])
        details["curseforge_project_id"] = project_id or record.get("project_id")
        details["curseforge_file_id"] = file_id or record.get("file_id")
        break
    return details


def _normalize_unknown_mod_policy(value: str) -> str:
    """Strict server builds never install an unknown mod, even under legacy settings."""
    requested = str(value or "exclude").strip().casefold()
    if requested not in {"exclude", "include", "include_with_warning", "ask"}:
        raise ValueError("unknown_mod_policy must be 'exclude'.")
    if requested != "exclude":
        LOGGER.warning(
            "Legacy unknown-mod policy '%s' is overridden: unknown compatibility is excluded pending review.",
            requested,
        )
    return "exclude"


def _merge_compatibility_signals(
    metadata_classification: str,
    metadata_reason: str,
    archive_details: dict,
) -> tuple[str, str]:
    archive_classification = archive_details.get("classification", "UNKNOWN")
    if metadata_classification != "UNKNOWN" and archive_classification != "UNKNOWN":
        if metadata_classification != archive_classification:
            # A CurseForge serverSide=required declaration confirms server
            # support but does not, by itself, say the client side is
            # unsupported. It is therefore compatible with a stronger
            # exact-file Client & Server declaration.
            if {metadata_classification, archive_classification} == {
                "SERVER_REQUIRED",
                "BOTH_SIDES",
            }:
                return "BOTH_SIDES", (
                    "CurseForge metadata confirms server-side support and exact-file/archive evidence "
                    "confirms that the mod supports both client and server."
                )
            return "UNKNOWN", (
                "CurseForge and embedded loader metadata disagree about side compatibility; "
                "the file is held for review."
            )
    if metadata_classification != "UNKNOWN":
        return metadata_classification, metadata_reason
    if archive_classification != "UNKNOWN":
        return archive_classification, archive_details.get("reason", "")
    return "UNKNOWN", metadata_reason or archive_details.get(
        "reason", "No compatibility evidence was found."
    )


def _preserve_compatibility_review_archive(
    source: Path,
    review_directory: Path,
    project_id: int | None,
    file_id: int | None,
    filename: str,
    report: dict,
) -> str:
    """Keep an inspected UNKNOWN JAR outside the live mods directory for review."""
    source = Path(source)
    if not source.is_file():
        return ""
    review_directory.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name or source.name)
    prefix = f"{project_id or 'unknown'}-{file_id or 'unknown'}-"
    target = review_directory / f"{prefix}{safe_name}"
    if target.exists():
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        if hashlib.sha256(target.read_bytes()).hexdigest() != source_hash:
            target = review_directory / f"{prefix}{source_hash[:12]}-{safe_name}"
    if not target.exists():
        shutil.copy2(source, target)
    try:
        relative = target.relative_to(review_directory.parent).as_posix()
    except ValueError:
        relative = str(target)
    entry = {
        "project_id": project_id,
        "file_id": file_id,
        "filename": filename,
        "review_archive": relative,
        "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
    }
    if entry not in report.setdefault("pending_review_archives", []):
        report["pending_review_archives"].append(entry)
    return relative


def _record_compatibility_decision(
    report: dict,
    entry: dict,
    details: dict,
    *,
    curseforge_metadata: dict | None = None,
) -> None:
    _attach_compatibility_details(
        entry,
        details,
        curseforge_metadata=curseforge_metadata,
        decision=entry.get("action", "review"),
    )
    report.setdefault("mod_compatibility_decisions", []).append(dict(entry))


def _archive_target_incompatibility(
    details: dict,
    expected_minecraft_version: str = "",
    expected_loader_id: str = "",
) -> str:
    target_loader = str(expected_loader_id).split("-", 1)[0].casefold()
    detected_loader = str(details.get("loader", "unknown")).casefold()
    reviewed_loaders = {
        str(item).casefold() for item in details.get("supported_loaders", [])
    }
    if (
        target_loader
        and detected_loader not in {"", "unknown", target_loader}
        and target_loader not in reviewed_loaders
    ):
        return (
            f"Mod loader mismatch: archive metadata declares {detected_loader}, "
            f"but the server pack targets {target_loader}."
        )
    if expected_minecraft_version:
        detected_mc = str(details.get("minecraft_version", "")).strip()
        if detected_mc and detected_mc != expected_minecraft_version:
            return (
                f"Minecraft version mismatch: archive metadata targets {detected_mc}, "
                f"but the server pack targets {expected_minecraft_version}."
            )
        requirement = str(details.get("minecraft_version_requirement", "")).strip()
        if (
            requirement
            and version_satisfies(expected_minecraft_version, requirement) is False
        ):
            return (
                f"Minecraft version mismatch: mod requires {requirement}, "
                f"server pack targets {expected_minecraft_version}."
            )
    # Forge/NeoForge mods.toml has a separate loaderVersion interval. The
    # loader family check above is not sufficient: a Forge 47.x JAR can still
    # require a newer Forge build than the target pack provides.
    loader_requirement = str(details.get("loader_version_requirement", "")).strip()
    target_loader_version = (
        str(expected_loader_id).split("-", 1)[1].strip()
        if "-" in str(expected_loader_id)
        else ""
    )
    if loader_requirement and target_loader_version:
        loader_match = version_satisfies(target_loader_version, loader_requirement)
        if loader_match is False:
            return (
                f"Loader version mismatch: mod requires {detected_loader} {loader_requirement}, "
                f"but the server pack provides {target_loader_version}."
            )
    return ""


def _classify_mod_archive(path: Path | bytes) -> tuple[str, str]:
    details = _apply_known_mod_compatibility(_inspect_mod_archive(path))
    return details["classification"], details["reason"]


def _attach_compatibility_details(
    entry: dict,
    details: dict,
    *,
    curseforge_metadata: dict | None = None,
    decision: str | None = None,
) -> dict:
    metadata = curseforge_metadata or {}
    mod = metadata.get("mod") if isinstance(metadata.get("mod"), dict) else {}
    ids = details.get("mod_ids", [])
    names = details.get("mod_names", [])
    raw_classification = entry.get(
        "classification", details.get("classification", "UNKNOWN")
    )
    canonical_classification = {
        "SERVER_REQUIRED": "SERVER_ONLY",
        "BOTH_SIDES": "CLIENT_AND_SERVER",
        "CLIENT_ONLY": "CLIENT_ONLY",
        "UNKNOWN": "UNKNOWN",
        "INCOMPATIBLE": "INCOMPATIBLE",
    }.get(raw_classification, "UNKNOWN")
    # Keep the detailed physical-side classification above for diagnostics,
    # while exposing the four stable decision values requested by report
    # consumers. UNKNOWN is a review state, never a client-only decision.
    decision_classification = {
        "SERVER_REQUIRED": "SERVER_COMPATIBLE",
        "BOTH_SIDES": "SERVER_COMPATIBLE",
        "CLIENT_ONLY": "CLIENT_ONLY",
        "INCOMPATIBLE": "INCOMPATIBLE",
        "UNKNOWN": "UNKNOWN_REQUIRES_REVIEW",
    }.get(raw_classification, "UNKNOWN_REQUIRES_REVIEW")
    install_action = decision or entry.get("action", "review")
    blocks_ready = decision_classification == "UNKNOWN_REQUIRES_REVIEW" or str(
        install_action
    ).casefold() in {"failed", "pending", "review"}
    evidence = details.get("evidence", [])
    unknown_reason_category = details.get("unknown_reason_category", "")
    if raw_classification == "UNKNOWN":
        metadata_sources = [metadata, mod]
        explicit_environment = any(
            _normalize_curseforge_environment(str(source.get("environment", "")))
            not in {"", "not set", "unknown"}
            for source in metadata_sources
            if isinstance(source, dict)
        )
        explicit_side_fields = any(
            any(
                key in source
                for key in (
                    "clientSide",
                    "serverSide",
                    "isClientSide",
                    "isServerSide",
                    "isClientSideOnly",
                    "isServerSideOnly",
                    "clientOnly",
                    "serverOnly",
                )
            )
            for source in metadata_sources
            if isinstance(source, dict)
        )
        if not explicit_environment and not explicit_side_fields:
            unknown_reason_category = "missing_curseforge_environment"
    evidence_sources = list(
        dict.fromkeys(
            str(item.get("source", ""))
            for item in evidence
            if isinstance(item, dict) and item.get("source")
        )
    )
    entry.update(
        {
            "decision": decision_classification,
            "installation_action": install_action,
            "blocks_ready": blocks_ready,
            "compatibility_classification": canonical_classification,
            "archive_inspected": bool(details.get("archive_sha256")),
            "mod_name": str(
                metadata.get("displayName")
                or mod.get("name")
                or (names[0] if names else entry.get("filename", "Unknown mod"))
            ),
            "mod_id": ids[0] if ids else "unknown",
            "mod_ids": ids,
            "mod_versions": details.get("mod_versions", {}),
            "minecraft_version": details.get("minecraft_version")
            or _metadata_minecraft_version(metadata),
            "minecraft_version_requirement": details.get(
                "minecraft_version_requirement", ""
            ),
            "loader": (
                details.get("loader")
                if details.get("loader") not in {None, "", "unknown"}
                else _metadata_loader(metadata)
            ),
            "loader_version_requirement": details.get("loader_version_requirement", ""),
            "side_compatibility": (
                "UNKNOWN"
                if raw_classification == "INCOMPATIBLE"
                else canonical_classification
            ),
            "installation_decision": decision or entry.get("action", "review"),
            "evidence": evidence,
            "evidence_sources": evidence_sources,
            "metadata_files": details.get("metadata_files", []),
            "embedded_mods": details.get("embedded_mods", []),
            "embedded_dependencies": details.get("embedded_dependencies", []),
            "dependency_side_declarations": details.get(
                "dependency_side_declarations", []
            ),
            "declared_dependencies": details.get("declared_dependencies", []),
            "curseforge_dependency_side_declarations": [
                {
                    "dependency_project_id": dependency.get("modId"),
                    "side": str(
                        dependency.get("side", dependency.get("serverSide", ""))
                    ).upper(),
                    "relation_type": dependency.get("relationType"),
                    "required": dependency.get("required"),
                }
                for dependency in metadata.get("dependencies", [])
                if isinstance(dependency, dict)
                and (dependency.get("side") or dependency.get("serverSide"))
            ],
            "archive_sha256": details.get("archive_sha256", ""),
            "entrypoints": details.get("entrypoints", []),
            "service_declarations": details.get("service_declarations", []),
            "class_analysis": details.get("class_analysis", {}),
            "curseforge_environment_evidence": details.get(
                "curseforge_environment_evidence", {}
            ),
            "unknown_reason_category": unknown_reason_category,
        }
    )
    if entry.get("project_id") is not None:
        entry["curseforge_project_id"] = entry["project_id"]
        entry.setdefault("evidence", []).append(
            {
                "source": f"CurseForge file metadata {entry['project_id']}:{entry.get('file_id', 'unknown')}",
                "detail": entry.get("reason", "Compatibility metadata inspected."),
            }
        )
    if entry.get("file_id") is not None:
        entry["curseforge_file_id"] = entry["file_id"]
    if details.get("curseforge_project_id"):
        entry["curseforge_project_id"] = details["curseforge_project_id"]
        entry["curseforge_file_id"] = details.get("curseforge_file_id")
    if decision:
        entry["installation_decision"] = decision
    entry["reason"] = entry.get("reason") or details.get("reason", "")
    return entry


def _metadata_loader(metadata: dict) -> str:
    loader_type = metadata.get("modLoaderType")
    try:
        loader_number = int(loader_type)
    except (TypeError, ValueError):
        loader_number = None
    loader_by_number = {1: "forge", 4: "fabric", 5: "quilt", 6: "neoforge"}
    if loader_number in loader_by_number:
        return loader_by_number[loader_number]
    versions = metadata.get("gameVersions", [])
    if isinstance(versions, list):
        normalized = {str(value).strip().casefold() for value in versions}
        for loader in ("neoforge", "forge", "fabric", "quilt"):
            if loader in normalized:
                return loader
    return "unknown"


def _metadata_minecraft_version(metadata: dict) -> str:
    versions = metadata.get("gameVersions", [])
    if isinstance(versions, list):
        candidates = [
            str(value)
            for value in versions
            if re.fullmatch(r"\d+\.\d+(?:\.\d+)?", str(value))
        ]
        if len(candidates) == 1:
            return candidates[0]
    return ""


def _classify_override_asset(
    relative: Path,
    source_file: Path | None = None,
    content: bytes | None = None,
) -> tuple[str, str] | None:
    parts = [part.casefold() for part in relative.parts]
    if any(
        part in {"resourcepacks", "resource-packs", "resourcepack"} for part in parts
    ):
        return (
            "resource",
            "Resource-pack content is not installed on a dedicated server.",
        )
    if any(part in {"shaderpacks", "shader-packs", "shaderpack"} for part in parts):
        return "shader", "Shader-pack content is not installed on a dedicated server."
    if any(part in {"screenshots", "saves"} for part in parts):
        return "client", "Minecraft screenshots and local saves are client-only data."
    if relative.name.casefold() in {"options.txt", "servers.dat"}:
        return (
            "client",
            "Minecraft client preferences and server lists are not server data.",
        )
    inspect_zip = relative.suffix.casefold() == ".zip" and (
        content is not None or (source_file is not None and source_file.is_file())
    )
    if inspect_zip:
        try:
            if content is not None:
                zip_source = io.BytesIO(content)
            elif source_file is not None:
                zip_source = source_file
            else:
                return None
            with zipfile.ZipFile(zip_source) as archive:
                entries = {
                    entry.filename.replace("\\", "/").lstrip("/").casefold()
                    for entry in archive.infolist()
                }
        except (OSError, zipfile.BadZipFile, EOFError):
            entries = set()
        if any(
            name == "shaders.properties"
            or name.startswith("shaders/")
            or "/shaders/" in name
            for name in entries
        ):
            return "shader", "ZIP contents identify this as a shader pack."
        if "pack.mcmeta" in entries:
            return (
                "resource",
                "ZIP contents include resource-pack metadata (pack.mcmeta).",
            )
    if "config" in parts:
        if any(
            part in {"client", "clients", "client-config", "client-configs"}
            for part in parts
        ):
            return (
                "client",
                "The override path explicitly identifies this as client configuration.",
            )
        if (
            content is None
            and source_file
            and source_file.is_file()
            and source_file.stat().st_size <= 65536
        ):
            content = source_file.read_bytes()
        if content is not None and len(content) <= 65536:
            text = content.decode("utf-8", errors="replace")
            if re.search(
                r"(?im)^\s*(?:client[_-]?only|clientSideOnly|environment|side)\s*[:=]\s*['\"]?client\b",
                text,
            ):
                return (
                    "client",
                    "Configuration content explicitly declares client-only scope.",
                )
    return None


def inspect_server_pack(archive_path: Path) -> PackInspection:
    archive_path = Path(archive_path)
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        names = [entry.filename.replace("\\", "/").lstrip("/") for entry in entries]
        file_names = [
            entry.filename.replace("\\", "/").lstrip("/")
            for entry in entries
            if not entry.is_dir()
        ]
        top_level = sorted({name.split("/", 1)[0] for name in names if name})
        diagnostics = [
            f"ZIP contains {len(names)} entries.",
            "Top-level entries: " + (", ".join(top_level[:30]) or "(none)"),
        ]
        manifest_names = [
            name
            for name in file_names
            if PurePosixPath(name).name.lower() == "manifest.json"
        ]
        manifest_path = ""
        manifest = None
        if manifest_names:
            manifest_path = (
                "manifest.json"
                if "manifest.json" in manifest_names
                else manifest_names[0]
            )
            try:
                manifest = json.loads(archive.read(manifest_path).decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(
                    f"CurseForge manifest '{manifest_path}' is invalid: {exc}"
                ) from exc
            diagnostics.append(f"Manifest found: {manifest_path}.")

        startup_names = [
            name
            for name in file_names
            if (
                PurePosixPath(name).name.lower() in PREBUILT_MARKERS
                or PurePosixPath(name).name.lower().endswith("-server.jar")
                or PurePosixPath(name).name.lower().endswith("-universal.jar")
                or name.lower().endswith("/win_args.txt")
            )
            and not any(
                part.casefold() == "overrides"
                for part in PurePosixPath(name).parts[:-1]
            )
        ]
        installer_names = [
            name
            for name in file_names
            if PurePosixPath(name).name.lower().endswith("-installer.jar")
            and not any(
                part.casefold() == "overrides"
                for part in PurePosixPath(name).parts[:-1]
            )
        ]
        if startup_names:
            diagnostics.append(
                "Server startup markers: " + ", ".join(startup_names[:20])
            )
        if installer_names:
            diagnostics.append(
                "Forge installer artifacts: " + ", ".join(installer_names[:20])
            )

        if manifest is not None:
            if (
                manifest.get("manifestType") != "minecraftModpack"
                or manifest.get("manifestVersion") != 1
            ):
                raise ValueError(
                    "Unsupported CurseForge manifest format; cannot establish a supported server export "
                    "(it may be client-only)."
                )
            minecraft = manifest.get("minecraft", {})
            if not isinstance(minecraft, dict):
                raise ValueError(
                    "CurseForge manifest 'minecraft' metadata must be an object."
                )
            minecraft_version = str(minecraft.get("version", ""))
            loaders = minecraft.get("modLoaders", [])
            if not isinstance(loaders, list):
                raise ValueError(
                    "CurseForge manifest 'modLoaders' metadata must be a list."
                )
            primary_loader = next(
                (
                    item
                    for item in loaders
                    if isinstance(item, dict) and item.get("primary")
                ),
                None,
            )
            loader_id = str((primary_loader or {}).get("id", ""))
            pack_name = str(manifest.get("name", ""))
            files = manifest.get("files", [])
            if not isinstance(files, list):
                raise ValueError("CurseForge manifest 'files' metadata must be a list.")
            override_value = manifest.get("overrides", "overrides")
            if not isinstance(override_value, str):
                raise ValueError(
                    "CurseForge manifest 'overrides' metadata must be a path string."
                )
            override_value = override_value.replace("\\", "/")
            if override_value.strip():
                override_path = PurePosixPath(manifest_path).parent / PurePosixPath(
                    override_value
                )
                if (
                    override_path.is_absolute()
                    or ".." in override_path.parts
                    or any(part.endswith(":") for part in override_path.parts)
                ):
                    raise ValueError(
                        "CurseForge manifest contains an unsafe overrides path."
                    )
                overrides_path = (
                    "" if str(override_path) == "." else override_path.as_posix()
                )
            else:
                overrides_path = ""
            has_overrides = (
                any(
                    name == overrides_path
                    or name.startswith(overrides_path.rstrip("/") + "/")
                    for name in names
                )
                if overrides_path
                else False
            )
            if overrides_path and has_overrides:
                diagnostics.append(f"Overrides directory found: {overrides_path}.")
            diagnostics.append(
                f"Pack metadata: {pack_name or '(unnamed)'}; Minecraft {minecraft_version or '(missing)'}; "
                f"loader {loader_id or '(missing)'}; {len(files)} manifest file(s)."
            )

            if startup_names:
                return PackInspection(
                    "prebuilt_server",
                    tuple(diagnostics),
                    manifest_path,
                    manifest,
                    minecraft_version,
                    loader_id,
                    overrides_path,
                )

            server_indicators = (
                "server" in pack_name.casefold()
                or any(
                    name.lower() in {"server.properties", "eula.txt"}
                    for name in file_names
                )
                or any(
                    name.lower().endswith(("/server.properties", "/eula.txt"))
                    for name in file_names
                )
            )
            if not minecraft_version or not loader_id:
                return PackInspection(
                    "invalid_curseforge_export",
                    tuple(diagnostics),
                    manifest_path,
                    manifest,
                    minecraft_version,
                    loader_id,
                    overrides_path,
                )
            loader_family = loader_id.split("-", 1)[0].casefold()
            if loader_family not in {"forge", "fabric", "neoforge", "quilt"}:
                return PackInspection(
                    "unsupported_loader_export",
                    tuple(diagnostics),
                    manifest_path,
                    manifest,
                    minecraft_version,
                    loader_id,
                    overrides_path,
                )
            if server_indicators:
                diagnostics.append(
                    "Manifest is accompanied by dedicated-server markers."
                )
                return PackInspection(
                    "curseforge_server_export",
                    tuple(diagnostics),
                    manifest_path,
                    manifest,
                    minecraft_version,
                    loader_id,
                    overrides_path,
                )
            diagnostics.append(
                "Manifest is accepted as the authoritative client-modpack source for dedicated-server conversion."
            )
            return PackInspection(
                "curseforge_modpack",
                tuple(diagnostics),
                manifest_path,
                manifest,
                minecraft_version,
                loader_id,
                overrides_path,
            )

        if startup_names or installer_names:
            diagnostics.append(
                "No CurseForge manifest found; recognized a prebuilt server distribution."
            )
            return PackInspection("prebuilt_server", tuple(diagnostics))
        diagnostics.append("No manifest or dedicated-server startup files were found.")
        return PackInspection("unsupported", tuple(diagnostics))


def detect_pack_metadata(server_dir: Path):
    minecraft = ""
    forge = ""
    manifest = next(server_dir.rglob("manifest.json"), None)
    if manifest:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        minecraft = str(data.get("minecraft", {}).get("version", ""))
        loaders = data.get("minecraft", {}).get("modLoaders", [])
        for loader in loaders:
            if loader.get("primary") and str(loader.get("id", "")).startswith("forge-"):
                forge = str(loader["id"]).removeprefix("forge-")
    if not minecraft or not forge:
        for installer in server_dir.rglob("forge-*-installer.jar"):
            match = re.match(
                r"forge-(\d+\.\d+(?:\.\d+)?)-([\w.]+)-installer\.jar$",
                installer.name,
                re.IGNORECASE,
            )
            if match:
                minecraft = minecraft or match.group(1)
                forge = forge or match.group(2)
                break
    return minecraft, forge


def detect_server_directory(extract_dir: Path) -> Path:
    startup_names = {
        "run.bat",
        "run.sh",
        "start.bat",
        "start.sh",
        "startserver.bat",
        "startserver.sh",
        "start-server.bat",
        "server-start.bat",
        "launch.bat",
        "server.jar",
        "forge-server.jar",
    }
    for candidate in (extract_dir, *extract_dir.rglob("*")):
        if not candidate.is_dir():
            continue
        if any((candidate / name).is_file() for name in startup_names):
            return candidate
        if any(candidate.glob("forge-*-server.jar")) or any(
            candidate.glob("forge-*-universal.jar")
        ):
            return candidate
        if any(candidate.glob("libraries/net/minecraftforge/forge/*/win_args.txt")):
            return candidate
    raise FileNotFoundError(
        "No dedicated-server startup files were found. Confirm the selected archive is the server pack, not the client pack."
    )


def validate_server_pack(archive_path: Path) -> None:
    try:
        inspection = inspect_server_pack(archive_path)
    except zipfile.BadZipFile as exc:
        raise ValueError("Selected server pack is not a valid ZIP archive.") from exc
    for diagnostic in inspection.diagnostics:
        LOGGER.info("Server pack inspection: %s", diagnostic)
    if inspection.kind not in {
        "prebuilt_server",
        "curseforge_server_export",
        "curseforge_modpack",
    }:
        if inspection.kind == "client_only_export":
            raise ValueError(
                "This CurseForge archive appears to be a client-only modpack: it has no server launch files or server-specific metadata."
            )
        if inspection.kind == "unsupported_loader_export":
            raise ValueError(
                f"This CurseForge export uses unsupported loader '{inspection.loader_id}'."
            )
        if inspection.kind == "invalid_curseforge_export":
            raise ValueError(
                "The CurseForge manifest is missing required server metadata (Minecraft version or primary mod loader); "
                "this may be an invalid or client-only export."
            )
        raise ValueError(
            "The ZIP does not contain recognizable dedicated-server files or a supported CurseForge server export. "
            "Detected: " + inspection.kind
        )


def _safe_mod_filename(value: str) -> str:
    filename = Path(value.replace("\\", "/")).name
    if not filename or filename in {".", ".."}:
        raise ValueError(f"CurseForge returned an invalid mod filename: {value!r}")
    return "".join(
        char if char.isalnum() or char in "._- ()" else "_" for char in filename
    )


def _sha1_file(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _expected_sha1(metadata: dict) -> str:
    hashes = metadata.get("hashes", [])
    if not isinstance(hashes, list):
        return ""
    return next(
        (
            str(value.get("value", "")).lower()
            for value in hashes
            if isinstance(value, dict) and value.get("algo") == 1
        ),
        "",
    )


def _expected_sha256(metadata: dict) -> str:
    hashes = metadata.get("hashes", [])
    if not isinstance(hashes, list):
        return ""
    for value in hashes:
        if not isinstance(value, dict):
            continue
        algorithm = value.get("algorithm", value.get("algo"))
        named_algorithm = str(algorithm).strip().casefold()
        if named_algorithm in {"sha256", "sha-256"}:
            return str(value.get("value", "")).lower()
        sha256 = value.get("sha256")
        if isinstance(sha256, str) and sha256.strip():
            return sha256.strip().lower()
    return ""


def _expected_file_size(metadata: dict) -> int | None:
    value = metadata.get("fileLength")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _verify_file_metadata(
    path: Path,
    expected_sha1: str = "",
    expected_sha256: str = "",
    expected_size: int | None = None,
    project_id: int | None = None,
    file_id: int | None = None,
) -> None:
    identity = (
        f"CurseForge project {project_id}, file {file_id}: "
        if project_id is not None and file_id is not None
        else ""
    )
    if expected_size is not None and path.stat().st_size != expected_size:
        raise ValueError(
            f"{identity}Expected {expected_size} bytes, received {path.stat().st_size} "
            f"for '{path.name}'."
        )
    if expected_sha1 and _sha1_file(path).casefold() != expected_sha1.casefold():
        raise ValueError(f"{identity}SHA-1 validation failed for '{path.name}'.")
    if expected_sha256 and _sha256_file(path).casefold() != expected_sha256.casefold():
        raise ValueError(f"{identity}SHA-256 validation failed for '{path.name}'.")


def _looks_like_java_archive(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            if archive.testzip():
                return False
            names = {name.replace("\\", "/").casefold() for name in archive.namelist()}
    except (OSError, zipfile.BadZipFile, EOFError):
        return False
    return (
        "meta-inf/manifest.mf" in names
        or "meta-inf/mods.toml" in names
        or "fabric.mod.json" in names
        or "quilt.mod.json" in names
        or "mcmod.info" in names
        or any(name.endswith(".class") for name in names)
    )


def _copy_to_pending_assets(
    source: Path,
    destination: Path,
    filename: str,
    project_id: int,
    file_id: int,
) -> Path:
    if destination.is_symlink():
        raise ValueError(
            f"Refusing to store pending assets through a symbolic link: {destination}"
        )
    if destination.exists() and not destination.is_dir():
        raise NotADirectoryError(
            f"Pending asset location is not a directory: {destination}"
        )
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / filename
    if target.exists():
        if _sha256_file(target) == _sha256_file(source):
            return target
        target = destination / f"{project_id}-{file_id}-{filename}"
        if target.exists():
            if _sha256_file(target) == _sha256_file(source):
                return target
            raise FileExistsError(
                f"Refusing to overwrite a different pending asset at '{target}'."
            )
    temporary = destination / f".{project_id}-{file_id}-{uuid.uuid4().hex}.tmp"
    try:
        shutil.copy2(source, temporary)
        if _sha256_file(temporary) != _sha256_file(source):
            raise OSError("Pending asset changed while it was being copied.")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def _write_pending_asset_report(
    directory: Path,
    report: dict,
    has_unresolved_files: bool = False,
) -> None:
    if not report.get("pending_assets") and not has_unresolved_files:
        return
    if directory.is_symlink():
        raise ValueError(
            f"Refusing to write asset review report through a symbolic link: {directory}"
        )
    directory.mkdir(parents=True, exist_ok=True)
    report_path = directory / "mod_filter_report.json"
    if report_path.is_symlink():
        raise ValueError(f"Refusing to replace a symbolic link: {report_path}")
    temporary = directory / f".mod-filter-report-{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, report_path)
    finally:
        temporary.unlink(missing_ok=True)


def _download_curseforge_zip(
    client,
    url: str,
    filename: str,
    project_id: int,
    file_id: int,
    version: str,
    expected_sha1: str,
    expected_sha256: str,
    expected_size: int | None,
    destination: Path,
    download_manager: DownloadManager | None,
    source: str,
) -> tuple[tempfile.TemporaryDirectory, Path]:
    if not _is_official_curseforge_url(url):
        raise ValueError(
            "CurseForge ZIP downloads must use an approved official HTTPS source."
        )
    temporary_parent = (
        destination.parent if destination.name.casefold() == "mods" else destination
    )
    temporary_directory = tempfile.TemporaryDirectory(
        prefix=f".curseforge-{project_id}-{file_id}-",
        dir=temporary_parent,
    )
    staged = Path(temporary_directory.name) / filename
    request = DownloadRequest(
        source=source,
        url=url,
        kind="server_zip",
        expected_filename=filename,
        project_id=project_id,
        file_id=file_id,
        version=version,
        expected_sha1=expected_sha1,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
        destination=temporary_directory.name,
        allowed_hosts=("curseforge.com", "forgecdn.net"),
        retryable=False,
        allow_generated_filename=True,
    )
    try:
        if download_manager is not None:
            if source == "CurseForge file page":
                downloaded = download_manager.download_browser(request)
            else:
                downloaded = download_manager.download_http(request, session=client)
            downloaded = Path(downloaded).expanduser()
            if downloaded.is_symlink():
                raise ValueError(
                    f"CurseForge project {project_id}, file {file_id} download manager "
                    "returned a symbolic link instead of a regular staged file."
                )
            downloaded = downloaded.resolve()
            temporary_root = Path(temporary_directory.name).resolve()
            if downloaded.parent != temporary_root:
                raise ValueError(
                    f"CurseForge project {project_id}, file {file_id} returned a file "
                    f"outside its isolated staging directory: {downloaded}."
                )
            if not downloaded.is_file():
                raise FileNotFoundError(
                    f"CurseForge project {project_id}, file {file_id} download manager "
                    f"returned no regular file at '{downloaded}'."
                )
            validate_download(downloaded, request, downloaded.name)
            if downloaded != staged.resolve():
                if staged.exists():
                    raise FileExistsError(
                        f"Both the canonical and browser-suggested files exist for "
                        f"CurseForge project {project_id}, file {file_id}."
                    )
                os.replace(downloaded, staged)
        else:
            if source == "CurseForge file page":
                raise RuntimeError(
                    "Browser-assisted ZIP downloads require the configured download manager."
                )
            with client.get(url, stream=True, timeout=60) as response:
                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "").casefold()
                if "text/html" in content_type or "application/xhtml" in content_type:
                    raise ValueError(
                        "CurseForge returned an HTML page instead of a ZIP archive."
                    )
                content_length = response.headers.get("Content-Length")
                expected_response_size = (
                    int(content_length)
                    if content_length and content_length.isdigit()
                    else None
                )
                received = 0
                with staged.open("xb") as output:
                    for chunk in response.iter_content(1024 * 128):
                        if chunk:
                            output.write(chunk)
                            received += len(chunk)
                if (
                    expected_response_size is not None
                    and received != expected_response_size
                ):
                    raise requests.ConnectionError(
                        f"Interrupted ZIP download: expected {expected_response_size} bytes, "
                        f"received {received}."
                    )
            validate_download(staged, request, filename)
        if not staged.is_file():
            raise FileNotFoundError(
                f"CurseForge project {project_id}, file {file_id} download did not produce "
                f"the canonical file '{filename}'."
            )
        return temporary_directory, staged
    except Exception:
        temporary_directory.cleanup()
        raise


def _verification_summary(
    expected_sha1: str,
    expected_sha256: str,
    expected_size: int | None,
) -> str:
    checks = []
    if expected_sha1:
        checks.append("SHA-1 verified")
    if expected_sha256:
        checks.append("SHA-256 verified")
    if expected_size is not None:
        checks.append("file size verified")
    return (
        ", ".join(checks) if checks else "unverified identity; archive integrity only"
    )


def _resolve_zip_asset(
    *,
    client,
    project_id: int,
    file_id: int,
    filename: str,
    metadata: dict,
    api_error: str,
    version: str,
    expected_sha1: str,
    expected_sha256: str,
    expected_size: int | None,
    metadata_asset_kind: tuple[str, str] | None,
    classification: str,
    classification_reason: str,
    compatibility_override: str | None = None,
    unknown_mod_policy: str = "exclude",
    destination: Path,
    resource_pack_library: Path,
    pending_asset_directory: Path,
    direct_download_urls: dict,
    verified_file_pages: dict,
    api_key: str,
    download_manager: DownloadManager | None,
    filter_report: dict,
    missing: list[str],
    expected_minecraft_version: str = "",
    expected_loader_id: str = "",
) -> tuple[Path | None, str]:
    unknown_mod_policy = _normalize_unknown_mod_policy(unknown_mod_policy)
    project_label = f"project {project_id}, file {file_id}"
    page_url = ""
    errors = []
    try:
        configured_url = _configured_file_url(direct_download_urls, project_id, file_id)
    except ValueError as exc:
        configured_url = ""
        errors.append(f"configured URL is invalid: {exc}")

    download_url = metadata.get("downloadUrl") if metadata else None
    if download_url:
        urls = [(str(download_url), "CurseForge API")]
    else:
        urls = []
        if api_error:
            errors.append(f"CurseForge API lookup failed: {api_error}")
    if configured_url:
        urls.append((configured_url, "Configured CurseForge URL"))

    temporary_directory = None
    staged = None
    for url, source in urls:
        try:
            temporary_directory, staged = _download_curseforge_zip(
                client,
                url,
                filename,
                project_id,
                file_id,
                version,
                expected_sha1,
                expected_sha256,
                expected_size,
                destination,
                download_manager,
                source,
            )
            break
        except (
            requests.RequestException,
            OSError,
            RuntimeError,
            TimeoutError,
            ValueError,
            zipfile.BadZipFile,
        ) as exc:
            errors.append(f"{source} ZIP download failed: {exc}")

    if staged is None:
        try:
            page_url = _verified_curseforge_page_url(
                client,
                project_id,
                file_id,
                api_key,
                metadata,
                verified_file_pages,
            )
        except RuntimeError:
            raise
        except (requests.RequestException, ValueError, KeyError) as exc:
            errors.append(f"verified file page lookup failed: {exc}")
        if page_url and download_manager is not None:
            try:
                temporary_directory, staged = _download_curseforge_zip(
                    client,
                    page_url,
                    filename,
                    project_id,
                    file_id,
                    version,
                    expected_sha1,
                    expected_sha256,
                    expected_size,
                    destination,
                    download_manager,
                    "CurseForge file page",
                )
            except (
                InterruptedError,
                OSError,
                RuntimeError,
                TimeoutError,
                ValueError,
                zipfile.BadZipFile,
            ) as exc:
                errors.append(f"browser-assisted ZIP download failed: {exc}")

    if staged is None:
        reason = (
            "; ".join(errors) or "No verified CurseForge download source was available."
        )
        is_known_resource = bool(
            metadata_asset_kind and metadata_asset_kind[0] == "resource"
        )
        entry = _record_mod_filter_event(
            filter_report,
            "pending_assets",
            filename,
            classification,
            "pending",
            f"{reason} "
            + (
                f"Manual download page: {page_url}"
                if page_url
                else "No verified official file page is available."
            ),
            project_id,
            file_id,
        )
        entry["asset_type"] = (
            "resource_pack" if is_known_resource else "unknown_archive"
        )
        if is_known_resource:
            return None, "asset_pending"
        missing.append(
            f"{project_label} ({filename}): archive could not be verified or classified; {reason}"
        )
        return None, "pending"

    try:
        try:
            pack_info = inspect_resource_pack(staged)
        except ResourcePackError:
            pack_info = None
        if pack_info is not None and pack_info.is_shader_pack:
            reason = (
                pack_info.reason
                or "Archive contents identify a client-side shader pack."
            )
            _record_mod_filter_event(
                filter_report,
                "skipped_shader_packs",
                filename,
                "CLIENT_ONLY",
                "skipped",
                reason,
                project_id,
                file_id,
            )
            return None, "skipped"
        if pack_info is not None and pack_info.valid_zip:
            installed = install_resource_pack(
                staged,
                resource_pack_library,
                install_filename=filename,
            )
            entry = _record_mod_filter_event(
                filter_report,
                "installed_resource_packs",
                installed.info.filename,
                "CLIENT_ONLY",
                installed.status,
                "Validated resource pack stored in the separate Resource Pack Library.",
                project_id,
                file_id,
            )
            entry.update(
                {
                    "path": str(installed.info.path),
                    "size_bytes": installed.info.size_bytes,
                    "sha1": installed.info.sha1,
                    "validation": _verification_summary(
                        expected_sha1, expected_sha256, expected_size
                    ),
                }
            )
            return None, "asset_installed"

        if _looks_like_java_archive(staged) and not (
            metadata_asset_kind and metadata_asset_kind[0] == "resource"
        ):
            archive_details = _apply_known_mod_compatibility(
                _inspect_mod_archive(staged), project_id=project_id, file_id=file_id
            )
            classification, classification_reason = _merge_compatibility_signals(
                classification, classification_reason, archive_details
            )
            if compatibility_override == "CLIENT_ONLY":
                classification = "CLIENT_ONLY"
                classification_reason = (
                    "Excluded by the explicit client-only rule configured in Barkly Server Installer. "
                    "This rule takes priority over CurseForge BOTH_SIDES metadata."
                )
            target_incompatibility = _archive_target_incompatibility(
                archive_details, expected_minecraft_version, expected_loader_id
            )
            if target_incompatibility:
                event = _record_mod_filter_event(
                    filter_report,
                    "skipped_incompatible_files",
                    filename,
                    "INCOMPATIBLE",
                    "skipped",
                    target_incompatibility,
                    project_id,
                    file_id,
                )
                _record_compatibility_decision(
                    filter_report, event, archive_details, curseforge_metadata=metadata
                )
                return None, "skipped_incompatible"
            decision = (
                "installed"
                if classification in {"SERVER_REQUIRED", "BOTH_SIDES"}
                else "skipped"
            )
            if classification == "CLIENT_ONLY":
                event = _record_mod_filter_event(
                    filter_report,
                    "skipped_client_only_mods",
                    filename,
                    classification,
                    "skipped",
                    classification_reason,
                    project_id,
                    file_id,
                )
                _record_compatibility_decision(
                    filter_report, event, archive_details, curseforge_metadata=metadata
                )
                return None, "skipped"
            if classification == "UNKNOWN":
                event = _record_mod_filter_event(
                    filter_report,
                    "unknown_compatibility_files",
                    filename,
                    classification,
                    "skipped",
                    "ZIP contains a Java archive, but dedicated-server compatibility is unknown; excluded pending review. "
                    + classification_reason,
                    project_id,
                    file_id,
                )
                _record_compatibility_decision(
                    filter_report, event, archive_details, curseforge_metadata=metadata
                )
                return None, "skipped_unknown"

            jar_filename = _safe_mod_filename(Path(filename).with_suffix(".jar").name)
            temporary_jar = destination / (
                f".{project_id}-{file_id}-{uuid.uuid4().hex}.part.jar"
            )
            try:
                shutil.copy2(staged, temporary_jar)
                validate_jar_archive(temporary_jar)
                _verify_file_metadata(
                    temporary_jar,
                    expected_sha1,
                    expected_sha256,
                    expected_size,
                    project_id,
                    file_id,
                )
                installed_path = _commit_mod_file(
                    temporary_jar,
                    destination,
                    jar_filename,
                    project_id,
                    file_id,
                )
            finally:
                temporary_jar.unlink(missing_ok=True)

            reason = (
                classification_reason
                + " The downloaded ZIP is a Java archive and was stored as a JAR."
            )
            if classification == "UNKNOWN":
                unknown_reason = reason + " Included by the configured safe policy."
                _record_mod_filter_event(
                    filter_report,
                    "unknown_compatibility_files",
                    jar_filename,
                    classification,
                    "installed",
                    unknown_reason,
                    project_id,
                    file_id,
                )
            entry = _record_mod_filter_event(
                filter_report,
                "installed_mods",
                jar_filename,
                classification,
                "installed",
                reason,
                project_id,
                file_id,
            )
            _record_compatibility_decision(
                filter_report, entry, archive_details, curseforge_metadata=metadata
            )
            entry["validation"] = _verification_summary(
                expected_sha1, expected_sha256, expected_size
            )
            LOGGER.info(
                "CurseForge %s archive classified from its contents as a Java mod: %s",
                project_label,
                installed_path,
            )
            return installed_path, "successful"

        retained = _copy_to_pending_assets(
            staged,
            pending_asset_directory,
            filename,
            project_id,
            file_id,
        )
        is_known_resource = bool(
            metadata_asset_kind and metadata_asset_kind[0] == "resource"
        )
        reason = (
            "Archive is a valid ZIP, but its contents are neither a resource pack, shader pack, "
            "nor a structurally plausible Java archive."
        )
        entry = _record_mod_filter_event(
            filter_report,
            "pending_assets",
            filename,
            classification,
            "pending",
            reason + f" Retained for user review at '{retained}'.",
            project_id,
            file_id,
        )
        entry.update(
            {
                "path": str(retained),
                "asset_type": (
                    "resource_pack_candidate"
                    if is_known_resource
                    else "unknown_archive"
                ),
                "validation": _verification_summary(
                    expected_sha1, expected_sha256, expected_size
                ),
            }
        )
        if not is_known_resource and classification != "CLIENT_ONLY":
            missing.append(
                f"{project_label} ({filename}): unknown archive retained for review at '{retained}'."
            )
            return None, "pending"
        return None, "asset_pending"
    finally:
        if temporary_directory is not None:
            temporary_directory.cleanup()


def _is_official_curseforge_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    official_hosts = ("curseforge.com", "forgecdn.net")
    return parsed.scheme == "https" and any(
        host == domain or host.endswith("." + domain) for domain in official_hosts
    )


def _configured_file_url(urls: dict, project_id: int, file_id: int) -> str:
    url = urls.get(f"{project_id}:{file_id}", "")
    if not url:
        return ""
    if not isinstance(url, str) or not _is_official_curseforge_url(url):
        raise ValueError(
            f"Configured URL for CurseForge project {project_id}, file {file_id} must be an official HTTPS CurseForge or Forge CDN URL."
        )
    return url


def _find_installed_mod_provider(mods_directory: str | Path, requested_mod_id: str):
    """Find an installed provider by case-insensitive Forge mod ID.

    Scan each JAR independently instead of relying only on the directory index.
    This is deliberately conservative: if a mod ID is already present in any
    readable JAR, dependency resolution must not download a second provider.
    """
    wanted = str(requested_mod_id or "").strip().casefold()
    if not wanted:
        return None, []
    providers = []
    for jar_path in sorted(Path(mods_directory).glob("*.jar")):
        if not jar_path.is_file() or jar_path.is_symlink():
            continue
        jar_mods, _ = read_mod_metadata(jar_path)
        for found_id, details in jar_mods.items():
            if str(found_id).strip().casefold() == wanted:
                providers.append({**details, "file": jar_path.name})
                break
    return (providers[0] if providers else None), providers


def _installed_forge_dependency_for_curseforge_project(
    mods_directory: str | Path,
    parent_dependencies: list[dict],
    project_info: dict,
    dependency: dict,
    dependency_name: str | None = None,
    provider_index: dict | None = None,
) -> dict[str, dict]:
    """Return already-installed Forge providers matching a CurseForge project.

    CurseForge uses numeric project IDs; Forge uses mod IDs. We only match when
    the normalized project slug/name exactly matches a mandatory server-side
    Forge mod ID declared by the parent JAR, avoiding fuzzy guesses.
    """
    aliases = {
        re.sub(r"[^a-z0-9]", "", str(value or "").casefold())
        for value in (
            project_info.get("slug"),
            project_info.get("name"),
            project_info.get("title"),
            dependency_name,
            dependency.get("name"),
            dependency.get("projectName"),
            dependency.get("modName"),
        )
        if value
    }
    if not aliases:
        return {}
    matching_ids = {
        str(required.get("modId", "")).strip().casefold()
        for required in parent_dependencies
        if isinstance(required, dict)
        and required.get("mandatory", True) is not False
        and str(required.get("side", "BOTH")).strip().upper() != "CLIENT"
        and required.get("modId")
        and re.sub(r"[^a-z0-9]", "", str(required.get("modId", "")).casefold())
        in aliases
    }
    if not matching_ids:
        return {}
    installed = (
        provider_index.get("mods", {})
        if isinstance(provider_index, dict)
        else read_mod_metadata(mods_directory)[0]
    )
    return {mod_id: installed[mod_id] for mod_id in matching_ids if mod_id in installed}


_CURSEFORGE_PROJECT_MOD_ID_ALIASES = {
    419699: {"architectury"},
    328085: {"create"},
}


def _project_artifact_aliases(
    project_info: dict, dependency: dict, dependency_name: str | None = None
) -> set[str]:
    values = [
        project_info.get("slug"),
        project_info.get("name"),
        project_info.get("title"),
        dependency_name,
        dependency.get("name"),
        dependency.get("projectName"),
        dependency.get("modName"),
    ]
    try:
        project_id = int(
            project_info.get(
                "id", dependency.get("modId", dependency.get("projectId", 0))
            )
        )
    except (TypeError, ValueError):
        project_id = 0
    values.extend(_CURSEFORGE_PROJECT_MOD_ID_ALIASES.get(project_id, set()))
    aliases = set()
    for value in values:
        normalized = re.sub(r"[^a-z0-9]", "", str(value or "").casefold())
        if normalized:
            aliases.add(normalized)
    return aliases


def _embedded_jarjar_providers_for_project(
    mods_directory: str | Path,
    project_info: dict,
    dependency: dict,
    dependency_name: str | None = None,
    required_ranges: list[str] | None = None,
    provider_index: dict | None = None,
) -> tuple[list[dict], list[dict]]:
    """Match embedded Maven artifacts to a CurseForge project by exact artifact tokens.

    This intentionally does not equate a CurseForge project ID with a Forge mod ID.
    It only matches an embedded Jar-in-Jar artifact whose artifact-name token is an
    exact normalized project slug/name token, then checks both the embedded JarJar
    negotiation range and the parent mod's declared version range.
    """
    aliases = _project_artifact_aliases(project_info, dependency, dependency_name)
    if not aliases:
        return [], []
    required_ranges = [
        str(value).strip() for value in (required_ranges or []) if str(value).strip()
    ]
    matched, rejected = [], []
    libraries = (
        provider_index.get("jarjar_libraries", [])
        if isinstance(provider_index, dict)
        else read_jarjar_libraries(mods_directory)
    )
    for library in libraries:
        artifact = str(library.get("artifact", "")).casefold()
        tokens = {
            re.sub(r"[^a-z0-9]", "", token)
            for token in re.split(r"[-_.]+", artifact)
            if token
        }
        normalized_artifact = re.sub(r"[^a-z0-9]", "", artifact)
        if normalized_artifact:
            tokens.add(normalized_artifact)
        if not aliases.intersection(tokens):
            continue
        version = str(library.get("artifact_version", "")).strip()
        jarjar_range = str(library.get("version_range", "")).strip()
        reasons = []
        if not version:
            reasons.append("embedded artifact version is not declared")
        if jarjar_range and version_satisfies(version, jarjar_range) is not True:
            reasons.append(
                f"embedded version {version or '(unknown)'} does not satisfy its Jar-in-Jar range {jarjar_range}"
            )
        for constraint in required_ranges:
            if version_satisfies(version, constraint) is not True:
                reasons.append(
                    f"embedded version {version or '(unknown)'} does not satisfy required range {constraint}"
                )
        provider = {
            "provider_type": "embedded",
            "provider_file": library.get("file"),
            "provider_path": library.get("embedded_path"),
            "provider_version": version,
            "group": library.get("group"),
            "artifact": library.get("artifact"),
            "jarjar_version_range": jarjar_range,
            "required_version_ranges": required_ranges,
        }
        if reasons:
            rejected.append({**provider, "reason": "; ".join(reasons)})
        else:
            matched.append(provider)
    return matched, rejected


def _required_version_ranges_for_project(
    parent_dependencies: list[dict] | None,
    project_info: dict,
    dependency: dict,
    dependency_name: str | None = None,
) -> list[str]:
    if not parent_dependencies:
        return []
    aliases = _project_artifact_aliases(project_info, dependency, dependency_name)
    ranges = []
    for item in parent_dependencies:
        if not isinstance(item, dict):
            continue
        mod_id = re.sub(r"[^a-z0-9]", "", str(item.get("modId", "")).casefold())
        if (
            mod_id in aliases
            and item.get("mandatory", True) is not False
            and str(item.get("side", "BOTH")).upper() != "CLIENT"
        ):
            ranges.append(str(item.get("versionRange", "")).strip())
    return [value for value in ranges if value]


def _commit_mod_file(
    temporary_file: Path,
    destination: Path,
    filename: str,
    project_id: int,
    file_id: int,
    replace_mod_ids: set[str] | None = None,
) -> Path:
    target = destination / filename
    if target.exists():
        if _sha256_file(target) == _sha256_file(temporary_file):
            temporary_file.unlink()
            LOGGER.info(
                "CurseForge project %s file %s was already present with identical contents.",
                project_id,
                file_id,
            )
            return target
        target = destination / f"{project_id}-{file_id}-{filename}"
        if target.exists():
            if _sha256_file(target) == _sha256_file(temporary_file):
                temporary_file.unlink()
                return target
            raise FileExistsError(
                f"Refusing to overwrite a different mod file at '{target}'."
            )
    candidate_mods, candidate_issues = read_mod_metadata(temporary_file)
    candidate_conflicts = [
        issue
        for issue in candidate_issues
        if issue.get("type") in {"duplicate_mod_id", "jarjar_version_conflict"}
    ]
    if candidate_conflicts:
        raise InstallationConflictError(
            candidate_conflicts[0].get(
                "detail",
                "Candidate JAR contains conflicting mod or Jar-in-Jar metadata.",
            )
        )
    if candidate_mods:
        # Dependency resolution may explicitly authorize replacing a mod whose
        # installed version failed a Forge version range. Only single-mod JARs
        # are eligible; multi-mod archives are never removed automatically.
        authorized = {str(value).casefold() for value in (replace_mod_ids or set())}
        for candidate_id in candidate_mods:
            if candidate_id.casefold() not in authorized:
                continue
            for provider in sorted(destination.glob("*.jar")):
                if provider == temporary_file:
                    continue
                provider_mods, _ = read_mod_metadata(provider)
                if candidate_id not in provider_mods:
                    continue
                other_ids = set(provider_mods) - {candidate_id}
                if other_ids:
                    raise ValueError(
                        f"Cannot safely replace '{candidate_id}': {provider.name} also provides "
                        f"{', '.join(sorted(other_ids))}."
                    )
                provider.unlink()
                LOGGER.info(
                    "Removed incompatible staged provider %s for explicitly authorized dependency replacement %s.",
                    provider.name,
                    candidate_id,
                )
        installed_mods, _ = read_mod_metadata(
            destination,
            exclude_files={temporary_file},
        )
        for mod_id, candidate in candidate_mods.items():
            installed = next(
                (
                    details
                    for installed_id, details in installed_mods.items()
                    if str(installed_id).casefold() == str(mod_id).casefold()
                ),
                None,
            )
            if installed is None:
                continue
            installed_path = destination / str(installed.get("file", ""))
            if (
                str(installed.get("version", "")) == str(candidate.get("version", ""))
                and installed_path.is_file()
                and _sha256_file(installed_path) == _sha256_file(temporary_file)
            ):
                temporary_file.unlink()
                LOGGER.info(
                    "CurseForge project %s file %s duplicates installed mod ID %s version %s; retaining %s.",
                    project_id,
                    file_id,
                    mod_id,
                    candidate.get("version", ""),
                    installed_path.name,
                )
                return installed_path
            if _embedded_providers_compatible(installed, candidate):
                LOGGER.info(
                    "Jar-in-Jar negotiation permits embedded provider %s for mod/library ID %s alongside %s (compatible version ranges).",
                    candidate.get("version") or "(unknown version)",
                    mod_id,
                    installed_path.name,
                )
                continue
            raise InstallationConflictError(
                f"Refusing to install duplicate mod ID '{mod_id}': "
                f"{installed.get('version') or '(unknown version)'} is already installed "
                f"in '{installed_path.name}', candidate version is "
                f"{candidate.get('version') or '(unknown version)'}. "
                "Only compatible embedded Jar-in-Jar providers may coexist; standalone duplicate mod IDs remain blocked."
            )
    existing_libraries = read_jarjar_libraries(
        destination, exclude_files={temporary_file}
    )
    candidate_libraries = read_jarjar_libraries(temporary_file)
    library_conflicts = _jarjar_library_conflicts(
        existing_libraries + candidate_libraries
    )
    if library_conflicts:
        first_conflict = library_conflicts[0]
        raise InstallationConflictError(
            first_conflict.get(
                "detail", "Conflicting Jar-in-Jar library versions were detected."
            )
        )
    temporary_file.replace(target)
    return target


def _download_mod_file(
    client,
    url: str,
    destination: Path,
    filename: str,
    project_id: int,
    file_id: int,
    expected_sha1: str = "",
    expected_sha256: str = "",
    expected_size: int | None = None,
) -> Path:
    temporary_file = (
        destination / f".{project_id}-{file_id}-{uuid.uuid4().hex}.part.jar"
    )
    try:
        with client.get(url, stream=True, timeout=60) as response:
            response.raise_for_status()
            with temporary_file.open("xb") as output:
                for chunk in response.iter_content(1024 * 1024):
                    if chunk:
                        output.write(chunk)
        validate_jar_archive(temporary_file)
        _verify_file_metadata(
            temporary_file,
            expected_sha1,
            expected_sha256,
            expected_size,
            project_id,
            file_id,
        )
        return _commit_mod_file(
            temporary_file,
            destination,
            filename,
            project_id,
            file_id,
        )
    except Exception:
        temporary_file.unlink(missing_ok=True)
        raise


def _copy_manual_mod_file(
    source: Path,
    destination: Path,
    filename: str,
    project_id: int,
    file_id: int,
    expected_sha1: str = "",
    expected_sha256: str = "",
    expected_size: int | None = None,
    allow_generated_filename: bool = False,
    replace_mod_ids: set[str] | None = None,
) -> Path:
    if allow_generated_filename:
        browser_name = is_generated_browser_filename(source.name, project_id, file_id)
        internal_cache_name = is_internal_cached_filename(
            source.name, project_id, file_id
        )
        if not (browser_name or internal_cache_name):
            raise ValueError(
                f"Download staging filename '{source.name}' is not recognized for "
                f"CurseForge project {project_id}, file {file_id}."
            )
        if not (expected_sha1 or expected_sha256 or expected_size):
            raise ValueError(
                f"CurseForge project {project_id}, file {file_id}: generated or internal staging file "
                f"cannot be verified against '{filename}' without a trusted hash or file size."
            )
        source = validate_jar_archive(source)
    else:
        source = validate_jar_archive(source, filename)
    temporary_file = (
        destination / f".{project_id}-{file_id}-{uuid.uuid4().hex}.part.jar"
    )
    try:
        shutil.copy2(source, temporary_file)
        validate_jar_archive(temporary_file)
        _verify_file_metadata(
            temporary_file,
            expected_sha1,
            expected_sha256,
            expected_size,
            project_id,
            file_id,
        )
        return _commit_mod_file(
            temporary_file,
            destination,
            filename,
            project_id,
            file_id,
            replace_mod_ids=replace_mod_ids,
        )
    except Exception:
        temporary_file.unlink(missing_ok=True)
        raise


def _verified_curseforge_page_url(
    client,
    project_id: int,
    file_id: int,
    api_key: str,
    file_metadata: dict,
    verified_file_pages: dict[str, str],
) -> str:
    key = f"{project_id}:{file_id}"
    if (
        project_id,
        file_id,
    ) in VERIFIED_CURSEFORGE_FILE_PAGES or key in verified_file_pages:
        return curseforge_file_page_url(project_id, file_id, verified_file_pages)

    mod_metadata = file_metadata.get("mod", {})
    slug = mod_metadata.get("slug") if isinstance(mod_metadata, dict) else None
    slug = slug or file_metadata.get("slug")
    if isinstance(slug, str) and slug:
        return curseforge_file_page_url(
            project_id,
            file_id,
            verified_file_pages,
            verified_slug=slug,
        )

    response = client.get(
        f"{CURSEFORGE_API}/mods/{project_id}",
        headers={"x-api-key": api_key},
        timeout=30,
    )
    if response.status_code in (401, 403):
        raise RuntimeError(
            "CurseForge rejected the API key while looking up verified project metadata."
        )
    response.raise_for_status()
    payload = response.json()
    project = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(project, dict) or not isinstance(project.get("slug"), str):
        raise ValueError(
            f"CurseForge did not return a verified slug for project {project_id}."
        )
    return curseforge_file_page_url(
        project_id,
        file_id,
        verified_file_pages,
        verified_slug=project["slug"],
    )


def _curseforge_project_metadata(client, project_id: int, api_key: str) -> dict:
    response = client.get(
        f"{CURSEFORGE_API}/mods/{project_id}",
        headers={"x-api-key": api_key},
        timeout=30,
    )
    if response.status_code in (401, 403):
        raise RuntimeError(
            "CurseForge rejected the API key while looking up project compatibility metadata."
        )
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    payload = response.json()
    project = payload.get("data") if isinstance(payload, dict) else None
    return project if isinstance(project, dict) else {}


def _combined_curseforge_metadata(file_metadata: dict, project_metadata: dict) -> dict:
    """Combine display/asset identity without borrowing project-wide side labels.

    Side/environment fields are intentionally kept out of this merge: a project
    environment label must not silently become a decision for every historical
    file version. Exact-file side evidence comes from that file's metadata or
    its exact CurseForge file page.
    """
    combined = dict(file_metadata)
    combined.setdefault("slug", project_metadata.get("slug", ""))
    combined.setdefault("displayName", project_metadata.get("name", ""))
    file_mod = file_metadata.get("mod")
    combined["mod"] = dict(file_mod) if isinstance(file_mod, dict) else {}
    if not combined["mod"].get("name") and project_metadata.get("name"):
        combined["mod"]["name"] = project_metadata["name"]
    combined["_project_metadata"] = project_metadata
    return combined


def _curseforge_loader_type(loader_id: str) -> int | None:
    loader = loader_id.split("-", 1)[0].casefold()
    return {
        "forge": 1,
        "cauldron": 2,
        "liteloader": 3,
        "fabric": 4,
        "quilt": 5,
        "neoforge": 6,
    }.get(loader)


def _dependency_relation(dependency: dict) -> str:
    relation = dependency.get("relationType")
    try:
        relation_id = int(relation)
    except (TypeError, ValueError):
        relation_id = None
    if relation_id == 3 or str(relation).strip().casefold() in {
        "required",
        "required dependency",
    }:
        return "required"
    if relation_id == 2 or str(relation).strip().casefold() in {
        "optional",
        "optional dependency",
    }:
        return "optional"
    if relation_id == 1:
        return "embedded"
    if relation_id == 4:
        return "tool"
    if relation_id == 5:
        return "incompatible"
    if relation_id == 6:
        return "include"
    relation_label = str(relation).strip().casefold()
    if relation_label in {"embedded", "embedded library"}:
        return "embedded"
    if relation_label == "tool":
        return "tool"
    if relation_label in {"incompatible", "incompatible mod"}:
        return "incompatible"
    if relation_label in {"include", "included"}:
        return "include"
    if dependency.get("required") is True:
        return "required"
    if dependency.get("required") is False:
        return "optional"
    return "unclassified"


def _compatible_dependency_file(
    metadata: dict,
    minecraft_version: str,
    loader_type: int | None,
    require_explicit_compatibility: bool = False,
) -> bool:
    filename = str(metadata.get("fileName", ""))
    if Path(filename).suffix.casefold() != ".jar":
        return False

    versions = metadata.get("gameVersions")
    if isinstance(versions, str):
        version_tags = re.split(r"[,;|]", versions)
    elif isinstance(versions, (list, tuple, set)):
        version_tags = [str(value) for value in versions]
    else:
        version_tags = []

    recognized_minecraft_versions = set()
    recognized_loaders = set()
    for tag in version_tags:
        normalized = re.sub(r"[\s_-]+", " ", tag.strip().casefold())
        loader_match = next(
            (
                loader
                for loader in (
                    "neoforge",
                    "forge",
                    "fabric",
                    "quilt",
                    "cauldron",
                    "liteloader",
                )
                if normalized == loader or normalized.startswith(loader + " ")
            ),
            None,
        )
        if loader_match:
            recognized_loaders.add(loader_match)
            if "minecraft" not in normalized and not normalized.startswith("mc "):
                continue
        recognized_minecraft_versions.update(
            re.findall(r"(?<!\d)(\d+\.\d+(?:\.\d+)?)(?!\d)", normalized)
        )

    if (
        recognized_minecraft_versions
        and minecraft_version not in recognized_minecraft_versions
    ):
        return False

    loader_names = {
        1: "forge",
        2: "cauldron",
        3: "liteloader",
        4: "fabric",
        5: "quilt",
        6: "neoforge",
    }
    expected_loader = loader_names.get(loader_type)
    if (
        recognized_loaders
        and expected_loader
        and expected_loader not in recognized_loaders
    ):
        return False

    file_loader = metadata.get("modLoaderType")
    try:
        normalized_file_loader = (
            int(file_loader)
            if file_loader is not None and not isinstance(file_loader, bool)
            else None
        )
    except (TypeError, ValueError):
        normalized_file_loader = None
    if (
        loader_type is not None
        and normalized_file_loader is not None
        and normalized_file_loader not in (0, loader_type)
    ):
        return False

    if require_explicit_compatibility:
        minecraft_confirmed = minecraft_version in recognized_minecraft_versions
        loader_confirmed = (
            expected_loader in recognized_loaders
            if expected_loader
            else normalized_file_loader is not None
        ) or (loader_type is not None and normalized_file_loader == loader_type)
        if not minecraft_confirmed or not loader_confirmed:
            return False
    return True


def _list_curseforge_files(
    client,
    project_id: int,
    api_key: str,
    minecraft_version: str = "",
    loader_type: int | None = None,
) -> list[dict]:
    page_size = 50
    index = 0
    files = []
    seen_pages = set()
    while True:
        params = {"pageSize": page_size, "index": index}
        if minecraft_version:
            params["gameVersion"] = minecraft_version
        if loader_type is not None:
            params["modLoaderType"] = loader_type
        response = client.get(
            f"{CURSEFORGE_API}/mods/{project_id}/files",
            headers={"x-api-key": api_key},
            params=params,
            timeout=30,
        )
        if response.status_code in (401, 403):
            raise RuntimeError(
                "CurseForge rejected the API key while resolving a required dependency."
            )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            raise ValueError(
                f"CurseForge returned malformed file metadata for dependency project {project_id}."
            )
        if not data:
            break
        page_key = tuple(
            str(item.get("id") or item.get("fileName") or item)
            for item in data
            if isinstance(item, dict)
        )
        if page_key and page_key in seen_pages:
            raise ValueError(
                f"CurseForge repeated a file-list page for dependency project {project_id}."
            )
        if page_key:
            seen_pages.add(page_key)
        files.extend(item for item in data if isinstance(item, dict))
        index += len(data)
        pagination = payload.get("pagination", {}) if isinstance(payload, dict) else {}
        raw_total = (
            pagination.get("totalCount") if isinstance(pagination, dict) else None
        )
        try:
            total = int(raw_total) if raw_total is not None else None
        except (TypeError, ValueError):
            total = None
        if total is not None and total > 0 and index >= total:
            break
        if len(data) < page_size:
            break
    return files


def _dependency_file_availability(files: list[dict]) -> dict:
    minecraft_versions = set()
    loaders = set()
    file_summaries = []
    loader_names = {
        1: "Forge",
        2: "Cauldron",
        3: "LiteLoader",
        4: "Fabric",
        5: "Quilt",
        6: "NeoForge",
    }
    for item in files:
        versions = item.get("gameVersions")
        if isinstance(versions, str):
            tags = re.split(r"[,;|]", versions)
        elif isinstance(versions, (list, tuple, set)):
            tags = [str(value) for value in versions]
        else:
            tags = []
        for tag in tags:
            normalized = re.sub(r"[\s_-]+", " ", tag.strip().casefold())
            loader = next(
                (
                    label
                    for label in loader_names.values()
                    if normalized == label.casefold()
                    or normalized.startswith(label.casefold() + " ")
                ),
                None,
            )
            if loader:
                loaders.add(loader)
                if "minecraft" not in normalized and not normalized.startswith("mc "):
                    continue
            minecraft_versions.update(
                re.findall(r"(?<!\d)(\d+\.\d+(?:\.\d+)?)(?!\d)", normalized)
            )
        file_loader = item.get("modLoaderType")
        try:
            file_loader = int(file_loader) if file_loader is not None else None
        except (TypeError, ValueError):
            file_loader = None
        if file_loader in loader_names:
            loaders.add(loader_names[file_loader])
        file_summaries.append(
            {
                "file_id": item.get("id"),
                "filename": item.get("fileName"),
                "minecraft_versions": sorted(
                    {
                        version
                        for tag in tags
                        for version in re.findall(
                            r"(?<!\d)(\d+\.\d+(?:\.\d+)?)(?!\d)",
                            tag.casefold(),
                        )
                    }
                ),
                "modloaders": sorted(
                    {
                        label
                        for tag in tags
                        for label in loader_names.values()
                        if re.sub(r"[\s_-]+", " ", tag.strip().casefold()).startswith(
                            label.casefold()
                        )
                    }
                ),
            }
        )
    return {
        "file_count": len(files),
        "minecraft_versions": sorted(minecraft_versions),
        "modloaders": sorted(loaders),
        "files": file_summaries[:25],
    }


def _best_curseforge_file(files: list[dict]) -> dict | None:
    if not files:
        return None
    files.sort(key=lambda item: str(item.get("fileDate", "")), reverse=True)

    def release_rank(item: dict) -> int:
        try:
            return int(item.get("releaseType", 0) or 0)
        except (TypeError, ValueError):
            return 0

    files.sort(key=lambda item: release_rank(item) != 1)
    return files[0]


_PREFERRED_REQUIRED_DEPENDENCY_FILES = {
    # Reviewed files selected against Power Grid 0.6.2's actual mods.toml ranges.
    (419699, "1.20.1", "forge"): 5137938,  # Architectury API 9.2.14, [9.2.14,)
    (328085, "1.20.1", "forge"): 7178761,  # Create 6.0.8, [6.0.7,6.1.0)
}


def _find_compatible_curseforge_file(
    client,
    project_id: int,
    api_key: str,
    minecraft_version: str,
    loader_id: str,
    required_version_ranges: list[str] | None = None,
) -> tuple[dict | None, dict]:
    loader_type = _curseforge_loader_type(loader_id)
    filtered_files = _list_curseforge_files(
        client,
        project_id,
        api_key,
        minecraft_version,
        loader_type,
    )
    compatible = [
        item
        for item in filtered_files
        if _compatible_dependency_file(
            item,
            minecraft_version,
            loader_type,
        )
    ]
    if compatible:
        ranges = [
            str(value).strip()
            for value in (required_version_ranges or [])
            if str(value).strip()
        ]
        if ranges:
            matched = []
            unknown_version = []
            for item in compatible:
                version = _curseforge_file_version(item, minecraft_version, "")
                if version is None:
                    unknown_version.append(item)
                elif all(
                    version_satisfies(version, constraint) is True
                    for constraint in ranges
                ):
                    matched.append(item)
            selection_pool = matched or unknown_version
            if selection_pool:
                preferred_id = _PREFERRED_REQUIRED_DEPENDENCY_FILES.get(
                    (
                        project_id,
                        minecraft_version,
                        loader_id.split("-", 1)[0].casefold(),
                    )
                )
                preferred = next(
                    (item for item in selection_pool if item.get("id") == preferred_id),
                    None,
                )
                candidate = preferred or _best_curseforge_file(selection_pool)
                return candidate, _dependency_file_availability(filtered_files)
            return None, _dependency_file_availability(filtered_files)
        candidate = _best_curseforge_file(compatible)
        return candidate, _dependency_file_availability(filtered_files)

    all_files = _list_curseforge_files(client, project_id, api_key)
    compatible = [
        item
        for item in all_files
        if _compatible_dependency_file(
            item,
            minecraft_version,
            loader_type,
            require_explicit_compatibility=True,
        )
    ]
    ranges = [
        str(value).strip()
        for value in (required_version_ranges or [])
        if str(value).strip()
    ]
    if ranges:
        matched = []
        unknown_version = []
        for item in compatible:
            version = _curseforge_file_version(item, minecraft_version, "")
            if version is None:
                unknown_version.append(item)
            elif all(
                version_satisfies(version, constraint) is True for constraint in ranges
            ):
                matched.append(item)
        compatible = matched or unknown_version
    preferred_id = _PREFERRED_REQUIRED_DEPENDENCY_FILES.get(
        (project_id, minecraft_version, loader_id.split("-", 1)[0].casefold())
    )
    preferred = next(
        (item for item in compatible if item.get("id") == preferred_id), None
    )
    return preferred or _best_curseforge_file(
        compatible
    ), _dependency_file_availability(all_files)


def _search_curseforge_projects(
    client,
    api_key: str,
    mod_id: str,
) -> list[dict]:
    page_size = 50
    index = 0
    projects = []
    seen_pages = set()
    while True:
        response = client.get(
            f"{CURSEFORGE_API}/mods/search",
            headers={"x-api-key": api_key},
            params={
                "gameId": 432,
                "classId": 6,
                "searchFilter": mod_id,
                "pageSize": page_size,
                "index": index,
            },
            timeout=30,
        )
        if response.status_code in (401, 403):
            raise RuntimeError(
                "CurseForge rejected the API key while searching for a Forge dependency."
            )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            raise ValueError(
                f"CurseForge returned malformed project search results for mod ID {mod_id}."
            )
        if not data:
            break
        page_key = tuple(
            str(item.get("id") or item) for item in data if isinstance(item, dict)
        )
        if page_key and page_key in seen_pages:
            raise ValueError(
                f"CurseForge repeated a project search page for mod ID {mod_id}."
            )
        if page_key:
            seen_pages.add(page_key)
        projects.extend(item for item in data if isinstance(item, dict))
        index += len(data)
        pagination = payload.get("pagination", {}) if isinstance(payload, dict) else {}
        raw_total = (
            pagination.get("totalCount") if isinstance(pagination, dict) else None
        )
        try:
            total = int(raw_total) if raw_total is not None else None
        except (TypeError, ValueError):
            total = None
        if total is not None and total > 0 and index >= total:
            break
        if len(data) < page_size:
            break
    return projects


def _detect_dependency_cycles(edges: list[dict]) -> list[list[str]]:
    graph: dict[str, set[str]] = {}
    for edge in edges:
        if edge.get("relation") == "required" and edge.get("to"):
            graph.setdefault(edge["from"], set()).add(edge["to"])
    visited: set[str] = set()
    active: list[str] = []
    found: set[tuple[str, ...]] = set()

    def visit(node: str):
        if node in active:
            cycle = active[active.index(node) :] + [node]
            body = cycle[:-1]
            rotations = [
                tuple(body[offset:] + body[:offset] + [body[offset]])
                for offset in range(len(body))
            ]
            found.add(min(rotations))
            return
        if node in visited:
            return
        active.append(node)
        for child in sorted(graph.get(node, ())):
            visit(child)
        active.pop()
        visited.add(node)

    for node in sorted(graph):
        visit(node)
    return [list(cycle) for cycle in sorted(found)]


def resolve_curseforge_mods(
    manifest: dict,
    destination: Path,
    api_key: str,
    session=None,
    direct_download_urls: dict | None = None,
    manual_download_callback=None,
    verified_file_pages: dict[str, str] | None = None,
    compatibility_overrides: dict[str, str] | None = None,
    unknown_mod_policy: str = "exclude",
    filter_report: dict | None = None,
    download_manager: DownloadManager | None = None,
    manual_selection_callback=None,
    unknown_required_dependency_callback=None,
    resource_pack_library: Path | None = None,
    pending_asset_directory: Path | None = None,
    replace_mod_ids: set[str] | None = None,
    expected_minecraft_version: str = "",
    expected_loader_id: str = "",
) -> list[Path]:
    """Resolve mods and classify them before placing them in the dedicated server."""
    if not api_key or not api_key.strip():
        raise ValueError(
            "CurseForge mod downloads require an API key. Configure CURSEFORGE_API_KEY or provide a key in the installer."
        )
    unknown_mod_policy = _normalize_unknown_mod_policy(unknown_mod_policy)
    files = manifest.get("files")
    if not isinstance(files, list):
        raise ValueError("CurseForge manifest 'files' must be a list.")
    destination.mkdir(parents=True, exist_ok=True)
    asset_root = (
        destination.parent if destination.name.casefold() == "mods" else destination
    )
    resource_pack_library = (
        Path(resource_pack_library)
        if resource_pack_library
        else (asset_root / "resource-pack-library")
    )
    pending_asset_directory = (
        Path(pending_asset_directory)
        if pending_asset_directory
        else (asset_root / "pending-assets")
    )
    client = session or requests.Session()
    missing: list[str] = []
    downloaded: list[Path] = []
    if direct_download_urls is None:
        direct_download_urls = {}
    elif not isinstance(direct_download_urls, dict):
        raise ValueError(
            "Configured CurseForge direct download URLs must be a project:file-to-URL object."
        )
    if verified_file_pages is None:
        verified_file_pages = {}
    elif not isinstance(verified_file_pages, dict):
        raise ValueError(
            "Verified CurseForge file pages must be a project:file-to-URL object."
        )
    if compatibility_overrides is None:
        compatibility_overrides = {}
    elif not isinstance(compatibility_overrides, dict):
        raise ValueError("Mod compatibility overrides must be an object.")
    for key, value in compatibility_overrides.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError(
                "Mod compatibility overrides must map string IDs or paths to string policies."
            )
        normalized = value.strip().upper()
        normalized = {
            "SERVER_ONLY": "SERVER_REQUIRED",
            "CLIENT_AND_SERVER": "BOTH_SIDES",
        }.get(normalized, normalized)
        if normalized not in MOD_CLASSIFICATIONS and normalized != "EXCLUDE":
            raise ValueError(
                f"Unsupported mod compatibility override '{value}' for '{key}'."
            )
    filter_report = _ensure_mod_filter_report(filter_report, unknown_mod_policy)
    statuses: dict[str, str] = {}
    minecraft_metadata = manifest.get("minecraft", {})
    minecraft_version = (
        str(minecraft_metadata.get("version", ""))
        if isinstance(minecraft_metadata, dict)
        else ""
    )
    loaders = (
        minecraft_metadata.get("modLoaders", [])
        if isinstance(minecraft_metadata, dict)
        else []
    )
    primary_loader = (
        next(
            (
                entry
                for entry in loaders
                if isinstance(entry, dict) and entry.get("primary") is True
            ),
            next((entry for entry in loaders if isinstance(entry, dict)), {}),
        )
        if isinstance(loaders, list)
        else {}
    )
    loader_id = (
        str(primary_loader.get("id", "")) if isinstance(primary_loader, dict) else ""
    )
    pending_items = deque((item, None) for item in files)
    queued_file_ids = {
        (item.get("projectID"), item.get("fileID"))
        for item in files
        if isinstance(item, dict)
        and isinstance(item.get("projectID"), int)
        and not isinstance(item.get("projectID"), bool)
        and isinstance(item.get("fileID"), int)
        and not isinstance(item.get("fileID"), bool)
    }
    # The client manifest is authoritative for selected CurseForge project
    # versions. Keep every selected file ID by project so dependency expansion
    # can recognize that a required project is already represented in the pack.
    manifest_file_ids_by_project: dict[int, set[int]] = {}
    for manifest_item in files:
        if not isinstance(manifest_item, dict):
            continue
        manifest_project_id = manifest_item.get("projectID")
        manifest_file_id = manifest_item.get("fileID")
        if (
            isinstance(manifest_project_id, int)
            and not isinstance(manifest_project_id, bool)
            and isinstance(manifest_file_id, int)
            and not isinstance(manifest_file_id, bool)
        ):
            manifest_file_ids_by_project.setdefault(manifest_project_id, set()).add(
                manifest_file_id
            )
    processed_file_ids: set[tuple[int, int]] = set()
    file_metadata_cache: dict[tuple[int, int], dict] = {}
    project_metadata_cache: dict[int, dict] = {}
    file_page_metadata_cache: dict[tuple[int, int], dict] = {}
    project_page_metadata_cache: dict[int, dict] = {}
    parent_forge_dependencies_cache: dict[str, list[dict] | None] = {}
    parent_archive_by_key: dict[str, Path] = {}
    provider_index_cache: dict | None = None
    inspection_cache_root = (
        Path(download_manager.download_dir) / ".barkly-cache"
        if download_manager is not None
        and getattr(download_manager, "download_dir", None)
        else Path.home() / ".barkly-server-installer" / ".barkly-cache"
    )
    inspection_cache = InspectionEvidenceCache(
        inspection_cache_root / "inspection-evidence.json"
    )
    filter_report["inspection_cache"]["path"] = str(
        inspection_cache_root / "inspection-evidence.json"
    )
    dependency_graph = filter_report["dependency_graph"]
    dependency_nodes = {
        node.get("id"): node
        for node in dependency_graph.setdefault("nodes", [])
        if isinstance(node, dict) and node.get("id")
    }
    dependency_edges = dependency_graph.setdefault("edges", [])

    def record_file_origin(identity: tuple[int, int], *, cached: bool) -> None:
        key = f"{identity[0]}:{identity[1]}"
        field = "cached_files" if cached else "downloaded_files"
        if key not in filter_report[field]:
            filter_report[field].append(key)

    def record_dependency_issue(
        parent_key: str,
        project_id: int | None,
        file_id: int | None,
        detail: str,
        dependency_name: str | None = None,
        relation: str = "required",
        status: str = "unresolved",
        availability: dict | None = None,
    ):
        dependency_name = dependency_name or (
            f"project {project_id}" if project_id is not None else "unknown project"
        )
        report_detail = (
            f"{relation.capitalize()} dependency '{dependency_name}' "
            f"(project {project_id}): {detail}"
        )
        filter_report["dependency_issues"].append(
            {
                "parent": parent_key,
                "project_id": project_id,
                "file_id": file_id,
                "dependency_name": dependency_name,
                "relation": relation,
                "status": status,
                "detail": detail,
                **({"availability": availability} if availability is not None else {}),
            }
        )
        missing.append(
            f"{parent_key} requires an unresolved dependency: {report_detail}"
        )
        LOGGER.warning(
            "CurseForge dependency resolution for %s: %s",
            parent_key,
            report_detail,
        )

    def dependency_project_name(project_id: int, dependency: dict) -> str:
        name = next(
            (
                str(dependency[key]).strip()
                for key in ("name", "projectName", "modName")
                if dependency.get(key)
            ),
            "",
        )
        if name:
            return name
        project = project_metadata_cache.get(project_id)
        if project is None:
            try:
                project = _curseforge_project_metadata(client, project_id, api_key)
            except (requests.RequestException, ValueError, KeyError) as exc:
                filter_report["metadata_warnings"].append(
                    {
                        "project_id": project_id,
                        "detail": f"Could not retrieve dependency project name: {exc}",
                    }
                )
                return f"project {project_id}"
            project_metadata_cache[project_id] = project
        name = project.get("name") or project.get("title")
        return str(name).strip() if name else f"project {project_id}"

    def parent_forge_dependencies(parent_archive: Path | None) -> list[dict] | None:
        if parent_archive is None or not parent_archive.is_file():
            return None
        cache_key = str(parent_archive.resolve())
        if cache_key in parent_forge_dependencies_cache:
            return parent_forge_dependencies_cache[cache_key]
        # Prefer the shared loader inspector. Fall back to the existing Forge
        # metadata reader for legacy structures it knows how to normalize.
        try:
            details = inspect_loader_metadata(parent_archive)
        except Exception:
            details = {}
        if details.get("loader") in {"fabric", "quilt", "forge", "neoforge"}:
            dependencies = []
            for dependency in details.get("declared_dependencies", []):
                item = dict(dependency)
                item.setdefault("modId", item.get("mod_id", ""))
                item.setdefault("versionRange", item.get("version_range", ""))
                item.setdefault(
                    "mandatory", item.get("relation", "required") == "required"
                )
                item.setdefault("side", item.get("side", "BOTH"))
                dependencies.append(item)
            parent_forge_dependencies_cache[cache_key] = dependencies
            return dependencies
        installed, issues = read_mod_metadata(parent_archive.parent)
        if any(issue.get("file") == parent_archive.name for issue in issues):
            parent_forge_dependencies_cache[cache_key] = None
            return None
        parent_mods = [
            mod for mod in installed.values() if mod.get("file") == parent_archive.name
        ]
        if not parent_mods:
            parent_forge_dependencies_cache[cache_key] = None
            return None
        dependencies = [
            dependency
            for mod in parent_mods
            for dependency in mod.get("dependencies", [])
            if isinstance(dependency, dict)
        ]
        parent_forge_dependencies_cache[cache_key] = dependencies
        return dependencies

    def dependency_declared_client_only(
        parent_archive: Path | None,
        project: dict,
        dependency: dict,
    ) -> bool | None:
        """Return True only when the parent archive declares this dependency for CLIENT only."""
        declared_dependencies = parent_forge_dependencies(parent_archive)
        if declared_dependencies is None:
            return None

        aliases = {
            re.sub(r"[^a-z0-9]", "", str(value).casefold())
            for value in (
                project.get("slug"),
                project.get("name"),
                project.get("title"),
                dependency.get("name"),
                dependency.get("projectName"),
                dependency.get("modName"),
            )
            if value
        }
        aliases.discard("")
        if not aliases:
            return None

        matching = [
            item
            for item in declared_dependencies
            if re.sub(r"[^a-z0-9]", "", str(item.get("modId", "")).casefold())
            in aliases
        ]
        if not matching:
            return False

        required_matches = [
            item for item in matching if item.get("mandatory", True) is not False
        ]
        if not required_matches:
            return False

        return all(
            str(item.get("side", "BOTH")).strip().upper() == "CLIENT"
            for item in required_matches
        )

    def selected_file_requires_dependency(
        parent_archive: Path | None,
        project: dict,
        dependency: dict,
    ) -> bool | None:
        declared_dependencies = parent_forge_dependencies(parent_archive)
        if declared_dependencies is None:
            return None

        def normalized_aliases(values) -> set[str]:
            aliases = set()
            for value in values:
                if not value:
                    continue
                normalized = re.sub(r"[^a-z0-9]", "", str(value).casefold())
                if normalized:
                    aliases.add(normalized)
                    for suffix in ("library", "lib", "api", "mod"):
                        if normalized.endswith(suffix) and len(normalized) > len(
                            suffix
                        ):
                            aliases.add(normalized[: -len(suffix)])
            return aliases

        target_ids = normalized_aliases(
            (
                project.get("slug"),
                project.get("name"),
                project.get("title"),
                dependency.get("name"),
                dependency.get("projectName"),
                dependency.get("modName"),
            )
        )
        target_ids.discard("")
        if not target_ids:
            return None
        matching = [
            item
            for item in declared_dependencies
            if re.sub(r"[^a-z0-9]", "", str(item.get("modId", "")).casefold())
            in target_ids
        ]
        if not matching:
            return False
        return any(
            item.get("mandatory", True) is not False
            and str(item.get("side", "BOTH")).strip().upper() != "CLIENT"
            for item in matching
        )

    def log_dependency_edge(
        parent_key: str,
        parent_mod: str,
        project_id: int | None,
        file_id: int | None,
        relation: str,
        status: str,
    ):
        try:
            parent_project_id, parent_file_id = parent_key.split(":", 1)
        except ValueError:
            parent_project_id, parent_file_id = "(unknown)", parent_key
        LOGGER.info(
            "CurseForge dependency edge parent_mod=%s parent_project_id=%s "
            "parent_file_id=%s dependency_project_id=%s selected_file_id=%s "
            "relationship=%s minecraft_version=%s loader=%s status=%s",
            parent_mod,
            parent_project_id,
            parent_file_id,
            project_id,
            file_id,
            relation,
            minecraft_version,
            loader_id or "(unknown)",
            status,
        )

    def queue_required_dependencies(
        parent_key: str,
        file_metadata: dict,
        parent_archive: Path | None,
    ):
        nonlocal provider_index_cache
        parent_mod_data = file_metadata.get("mod")
        parent_mod = (
            file_metadata.get("displayName")
            or (
                parent_mod_data.get("name")
                if isinstance(parent_mod_data, dict)
                else None
            )
            or file_metadata.get("fileName")
            or parent_key
        )
        dependencies = file_metadata.get("dependencies", [])
        if not isinstance(dependencies, list):
            filter_report["metadata_warnings"].append(
                {
                    "project_file": parent_key,
                    "detail": "CurseForge dependency metadata is not a list.",
                }
            )
            return
        for dependency in dependencies:
            if not isinstance(dependency, dict):
                filter_report["metadata_warnings"].append(
                    {
                        "project_file": parent_key,
                        "detail": "Ignored malformed CurseForge dependency metadata.",
                    }
                )
                continue
            relation = _dependency_relation(dependency)
            raw_project_id = dependency.get("modId", dependency.get("projectId"))
            try:
                dependency_project_id = int(raw_project_id)
            except (TypeError, ValueError):
                dependency_project_id = None
            raw_file_id = dependency.get("fileId")
            try:
                dependency_file_id = int(raw_file_id) if raw_file_id else None
            except (TypeError, ValueError):
                dependency_file_id = None
            log_dependency_edge(
                parent_key,
                str(parent_mod),
                dependency_project_id,
                dependency_file_id,
                relation,
                "curseforge_metadata",
            )
            dependency_name = (
                str(
                    dependency.get("name")
                    or dependency.get("projectName")
                    or dependency.get("modName")
                ).strip()
                if (
                    dependency.get("name")
                    or dependency.get("projectName")
                    or dependency.get("modName")
                )
                else None
            )
            target_key = (
                f"{dependency_project_id}:{dependency_file_id or 'compatible'}"
                if dependency_project_id is not None
                else "unknown"
            )
            dependency_edges.append(
                {
                    "from": parent_key,
                    "to": target_key,
                    "relation": relation,
                }
            )
            if relation == "optional":
                filter_report["optional_dependencies"].append(
                    {
                        "parent": parent_key,
                        "project_id": dependency_project_id,
                        "file_id": dependency_file_id,
                        "relation": relation,
                        "status": "not_installed_unless_in_manifest",
                    }
                )
                LOGGER.info(
                    "Skipping optional CurseForge dependency: parent_mod=%s parent=%s dependency_project_id=%s file_id=%s relationship=optional; not downloaded unless explicitly present in the manifest.",
                    parent_mod,
                    parent_key,
                    dependency_project_id,
                    dependency_file_id,
                )
                continue
            if relation != "required":
                filter_report["dependency_issues"].append(
                    {
                        "parent": parent_key,
                        "project_id": dependency_project_id,
                        "file_id": dependency_file_id,
                        "detail": f"Dependency relation '{relation}' was not automatically installed.",
                    }
                )
                continue
            if dependency_project_id is None or dependency_project_id < 1:
                record_dependency_issue(
                    parent_key,
                    dependency_project_id,
                    dependency_file_id,
                    "Required dependency has no valid CurseForge project ID.",
                    dependency_name=dependency_name,
                    relation=relation,
                )
                continue

            project_info_for_side = project_metadata_cache.get(dependency_project_id)
            if project_info_for_side is None:
                try:
                    project_info_for_side = _curseforge_project_metadata(
                        client, dependency_project_id, api_key
                    )
                except (requests.RequestException, ValueError, KeyError) as exc:
                    project_info_for_side = {}
                    filter_report["metadata_warnings"].append(
                        {
                            "project_id": dependency_project_id,
                            "detail": (
                                "Could not retrieve dependency project identity while checking "
                                f"the parent JAR's dependency side: {exc}"
                            ),
                        }
                    )
                project_metadata_cache[dependency_project_id] = project_info_for_side

            if dependency_name is None:
                dependency_name = (
                    str(
                        project_info_for_side.get("name")
                        or project_info_for_side.get("title")
                        or ""
                    ).strip()
                    or None
                )

            # CurseForge relation type alone does not carry physical-side
            # semantics. If the exact parent Forge metadata explicitly says
            # this required edge is CLIENT-only, it must not be downloaded
            # for the dedicated server.
            client_only_edge = dependency_declared_client_only(
                parent_archive, project_info_for_side, dependency
            )
            if client_only_edge is True:
                dependency_edges[-1].update(
                    {
                        "resolution": "client_only_dependency_edge",
                        "status": "skipped",
                        "sources": ["curseforge_file_metadata", "forge_mods_toml"],
                    }
                )
                filter_report.setdefault("client_only_dependencies", []).append(
                    {
                        "parent": parent_key,
                        "project_id": dependency_project_id,
                        "file_id": dependency_file_id,
                        "dependency_name": dependency_name,
                        "status": "not_installed_on_dedicated_server",
                        "reason": (
                            "The exact parent JAR declares this dependency with side=CLIENT; "
                            "the dependency is not required by the dedicated server."
                        ),
                    }
                )
                LOGGER.info(
                    "Skipping client-only dependency edge: parent=%s dependency_project_id=%s file_id=%s",
                    parent_key,
                    dependency_project_id,
                    dependency_file_id,
                )
                continue

            if parent_key == "714958:9106214" and dependency_project_id == 1028211:
                # The exact Ad Astra: Giselle Addon file has a suspected stale
                # Common Storage Lib relation. A required edge is actionable only
                # when this exact selected JAR's
                # parsed Forge metadata also declares that dependency as mandatory
                # for a non-client side. If the JAR metadata is unavailable or could
                # not be parsed, retain the CurseForge edge (fail closed); if it is
                # successfully parsed and has no matching required declaration,
                # record the disagreement and do not block installation on it.
                project_info = project_metadata_cache.get(dependency_project_id)
                if project_info is None:
                    try:
                        project_info = _curseforge_project_metadata(
                            client, dependency_project_id, api_key
                        )
                    except (requests.RequestException, ValueError, KeyError) as exc:
                        project_info = {}
                        filter_report["metadata_warnings"].append(
                            {
                                "project_id": dependency_project_id,
                                "detail": (
                                    "Could not retrieve project identity while reconciling "
                                    f"the selected JAR dependency metadata: {exc}"
                                ),
                            }
                        )
                    project_metadata_cache[dependency_project_id] = project_info
                if dependency_name is None:
                    dependency_name = (
                        str(
                            project_info.get("name") or project_info.get("title") or ""
                        ).strip()
                        or None
                    )

                selected_file_requirement = selected_file_requires_dependency(
                    parent_archive, project_info, dependency
                )
                if selected_file_requirement is False:
                    # A matching Jar-in-Jar artifact can itself provide the
                    # dependency even when the parent does not list a separate
                    # mods.toml dependency entry. Validate its declared JarJar
                    # range before classifying the CurseForge edge as stale.
                    if provider_index_cache is None:
                        provider_index_cache = build_provider_index(destination)
                    embedded_matches, embedded_rejections = (
                        _embedded_jarjar_providers_for_project(
                            destination,
                            project_info,
                            dependency,
                            dependency_name,
                            [],
                            provider_index_cache,
                        )
                    )
                    if embedded_matches:
                        provider = embedded_matches[0]
                        dependency_edges[-1].update(
                            {
                                "resolution": "embedded_provider_found",
                                "status": "already_installed",
                                "sources": [
                                    "curseforge_file_metadata",
                                    "jarjar_metadata",
                                ],
                                **provider,
                                "version_satisfied": True,
                            }
                        )
                        filter_report.setdefault(
                            "embedded_dependency_providers", []
                        ).append(
                            {
                                "parent": parent_key,
                                "dependency_project_id": dependency_project_id,
                                "dependency_file_id": dependency_file_id,
                                **provider,
                                "status": "satisfied",
                                "reason": (
                                    "The selected JAR already bundles a matching Jar-in-Jar "
                                    "artifact whose declared version satisfies its JarJar range."
                                ),
                            }
                        )
                        continue
                    if embedded_rejections:
                        rejection = embedded_rejections[0]
                        dependency_edges[-1].update(
                            {
                                "resolution": "embedded_provider_version_conflict",
                                "status": "version_conflict",
                                "sources": [
                                    "curseforge_file_metadata",
                                    "jarjar_metadata",
                                ],
                                **rejection,
                                "version_satisfied": False,
                            }
                        )
                        record_dependency_issue(
                            parent_key,
                            dependency_project_id,
                            dependency_file_id,
                            "A matching embedded Jar-in-Jar provider exists but is incompatible: "
                            + rejection["reason"],
                            dependency_name=dependency_name,
                            status="version_conflict",
                        )
                        continue
                    declared = parent_forge_dependencies(parent_archive) or []
                    normalized_targets = {
                        re.sub(r"[^a-z0-9]", "", str(value).casefold())
                        for value in (
                            project_info.get("slug"),
                            project_info.get("name"),
                            project_info.get("title"),
                            dependency_name,
                        )
                        if value
                    }
                    declared_ids = [
                        str(entry.get("modId", ""))
                        for entry in declared
                        if isinstance(entry, dict)
                    ]
                    edge = dependency_edges[-1]
                    edge.update(
                        {
                            "resolution": "not_required_by_selected_file",
                            "status": "metadata_disagreement",
                            "sources": [
                                "curseforge_file_metadata",
                                "jar_mods_toml",
                                "jarjar_metadata",
                            ],
                        }
                    )
                    discrepancy = {
                        "parent": parent_key,
                        "dependency_project_id": dependency_project_id,
                        "dependency_file_id": dependency_file_id,
                        "dependency_name": dependency_name
                        or f"project {dependency_project_id}",
                        "curseforge_metadata": {
                            "source": "curseforge_file_metadata",
                            "relation": relation,
                            "declared_required": True,
                        },
                        "jar_metadata": {
                            "source": "META-INF/mods.toml",
                            "parsed": True,
                            "declared_required": False,
                            "declared_dependency_ids": declared_ids,
                            "matched_project_aliases": sorted(normalized_targets),
                            "jarjar_metadata": {
                                "source": "META-INF/jarjar/metadata.json",
                                "matching_provider_found": False,
                                "matching_provider_rejected": False,
                                "embedded_artifacts_inspected": (
                                    len(
                                        provider_index_cache.get("jarjar_libraries", [])
                                    )
                                    if isinstance(provider_index_cache, dict)
                                    else 0
                                ),
                            },
                        },
                        "status": "ignored_not_declared_by_selected_file",
                        "decision": "not_queued",
                        "reason": (
                            "CurseForge marks this project relation required, but the "
                            "selected JAR's parsed Forge metadata has no matching "
                            "mandatory non-client dependency declaration."
                        ),
                    }
                    filter_report.setdefault(
                        "dependency_metadata_discrepancies", []
                    ).append(discrepancy)
                    LOGGER.warning(
                        "Ignoring stale/mismatched CurseForge dependency relation: "
                        "parent=%s dependency_project=%s (%s); selected JAR declares "
                        "no matching required Forge dependency.",
                        parent_key,
                        dependency_project_id,
                        dependency_name or "unknown",
                    )
                    continue

            # Do this before project metadata, compatible-file lookup, cache
            # lookup, API download, or browser automation. If the manifest's
            # exact selected file for this project was successfully installed,
            # that file wins over any newer file ID advertised by dependency
            # metadata. This prevents the resolver from trying to add GeckoLib
            # 4.8.6 when the pack already selected and installed 4.8.5.
            pinned_file_ids = manifest_file_ids_by_project.get(
                dependency_project_id, set()
            )
            if pinned_file_ids:
                selected_manifest_file_id = sorted(pinned_file_ids)[0]
                dependency_edges[-1][
                    "to"
                ] = f"{dependency_project_id}:{selected_manifest_file_id}"
                dependency_edges[-1]["resolution"] = "manifest_selected_file"
                dependency_edges[-1]["status"] = "already_installed"
                LOGGER.info(
                    "SKIP DEPENDENCY DOWNLOAD: project %s is already selected in the manifest as file %s; ignoring dependency metadata file_id=%s. The selected manifest file will be processed by the normal queue. No alternate-file lookup, cache lookup, API download, or browser automation will run.",
                    dependency_project_id,
                    selected_manifest_file_id,
                    dependency_file_id,
                )
                log_dependency_edge(
                    parent_key,
                    str(parent_mod),
                    dependency_project_id,
                    selected_manifest_file_id,
                    relation,
                    "manifest_selected_file_already_installed",
                )
                continue

            # Provider matching is deferred until this dependency item is popped.
            # By then every manifest-selected JAR has been staged and inspected,
            # so embedded providers in later manifest entries are visible.
            # CurseForge's selected-file relationship is authoritative here.
            # Do not second-guess a required edge by trying to infer a project-to-
            # Forge-mod-ID mapping from the parent's TOML: that caused genuine
            # required dependencies (notably FTB Quests) to be silently skipped.
            if dependency_file_id is None:
                project_info = project_metadata_cache.get(dependency_project_id)
                if project_info is None:
                    try:
                        project_info = _curseforge_project_metadata(
                            client, dependency_project_id, api_key
                        )
                    except (requests.RequestException, ValueError, KeyError) as exc:
                        project_info = {}
                        filter_report["metadata_warnings"].append(
                            {
                                "project_id": dependency_project_id,
                                "detail": f"Could not retrieve dependency project metadata before file selection: {exc}",
                            }
                        )
                    project_metadata_cache[dependency_project_id] = project_info
                dependency_name = (
                    dependency_name
                    or str(
                        project_info.get("name") or project_info.get("title") or ""
                    ).strip()
                    or None
                )
                parent_archive = parent_archive_by_key.get(parent_key)
                required_version_ranges = _required_version_ranges_for_project(
                    parent_forge_dependencies(parent_archive),
                    project_info,
                    dependency,
                    dependency_name,
                )
                try:
                    candidate, availability = _find_compatible_curseforge_file(
                        client,
                        dependency_project_id,
                        api_key,
                        minecraft_version,
                        loader_id,
                        required_version_ranges=required_version_ranges,
                    )
                except (requests.RequestException, ValueError, KeyError) as exc:
                    dependency_name = dependency_project_name(
                        dependency_project_id,
                        dependency,
                    )
                    record_dependency_issue(
                        parent_key,
                        dependency_project_id,
                        None,
                        f"CurseForge file lookup failed for Minecraft {minecraft_version} "
                        f"and loader {loader_id or '(unknown)'}: {exc}",
                        dependency_name=dependency_name,
                        relation=relation,
                        status="lookup_failed",
                    )
                    continue
                if candidate is None:
                    dependency_name = dependency_name or dependency_project_name(
                        dependency_project_id, dependency
                    )
                    available_versions = availability.get("minecraft_versions", [])
                    available_loaders = availability.get("modloaders", [])
                    versions_text = ", ".join(available_versions) or "not declared"
                    loaders_text = ", ".join(available_loaders) or "not declared"
                    record_dependency_issue(
                        parent_key,
                        dependency_project_id,
                        None,
                        f"No compatible {loader_id or 'unknown loader'} file is available "
                        f"for Minecraft {minecraft_version}"
                        + (
                            f" satisfying required version range(s) {', '.join(required_version_ranges)}"
                            if required_version_ranges
                            else ""
                        )
                        + ". Published files advertise "
                        f"Minecraft versions [{versions_text}] and modloaders [{loaders_text}].",
                        dependency_name=dependency_name,
                        relation=relation,
                        status="unavailable",
                        availability=availability,
                    )
                    continue
                try:
                    dependency_file_id = int(candidate.get("id"))
                except (TypeError, ValueError):
                    dependency_file_id = None
                if dependency_file_id is None or dependency_file_id < 1:
                    record_dependency_issue(
                        parent_key,
                        dependency_project_id,
                        None,
                        "CurseForge returned a compatible file without a valid file ID.",
                        dependency_name=dependency_name,
                        relation=relation,
                        status="lookup_failed",
                    )
                    continue
                file_metadata_cache[(dependency_project_id, dependency_file_id)] = (
                    candidate
                )
                target_key = f"{dependency_project_id}:{dependency_file_id}"
                dependency_edges[-1]["to"] = target_key
            log_dependency_edge(
                parent_key,
                str(parent_mod),
                dependency_project_id,
                dependency_file_id,
                relation,
                "selected",
            )
            child_key = f"{dependency_project_id}:{dependency_file_id}"
            node = dependency_nodes.get(child_key)
            if node is None:
                node = {
                    "id": child_key,
                    "project_id": dependency_project_id,
                    "file_id": dependency_file_id,
                    "name": dependency_name or f"project {dependency_project_id}",
                    "kind": "required_dependency",
                    "status": "queued",
                    "required_by": [],
                }
                dependency_nodes[child_key] = node
                dependency_graph["nodes"].append(node)
            if parent_key not in node["required_by"]:
                node["required_by"].append(parent_key)
            identity = (dependency_project_id, dependency_file_id)
            if identity in processed_file_ids:
                if statuses.get(child_key) == "skipped_client_only":
                    record_dependency_issue(
                        parent_key,
                        dependency_project_id,
                        dependency_file_id,
                        "Required dependency was classified as client-only.",
                    )
                elif statuses.get(child_key) == "skipped_unknown":
                    record_dependency_issue(
                        parent_key,
                        dependency_project_id,
                        dependency_file_id,
                        "Required dependency was excluded because compatibility is unknown.",
                    )
                continue
            if identity not in queued_file_ids:
                queued_file_ids.add(identity)
                pending_items.append(
                    (
                        {
                            "projectID": dependency_project_id,
                            "fileID": dependency_file_id,
                            "required": True,
                            "_dependency_metadata": dict(dependency),
                            "_dependency_name": dependency_name,
                        },
                        parent_key,
                    )
                )

    owns_session = session is None
    try:
        while pending_items:
            item, dependency_of = pending_items.popleft()
            if not isinstance(item, dict):
                raise ValueError("CurseForge manifest contains a malformed file entry.")
            if item.get("required", True) is False:
                LOGGER.info(
                    "Skipping optional CurseForge project %s.",
                    item.get("projectID", "(unknown)"),
                )
                _record_mod_filter_event(
                    filter_report,
                    "unknown_compatibility_files",
                    str(
                        item.get("fileName")
                        or f"project-{item.get('projectID', 'unknown')}-file-{item.get('fileID', 'unknown')}"
                    ),
                    "UNKNOWN",
                    "skipped",
                    "The CurseForge manifest marks this file optional.",
                    (
                        item.get("projectID")
                        if isinstance(item.get("projectID"), int)
                        else None
                    ),
                    item.get("fileID") if isinstance(item.get("fileID"), int) else None,
                )
                continue
            project_id = item.get("projectID")
            file_id = item.get("fileID")
            if not isinstance(project_id, int) or not isinstance(file_id, int):
                raise ValueError(
                    "CurseForge manifest contains a file without numeric projectID/fileID."
                )
            label = f"project {project_id}, file {file_id}"
            status_key = f"{project_id}:{file_id}"
            identity = (project_id, file_id)
            if identity in processed_file_ids:
                continue
            processed_file_ids.add(identity)
            node = dependency_nodes.get(status_key)
            if node is None:
                node = {
                    "id": status_key,
                    "project_id": project_id,
                    "file_id": file_id,
                    "kind": (
                        "manifest" if dependency_of is None else "required_dependency"
                    ),
                    "status": "resolving",
                    "required_by": [],
                }
                dependency_nodes[status_key] = node
                dependency_graph["nodes"].append(node)
            if dependency_of and dependency_of not in node["required_by"]:
                node["required_by"].append(dependency_of)

            # Resolve dependencies against the complete manifest provider index.
            # This runs only after the initial manifest queue has been processed.
            dependency_descriptor = item.get("_dependency_metadata", {})
            dependency_name = item.get("_dependency_name")
            required_version_ranges = []
            project_info = {}
            if dependency_of:
                parent_archive = parent_archive_by_key.get(dependency_of)
                parent_dependencies = parent_forge_dependencies(parent_archive)
                project_info = project_metadata_cache.get(project_id)
                if project_info is None:
                    try:
                        project_info = _curseforge_project_metadata(
                            client, project_id, api_key
                        )
                    except (requests.RequestException, ValueError, KeyError) as exc:
                        project_info = {}
                        filter_report["metadata_warnings"].append(
                            {
                                "project_id": project_id,
                                "detail": f"Could not retrieve dependency project metadata: {exc}",
                            }
                        )
                    project_metadata_cache[project_id] = project_info
                if dependency_name is None:
                    dependency_name = (
                        str(
                            project_info.get("name") or project_info.get("title") or ""
                        ).strip()
                        or None
                    )
                required_ranges = _required_version_ranges_for_project(
                    parent_dependencies,
                    project_info,
                    dependency_descriptor,
                    dependency_name,
                )
                required_version_ranges = list(required_ranges)
                if provider_index_cache is None:
                    provider_index_cache = build_provider_index(destination)
                embedded_matches, embedded_rejections = (
                    _embedded_jarjar_providers_for_project(
                        destination,
                        project_info,
                        dependency_descriptor,
                        dependency_name,
                        required_ranges,
                        provider_index_cache,
                    )
                )
                matching_edge = next(
                    (
                        edge
                        for edge in reversed(dependency_edges)
                        if edge.get("from") == dependency_of
                        and edge.get("relation") == "required"
                        and (
                            str(edge.get("to", "")).startswith(f"{project_id}:")
                            or edge.get("to") == f"{project_id}:compatible"
                        )
                    ),
                    None,
                )
                if embedded_matches:
                    provider = embedded_matches[0]
                    if matching_edge is not None:
                        matching_edge.update(
                            {
                                "resolution": "embedded_provider_found",
                                "status": "already_installed",
                                **provider,
                                "version_satisfied": True,
                            }
                        )
                    filter_report.setdefault(
                        "embedded_dependency_providers", []
                    ).append(
                        {
                            "parent": dependency_of,
                            "dependency_project_id": project_id,
                            "dependency_file_id": file_id,
                            **provider,
                            "status": "satisfied",
                            "reason": "A manifest-selected JAR already supplies this embedded Jar-in-Jar artifact and its declared version satisfies the required ranges.",
                        }
                    )
                    LOGGER.info(
                        "SKIP DOWNLOAD: embedded provider %s:%s version %s from %s satisfies CurseForge dependency project %s.",
                        provider.get("group"),
                        provider.get("artifact"),
                        provider.get("provider_version"),
                        provider.get("provider_file"),
                        project_id,
                    )
                    log_dependency_edge(
                        dependency_of,
                        str(dependency_name or project_id),
                        project_id,
                        file_id,
                        "required",
                        "embedded_provider_found",
                    )
                    statuses[status_key] = "satisfied_embedded"
                    node["status"] = "satisfied_embedded"
                    continue
                if embedded_rejections:
                    rejection = embedded_rejections[0]
                    if matching_edge is not None:
                        matching_edge.update(
                            {
                                "resolution": "embedded_provider_version_conflict",
                                "status": "version_conflict",
                                **rejection,
                                "version_satisfied": False,
                            }
                        )
                    record_dependency_issue(
                        dependency_of,
                        project_id,
                        file_id,
                        "An embedded provider exists but does not satisfy the required version constraints: "
                        + rejection["reason"],
                        dependency_name=dependency_name,
                        status="version_conflict",
                    )
                    statuses[status_key] = "version_conflict"
                    node["status"] = "version_conflict"
                    continue
                if parent_dependencies is not None:
                    existing_matches = (
                        _installed_forge_dependency_for_curseforge_project(
                            destination,
                            parent_dependencies,
                            project_info,
                            dependency_descriptor,
                            dependency_name,
                            provider_index_cache,
                        )
                    )
                    if existing_matches:
                        incompatible_existing = []
                        for existing_id, existing in sorted(existing_matches.items()):
                            existing_version = str(existing.get("version", "")).strip()
                            failed_ranges = [
                                constraint
                                for constraint in required_ranges
                                if version_satisfies(existing_version, constraint)
                                is not True
                            ]
                            if failed_ranges:
                                incompatible_existing.append(
                                    (existing_id, existing, failed_ranges)
                                )
                        if not incompatible_existing:
                            existing_id, existing = next(
                                iter(sorted(existing_matches.items()))
                            )
                            provider_type = (
                                "embedded"
                                if existing.get("embedded")
                                else "manifest_standalone"
                            )
                            resolution = (
                                "embedded_provider_found"
                                if existing.get("embedded")
                                else "manifest_provider_found"
                            )
                            if matching_edge is not None:
                                matching_edge.update(
                                    {
                                        "resolution": resolution,
                                        "status": "already_installed",
                                        "provider_type": provider_type,
                                        "provider_file": existing.get("file"),
                                        "provider_version": existing.get("version", ""),
                                        "version_satisfied": True,
                                    }
                                )
                            if existing.get("embedded"):
                                filter_report.setdefault(
                                    "embedded_dependency_providers", []
                                ).append(
                                    {
                                        "parent": dependency_of,
                                        "dependency_project_id": project_id,
                                        "dependency_file_id": file_id,
                                        "provider_type": "embedded",
                                        "provider_file": existing.get("file"),
                                        "provider_version": existing.get("version", ""),
                                        "provider_mod_id": existing_id,
                                        "status": "satisfied",
                                        "reason": "The manifest-selected JAR declares this required mod ID in a nested Jar-in-Jar archive and its version satisfies the parent's Forge range.",
                                    }
                                )
                            LOGGER.info(
                                "SKIP DOWNLOAD: manifest-selected provider %s (%s, version %s) satisfies CurseForge dependency project %s.",
                                existing_id,
                                existing.get("file"),
                                existing.get("version"),
                                project_id,
                            )
                            statuses[status_key] = "satisfied_manifest_provider"
                            node["status"] = "satisfied_manifest_provider"
                            continue
                        existing_id, existing, failed_ranges = incompatible_existing[0]
                        detail = (
                            f"Installed provider {existing_id} in {existing.get('file')} has version "
                            f"{existing.get('version') or '(unknown)'}; required range(s) "
                            f"{', '.join(failed_ranges)} are not satisfied."
                        )
                        if matching_edge is not None:
                            matching_edge.update(
                                {
                                    "resolution": "installed_provider_version_conflict",
                                    "status": "version_conflict",
                                    "provider_type": "manifest_standalone",
                                    "provider_file": existing.get("file"),
                                    "provider_version": existing.get("version", ""),
                                    "version_satisfied": False,
                                }
                            )
                        record_dependency_issue(
                            dependency_of,
                            project_id,
                            file_id,
                            detail,
                            dependency_name=dependency_name,
                            status="version_conflict",
                        )
                        statuses[status_key] = "version_conflict"
                        node["status"] = "version_conflict"
                        continue

            page_url = ""
            metadata = file_metadata_cache.pop(identity, {})
            api_error = ""
            if not metadata:
                try:
                    response = client.get(
                        f"{CURSEFORGE_API}/mods/{project_id}/files/{file_id}",
                        headers={"x-api-key": api_key},
                        timeout=30,
                    )
                    if response.status_code in (401, 403):
                        raise RuntimeError(
                            "CurseForge rejected the API key. Check that the key is valid and permitted to access mod files."
                        )
                    if response.status_code == 404:
                        api_error = "file metadata was not found (HTTP 404)"
                    else:
                        response.raise_for_status()
                        payload = response.json()
                        metadata = (
                            payload.get("data") if isinstance(payload, dict) else None
                        )
                        if not isinstance(metadata, dict):
                            api_error = "CurseForge returned malformed file metadata"
                            metadata = {}
                except RuntimeError:
                    raise
                except (requests.RequestException, ValueError, KeyError) as exc:
                    api_error = str(exc)

            if (
                metadata
                and str(metadata.get("fileName", "")).casefold().endswith(".jar")
                and not _compatible_dependency_file(
                    metadata,
                    minecraft_version,
                    _curseforge_loader_type(loader_id),
                )
            ):
                reason = (
                    f"CurseForge file metadata identifies this JAR as incompatible with "
                    f"Minecraft {minecraft_version} and loader {loader_id or '(unknown)'}."
                )
                event = _record_mod_filter_event(
                    filter_report,
                    "skipped_incompatible_files",
                    str(metadata.get("fileName") or label),
                    "INCOMPATIBLE",
                    "skipped",
                    reason,
                    project_id,
                    file_id,
                )
                _record_compatibility_decision(
                    filter_report,
                    event,
                    {
                        "mod_ids": [],
                        "mod_names": [],
                        "mod_versions": {},
                        "minecraft_version": _metadata_minecraft_version(metadata),
                        "minecraft_version_requirement": "",
                        "loader": _metadata_loader(metadata),
                        "metadata_files": [],
                        "embedded_mods": [],
                        "evidence": [
                            {"source": "CurseForge file metadata", "detail": reason}
                        ],
                    },
                    curseforge_metadata=metadata,
                )
                node["status"] = "incompatible"
                statuses[status_key] = "incompatible"
                if dependency_of:
                    record_dependency_issue(
                        dependency_of,
                        project_id,
                        file_id,
                        "Required dependency file is positively incompatible: "
                        + reason,
                    )
                else:
                    missing.append(
                        f"{label} ({metadata.get('fileName') or 'unnamed JAR'}): manifest-selected file is "
                        f"incompatible with Minecraft {minecraft_version} / loader {loader_id}; it was excluded."
                    )
                continue

            raw_filename = str(
                metadata.get("fileName") or f"project-{project_id}-file-{file_id}.jar"
            )
            if dependency_of and node.get("name", "").startswith("project "):
                node["name"] = str(metadata.get("displayName") or raw_filename)
            classification_metadata = metadata
            asset_kind = _curseforge_asset_kind(classification_metadata)
            metadata_classification, metadata_reason = _classify_curseforge_metadata(
                classification_metadata
            )
            if asset_kind is None and metadata_classification == "UNKNOWN":
                if project_id not in project_metadata_cache:
                    try:
                        project_metadata_cache[project_id] = (
                            _curseforge_project_metadata(client, project_id, api_key)
                        )
                    except (requests.RequestException, ValueError, KeyError) as exc:
                        project_metadata_cache[project_id] = {}
                        filter_report["metadata_warnings"].append(
                            {
                                "project_id": project_id,
                                "detail": f"Project compatibility metadata lookup failed: {exc}",
                            }
                        )
                project_metadata = project_metadata_cache[project_id]
                if project_metadata:
                    if project_metadata.get("slug") and not metadata.get("slug"):
                        metadata["slug"] = project_metadata["slug"]
                    classification_metadata = _combined_curseforge_metadata(
                        metadata, project_metadata
                    )
                    asset_kind = _curseforge_asset_kind(classification_metadata)
                    metadata_classification, metadata_reason = (
                        _classify_curseforge_metadata(classification_metadata)
                    )
            if asset_kind and asset_kind[0] == "shader":
                _record_mod_filter_event(
                    filter_report,
                    "skipped_shader_packs",
                    raw_filename,
                    "CLIENT_ONLY",
                    "skipped",
                    asset_kind[1],
                    project_id,
                    file_id,
                )
                statuses[status_key] = "skipped_client_only"
                node["status"] = "skipped_shader"
                continue

            try:
                override = _configured_mod_override(
                    compatibility_overrides, project_id, file_id
                )
            except ValueError as exc:
                statuses[status_key] = "failed"
                _record_mod_filter_event(
                    filter_report,
                    "failed_mods",
                    raw_filename,
                    metadata_classification,
                    "failed",
                    str(exc),
                    project_id,
                    file_id,
                )
                missing.append(f"{label}: {exc}")
                continue

            if override == "UNKNOWN":
                override = None
            if override == "EXCLUDE":
                event = _record_mod_filter_event(
                    filter_report,
                    "skipped_user_excluded_mods",
                    raw_filename,
                    metadata_classification,
                    "skipped",
                    "Excluded by the configured user override.",
                    project_id,
                    file_id,
                )
                _record_compatibility_decision(
                    filter_report,
                    event,
                    {
                        "mod_ids": [],
                        "mod_names": [],
                        "mod_versions": {},
                        "minecraft_version": _metadata_minecraft_version(
                            classification_metadata
                        ),
                        "minecraft_version_requirement": "",
                        "loader": _metadata_loader(classification_metadata),
                        "metadata_files": [],
                        "embedded_mods": [],
                        "embedded_dependencies": [],
                        "evidence": [
                            {
                                "source": "CurseForge file metadata",
                                "detail": "Excluded by explicit user policy.",
                            }
                        ],
                    },
                    curseforge_metadata=classification_metadata,
                )
                statuses[status_key] = "skipped"
                node["status"] = "excluded_by_user"
                if dependency_of:
                    record_dependency_issue(
                        dependency_of,
                        project_id,
                        file_id,
                        "Required dependency was excluded by the configured user override.",
                    )
                continue
            if metadata_classification == "CLIENT_ONLY":
                classification = "CLIENT_ONLY"
                classification_reason = metadata_reason
            elif override:
                classification = override
                classification_reason = (
                    "Compatibility was set by the configured user override."
                )
            else:
                classification = metadata_classification
                classification_reason = metadata_reason

            try:
                filename = _safe_mod_filename(raw_filename)
            except ValueError as exc:
                statuses[status_key] = "failed"
                _record_mod_filter_event(
                    filter_report,
                    "failed_mods",
                    raw_filename,
                    classification,
                    "failed",
                    str(exc),
                    project_id,
                    file_id,
                )
                missing.append(f"{label}: {exc}")
                continue

            expected_hash = _expected_sha1(metadata)
            expected_sha256 = _expected_sha256(metadata)
            expected_size = _expected_file_size(metadata)
            display_name = metadata.get("displayName", "")
            game_versions = metadata.get("gameVersions", [])
            version_metadata = (
                str(display_name)
                if display_name
                else (
                    ", ".join(str(value) for value in game_versions)
                    if isinstance(game_versions, list)
                    else ""
                )
            )
            suffix = Path(filename).suffix.casefold()

            if asset_kind and asset_kind[0] == "resource" and suffix != ".zip":
                entry = _record_mod_filter_event(
                    filter_report,
                    "pending_assets",
                    filename,
                    "CLIENT_ONLY",
                    "pending",
                    "CurseForge metadata identifies a resource pack, but resource-pack storage accepts ZIP files only.",
                    project_id,
                    file_id,
                )
                entry["asset_type"] = "unsupported_resource_pack_format"
                statuses[status_key] = "asset_pending"
                node["status"] = "pending_unsupported_resource_pack"
                if dependency_of:
                    record_dependency_issue(
                        dependency_of,
                        project_id,
                        file_id,
                        "Required dependency is a non-ZIP resource pack and cannot be installed as a server mod.",
                    )
                continue

            if suffix == ".zip":
                resolved_path, asset_status = _resolve_zip_asset(
                    client=client,
                    project_id=project_id,
                    file_id=file_id,
                    filename=filename,
                    metadata=metadata,
                    api_error=api_error,
                    version=version_metadata,
                    expected_sha1=expected_hash,
                    expected_sha256=expected_sha256,
                    expected_size=expected_size,
                    metadata_asset_kind=asset_kind,
                    classification=classification,
                    classification_reason=classification_reason,
                    compatibility_override=override,
                    unknown_mod_policy=unknown_mod_policy,
                    destination=destination,
                    resource_pack_library=resource_pack_library,
                    pending_asset_directory=pending_asset_directory,
                    direct_download_urls=direct_download_urls,
                    verified_file_pages=verified_file_pages,
                    api_key=api_key,
                    download_manager=download_manager,
                    filter_report=filter_report,
                    missing=missing,
                    expected_minecraft_version=expected_minecraft_version,
                    expected_loader_id=expected_loader_id,
                )
                if resolved_path is not None:
                    downloaded.append(resolved_path)
                statuses[status_key] = asset_status
                node["status"] = asset_status
                if asset_status == "successful":
                    queue_required_dependencies(status_key, metadata, resolved_path)
                elif dependency_of:
                    record_dependency_issue(
                        dependency_of,
                        project_id,
                        file_id,
                        f"Required dependency was classified as a non-mod asset ({asset_status}).",
                    )
                continue

            if suffix != ".jar":
                reason = (
                    "Unsupported CurseForge file format. Only validated JAR mods and ZIP assets "
                    "are handled automatically."
                )
                entry = _record_mod_filter_event(
                    filter_report,
                    "pending_assets",
                    filename,
                    classification,
                    "pending",
                    reason,
                    project_id,
                    file_id,
                )
                entry["asset_type"] = "unsupported"
                statuses[status_key] = "pending"
                if classification != "CLIENT_ONLY":
                    missing.append(f"{label} ({filename}): {reason}")
                continue

            def managed_download(url: str, source: str) -> Path:
                request = DownloadRequest(
                    source=source,
                    url=url,
                    kind="jar",
                    expected_filename=filename,
                    project_id=project_id,
                    file_id=file_id,
                    version=version_metadata,
                    expected_sha1=expected_hash,
                    expected_sha256=expected_sha256,
                    expected_size=expected_size,
                    destination=str(destination),
                    allowed_hosts=("curseforge.com", "forgecdn.net"),
                    compatibility=classification,
                    retryable=False,
                )
                cache_path = (
                    Path(download_manager.download_dir)
                    / ".barkly-cache"
                    / f"{project_id}-{file_id}.jar"
                )
                cache_hit = False
                if cache_path.is_file():
                    try:
                        validate_download(cache_path, request, filename)
                    except (OSError, ValueError, zipfile.BadZipFile):
                        cache_hit = False
                    else:
                        cache_hit = True
                if cache_hit:
                    record_file_origin(identity, cached=True)
                result = download_manager.download_http(
                    request,
                    commit=lambda temporary: _commit_mod_file(
                        temporary,
                        destination,
                        filename,
                        project_id,
                        file_id,
                        replace_mod_ids=replace_mod_ids,
                    ),
                    session=client,
                )
                if not cache_hit:
                    record_file_origin(identity, cached=False)
                return result

            source_errors = []
            installation_conflict = None
            try:
                configured_url = _configured_file_url(
                    direct_download_urls, project_id, file_id
                )
            except ValueError as exc:
                configured_url = ""
                source_errors.append(f"configured URL is invalid: {exc}")
            resolved_path = None
            download_url = metadata.get("downloadUrl") if metadata else None
            if download_url:
                try:
                    resolved_path = (
                        managed_download(download_url, "CurseForge API")
                        if download_manager is not None
                        else _download_mod_file(
                            client,
                            download_url,
                            destination,
                            filename,
                            project_id,
                            file_id,
                            expected_hash,
                            expected_sha256,
                            expected_size,
                        )
                    )
                except InstallationConflictError as exc:
                    installation_conflict = exc
                    source_errors.append(f"installation conflict: {exc}")
                except (
                    requests.RequestException,
                    OSError,
                    ValueError,
                    zipfile.BadZipFile,
                ) as exc:
                    source_errors.append(f"CurseForge API download failed: {exc}")
            elif api_error:
                source_errors.append(f"CurseForge API lookup failed: {api_error}")

            if (
                resolved_path is None
                and configured_url
                and installation_conflict is None
            ):
                try:
                    resolved_path = (
                        managed_download(configured_url, "Configured CurseForge URL")
                        if download_manager is not None
                        else _download_mod_file(
                            client,
                            configured_url,
                            destination,
                            filename,
                            project_id,
                            file_id,
                            expected_hash,
                            expected_sha256,
                            expected_size,
                        )
                    )
                except InstallationConflictError as exc:
                    installation_conflict = exc
                    source_errors.append(f"installation conflict: {exc}")
                except (
                    requests.RequestException,
                    OSError,
                    ValueError,
                    zipfile.BadZipFile,
                ) as exc:
                    source_errors.append(f"configured URL failed: {exc}")

            page_error = ""
            if resolved_path is None and installation_conflict is None:
                try:
                    page_url = _verified_curseforge_page_url(
                        client,
                        project_id,
                        file_id,
                        api_key,
                        metadata,
                        verified_file_pages,
                    )
                except RuntimeError:
                    raise
                except (requests.RequestException, ValueError, KeyError) as exc:
                    page_error = str(exc)
                    source_errors.append(
                        f"verified file page lookup failed: {page_error}"
                    )

            if (
                resolved_path is None
                and installation_conflict is None
                and download_manager is not None
                and page_url
            ):
                try:
                    request = DownloadRequest(
                        source="CurseForge file page",
                        url=page_url,
                        kind="jar",
                        expected_filename=filename,
                        project_id=project_id,
                        file_id=file_id,
                        version=version_metadata,
                        expected_sha1=expected_hash,
                        expected_sha256=expected_sha256,
                        expected_size=expected_size,
                        destination=str(destination),
                        allowed_hosts=("curseforge.com", "forgecdn.net"),
                        compatibility=classification,
                        retryable=False,
                        allow_generated_filename=True,
                    )
                    resolved_path = download_manager.download_browser(
                        request,
                        commit=lambda source: _copy_manual_mod_file(
                            Path(source),
                            destination,
                            filename,
                            project_id,
                            file_id,
                            expected_hash,
                            expected_sha256,
                            expected_size,
                            allow_generated_filename=True,
                            replace_mod_ids=replace_mod_ids,
                        ),
                        selection_callback=manual_selection_callback,
                    )
                except InstallationConflictError as exc:
                    installation_conflict = exc
                    source_errors.append(f"installation conflict: {exc}")
                except (
                    InterruptedError,
                    OSError,
                    RuntimeError,
                    TimeoutError,
                    ValueError,
                ) as exc:
                    source_errors.append(f"browser-assisted download failed: {exc}")
            elif (
                resolved_path is None
                and installation_conflict is None
                and manual_download_callback is not None
                and page_url
            ):
                try:
                    LOGGER.info(
                        "Manual CurseForge download queued for %s (%s).",
                        label,
                        filename,
                    )
                    source = manual_download_callback(
                        project_id, file_id, filename, page_url
                    )
                    resolved_path = _copy_manual_mod_file(
                        Path(source),
                        destination,
                        filename,
                        project_id,
                        file_id,
                        expected_hash,
                        expected_sha256,
                        expected_size,
                    )
                except InstallationConflictError as exc:
                    installation_conflict = exc
                    source_errors.append(f"installation conflict: {exc}")
                except (
                    InterruptedError,
                    OSError,
                    RuntimeError,
                    TimeoutError,
                    ValueError,
                ) as exc:
                    source_errors.append(f"browser-assisted download failed: {exc}")
            elif (
                resolved_path is None
                and installation_conflict is None
                and manual_download_callback is not None
            ):
                source_errors.append(
                    "browser-assisted download could not start without a verified file page"
                )

            if installation_conflict is not None:
                conflict_entry = {
                    "parent": dependency_of,
                    "project_id": project_id,
                    "file_id": file_id,
                    "filename": filename,
                    "detail": str(installation_conflict),
                    "archive_integrity": "verified",
                    "download_cache": "preserved_if_cached",
                    "retry_suppressed": True,
                }
                filter_report.setdefault("installation_conflicts", []).append(
                    conflict_entry
                )
                statuses[status_key] = "installation_conflict"
                node["status"] = "installation_conflict"
                missing.append(
                    f"{label} ({filename}): installation conflict; archive integrity was verified and no browser retry was attempted: {installation_conflict}"
                )
                if dependency_of:
                    record_dependency_issue(
                        dependency_of,
                        project_id,
                        file_id,
                        f"Required dependency archive is valid but installation was rejected by deterministic conflict policy: {installation_conflict}",
                        status=(
                            "version_conflict"
                            if "version" in str(installation_conflict).casefold()
                            else "unresolved"
                        ),
                    )
                LOGGER.error(
                    "Not retrying browser download for %s: archive passed integrity validation but installation conflict is deterministic: %s",
                    label,
                    installation_conflict,
                )
                continue

            if resolved_path is not None:
                accounting_key = f"{project_id}:{file_id}"
                if (
                    accounting_key not in filter_report["cached_files"]
                    and accounting_key not in filter_report["downloaded_files"]
                ):
                    record_file_origin(identity, cached=False)
                inspected_key = f"{project_id}:{file_id}"
                if inspected_key not in filter_report["inspected_files"]:
                    filter_report["inspected_files"].append(inspected_key)
                raw_archive_details, cache_hit = inspection_cache.inspect(
                    resolved_path,
                    project_id,
                    file_id,
                    lambda: inspect_archive_supporting_evidence(
                        resolved_path, _inspect_mod_archive(resolved_path)
                    ),
                )
                archive_details = _apply_known_mod_compatibility(
                    raw_archive_details, project_id=project_id, file_id=file_id
                )
                filter_report["inspection_cache"] = {
                    "path": str(inspection_cache.path),
                    **inspection_cache.stats,
                    "last_result": "reused" if cache_hit else "inspected",
                }
                # The documented CurseForge API file schema does not expose
                # the website's Environment field consistently. For an exact
                # file still marked UNKNOWN, inspect that exact official file
                # page rather than reusing a decision from another release.
                if (
                    classification == "UNKNOWN"
                    and archive_details.get("classification") == "UNKNOWN"
                ):
                    page_key = (project_id, file_id)
                    if page_key not in file_page_metadata_cache:
                        cached_environment = archive_details.get(
                            "curseforge_environment_evidence"
                        )
                        cached_file_page = (
                            cached_environment.get("file_page")
                            if isinstance(cached_environment, dict)
                            else None
                        )
                        reusable_file_page = (
                            isinstance(cached_file_page, dict)
                            and bool(cached_file_page.get("environment"))
                            and cached_file_page.get("lookup_status") != "unavailable"
                        )
                        if reusable_file_page:
                            file_page_metadata_cache[page_key] = dict(cached_file_page)
                            cached_project_page = cached_environment.get("project_page")
                            # Empty/error results are not durable evidence. Retry them
                            # on the next run so a transient CurseForge 403 can recover.
                            if isinstance(
                                cached_project_page, dict
                            ) and cached_project_page.get("environment"):
                                project_page_metadata_cache[project_id] = dict(
                                    cached_project_page
                                )
                        else:
                            file_mod_metadata = classification_metadata.get("mod", {})
                            if not isinstance(file_mod_metadata, dict):
                                file_mod_metadata = {}
                            slug = str(
                                classification_metadata.get("slug")
                                or file_mod_metadata.get("slug")
                                or (project_metadata_cache.get(project_id) or {}).get(
                                    "slug"
                                )
                                or ""
                            )
                            try:
                                if slug:
                                    file_page_metadata_cache[page_key] = (
                                        _curseforge_file_page_environment(
                                            client, project_id, file_id, slug
                                        )
                                    )
                                else:
                                    file_page_metadata_cache[page_key] = {}
                                    filter_report["metadata_warnings"].append(
                                        {
                                            "project_id": project_id,
                                            "file_id": file_id,
                                            "detail": (
                                                "Exact CurseForge file-page Environment lookup was not attempted: "
                                                "no verified project slug was present in file or project metadata."
                                            ),
                                        }
                                    )
                            except (
                                requests.RequestException,
                                OSError,
                                ValueError,
                                UnicodeError,
                            ) as exc:
                                file_page_metadata_cache[page_key] = {
                                    "compatibility_page_url": (
                                        f"https://www.curseforge.com/minecraft/mc-mods/{slug}/files/{int(file_id)}"
                                        if slug
                                        else ""
                                    ),
                                    "lookup_status": "unavailable",
                                    "lookup_error": str(exc),
                                }
                                filter_report["metadata_warnings"].append(
                                    {
                                        "project_id": project_id,
                                        "file_id": file_id,
                                        "detail": f"Exact CurseForge file-page environment lookup failed: {exc}",
                                    }
                                )
                            except Exception as exc:
                                # Test doubles and non-requests clients may not
                                # implement public HTML retrieval. Keep UNKNOWN,
                                # but still allow an independent project-scope lookup.
                                file_page_metadata_cache[page_key] = {
                                    "compatibility_page_url": (
                                        f"https://www.curseforge.com/minecraft/mc-mods/{slug}/files/{int(file_id)}"
                                        if slug
                                        else ""
                                    ),
                                    "lookup_status": "unavailable",
                                    "lookup_error": str(exc),
                                }
                                filter_report["metadata_warnings"].append(
                                    {
                                        "project_id": project_id,
                                        "file_id": file_id,
                                        "detail": f"Exact CurseForge file-page environment lookup unavailable: {exc}",
                                    }
                                )
                    page_metadata = file_page_metadata_cache[page_key]
                    if page_metadata or page_key in file_page_metadata_cache:
                        page_classification, page_reason = (
                            _classify_curseforge_metadata(page_metadata)
                        )
                        if page_classification != "UNKNOWN":
                            classification, classification_reason = (
                                _merge_compatibility_signals(
                                    page_classification, page_reason, archive_details
                                )
                            )
                            classification_metadata = {
                                **classification_metadata,
                                **page_metadata,
                            }
                            archive_details.setdefault("evidence", []).append(
                                {
                                    "source": page_metadata.get(
                                        "compatibility_page_url",
                                        "CurseForge exact file page",
                                    ),
                                    "detail": f"Exact-file Environment={page_metadata.get('environment')}; {page_reason}",
                                }
                            )
                        else:
                            if page_metadata.get("lookup_status") == "unavailable":
                                file_page_detail = (
                                    "Exact file page Environment could not be retrieved; checking the verified "
                                    "project page independently as lower-priority evidence. "
                                    + str(page_metadata.get("lookup_error", ""))
                                ).strip()
                            else:
                                file_page_detail = (
                                    f"Exact file page reports Environment={page_metadata.get('environment', 'Not Set')}; "
                                    "checking the verified project page as lower-priority evidence."
                                )
                            archive_details.setdefault("evidence", []).append(
                                {
                                    "source": page_metadata.get(
                                        "compatibility_page_url",
                                        "CurseForge exact file page",
                                    ),
                                    "detail": file_page_detail,
                                }
                            )
                            # A Not Set file-level value is absence of a file-specific
                            # decision, not a contradictory side declaration. Fall back
                            # to the official project page, but preserve the scope in
                            # evidence and never let it override an explicit file value.
                            project_metadata = (
                                project_metadata_cache.get(project_id) or {}
                            )
                            project_slug = str(
                                project_metadata.get("slug")
                                or classification_metadata.get("slug")
                                or ""
                            )
                            if project_id not in project_page_metadata_cache:
                                try:
                                    project_page_metadata_cache[project_id] = (
                                        _curseforge_project_page_environment(
                                            client, project_id, project_slug
                                        )
                                        if project_slug
                                        else {}
                                    )
                                except (
                                    requests.RequestException,
                                    OSError,
                                    ValueError,
                                    UnicodeError,
                                ) as exc:
                                    project_page_metadata_cache[project_id] = {}
                                    filter_report["metadata_warnings"].append(
                                        {
                                            "project_id": project_id,
                                            "detail": f"CurseForge project-page Environment lookup failed: {exc}",
                                        }
                                    )
                                except Exception as exc:
                                    project_page_metadata_cache[project_id] = {}
                                    filter_report["metadata_warnings"].append(
                                        {
                                            "project_id": project_id,
                                            "detail": f"CurseForge project-page Environment lookup unavailable: {exc}",
                                        }
                                    )
                            project_page_metadata = project_page_metadata_cache[
                                project_id
                            ]
                            project_classification, project_reason = (
                                _classify_curseforge_metadata(project_page_metadata)
                                if project_page_metadata
                                else ("UNKNOWN", "")
                            )
                            if project_classification != "UNKNOWN":
                                classification, classification_reason = (
                                    _merge_compatibility_signals(
                                        project_classification,
                                        "CurseForge project-level Environment declaration: "
                                        + project_reason,
                                        archive_details,
                                    )
                                )
                                classification_metadata = {
                                    **classification_metadata,
                                    "project_environment": project_page_metadata.get(
                                        "environment", ""
                                    ),
                                }
                                archive_details.setdefault("evidence", []).append(
                                    {
                                        "source": project_page_metadata.get(
                                            "compatibility_page_url",
                                            "CurseForge project page",
                                        ),
                                        "detail": (
                                            f"Project-level Environment={project_page_metadata.get('environment')}; "
                                            "used only because the exact file page was Not Set. "
                                            + project_reason
                                        ),
                                    }
                                )
                        archive_details["curseforge_environment_evidence"] = {
                            "file_page": dict(page_metadata),
                            "project_page": dict(
                                project_page_metadata_cache.get(project_id) or {}
                            ),
                        }
                        inspection_cache.update_details(
                            project_id,
                            file_id,
                            archive_details.get("archive_sha256", ""),
                            archive_details,
                        )
                if dependency_of and required_version_ranges:
                    aliases = _project_artifact_aliases(
                        project_info, dependency_descriptor, dependency_name
                    )
                    actual_versions = [
                        str(version).strip()
                        for mod_id, version in archive_details.get(
                            "mod_versions", {}
                        ).items()
                        if re.sub(r"[^a-z0-9]", "", str(mod_id).casefold()) in aliases
                        and str(version).strip()
                    ]
                    actual_version = actual_versions[0] if actual_versions else None
                    failed_ranges = [
                        constraint
                        for constraint in required_version_ranges
                        if actual_version is None
                        or version_satisfies(actual_version, constraint) is not True
                    ]
                    if failed_ranges:
                        resolved_path.unlink()
                        detail = (
                            "Required dependency archive did not prove a matching mod version: "
                            f"detected {actual_version or '(unknown)'}, required "
                            f"{', '.join(failed_ranges)}."
                        )
                        event = _record_mod_filter_event(
                            filter_report,
                            "skipped_incompatible_files",
                            filename,
                            "INCOMPATIBLE",
                            "skipped",
                            detail,
                            project_id,
                            file_id,
                        )
                        _record_compatibility_decision(
                            filter_report,
                            event,
                            archive_details,
                            curseforge_metadata=classification_metadata,
                        )
                        statuses[status_key] = "incompatible"
                        node["status"] = "incompatible"
                        record_dependency_issue(
                            dependency_of,
                            project_id,
                            file_id,
                            detail,
                            dependency_name=dependency_name,
                            status="version_conflict",
                        )
                        continue
                classification, classification_reason = _merge_compatibility_signals(
                    classification, classification_reason, archive_details
                )
                if override == "CLIENT_ONLY":
                    classification = "CLIENT_ONLY"
                    classification_reason = (
                        "Excluded by the explicit client-only rule configured in Barkly Server Installer. "
                        "This rule takes priority over CurseForge BOTH_SIDES metadata."
                    )
                target_incompatibility = _archive_target_incompatibility(
                    archive_details, expected_minecraft_version, expected_loader_id
                )
                if target_incompatibility:
                    resolved_path.unlink()
                    event = _record_mod_filter_event(
                        filter_report,
                        "skipped_incompatible_files",
                        filename,
                        "INCOMPATIBLE",
                        "skipped",
                        target_incompatibility,
                        project_id,
                        file_id,
                    )
                    _record_compatibility_decision(
                        filter_report,
                        event,
                        archive_details,
                        curseforge_metadata=metadata,
                    )
                    statuses[status_key] = "incompatible"
                    node["status"] = "incompatible"
                    if dependency_of:
                        record_dependency_issue(
                            dependency_of,
                            project_id,
                            file_id,
                            "Required dependency JAR metadata is incompatible with the target loader or Minecraft version.",
                        )
                    else:
                        missing.append(
                            f"{label} ({filename}): manifest-selected JAR metadata is incompatible with "
                            f"Minecraft {expected_minecraft_version} / loader {expected_loader_id}; "
                            "the file was excluded and the build cannot be marked READY."
                        )
                    continue
                if classification == "CLIENT_ONLY":
                    resolved_path.unlink()
                    event = _record_mod_filter_event(
                        filter_report,
                        "skipped_client_only_mods",
                        filename,
                        classification,
                        "skipped",
                        classification_reason,
                        project_id,
                        file_id,
                    )
                    _record_compatibility_decision(
                        filter_report,
                        event,
                        archive_details,
                        curseforge_metadata=metadata,
                    )
                    statuses[status_key] = "skipped_client_only"
                    node["status"] = "skipped_client_only"
                    if dependency_of:
                        record_dependency_issue(
                            dependency_of,
                            project_id,
                            file_id,
                            "Required dependency is classified as client-only.",
                        )
                    continue
                if classification == "UNKNOWN":
                    review_archive = _preserve_compatibility_review_archive(
                        resolved_path,
                        (
                            (destination.parent / "pending-compatibility-review")
                            if destination.name.casefold() == "mods"
                            else (destination / "pending-compatibility-review")
                        ),
                        project_id,
                        file_id,
                        filename,
                        filter_report,
                    )
                    resolved_path.unlink()
                    event = _record_mod_filter_event(
                        filter_report,
                        "unknown_compatibility_files",
                        filename,
                        "UNKNOWN",
                        "skipped",
                        classification_reason
                        + " Excluded pending compatibility review.",
                        project_id,
                        file_id,
                    )
                    if review_archive:
                        event["review_archive"] = review_archive
                    _record_compatibility_decision(
                        filter_report,
                        event,
                        archive_details,
                        curseforge_metadata=metadata,
                    )
                    statuses[status_key] = "skipped_unknown"
                    node["status"] = "skipped_unknown"
                    if dependency_of:
                        record_dependency_issue(
                            dependency_of,
                            project_id,
                            file_id,
                            "Required dependency has unknown dedicated-server compatibility and was not installed.",
                        )
                    else:
                        missing.append(
                            f"{label} ({filename}): dedicated-server compatibility is UNKNOWN; "
                            "the manifest-selected file is excluded until this exact project/file pair is reviewed."
                        )
                    continue
                installed_entry = _record_mod_filter_event(
                    filter_report,
                    "installed_mods",
                    filename,
                    classification,
                    "installed",
                    classification_reason,
                    project_id,
                    file_id,
                )
                installed_entry["source"] = (
                    "required_dependency" if dependency_of else "manifest_selected"
                )
                _record_compatibility_decision(
                    filter_report,
                    installed_entry,
                    archive_details,
                    curseforge_metadata=metadata,
                )
                installed_entry["validation"] = _verification_summary(
                    expected_hash, expected_sha256, expected_size
                )
                downloaded.append(resolved_path)
                statuses[status_key] = "successful"
                node["status"] = "installed"
                parent_archive_by_key[status_key] = resolved_path
                provider_index_cache = None
                queue_required_dependencies(status_key, metadata, resolved_path)
                LOGGER.info(
                    "CurseForge file %s installed as %s.", label, resolved_path.name
                )
                continue

            if classification == "CLIENT_ONLY":
                event = _record_mod_filter_event(
                    filter_report,
                    "skipped_client_only_mods",
                    filename,
                    "CLIENT_ONLY",
                    "skipped",
                    classification_reason
                    + " The exact JAR could not be downloaded for archive inspection.",
                    project_id,
                    file_id,
                )
                _record_compatibility_decision(
                    filter_report,
                    event,
                    {
                        "mod_ids": [],
                        "mod_names": [],
                        "mod_versions": {},
                        "minecraft_version": _metadata_minecraft_version(
                            classification_metadata
                        ),
                        "minecraft_version_requirement": "",
                        "loader": _metadata_loader(classification_metadata),
                        "metadata_files": [],
                        "embedded_mods": [],
                        "embedded_dependencies": [],
                        "evidence": [
                            {
                                "source": "CurseForge file/project metadata",
                                "detail": classification_reason,
                            }
                        ],
                        "archive_sha256": "",
                    },
                    curseforge_metadata=classification_metadata,
                )
                statuses[status_key] = "skipped_client_only"
                node["status"] = "skipped_client_only"
                if dependency_of:
                    record_dependency_issue(
                        dependency_of,
                        project_id,
                        file_id,
                        "Required dependency is confirmed client-only by CurseForge metadata; archive was unavailable for inspection.",
                    )
                continue

            if classification == "UNKNOWN":
                event = _record_mod_filter_event(
                    filter_report,
                    "unknown_compatibility_files",
                    filename,
                    classification,
                    "pending" if manual_download_callback is None else "failed",
                    classification_reason,
                    project_id,
                    file_id,
                )
                _record_compatibility_decision(
                    filter_report,
                    event,
                    {
                        "mod_ids": [],
                        "mod_names": [],
                        "mod_versions": {},
                        "minecraft_version": _metadata_minecraft_version(
                            classification_metadata
                        ),
                        "minecraft_version_requirement": "",
                        "loader": _metadata_loader(classification_metadata),
                        "metadata_files": [],
                        "embedded_mods": [],
                        "embedded_dependencies": [],
                        "evidence": [
                            {
                                "source": "CurseForge file/project metadata",
                                "detail": classification_reason,
                            }
                        ],
                    },
                    curseforge_metadata=classification_metadata,
                )
            page_detail = f"Manual download page: {page_url}"
            if not page_url:
                page_detail = (
                    "No verified official file page is available; confirm the project/file metadata "
                    f"for {label}."
                )
            if manual_download_callback is None:
                statuses[status_key] = "pending"
                prior_errors = "; ".join(source_errors)
                action = f"{prior_errors}; " if prior_errors else ""
                action += f"needs manual download of '{filename}'. {page_detail}"
                LOGGER.info(
                    "CurseForge file %s remains pending manual download.", label
                )
            else:
                statuses[status_key] = "failed"
                action = (
                    "; ".join(source_errors).rstrip(". ")
                    or "all available download methods failed"
                )
                action += f". {page_detail}"
                LOGGER.error("CurseForge file %s failed: %s", label, action)
            _record_mod_filter_event(
                filter_report,
                "failed_mods",
                filename,
                classification,
                statuses[status_key],
                action,
                project_id,
                file_id,
            )
            node["status"] = statuses[status_key]
            if dependency_of:
                record_dependency_issue(
                    dependency_of,
                    project_id,
                    file_id,
                    f"Required dependency could not be downloaded: {action}",
                )
            missing.append(f"{label} ({filename}): {action}")
        dependency_graph["cycles"] = _detect_dependency_cycles(dependency_edges)
        if dependency_graph["cycles"]:
            filter_report["dependency_issues"].extend(
                {
                    "detail": "Required dependency cycle detected: "
                    + " -> ".join(cycle),
                    "cycle": cycle,
                }
                for cycle in dependency_graph["cycles"]
            )
        # Persist the final evidence-based decision alongside the cached archive
        # inspection. The next run still re-evaluates fresh CurseForge metadata;
        # cached decisions are explanatory evidence, not an unconditional override.
        for decision_entry in filter_report.get("mod_compatibility_decisions", []):
            if not isinstance(decision_entry, dict) or not decision_entry.get(
                "archive_sha256"
            ):
                continue
            inspection_cache.record_decision(
                decision_entry.get("project_id"),
                decision_entry.get("file_id"),
                decision_entry.get("archive_sha256"),
                decision_entry.get("decision", "UNKNOWN_REQUIRES_REVIEW"),
                decision_entry.get("reason", ""),
                decision_entry.get("evidence", []),
                {
                    "declared_dependencies": decision_entry.get(
                        "declared_dependencies", []
                    ),
                    "embedded_dependencies": decision_entry.get(
                        "embedded_dependencies", []
                    ),
                    "embedded_mods": decision_entry.get("embedded_mods", []),
                },
            )
        filter_report["inspection_cache"] = {
            "path": str(inspection_cache.path),
            **inspection_cache.stats,
        }
        unknown_groups = {}
        for item in filter_report.get("unknown_compatibility_files", []):
            cause = (
                item.get("unknown_reason_category")
                or "no_authoritative_distribution_declaration"
            )
            unknown_groups[cause] = unknown_groups.get(cause, 0) + 1
        filter_report["unknown_reason_groups"] = unknown_groups
        _update_compatibility_report_summary(filter_report)
        _write_pending_asset_report(
            pending_asset_directory,
            filter_report,
            has_unresolved_files=bool(missing),
        )
        LOGGER.info(
            "CurseForge resolution totals: installed_mods=%d, installed_resource_packs=%d, "
            "skipped_client_only=%d, skipped_shaders=%d, pending_assets=%d, failed_mods=%d.",
            sum(status == "successful" for status in statuses.values()),
            len(filter_report.get("installed_resource_packs", [])),
            len(filter_report.get("skipped_client_only_mods", [])),
            len(filter_report.get("skipped_shader_packs", [])),
            len(filter_report.get("pending_assets", [])),
            sum(status == "failed" for status in statuses.values()),
        )
        if missing:
            raise MissingModDownloads(missing, filter_report)
        return downloaded
    finally:
        if owns_session:
            client.close()


def _copy_tree_without_overwrite(source: Path, destination: Path) -> None:
    if not source.exists():
        return
    for root, dirs, files in os.walk(source, followlinks=False):
        root_path = Path(root)
        relative = root_path.relative_to(source)
        target_root = destination / relative
        target_root.mkdir(parents=True, exist_ok=True)
        for name in list(dirs):
            source_dir = root_path / name
            if source_dir.is_symlink():
                dirs.remove(name)
                LOGGER.warning(
                    "Skipping symbolic link from server pack: %s", source_dir
                )
        for name in files:
            source_file = root_path / name
            if source_file.is_symlink():
                LOGGER.warning(
                    "Skipping symbolic link from server pack: %s", source_file
                )
                continue
            target_file = target_root / name
            if target_file.exists():
                continue
            shutil.copy2(source_file, target_file)


def _copy_preserved_server_data(existing: Path, staging: Path) -> None:
    for relative in PRESERVED_SERVER_PATHS:
        source = existing / relative
        if source.is_symlink():
            LOGGER.warning(
                "Not preserving symbolic link in existing server data: %s", source
            )
        elif source.is_dir():
            _copy_tree_without_overwrite(source, staging / relative)
        elif source.is_file() and not (staging / relative).exists():
            (staging / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, staging / relative)


def _install_overrides(
    archive_path: Path,
    inspection: PackInspection,
    staging: Path,
    filter_report: dict | None = None,
    unknown_mod_policy: str = "exclude",
    compatibility_overrides: dict[str, str] | None = None,
    unknown_compatibility_callback=None,
) -> None:
    unknown_mod_policy = _normalize_unknown_mod_policy(unknown_mod_policy)
    filter_report = _ensure_mod_filter_report(filter_report, unknown_mod_policy)
    if compatibility_overrides is None:
        compatibility_overrides = {}
    prefix = inspection.overrides_path.rstrip("/") + "/"
    if not prefix.strip("/"):
        LOGGER.info(
            "CurseForge manifest has no overrides directory; continuing with its mod list."
        )
        return
    overrides_archive = staging.parent / "overrides-extract"
    safe_extract(
        archive_path,
        overrides_archive,
        include=lambda member: member.filename.replace("\\", "/").startswith(prefix),
    )
    source = overrides_archive / Path(*PurePosixPath(inspection.overrides_path).parts)
    if not source.is_dir():
        raise ValueError(
            f"CurseForge overrides directory was not found: {inspection.overrides_path}"
        )
    for root, dirs, files in os.walk(source, followlinks=False):
        root_path = Path(root)
        relative = root_path.relative_to(source)
        target_root = staging / relative
        target_root.mkdir(parents=True, exist_ok=True)
        for name in list(dirs):
            source_dir = root_path / name
            relative_dir = relative / name
            asset = _classify_override_asset(relative_dir, source_dir)
            if asset:
                _record_override_filter_event(
                    filter_report, relative_dir, asset[0], asset[1]
                )
                dirs.remove(name)
        for name in files:
            source_file = root_path / name
            relative_file = relative / name
            if source_file.is_symlink():
                LOGGER.warning(
                    "Skipping symbolic link in CurseForge overrides: %s", source_file
                )
                continue
            asset = _classify_override_asset(relative_file, source_file)
            if asset:
                _record_override_filter_event(
                    filter_report, relative_file, asset[0], asset[1]
                )
                continue

            relative_parts = [part.casefold() for part in relative_file.parts]
            is_mod_jar = (
                bool(relative_parts)
                and relative_parts[0] == "mods"
                and source_file.suffix.casefold() == ".jar"
            )
            classification = "UNKNOWN"
            reason = "No compatibility metadata was available."
            if is_mod_jar:
                try:
                    override = _configured_mod_override(
                        compatibility_overrides,
                        filename=relative_file.as_posix(),
                    )
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid override for {relative_file.as_posix()}: {exc}"
                    ) from exc
                if override == "UNKNOWN":
                    override = None
                archive_details = _apply_known_mod_compatibility(
                    _inspect_mod_archive(source_file)
                )
                if override == "EXCLUDE":
                    event = _record_mod_filter_event(
                        filter_report,
                        "skipped_user_excluded_mods",
                        relative_file.as_posix(),
                        archive_details.get("classification", "UNKNOWN"),
                        "skipped",
                        "Excluded by the configured user override.",
                    )
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    continue
                if archive_details.get("classification") == "CLIENT_ONLY":
                    classification, reason = (
                        archive_details["classification"],
                        archive_details["reason"],
                    )
                elif override:
                    classification = override
                    reason = "Compatibility was set by the configured user override."
                else:
                    classification, reason = (
                        archive_details["classification"],
                        archive_details["reason"],
                    )
                target_incompatibility = _archive_target_incompatibility(
                    archive_details, inspection.minecraft_version, inspection.loader_id
                )
                if target_incompatibility:
                    event = _record_mod_filter_event(
                        filter_report,
                        "skipped_incompatible_files",
                        relative_file.as_posix(),
                        "INCOMPATIBLE",
                        "skipped",
                        target_incompatibility,
                    )
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    continue
                if classification == "CLIENT_ONLY":
                    event = _record_mod_filter_event(
                        filter_report,
                        "skipped_client_only_mods",
                        relative_file.as_posix(),
                        classification,
                        "skipped",
                        reason,
                    )
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    continue
                if not override:
                    classification, reason = _merge_compatibility_signals(
                        "UNKNOWN", reason, archive_details
                    )
                if classification == "UNKNOWN":
                    review_archive = _preserve_compatibility_review_archive(
                        source_file,
                        staging / "pending-compatibility-review",
                        None,
                        None,
                        relative_file.name,
                        filter_report,
                    )
                    event = _record_mod_filter_event(
                        filter_report,
                        "unknown_compatibility_files",
                        relative_file.as_posix(),
                        classification,
                        "skipped",
                        reason + " Excluded pending compatibility review.",
                    )
                    if review_archive:
                        event["review_archive"] = review_archive
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    continue
                if classification == "CLIENT_ONLY":
                    event = _record_mod_filter_event(
                        filter_report,
                        "skipped_client_only_mods",
                        relative_file.as_posix(),
                        classification,
                        "skipped",
                        reason,
                    )
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    continue

            target_file = target_root / name
            if target_file.exists():
                if is_mod_jar:
                    if classification == "UNKNOWN":
                        _record_mod_filter_event(
                            filter_report,
                            "unknown_compatibility_files",
                            relative_file.as_posix(),
                            classification,
                            "preserved_existing",
                            reason,
                        )
                    _record_mod_filter_event(
                        filter_report,
                        "skipped_overrides",
                        relative_file.as_posix(),
                        classification,
                        "preserved_existing",
                        "A staged file already exists; the override did not overwrite it.",
                    )
                continue
            shutil.copy2(source_file, target_file)
            if is_mod_jar:
                event = _record_mod_filter_event(
                    filter_report,
                    "installed_mods",
                    relative_file.as_posix(),
                    classification,
                    "installed",
                    reason,
                )
                _record_compatibility_decision(filter_report, event, archive_details)


def _record_override_filter_event(
    report: dict,
    relative: Path,
    asset_kind: str,
    reason: str,
) -> None:
    category = {
        "resource": "skipped_resource_packs",
        "shader": "skipped_shader_packs",
        "client": "skipped_client_files",
    }[asset_kind]
    _record_mod_filter_event(
        report,
        category,
        relative.as_posix(),
        "CLIENT_ONLY",
        "skipped",
        reason,
    )


def extract_prebuilt_server_pack(
    archive_path: Path,
    destination: Path,
    compatibility_overrides: dict[str, str] | None = None,
    unknown_mod_policy: str = "exclude",
    filter_report: dict | None = None,
    unknown_compatibility_callback=None,
    expected_minecraft_version: str = "",
    expected_loader_id: str = "",
    exclude_mod_jars: bool = False,
) -> Path:
    """Filter client assets and mod JARs before safely extracting a prebuilt pack."""
    unknown_mod_policy = _normalize_unknown_mod_policy(unknown_mod_policy)
    if compatibility_overrides is None:
        compatibility_overrides = {}
    elif not isinstance(compatibility_overrides, dict):
        raise ValueError("Mod compatibility overrides must be an object.")
    for key, value in compatibility_overrides.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError(
                "Mod compatibility overrides must map string IDs or paths to string policies."
            )
        normalized = value.strip().upper()
        normalized = {
            "SERVER_ONLY": "SERVER_REQUIRED",
            "CLIENT_AND_SERVER": "BOTH_SIDES",
        }.get(normalized, normalized)
        if normalized not in MOD_CLASSIFICATIONS and normalized != "EXCLUDE":
            raise ValueError(
                f"Unsupported mod compatibility override '{value}' for '{key}'."
            )
    filter_report = _ensure_mod_filter_report(filter_report, unknown_mod_policy)

    excluded_names: set[str] = set()
    excluded_prefixes: set[str] = set()
    archive_path = Path(archive_path)
    with tempfile.TemporaryDirectory(prefix="barkly-pack-filter-") as temp_dir:
        temporary_root = Path(temp_dir)
        with zipfile.ZipFile(archive_path) as archive:
            for index, member in enumerate(archive.infolist()):
                normalized = member.filename.replace("\\", "/").lstrip("/")
                if any(
                    normalized.casefold().startswith(prefix)
                    for prefix in excluded_prefixes
                ):
                    excluded_names.add(member.filename)
                    continue
                relative_posix = PurePosixPath(normalized)
                relative = Path(
                    *(part for part in relative_posix.parts if part not in {"/", ""})
                )
                if member.is_dir():
                    asset = _classify_override_asset(relative)
                    if asset:
                        _record_override_filter_event(
                            filter_report, relative, asset[0], asset[1]
                        )
                        excluded_names.add(member.filename)
                        excluded_prefixes.add(
                            relative_posix.as_posix().rstrip("/").casefold() + "/"
                        )
                    continue

                if relative.name.casefold() == "mod_filter_report.json":
                    excluded_names.add(member.filename)
                    continue

                mod_index = next(
                    (
                        part_index
                        for part_index, part in enumerate(relative.parts)
                        if part.casefold() == "mods"
                    ),
                    None,
                )
                is_mod_jar = (
                    mod_index is not None and relative.suffix.casefold() == ".jar"
                )
                needs_temp_file = (
                    is_mod_jar
                    or relative.suffix.casefold() == ".zip"
                    or "config" in {part.casefold() for part in relative.parts}
                )
                temporary_file = None
                if needs_temp_file:
                    temporary_file = (
                        temporary_root / f"{index}{relative.suffix.lower()}"
                    )
                    with archive.open(member, "r") as source, temporary_file.open(
                        "xb"
                    ) as output:
                        shutil.copyfileobj(source, output)

                asset = _classify_override_asset(relative, temporary_file)
                if asset:
                    _record_override_filter_event(
                        filter_report, relative, asset[0], asset[1]
                    )
                    excluded_names.add(member.filename)
                    continue

                if not is_mod_jar:
                    continue

                if exclude_mod_jars:
                    archive_details = _apply_known_mod_compatibility(
                        _inspect_mod_archive(temporary_file)
                    )
                    event = _record_mod_filter_event(
                        filter_report,
                        "prebuilt_mods_replaced_by_manifest",
                        relative_posix.as_posix(),
                        archive_details.get("classification", "UNKNOWN"),
                        "replaced_by_manifest",
                        "Bundled prebuilt JAR was inspected but not installed; the embedded CurseForge manifest is authoritative for selected project/file IDs.",
                    )
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    excluded_names.add(member.filename)
                    continue

                mod_relative = PurePosixPath(*relative.parts[mod_index:]).as_posix()
                try:
                    override = _configured_mod_override(
                        compatibility_overrides,
                        filename=mod_relative,
                    )
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid override for {mod_relative}: {exc}"
                    ) from exc
                if override == "UNKNOWN":
                    override = None
                archive_details = _apply_known_mod_compatibility(
                    _inspect_mod_archive(temporary_file)
                )
                if override == "EXCLUDE":
                    event = _record_mod_filter_event(
                        filter_report,
                        "skipped_user_excluded_mods",
                        relative_posix.as_posix(),
                        archive_details.get("classification", "UNKNOWN"),
                        "skipped",
                        "Excluded by the configured user override.",
                    )
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    excluded_names.add(member.filename)
                    continue
                if archive_details.get("classification") == "CLIENT_ONLY":
                    classification, reason = (
                        archive_details["classification"],
                        archive_details["reason"],
                    )
                elif override:
                    classification = override
                    reason = "Compatibility was set by the configured user override."
                else:
                    classification, reason = (
                        archive_details["classification"],
                        archive_details["reason"],
                    )
                target_incompatibility = _archive_target_incompatibility(
                    archive_details, expected_minecraft_version, expected_loader_id
                )
                if target_incompatibility:
                    event = _record_mod_filter_event(
                        filter_report,
                        "skipped_incompatible_files",
                        relative_posix.as_posix(),
                        "INCOMPATIBLE",
                        "skipped",
                        target_incompatibility,
                    )
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    excluded_names.add(member.filename)
                    continue
                if classification == "CLIENT_ONLY":
                    event = _record_mod_filter_event(
                        filter_report,
                        "skipped_client_only_mods",
                        relative_posix.as_posix(),
                        classification,
                        "skipped",
                        reason,
                    )
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    excluded_names.add(member.filename)
                    continue
                if classification == "UNKNOWN":
                    review_archive = _preserve_compatibility_review_archive(
                        temporary_file,
                        destination / "pending-compatibility-review",
                        None,
                        None,
                        relative_posix.name,
                        filter_report,
                    )
                    event = _record_mod_filter_event(
                        filter_report,
                        "unknown_compatibility_files",
                        relative_posix.as_posix(),
                        classification,
                        "skipped",
                        reason + " Excluded pending compatibility review.",
                    )
                    if review_archive:
                        event["review_archive"] = review_archive
                    _record_compatibility_decision(
                        filter_report, event, archive_details
                    )
                    excluded_names.add(member.filename)
                    continue
                event = _record_mod_filter_event(
                    filter_report,
                    "installed_mods",
                    relative_posix.as_posix(),
                    classification,
                    "installed",
                    reason,
                )
                _record_compatibility_decision(filter_report, event, archive_details)

    _update_compatibility_report_summary(filter_report)
    return safe_extract(
        archive_path,
        destination,
        include=lambda member: member.filename not in excluded_names,
    )


def _configure_java_memory(server_dir: Path, memory_mb: int) -> None:
    if memory_mb < 512:
        raise ValueError("Server memory allocation must be at least 512 MB.")
    args_file = server_dir / "user_jvm_args.txt"
    old_lines = (
        args_file.read_text(encoding="utf-8").splitlines() if args_file.exists() else []
    )
    preserved = [
        line for line in old_lines if not re.match(r"^\s*-Xm[sx]\d+[mMgG]\s*$", line)
    ]
    args_file.write_text(
        "\n".join([f"-Xms{min(2048, memory_mb)}M", f"-Xmx{memory_mb}M", *preserved])
        + "\n",
        encoding="utf-8",
    )


def _ensure_windows_forge_launcher(server_dir: Path) -> None:
    if (server_dir / "run.bat").is_file() or (server_dir / "run.sh").is_file():
        return
    win_args = next(
        server_dir.glob("libraries/net/minecraftforge/forge/*/win_args.txt"), None
    )
    if not win_args:
        raise RuntimeError(
            "Forge installation completed but did not create its expected Windows launch arguments."
        )
    relative_args = win_args.relative_to(server_dir).as_posix().replace("/", "\\")
    script = server_dir / "run.bat"
    script.write_text(
        "@echo off\r\n" "java @user_jvm_args.txt @" + relative_args + " %*\r\n",
        encoding="ascii",
    )


def _forge_dependency_candidates(
    client,
    api_key: str,
    mod_id: str,
    minecraft_version: str,
    forge_version: str,
    version_ranges: list[str] | None = None,
    parent_mods: list[str] | None = None,
) -> tuple[list[tuple[int, int, dict, dict]], list[str]]:
    projects = _search_curseforge_projects(client, api_key, mod_id)
    normalized_mod_id = re.sub(r"[^a-z0-9]", "", mod_id.casefold())
    version_ranges = [value for value in (version_ranges or []) if value]
    parent_mods = parent_mods or []
    LOGGER.info(
        "Searching CurseForge for Forge dependency mod_id=%s parent_mods=%s minecraft=%s loader=forge-%s version_ranges=%s",
        mod_id,
        ", ".join(parent_mods) or "(unknown)",
        minecraft_version,
        forge_version,
        version_ranges or ["(any)"],
    )

    def rank(project: dict) -> tuple[int, int]:
        aliases = {
            re.sub(r"[^a-z0-9]", "", str(project.get(key, "")).casefold())
            for key in ("slug", "name")
        }
        try:
            downloads = int(project.get("downloadCount", 0) or 0)
        except (TypeError, ValueError):
            downloads = 0
        return (0 if normalized_mod_id in aliases else 1, -downloads)

    projects.sort(key=rank)
    loader_type = _curseforge_loader_type(f"forge-{forge_version}")
    candidates = []
    errors = []
    for project in projects[:20]:
        try:
            project_id = int(project.get("id"))
        except (TypeError, ValueError):
            continue
        if project_id < 1:
            continue
        try:
            files = _list_curseforge_files(
                client,
                project_id,
                api_key,
                minecraft_version,
                loader_type,
            )
            require_explicit_compatibility = False
            if not any(
                _compatible_dependency_file(
                    item,
                    minecraft_version,
                    loader_type,
                )
                for item in files
            ):
                files = _list_curseforge_files(
                    client,
                    project_id,
                    api_key,
                )
                require_explicit_compatibility = True
        except (requests.RequestException, ValueError, KeyError) as exc:
            errors.append(f"project {project_id} file lookup failed: {exc}")
            continue
        compatible = []
        version_matched = []
        version_unknown = []
        for item in files:
            try:
                file_id = int(item.get("id"))
            except (TypeError, ValueError):
                LOGGER.warning(
                    "Rejecting Forge dependency candidate mod_id=%s project_id=%s file_id=(invalid): file metadata has no numeric ID.",
                    mod_id,
                    project_id,
                )
                continue
            if file_id < 1:
                continue
            if not _compatible_dependency_file(
                item,
                minecraft_version,
                loader_type,
                require_explicit_compatibility=require_explicit_compatibility,
            ):
                filename = str(item.get("fileName", ""))
                if Path(filename).suffix.casefold() != ".jar":
                    reason = "candidate is not a JAR"
                else:
                    reason = (
                        f"file metadata does not match Minecraft {minecraft_version} "
                        f"and Forge loader"
                    )
                LOGGER.info(
                    "Rejecting Forge dependency candidate mod_id=%s parent_mods=%s project_id=%s file_id=%s reason=%s",
                    mod_id,
                    ", ".join(parent_mods) or "(unknown)",
                    project_id,
                    file_id,
                    reason,
                )
                continue
            compatible.append((file_id, item))
            guessed_version = _curseforge_file_version(
                item,
                minecraft_version,
                forge_version,
            )
            if not version_ranges or guessed_version is None:
                version_unknown.append((file_id, item))
            elif all(
                version_satisfies(guessed_version, required_range) is True
                for required_range in version_ranges
            ):
                version_matched.append((file_id, item))
            else:
                LOGGER.info(
                    "Forge dependency candidate needs archive verification: mod_id=%s parent_mods=%s project_id=%s file_id=%s guessed_version=%s required_ranges=%s",
                    mod_id,
                    ", ".join(parent_mods) or "(unknown)",
                    project_id,
                    file_id,
                    guessed_version,
                    version_ranges,
                )

        selection_pool = version_matched or version_unknown or compatible
        if not selection_pool:
            errors.append(
                f"project {project_id} has no compatible Forge JAR for "
                f"Minecraft {minecraft_version}"
            )
            continue
        selected = _best_curseforge_file([item for _, item in selection_pool])
        selected_file_id = int(selected["id"])
        listed_file_ids = [file_id for file_id, _ in compatible]
        LOGGER.info(
            "Forge dependency project candidate mod_id=%s parent_mods=%s project_id=%s compatible_file_ids=%s selected_file_id=%s advertised_version=%s",
            mod_id,
            ", ".join(parent_mods) or "(unknown)",
            project_id,
            listed_file_ids,
            selected_file_id,
            _curseforge_file_version(selected, minecraft_version, forge_version)
            or "(unknown)",
        )
        candidates.append((project_id, selected_file_id, selected, project))
    return candidates, errors


def _curseforge_file_version(
    metadata: dict,
    minecraft_version: str,
    forge_version: str,
) -> str | None:
    for key in ("modVersion", "version", "projectVersion"):
        value = metadata.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()

    excluded = {minecraft_version, forge_version}
    version_pattern = re.compile(
        r"(?<![A-Za-z0-9])v?(\d+(?:\.\d+){1,3}"
        r"(?:[-+](?:alpha|beta|rc|pre|snapshot|milestone|preview|a|b|m|cr)"
        r"[.-]?\d*)?)(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    for key in ("fileName", "displayName"):
        text = str(metadata.get(key, ""))
        versions = version_pattern.findall(text)
        candidates = [version for version in versions if version not in excluded]
        if candidates:
            return candidates[-1]
    return None


def _forge_mod_matches_server(
    mod: dict,
    mod_id: str,
    version_ranges: list[str],
    minecraft_version: str,
    forge_version: str,
) -> tuple[bool, str]:
    actual_version = str(mod.get("version", "")).strip()
    if not actual_version:
        return False, f"{mod_id} has no verifiable mod version."
    for version_range in version_ranges:
        if version_satisfies(actual_version, version_range) is not True:
            return False, (
                f"{mod_id} version {actual_version} does not satisfy "
                f"required range {version_range or '(any)'}."
            )
    for dependency in mod.get("dependencies", []):
        if not isinstance(dependency, dict):
            continue
        dependency_id = str(dependency.get("modId", "")).strip().casefold()
        if dependency_id not in {"minecraft", "forge"}:
            continue
        if dependency.get("mandatory", True) is False:
            continue
        if str(dependency.get("side", "BOTH")).strip().upper() == "CLIENT":
            continue
        actual = minecraft_version if dependency_id == "minecraft" else forge_version
        version_range = str(dependency.get("versionRange", "")).strip()
        if version_satisfies(actual, version_range) is not True:
            return False, (
                f"{mod_id} requires {dependency_id} "
                f"{version_range or '(any)'}, incompatible with {actual}."
            )
    return True, ""


def resolve_missing_forge_dependencies(
    mods_directory: str | Path,
    minecraft_version: str,
    forge_version: str,
    api_key: str,
    session=None,
    direct_download_urls: dict | None = None,
    verified_file_pages: dict[str, str] | None = None,
    compatibility_overrides: dict[str, str] | None = None,
    unknown_mod_policy: str = "exclude",
    download_manager: DownloadManager | None = None,
    manual_selection_callback=None,
    filter_report: dict | None = None,
    max_rounds: int = 16,
    preserve_existing_mods: bool = True,
    strict_manifest_dependencies: bool = False,
    unknown_required_dependency_callback=None,
) -> dict:
    """Resolve missing Forge mod IDs without replacing files already in the pack.

    Existing mod JARs are treated as manifest-pinned by default. A caller must
    explicitly opt in to replacement for maintenance or repair workflows.
    """
    if max_rounds < 1:
        raise ValueError("Dependency resolution rounds must be positive.")
    unknown_mod_policy = _normalize_unknown_mod_policy(unknown_mod_policy)
    mods_directory = Path(mods_directory).expanduser().resolve()
    mods_directory.mkdir(parents=True, exist_ok=True)
    report = (
        filter_report
        if filter_report is not None
        else _new_mod_filter_report(unknown_mod_policy)
    )
    owns_session = session is None
    client = session or requests.Session()
    summary = {
        "discovered": [],
        "successfully_downloaded": [],
        "already_installed": [],
        "resolved_by_mod_id": {},
        "warnings": [],
        "skipped_optional": len(report.get("optional_dependencies", [])),
        "client_only_excluded": 0,
        "unresolved": [],
        "rounds": 0,
    }
    attempted_mod_ids = set()
    attempted_files = set()
    preserved_pinned_conflicts = set()
    try:
        with tempfile.TemporaryDirectory(
            prefix=".barkly-dependency-resolution-",
            dir=mods_directory.parent,
        ) as temp_dir:
            staged_mods = Path(temp_dir) / "mods"
            staged_mods.mkdir()
            original_names = set()
            replacement_backups = {}
            replacement_new_names = set()
            for jar in mods_directory.glob("*.jar"):
                if jar.is_symlink():
                    raise ValueError(
                        f"Refusing to stage a symbolic-link mod archive: {jar}"
                    )
                shutil.copy2(jar, staged_mods / jar.name)
                original_names.add(jar.name)

            for round_number in range(1, max_rounds + 1):
                summary["rounds"] = round_number
                forge_report = validate_mod_dependencies(
                    staged_mods,
                    minecraft_version,
                    forge_version,
                )
                missing = [
                    item
                    for item in forge_report.get("required_dependencies", [])
                    if item.get("status")
                    in {
                        "missing",
                        "incompatible",
                        "unverified_version",
                        "unverified_range",
                    }
                    and str(item.get("dependency", "")).casefold()
                    not in {"minecraft", "forge"}
                ]
                if not missing:
                    break
                grouped = {}
                for item in missing:
                    mod_id = str(item.get("dependency", "")).strip()
                    if mod_id:
                        grouped.setdefault(mod_id, []).append(item)
                if not grouped:
                    break
                LOGGER.info(
                    "Found %d missing dependencies. Resolving and downloading compatible files...",
                    len(grouped),
                )
                added_any = False
                for mod_id, requirements in grouped.items():
                    version_ranges = sorted(
                        {
                            str(item.get("version_range", "")).strip()
                            for item in requirements
                        }
                    )
                    installed_mod, installed_providers = _find_installed_mod_provider(
                        staged_mods, mod_id
                    )
                    if installed_providers:
                        LOGGER.info(
                            "Existing mod ID found; suppressing CurseForge download: requested_mod_id=%s providers=%s",
                            mod_id,
                            [item.get("file") for item in installed_providers],
                        )
                    if installed_mod and all(
                        version_satisfies(
                            str(installed_mod.get("version", "")),
                            version_range,
                        )
                        is True
                        for version_range in version_ranges
                    ):
                        summary["already_installed"].append(mod_id)
                        summary.setdefault("resolved_by_mod_id", {})[mod_id] = {
                            "version": str(installed_mod.get("version", "")),
                            "file": installed_mod.get("file"),
                            "source": "already_installed",
                        }
                        LOGGER.info(
                            "Forge dependency already installed: requested_mod_id=%s version=%s file=%s parent_mods=%s",
                            mod_id,
                            installed_mod.get("version", ""),
                            installed_mod.get("file"),
                            sorted(
                                {
                                    str(item.get("mod", "unknown"))
                                    for item in requirements
                                }
                            ),
                        )
                        continue
                    if installed_mod and preserve_existing_mods:
                        installed_version = str(installed_mod.get("version", ""))
                        detail = (
                            f"Keeping existing pack-pinned dependency '{mod_id}' "
                            f"version {installed_version or '(unknown version)'} in "
                            f"'{installed_mod.get('file')}'. It does not satisfy the "
                            f"declared Forge requirement(s) {version_ranges or ['any']}; "
                            "the installer will not redownload or replace an existing "
                            "modpack file. Update the modpack's selected file explicitly "
                            "if a newer dependency is required."
                        )
                        summary["already_installed"].append(mod_id)
                        preserved_pinned_conflicts.add(mod_id)
                        summary["warnings"].append(
                            {
                                "mod_id": mod_id,
                                "version": installed_version,
                                "file": installed_mod.get("file"),
                                "required_ranges": version_ranges,
                                "required_by": sorted(
                                    {
                                        f"{item.get('mod')} ({item.get('file')})"
                                        for item in requirements
                                    }
                                ),
                                "status": "manifest_pinned_version_preserved",
                                "detail": (
                                    f"Preserved manifest-selected {mod_id} {installed_version} "
                                    f"instead of downloading a different version. The installed "
                                    f"pack combination declares requirement(s) {version_ranges or ['any']}. "
                                    "The installer will assemble the pack unchanged; verify the "
                                    "same client pack launches successfully before hosting."
                                ),
                            }
                        )
                        summary.setdefault("resolved_by_mod_id", {})[mod_id] = {
                            "version": installed_version,
                            "file": installed_mod.get("file"),
                            "source": "existing_pack_file_preserved",
                        }
                        LOGGER.warning(
                            "Preserving pack-pinned Forge dependency without download: mod_id=%s installed_version=%s required_ranges=%s file=%s",
                            mod_id,
                            installed_version,
                            version_ranges,
                            installed_mod.get("file"),
                        )
                        continue
                    # A metadata index maps each mod ID to only one provider. A pack can
                    # nevertheless contain more than one JAR declaring that ID. Move every
                    # single-mod provider out of the staging directory before testing a
                    # replacement, otherwise _commit_mod_file correctly rejects the new
                    # JAR as a duplicate while a second old provider remains behind.
                    conflict_backups = []
                    if installed_mod:
                        providers = []
                        unsafe_providers = []
                        for provider_path in sorted(staged_mods.glob("*.jar")):
                            provider_mods, _ = read_mod_metadata(provider_path)
                            if mod_id not in provider_mods:
                                continue
                            other_mod_ids = sorted(set(provider_mods) - {mod_id})
                            if other_mod_ids:
                                unsafe_providers.append(
                                    (provider_path.name, other_mod_ids)
                                )
                            else:
                                providers.append(provider_path)
                        if unsafe_providers:
                            details = "; ".join(
                                f"{name} also contains {', '.join(other_ids)}"
                                for name, other_ids in unsafe_providers
                            )
                            summary["unresolved"].append(
                                {
                                    "mod_id": mod_id,
                                    "version_ranges": version_ranges,
                                    "required_by": sorted(
                                        {
                                            f"{item.get('mod')} ({item.get('file')})"
                                            for item in requirements
                                        }
                                    ),
                                    "detail": (
                                        f"Cannot safely replace incompatible {mod_id}: {details}."
                                    ),
                                }
                            )
                            continue
                        conflict_directory = Path(temp_dir) / "replaced-conflicts"
                        conflict_directory.mkdir(exist_ok=True)
                        safe_mod_id = re.sub(r"[^a-zA-Z0-9._-]", "_", mod_id)
                        for provider_index, conflict_path in enumerate(providers):
                            conflict_name = conflict_path.name
                            conflict_backup = conflict_directory / (
                                f"{round_number}-{safe_mod_id}-{provider_index}-{conflict_name}"
                            )
                            os.replace(conflict_path, conflict_backup)
                            conflict_backups.append((conflict_name, conflict_backup))
                    if mod_id in attempted_mod_ids:
                        for conflict_name, conflict_backup in conflict_backups:
                            if conflict_backup.exists():
                                os.replace(conflict_backup, staged_mods / conflict_name)
                        continue
                    if strict_manifest_dependencies:
                        attempted_mod_ids.add(mod_id)
                        detail = (
                            f"Forge metadata declares required mod ID '{mod_id}', but no "
                            "matching required CurseForge dependency edge was present in the "
                            "selected manifest dependency graph. Strict manifest mode will "
                            "not search unrelated CurseForge projects or download guessed matches."
                        )
                        summary["unresolved"].append(
                            {
                                "mod_id": mod_id,
                                "version_ranges": version_ranges,
                                "required_by": sorted(
                                    {
                                        f"{item.get('mod')} ({item.get('file')})"
                                        for item in requirements
                                    }
                                ),
                                "detail": detail,
                                "status": "not_in_manifest_dependency_graph",
                            }
                        )
                        LOGGER.warning("Strict manifest dependency policy: %s", detail)
                        continue
                    attempted_mod_ids.add(mod_id)
                    summary["discovered"].append(mod_id)
                    try:
                        candidates, search_errors = _forge_dependency_candidates(
                            client,
                            api_key,
                            mod_id,
                            minecraft_version,
                            forge_version,
                            version_ranges=version_ranges,
                            parent_mods=sorted(
                                {
                                    str(item.get("mod", "unknown"))
                                    for item in requirements
                                }
                            ),
                        )
                    except (requests.RequestException, ValueError, KeyError) as exc:
                        candidates = []
                        search_errors = [f"CurseForge project search failed: {exc}"]
                    attempt_errors = list(search_errors)
                    resolved = False
                    for project_id, file_id, file_metadata, project in candidates:
                        identity = (project_id, file_id)
                        if identity in attempted_files:
                            continue
                        attempted_files.add(identity)
                        before = {
                            jar.name
                            for jar in staged_mods.glob("*.jar")
                            if jar.is_file()
                        }
                        client_only_before = len(
                            report.get("skipped_client_only_mods", [])
                        )
                        candidate_manifest = {
                            "minecraft": {
                                "version": minecraft_version,
                                "modLoaders": [
                                    {
                                        "id": f"forge-{forge_version}",
                                        "primary": True,
                                    }
                                ],
                            },
                            "files": [
                                {
                                    "projectID": project_id,
                                    "fileID": file_id,
                                    "required": True,
                                }
                            ],
                        }
                        resolved_paths = []
                        try:
                            resolved_paths = resolve_curseforge_mods(
                                candidate_manifest,
                                staged_mods,
                                api_key,
                                session=client,
                                direct_download_urls=direct_download_urls,
                                verified_file_pages=verified_file_pages,
                                compatibility_overrides=compatibility_overrides,
                                unknown_mod_policy=unknown_mod_policy,
                                filter_report=report,
                                download_manager=download_manager,
                                manual_selection_callback=manual_selection_callback,
                                unknown_required_dependency_callback=unknown_required_dependency_callback,
                                replace_mod_ids={mod_id},
                                expected_minecraft_version=minecraft_version,
                                expected_loader_id=f"forge-{forge_version}",
                            )
                        except InterruptedError:
                            raise
                        except MissingModDownloads as exc:
                            attempt_errors.extend(exc.missing)
                        except (
                            requests.RequestException,
                            OSError,
                            ValueError,
                            zipfile.BadZipFile,
                        ) as exc:
                            attempt_errors.append(
                                f"{project.get('name', project_id)} file {file_id} failed: {exc}"
                            )
                        summary["client_only_excluded"] += max(
                            0,
                            len(report.get("skipped_client_only_mods", []))
                            - client_only_before,
                        )

                        after = {
                            jar.name
                            for jar in staged_mods.glob("*.jar")
                            if jar.is_file()
                        }
                        LOGGER.info(
                            "Forge dependency candidate materialized: requested_mod_id=%s project_id=%s file_id=%s expected_filename=%s new_filenames=%s resolved_paths=%s",
                            mod_id,
                            project_id,
                            file_id,
                            file_metadata.get("fileName"),
                            sorted(after - before),
                            [Path(path).name for path in resolved_paths],
                        )
                        expected_candidate_name = Path(
                            str(file_metadata.get("fileName", ""))
                        ).name
                        new_candidate_paths = [
                            staged_mods / name
                            for name in sorted(after - before)
                            if name.endswith(expected_candidate_name)
                        ]
                        if not new_candidate_paths:
                            exact_candidate = staged_mods / expected_candidate_name
                            if exact_candidate.is_file():
                                new_candidate_paths = [exact_candidate]
                        candidate_mods = {}
                        if new_candidate_paths:
                            candidate_mods, _ = read_mod_metadata(
                                new_candidate_paths[0]
                            )
                        actual_mod = candidate_mods.get(mod_id)
                        if actual_mod is None:
                            actual_ids = sorted(candidate_mods)
                            reason = (
                                f"candidate JAR did not declare required mod ID {mod_id}; "
                                f"found mod IDs {actual_ids or '(none)'}."
                            )
                            attempt_errors.append(
                                f"project {project_id}, file {file_id}: {reason}"
                            )
                            LOGGER.warning(
                                "Rejecting Forge dependency candidate requested_mod_id=%s parent_mods=%s project_id=%s file_id=%s actual_mod_ids=%s reason=%s",
                                mod_id,
                                sorted(
                                    {
                                        str(item.get("mod", "unknown"))
                                        for item in requirements
                                    }
                                ),
                                project_id,
                                file_id,
                                actual_ids,
                                reason,
                            )
                        else:
                            LOGGER.info(
                                "Inspected Forge dependency candidate requested_mod_id=%s project_id=%s file_id=%s candidate_mod_ids=%s version=%s",
                                mod_id,
                                project_id,
                                file_id,
                                sorted(candidate_mods),
                                actual_mod.get("version", ""),
                            )
                            valid, reason = _forge_mod_matches_server(
                                actual_mod,
                                mod_id,
                                version_ranges,
                                minecraft_version,
                                forge_version,
                            )
                            candidate_report = validate_mod_dependencies(
                                staged_mods,
                                minecraft_version,
                                forge_version,
                            )
                            previous_errors = set(forge_report.get("errors", []))
                            duplicate_errors = [
                                error
                                for error in candidate_report.get("errors", [])
                                if error.startswith("Duplicate mod ID")
                                and error not in previous_errors
                            ]
                            if valid and not duplicate_errors:
                                resolved = True
                                added_any = True
                                summary.setdefault("resolved_by_mod_id", {})[mod_id] = {
                                    "version": str(actual_mod.get("version", "")),
                                    "file": actual_mod.get("file"),
                                    "project_id": project_id,
                                    "file_id": file_id,
                                    "source": "curseforge",
                                }
                                if conflict_backups:
                                    for old_name, old_backup in conflict_backups:
                                        replacement_backups[old_name] = old_backup
                                    replacement_new_names.update(after - before)
                                for name in sorted(after - before):
                                    if name not in summary["successfully_downloaded"]:
                                        summary["successfully_downloaded"].append(name)
                                for issue in report.get("dependency_issues", []):
                                    if issue.get(
                                        "project_id"
                                    ) == project_id and issue.get("status") in {
                                        "unavailable",
                                        "lookup_failed",
                                        "unresolved",
                                    }:
                                        issue["status"] = "resolved_by_forge_validation"
                                        issue["resolved_mod_id"] = mod_id
                                        issue["selected_file_id"] = file_id
                                LOGGER.info(
                                    "Selected Forge dependency requested_mod_id=%s selected_mod_id=%s selected_version=%s parent_mods=%s project_id=%s selected_file_id=%s",
                                    mod_id,
                                    mod_id,
                                    actual_mod.get("version", ""),
                                    sorted(
                                        {
                                            str(item.get("mod", "unknown"))
                                            for item in requirements
                                        }
                                    ),
                                    project_id,
                                    file_id,
                                )
                                break
                            if not valid:
                                attempt_errors.append(reason)
                                LOGGER.warning(
                                    "Rejecting Forge dependency candidate requested_mod_id=%s parent_mods=%s project_id=%s file_id=%s actual_mod_id=%s actual_version=%s required_ranges=%s reason=%s",
                                    mod_id,
                                    sorted(
                                        {
                                            str(item.get("mod", "unknown"))
                                            for item in requirements
                                        }
                                    ),
                                    project_id,
                                    file_id,
                                    mod_id,
                                    actual_mod.get("version", ""),
                                    version_ranges,
                                    reason,
                                )
                            attempt_errors.extend(duplicate_errors)

                        for name in sorted(after - before):
                            candidate_path = staged_mods / name
                            if candidate_path.exists():
                                candidate_path.unlink()

                    if not resolved:
                        for conflict_name, conflict_backup in conflict_backups:
                            if conflict_backup.exists():
                                os.replace(conflict_backup, staged_mods / conflict_name)
                        unresolved = {
                            "mod_id": mod_id,
                            "version_ranges": version_ranges,
                            "required_by": sorted(
                                {
                                    f"{item.get('mod')} ({item.get('file')})"
                                    for item in requirements
                                }
                            ),
                            "detail": "; ".join(attempt_errors)
                            or (
                                "No CurseForge project file supports this Minecraft/Forge version."
                            ),
                        }
                        summary["unresolved"].append(unresolved)
                        report.setdefault("dependency_issues", []).append(
                            {
                                "dependency_mod_id": mod_id,
                                "relation": "required",
                                "status": "unavailable",
                                "minecraft_version": minecraft_version,
                                "loader": f"forge-{forge_version}",
                                **unresolved,
                            }
                        )
                if not added_any:
                    break

            final_validation = validate_mod_dependencies(
                staged_mods,
                minecraft_version,
                forge_version,
            )
            # A CurseForge manifest pins an exact set of mod files. When a required
            # dependency is also present in that selected set, never replace it with
            # a newer project release just because the embedded Forge range disagrees.
            # Keep the mismatch visible as a warning, but do not turn a reproducible
            # client pack into a failed server assembly solely due to auto-upgrade logic.
            pinned_validation_errors = set()
            for requirement in final_validation.get("required_dependencies", []):
                dependency_id = str(requirement.get("dependency", "")).strip()
                if dependency_id not in preserved_pinned_conflicts:
                    continue
                status = requirement.get("status")
                if status == "incompatible":
                    pinned_validation_errors.add(
                        f"{requirement.get('mod')} ({requirement.get('file')}) requires "
                        f"'{dependency_id}' {requirement.get('version_range') or 'any'}, "
                        f"but {requirement.get('installed_version')} is installed."
                    )
                    requirement["status"] = "satisfied_pinned"
                elif status == "unverified_version":
                    pinned_validation_errors.add(
                        f"{requirement.get('mod')} ({requirement.get('file')}) requires "
                        f"'{dependency_id}' {requirement.get('version_range') or 'any'}, "
                        "but its installed version could not be verified."
                    )
                    requirement["status"] = "satisfied_pinned_unverified"
                elif status == "unverified_range":
                    pinned_validation_errors.add(
                        f"{requirement.get('mod')} ({requirement.get('file')}) has an "
                        f"unverified version range '{requirement.get('version_range')}' "
                        f"for '{dependency_id}'."
                    )
                    requirement["status"] = "satisfied_pinned_unverified"
            if pinned_validation_errors:
                final_validation["errors"] = [
                    error
                    for error in final_validation.get("errors", [])
                    if error not in pinned_validation_errors
                ]
                final_validation.setdefault("warnings", []).extend(
                    warning["detail"] for warning in summary["warnings"]
                )
            summary["skipped_optional"] = len(
                final_validation.get("optional_dependencies", [])
            )
            summary["forge_validation"] = final_validation
            staged_mods_by_id, _ = read_mod_metadata(staged_mods)
            for requirement in final_validation.get("required_dependencies", []):
                dependency_id = str(requirement.get("dependency", "")).strip()
                if (
                    requirement.get("status") != "satisfied"
                    or dependency_id.casefold() in {"minecraft", "forge"}
                    or dependency_id in summary["resolved_by_mod_id"]
                ):
                    continue
                installed_mod = staged_mods_by_id.get(dependency_id)
                if installed_mod is None:
                    continue
                summary["already_installed"].append(dependency_id)
                summary["resolved_by_mod_id"][dependency_id] = {
                    "version": str(installed_mod.get("version", "")),
                    "file": installed_mod.get("file"),
                    "source": "already_installed",
                }
                LOGGER.info(
                    "Forge dependency already installed: requested_mod_id=%s version=%s file=%s parent_mod=%s",
                    dependency_id,
                    installed_mod.get("version", ""),
                    installed_mod.get("file"),
                    requirement.get("mod"),
                )
            unsatisfied_ids = {
                item.get("dependency")
                for item in final_validation.get("required_dependencies", [])
                if item.get("status") != "satisfied"
            }
            summary["unresolved"] = [
                item
                for item in summary["unresolved"]
                if not item.get("mod_id") or item.get("mod_id") in unsatisfied_ids
            ]
            for issue in report.get("dependency_issues", []):
                dependency_mod_id = issue.get("dependency_mod_id")
                if (
                    dependency_mod_id
                    and dependency_mod_id not in unsatisfied_ids
                    and issue.get("status") == "unavailable"
                ):
                    issue["status"] = "resolved_by_forge_validation"
            if final_validation.get("errors"):
                for error in final_validation["errors"]:
                    if not any(
                        item.get("detail") == error for item in summary["unresolved"]
                    ):
                        summary["unresolved"].append(
                            {
                                "detail": error,
                                "status": "forge_validation_failed",
                            }
                        )
                report["forge_dependency_resolution"] = summary
                return summary

            new_jars = [
                jar
                for jar in sorted(staged_mods.glob("*.jar"))
                if jar.name not in original_names or jar.name in replacement_new_names
            ]
            for jar in new_jars:
                target = mods_directory / jar.name
                if (
                    target.exists()
                    and target.name not in replacement_backups
                    and target.read_bytes() != jar.read_bytes()
                ):
                    summary["unresolved"].append(
                        {
                            "detail": f"Conflicting destination file already exists: {target.name}",
                            "status": "file_conflict",
                        }
                    )
                    report["forge_dependency_resolution"] = summary
                    return summary

            rollback_directory = Path(temp_dir) / "rollback"
            rollback_directory.mkdir(exist_ok=True)
            moved_old = []
            moved_new = []
            try:
                for old_name in replacement_backups:
                    old_target = mods_directory / old_name
                    if old_target.exists():
                        rollback_path = rollback_directory / old_name
                        os.replace(old_target, rollback_path)
                        moved_old.append((rollback_path, old_target))
                for jar in new_jars:
                    target = mods_directory / jar.name
                    if target.exists():
                        if target.read_bytes() == jar.read_bytes():
                            jar.unlink()
                            summary["already_installed"].append(jar.name)
                        else:
                            raise RuntimeError(
                                f"Conflicting destination file appeared during dependency installation: {target.name}"
                            )
                    else:
                        os.replace(jar, target)
                        moved_new.append((target, jar))
                final_validation = validate_mod_dependencies(
                    mods_directory,
                    minecraft_version,
                    forge_version,
                )
                # Reapply manifest-pinned dependency allowances to the committed
                # directory validation; otherwise the second pass would reintroduce
                # the exact conflict we intentionally preserved during staging.
                committed_pinned_errors = set()
                for requirement in final_validation.get("required_dependencies", []):
                    dependency_id = str(requirement.get("dependency", "")).strip()
                    if dependency_id not in preserved_pinned_conflicts:
                        continue
                    status = requirement.get("status")
                    if status == "incompatible":
                        committed_pinned_errors.add(
                            f"{requirement.get('mod')} ({requirement.get('file')}) requires "
                            f"'{dependency_id}' {requirement.get('version_range') or 'any'}, "
                            f"but {requirement.get('installed_version')} is installed."
                        )
                        requirement["status"] = "satisfied_pinned"
                    elif status == "unverified_version":
                        committed_pinned_errors.add(
                            f"{requirement.get('mod')} ({requirement.get('file')}) requires "
                            f"'{dependency_id}' {requirement.get('version_range') or 'any'}, "
                            "but its installed version could not be verified."
                        )
                        requirement["status"] = "satisfied_pinned_unverified"
                    elif status == "unverified_range":
                        committed_pinned_errors.add(
                            f"{requirement.get('mod')} ({requirement.get('file')}) has an "
                            f"unverified version range '{requirement.get('version_range')}' "
                            f"for '{dependency_id}'."
                        )
                        requirement["status"] = "satisfied_pinned_unverified"
                if committed_pinned_errors:
                    final_validation["errors"] = [
                        error
                        for error in final_validation.get("errors", [])
                        if error not in committed_pinned_errors
                    ]
                    final_validation.setdefault("warnings", []).extend(
                        warning["detail"] for warning in summary["warnings"]
                    )
                summary["forge_validation"] = final_validation
                if final_validation.get("errors"):
                    raise RuntimeError(
                        "Forge dependency validation failed after dependency installation: "
                        + "; ".join(final_validation["errors"])
                    )
            except (OSError, RuntimeError):
                for target, source in reversed(moved_new):
                    if target.exists():
                        os.replace(target, source)
                for backup, target in reversed(moved_old):
                    if backup.exists():
                        os.replace(backup, target)
                raise

            report["forge_dependency_resolution"] = summary
            LOGGER.info(
                "Forge dependency resolution totals: discovered=%d downloaded=%d already_installed=%d "
                "optional_skipped=%d unresolved=%d",
                len(summary["discovered"]),
                len(summary["successfully_downloaded"]),
                len(summary["already_installed"]),
                summary["skipped_optional"],
                len(summary["unresolved"]),
            )
            return summary
    finally:
        if owns_session:
            client.close()


def _validate_loader_dependency_graph(
    mods_directory: Path,
    minecraft_version: str,
    loader_family: str,
    loader_version: str,
    report: dict,
) -> dict:
    """Validate normalized loader metadata after CurseForge selection.

    Resolution remains manifest/CurseForge driven; this pass prevents a selected
    archive from silently violating its own loader metadata or required dependency
    graph. Client-only Forge dependency edges are intentionally ignored here.
    """
    installed: dict[str, tuple[str, str]] = {}
    inspections = []
    errors = []
    for jar in sorted(Path(mods_directory).glob("*.jar")):
        try:
            details = inspect_loader_metadata(jar)
        except Exception as exc:
            errors.append(f"Could not inspect {jar.name}: {exc}")
            continue
        if details.get("loader") not in {loader_family, "unknown"}:
            errors.append(
                f"Wrong-loader file {jar.name}: archive declares {details.get('loader')}, target is {loader_family}."
            )
            report.setdefault("wrong_loader_files", []).append(jar.name)
            continue
        target = LoaderTarget(loader_family, "", minecraft_version)
        compatible, reason = loader_archive_matches_target(details, target)
        if not compatible:
            errors.append(f"{jar.name}: {reason}")
            continue
        inspections.append((jar, details))
        for mod_id in details.get("mod_ids", []):
            installed[str(mod_id).casefold()] = (
                str(details.get("mod_versions", {}).get(mod_id, "")),
                jar.name,
            )
    for jar, details in inspections:
        for dep in details.get("declared_dependencies", []):
            dep_id = str(dep.get("mod_id", "")).casefold()
            if dep_id in {
                "minecraft",
                loader_family + "loader",
                "fabricloader",
                "quilt_loader",
            }:
                continue
            if not dependency_required_on_server(dep):
                if str(dep.get("side", "")).upper() == "CLIENT":
                    report.setdefault("dependencies_skipped", []).append(
                        {
                            "parent": jar.name,
                            "dependency": dep_id,
                            "reason": "Dependency explicitly declares side=CLIENT.",
                        }
                    )
                continue
            provider = installed.get(dep_id)
            if not provider:
                errors.append(
                    f"{jar.name} requires missing server dependency '{dep_id}' ({dep.get('version_range', '(any)')})."
                )
                report.setdefault("missing_dependencies", []).append(
                    {
                        "parent": jar.name,
                        "dependency": dep_id,
                        "version_range": dep.get("version_range", ""),
                    }
                )
            else:
                required_range = str(dep.get("version_range", "")).strip()
                actual_version = provider[0]
                if (
                    required_range
                    and actual_version
                    and version_satisfies(actual_version, required_range) is False
                ):
                    errors.append(
                        f"{jar.name} requires {dep_id} {required_range}, but installed provider is {actual_version} ({provider[1]})."
                    )
                    report.setdefault("version_conflicts", []).append(
                        {
                            "parent": jar.name,
                            "dependency": dep_id,
                            "required": required_range,
                            "installed": actual_version,
                            "file": provider[1],
                        }
                    )
    return {
        "loader": loader_family,
        "errors": errors,
        "inspected": len(inspections),
        "installed_providers": len(installed),
    }


def install_curseforge_server_pack(
    archive_path: Path,
    destination: Path,
    java: str,
    api_key: str,
    accept_eula: bool,
    memory_mb: int = 8000,
    replace_existing: bool = False,
    max_players: int = 20,
    motd: str = "Barkly Chem Lab",
    direct_download_urls: dict | None = None,
    manual_download_callback=None,
    verified_file_pages: dict[str, str] | None = None,
    compatibility_overrides: dict[str, str] | None = None,
    unknown_mod_policy: str = "exclude",
    download_manager: DownloadManager | None = None,
    manual_selection_callback=None,
    unknown_required_dependency_callback=None,
) -> Path:
    """Build a dedicated server from a manifest-pinned CurseForge modpack or prebuilt server pack."""
    unknown_mod_policy = _normalize_unknown_mod_policy(unknown_mod_policy)
    inspection = inspect_server_pack(archive_path)
    is_prebuilt_manifest_pack = (
        inspection.kind == "prebuilt_server" and inspection.manifest is not None
    )
    if (
        inspection.kind not in {"curseforge_server_export", "curseforge_modpack"}
        and not is_prebuilt_manifest_pack
    ):
        validate_server_pack(archive_path)
        raise ValueError(
            "Selected archive is not a supported CurseForge modpack/server export."
        )
    if inspection.manifest is None:
        raise ValueError(
            "A CurseForge manifest is required to resolve pinned project/file IDs."
        )
    if not inspection.minecraft_version or not inspection.loader_id:
        raise ValueError(
            "The embedded CurseForge manifest is missing Minecraft or loader metadata."
        )
    loader_family, loader_version = parse_loader_id(inspection.loader_id)
    if loader_family not in {"forge", "fabric", "neoforge", "quilt"}:
        raise ValueError(
            f"Unsupported dedicated-server loader in manifest: {inspection.loader_id}."
        )
    if not java:
        raise ValueError("Java is required to install and run this Forge server.")
    raw_destination = Path(destination).expanduser()
    if raw_destination.is_symlink():
        raise ValueError(
            f"Refusing to install through a symbolic-link destination: {raw_destination}"
        )
    destination = raw_destination.resolve()
    if destination == destination.parent:
        raise ValueError(
            "The filesystem root cannot be used as a server installation directory."
        )
    existing = destination.exists()
    if existing and not destination.is_dir():
        raise NotADirectoryError(
            f"Server installation destination is not a directory: {destination}"
        )
    if existing and any(destination.iterdir()) and not replace_existing:
        raise FileExistsError(
            f"Server installation directory is not empty: {destination}. Back it up and explicitly approve replacement."
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".barkly-server-build-",
        dir=destination.parent,
    ) as temp_dir:
        workspace = Path(temp_dir)
        filter_report = _new_mod_filter_report(
            str(unknown_mod_policy).strip().casefold()
        )
        filter_report["target"] = {
            "minecraft": inspection.minecraft_version,
            "loader": loader_family,
            "loader_version": loader_version,
        }
        if is_prebuilt_manifest_pack:
            staging = workspace / "prebuilt"
            extract_prebuilt_server_pack(
                Path(archive_path),
                staging,
                compatibility_overrides=compatibility_overrides,
                unknown_mod_policy=unknown_mod_policy,
                filter_report=filter_report,
                expected_minecraft_version=inspection.minecraft_version,
                expected_loader_id=inspection.loader_id,
                exclude_mod_jars=True,
            )
            try:
                server_dir = detect_server_directory(staging)
            except FileNotFoundError:
                installer_jar = next(
                    (
                        path
                        for path in staging.rglob("*-installer.jar")
                        if path.is_file()
                    ),
                    None,
                )
                if installer_jar and installer_jar.is_file():
                    server_dir = install_forge_installer(
                        installer_jar.parent, installer_jar, java
                    )
                else:
                    if loader_family == "forge":
                        install_forge(
                            staging, inspection.minecraft_version, loader_version, java
                        )
                    else:
                        install_loader_server(
                            staging,
                            LoaderTarget(
                                loader_family,
                                loader_version,
                                inspection.minecraft_version,
                            ),
                            java,
                        )
                    server_dir = (
                        detect_server_directory(staging)
                        if loader_family == "forge"
                        else staging
                    )
            if inspection.overrides_path:
                override_dir = staging / Path(
                    *PurePosixPath(inspection.overrides_path).parts
                )
                if (
                    override_dir.is_dir()
                    and override_dir != server_dir
                    and not server_dir.is_relative_to(override_dir)
                ):
                    _copy_tree_without_overwrite(override_dir, server_dir)
                    shutil.rmtree(override_dir)
            if existing and any(destination.iterdir()):
                _copy_preserved_server_data(destination, server_dir)
            mods_directory = server_dir / "mods"
            resource_pack_library = server_dir / "resource-pack-library"
        else:
            staging = workspace / "server"
            staging.mkdir()
            if existing and any(destination.iterdir()):
                _copy_preserved_server_data(destination, staging)
            mods_directory = staging / "mods"
            resource_pack_library = staging / "resource-pack-library"

        def persist_pending_build(
            blockers: list[str] | None = None,
        ) -> tuple[Path, Path]:
            """Keep the successfully prepared portion of a blocked build without marking it ready."""
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            pending_build = destination.parent / (
                f"{destination.name}-pending-build-{timestamp}-{uuid.uuid4().hex[:8]}"
            )
            pending_build.parent.mkdir(parents=True, exist_ok=True)
            if staging.exists():
                shutil.move(str(staging), str(pending_build))
            else:
                pending_build.mkdir(parents=True, exist_ok=True)
            filter_report["installation_state"] = "PENDING_REVIEW"
            filter_report["pending_build_path"] = str(pending_build)
            filter_report["readiness_blockers"] = list(blockers or [])
            _update_compatibility_report_summary(filter_report)
            report_path = pending_build / "mod_filter_report.json"
            report_path.write_text(
                json.dumps(filter_report, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            return pending_build, report_path

        try:
            resolve_curseforge_mods(
                inspection.manifest,
                mods_directory,
                api_key,
                direct_download_urls=direct_download_urls,
                manual_download_callback=manual_download_callback,
                verified_file_pages=verified_file_pages,
                compatibility_overrides=compatibility_overrides,
                unknown_mod_policy=unknown_mod_policy,
                filter_report=filter_report,
                download_manager=download_manager,
                manual_selection_callback=manual_selection_callback,
                unknown_required_dependency_callback=unknown_required_dependency_callback,
                resource_pack_library=resource_pack_library,
                pending_asset_directory=destination.parent
                / f"{destination.name}-pending-assets",
                expected_minecraft_version=inspection.minecraft_version,
                expected_loader_id=inspection.loader_id,
            )
        except MissingModDownloads as exc:
            blockers = list(getattr(exc, "missing", []) or [str(exc)])
            try:
                pending_build, decision_report = persist_pending_build(blockers)
            except OSError as report_error:
                LOGGER.warning(
                    "Could not preserve the pending server build: %s", report_error
                )
                raise
            exc.args = (
                f"{exc}\nPartial build preserved (NOT READY): {pending_build}\n"
                f"Compatibility decision report: {decision_report}",
            )
            raise

        if not is_prebuilt_manifest_pack:
            _install_overrides(
                Path(archive_path),
                inspection,
                staging,
                filter_report=filter_report,
                unknown_mod_policy=unknown_mod_policy,
                compatibility_overrides=compatibility_overrides,
                unknown_compatibility_callback=unknown_required_dependency_callback,
            )
            if filter_report.get("unknown_compatibility_files"):
                blockers = [
                    f"{entry.get('filename', 'unknown file')} (project {entry.get('project_id', 'unknown')}, "
                    f"file {entry.get('file_id', 'unknown')}): {entry.get('reason', 'compatibility review required')}"
                    for entry in filter_report["unknown_compatibility_files"]
                ]
                pending_build, decision_report = persist_pending_build(blockers)
                raise MissingModDownloads(
                    [
                        "Unreviewed compatibility decisions remain; no server was marked READY. "
                        f"Partial build preserved at {pending_build}; report: {decision_report}."
                    ],
                    filter_report,
                ) from None
            target = LoaderTarget(
                loader_family, loader_version, inspection.minecraft_version
            )
            if loader_family == "forge":
                install_forge(
                    staging, inspection.minecraft_version, loader_version, java
                )
                server_dir = detect_server_directory(staging)
            else:
                install_loader_server(staging, target, java)
                server_dir = staging
        if loader_family == "forge":
            _ensure_windows_forge_launcher(server_dir)
        _configure_java_memory(server_dir, memory_mb)
        configure_server(
            server_dir,
            accept_eula=accept_eula,
            max_players=max_players,
            motd=motd,
        )
        if loader_family == "forge":
            dependency_resolution = resolve_missing_forge_dependencies(
                server_dir / "mods",
                inspection.minecraft_version,
                loader_version,
                api_key,
                direct_download_urls=direct_download_urls,
                verified_file_pages=verified_file_pages,
                compatibility_overrides=compatibility_overrides,
                unknown_mod_policy=unknown_mod_policy,
                download_manager=download_manager,
                manual_selection_callback=manual_selection_callback,
                filter_report=filter_report,
                strict_manifest_dependencies=True,
                unknown_required_dependency_callback=unknown_required_dependency_callback,
            )
            forge_dependency_report = dependency_resolution["forge_validation"]
            filter_report["forge_dependency_validation"] = forge_dependency_report
            filter_report["forge_dependency_resolution"] = dependency_resolution
        else:
            dependency_resolution = {
                "unresolved": [],
                "warnings": [],
                "rounds": 0,
                "loader": loader_family,
            }
            forge_dependency_report = {"errors": [], "loader": loader_family}
            filter_report["loader_dependency_validation"] = (
                _validate_loader_dependency_graph(
                    server_dir / "mods",
                    inspection.minecraft_version,
                    loader_family,
                    loader_version,
                    filter_report,
                )
            )
        _update_compatibility_report_summary(filter_report)
        report_path = server_dir / "mod_filter_report.json"
        report_path.write_text(
            json.dumps(filter_report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        unresolved_compatibility = list(
            filter_report.get("unknown_compatibility_files", [])
        )
        loader_dependency_errors = filter_report.get(
            "loader_dependency_validation", {}
        ).get("errors", [])
        if (
            forge_dependency_report["errors"]
            or dependency_resolution["unresolved"]
            or unresolved_compatibility
            or loader_dependency_errors
        ):
            details = "\n".join(
                f"- {error}"
                for error in (
                    forge_dependency_report["errors"]
                    + [
                        item["detail"]
                        for item in dependency_resolution["unresolved"]
                        if item.get("detail")
                    ]
                    + loader_dependency_errors
                    + [
                        f"Unreviewed UNKNOWN file {item.get('project_id')}:{item.get('file_id')} "
                        f"({item.get('filename', 'unnamed')}): {item.get('reason', 'review required')}"
                        for item in unresolved_compatibility
                    ]
                )
            )
            blockers = [
                line[2:] if line.startswith("- ") else line
                for line in details.splitlines()
                if line
            ]
            pending_build, failure_report = persist_pending_build(blockers)
            raise RuntimeError(
                "Compatibility/dependency validation is incomplete; the server was not installed as READY. "
                f"Partial build preserved (NOT READY): {pending_build}\n"
                f"See {failure_report}.\n{details}"
            )
        validate_installed_server(server_dir)
        filter_report["installation_state"] = "FILES_VALIDATED_STARTUP_PENDING"
        report_path.write_text(
            json.dumps(filter_report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        if destination.exists() and not any(destination.iterdir()):
            destination.rmdir()
        elif destination.exists():
            backup_root = destination.parent / "backups"
            if backup_root == destination:
                backup_root = destination.parent / f"{destination.name}-history"
            backup = backup_directory(
                destination,
                backup_root,
                label=f"{destination.name}-before-upgrade",
            )
            LOGGER.info("Existing server backed up before replacement: %s", backup)
            displaced = workspace / "previous-server"
            destination.rename(displaced)
            try:
                server_dir.rename(destination)
            except Exception:
                displaced.rename(destination)
                raise
        else:
            server_dir.rename(destination)
    LOGGER.info("CurseForge server pack installed and validated at %s", destination)
    return destination


def validate_installed_server(server_dir: Path) -> None:
    if not server_dir.is_dir():
        raise FileNotFoundError(
            f"Server installation directory does not exist: {server_dir}"
        )
    if not any(
        (server_dir / name).is_file()
        for name in ("run.bat", "run.sh", "server.jar", "forge-server.jar")
    ):
        if not any(server_dir.glob("forge-*-server.jar")) and not any(
            server_dir.glob("libraries/net/minecraftforge/forge/*/win_args.txt")
        ):
            raise RuntimeError(
                "The staged installation does not contain a recognized Forge server launcher."
            )
    if not (server_dir / "mods").is_dir():
        (server_dir / "mods").mkdir()


def configure_server(
    server_dir: Path,
    port: int = 25565,
    accept_eula: bool = False,
    level_name: str = "world",
    max_players: int = 20,
    motd: str = "Barkly Chem Lab",
    view_distance: int = 10,
    simulation_distance: int = 10,
    server_ip: str = "",
    online_mode: bool = True,
):
    if not 1 <= port <= 65535:
        raise ValueError("Server port must be between 1 and 65535.")
    if max_players < 1:
        raise ValueError("Maximum player count must be at least one.")
    if view_distance < 2 or simulation_distance < 2:
        raise ValueError("View and simulation distances must be at least two chunks.")
    server_dir.mkdir(parents=True, exist_ok=True)
    props = server_dir / "server.properties"
    values = {}
    if props.exists():
        for line in props.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key] = value
    values.update(
        {
            "server-port": str(port),
            "server-ip": server_ip,
            "level-name": level_name,
            "max-players": str(max_players),
            "motd": motd.replace("\r", " ").replace("\n", " "),
            "view-distance": str(view_distance),
            "simulation-distance": str(simulation_distance),
        }
    )
    values.setdefault("online-mode", str(online_mode).lower())
    values.setdefault("allow-nether", "true")
    values.setdefault("difficulty", "normal")
    values.setdefault("gamemode", "survival")
    values.setdefault("pvp", "true")
    values.setdefault("white-list", "false")
    props.write_text(
        "\n".join(f"{key}={value}" for key, value in values.items()) + "\n",
        encoding="utf-8",
    )
    (server_dir / "eula.txt").write_text(
        "eula=true\n" if accept_eula else "eula=false\n", encoding="utf-8"
    )


def install_forge(server_dir: Path, minecraft: str, forge: str, java: str) -> Path:
    if not minecraft or not forge:
        raise ValueError(
            "Minecraft and Forge versions are required from the dedicated server pack manifest."
        )
    installer = server_dir / "forge-installer.jar"
    artifact = f"{minecraft}-{forge}"
    url = f"https://maven.minecraftforge.net/net/minecraftforge/forge/{artifact}/forge-{artifact}-installer.jar"
    with requests.get(url, stream=True, timeout=60) as response:
        if response.status_code != 200:
            raise RuntimeError(
                f"Forge installer download failed: HTTP {response.status_code}"
            )
        with installer.open("wb") as out:
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    out.write(chunk)
    try:
        with zipfile.ZipFile(installer) as installer_archive:
            bad_member = installer_archive.testzip()
    except (zipfile.BadZipFile, EOFError) as exc:
        raise RuntimeError(
            "Downloaded Forge installer is not a valid archive."
        ) from exc
    if bad_member:
        raise RuntimeError(
            f"Downloaded Forge installer failed integrity verification: {bad_member}"
        )
    return install_forge_installer(server_dir, installer, java)


def install_forge_installer(server_dir: Path, installer: Path, java: str) -> Path:
    result = subprocess.run(
        [java, "-jar", str(installer), "--installServer"],
        cwd=server_dir,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "Forge installation failed:\n" + (result.stdout + result.stderr)
        )
    try:
        return detect_server_directory(server_dir)
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Forge setup completed but no recognized server startup files were created."
        ) from exc
