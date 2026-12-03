"""Evidence collection and persistent inspection cache for mod archives.

This module never executes code from a mod. Bytecode inspection reads only class
file constant pools and records client API references as supporting evidence;
it does not infer that a mod is client-only from a reference alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Callable

INSPECTION_ENGINE_VERSION = "1.0.1"
METADATA_PARSER_VERSION = "2.0.0"
CACHE_SCHEMA_VERSION = 1
MAX_CLASS_FILES = 12000
MAX_CLASS_BYTES = 16 * 1024 * 1024
MAX_TOTAL_CLASS_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_ENTRY_BYTES = 64 * 1024 * 1024

_CLIENT_PREFIXES = (
    "net/minecraft/client/",
    "net/minecraftforge/client/",
    "com/mojang/blaze3d/",
    "net/minecraftforge/fml/client/",
)
_CLIENT_MARKERS = (
    "net/minecraft/client/",
    "net/minecraftforge/client/",
    "com/mojang/blaze3d/",
    "net/minecraftforge/fml/client/",
)
_CLIENT_GUARDS = (
    "net/minecraftforge/fml/DistExecutor",
    "net/minecraftforge/api/distmarker/OnlyIn",
    "net/minecraftforge/api/distmarker/Dist",
)


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _u2(data: bytes, offset: int) -> tuple[int, int]:
    if offset + 2 > len(data):
        raise ValueError("truncated class file")
    return int.from_bytes(data[offset : offset + 2], "big"), offset + 2


def _u4(data: bytes, offset: int) -> tuple[int, int]:
    if offset + 4 > len(data):
        raise ValueError("truncated class file")
    return int.from_bytes(data[offset : offset + 4], "big"), offset + 4


def class_file_references(data: bytes) -> set[str]:
    """Return internal class names and descriptor-like strings from a class CP."""
    if len(data) < 10 or data[:4] != b"\xca\xfe\xba\xbe":
        raise ValueError("not a Java class file")
    offset = 8
    count, offset = _u2(data, offset)
    utf8: dict[int, str] = {}
    classes: list[int] = []
    index = 1
    while index < count:
        if offset >= len(data):
            raise ValueError("truncated constant pool")
        tag = data[offset]
        offset += 1
        if tag == 1:
            length, offset = _u2(data, offset)
            if offset + length > len(data):
                raise ValueError("truncated UTF-8 constant")
            utf8[index] = data[offset : offset + length].decode("utf-8", "replace")
            offset += length
        elif tag in (3, 4):
            offset += 4
        elif tag in (5, 6):
            offset += 8
            index += 1
        elif tag == 7:
            name_index, offset = _u2(data, offset)
            classes.append(name_index)
        elif tag == 8 or tag == 16 or tag == 19 or tag == 20:
            _, offset = _u2(data, offset)
        elif tag in (9, 10, 11, 12, 17, 18):
            offset += 4
        elif tag == 15:
            offset += 3
        else:
            raise ValueError(f"unknown constant-pool tag {tag}")
        if offset > len(data):
            raise ValueError("truncated constant pool entry")
        index += 1
    refs = {utf8[item] for item in classes if item in utf8}
    # Descriptors/signatures can name classes not represented by CONSTANT_Class.
    for value in utf8.values():
        refs.update(
            re.findall(r"L((?:[A-Za-z_$][\w$]*/)+[A-Za-z_$][\w$]*)(?:[;<])", value)
        )
    return refs


def _manifest_attributes(raw: bytes) -> dict[str, str]:
    text = raw.decode("utf-8", "replace").replace("\r\n ", "").replace("\n ", "")
    result = {}
    for line in text.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            result[key.strip().casefold()] = value.strip()
    return result


def inspect_archive_supporting_evidence(path: str | Path, details: dict) -> dict:
    """Enrich an existing metadata inspection with manifest, services and class evidence."""
    result = dict(details)
    evidence = list(result.get("evidence", []))
    entrypoints: list[dict] = []
    services: list[dict] = []
    client_references: dict[str, int] = {}
    guard_references: set[str] = set()
    class_count = 0
    malformed_classes = 0
    skipped_classes = 0
    total_class_bytes = 0
    manifest = {}
    try:
        with zipfile.ZipFile(path) as archive:
            names = {
                name.replace("\\", "/").casefold(): name for name in archive.namelist()
            }
            manifest_name = names.get("meta-inf/manifest.mf")
            if manifest_name:
                info = archive.getinfo(manifest_name)
                if info.file_size <= MAX_ARCHIVE_ENTRY_BYTES:
                    manifest = _manifest_attributes(archive.read(manifest_name))
                    result["manifest_attributes"] = manifest
                    evidence.append(
                        {
                            "source": manifest_name,
                            "detail": "Manifest attributes inspected: "
                            + ", ".join(sorted(manifest)),
                        }
                    )

            for metadata_name in ("fabric.mod.json", "quilt.mod.json"):
                actual = names.get(metadata_name)
                if not actual:
                    continue
                try:
                    payload = json.loads(archive.read(actual).decode("utf-8-sig"))
                    loader_data = (
                        payload.get("quilt_loader", {})
                        if metadata_name.startswith("quilt")
                        else payload
                    )
                    for key in ("entrypoints", "mixin", "languageAdapters"):
                        value = (
                            loader_data.get(key)
                            if isinstance(loader_data, dict)
                            else None
                        )
                        if value:
                            entrypoints.append(
                                {"source": actual, "kind": key, "value": value}
                            )
                except (ValueError, UnicodeDecodeError, AttributeError):
                    evidence.append(
                        {
                            "source": actual,
                            "detail": "Entrypoint metadata could not be parsed.",
                        }
                    )

            for name in archive.namelist():
                normalized = name.replace("\\", "/")
                if normalized.casefold().startswith(
                    "meta-inf/services/"
                ) and not normalized.endswith("/"):
                    try:
                        info = archive.getinfo(name)
                        if info.file_size > 1024 * 1024:
                            continue
                        providers = [
                            line.split("#", 1)[0].strip()
                            for line in archive.read(name)
                            .decode("utf-8", "replace")
                            .splitlines()
                        ]
                        providers = [item for item in providers if item]
                        services.append({"service": normalized, "providers": providers})
                    except (KeyError, OSError):
                        continue

                if not normalized.casefold().endswith(".class"):
                    continue
                if (
                    class_count >= MAX_CLASS_FILES
                    or total_class_bytes >= MAX_TOTAL_CLASS_BYTES
                ):
                    skipped_classes += 1
                    continue
                try:
                    info = archive.getinfo(name)
                    if (
                        info.file_size > MAX_CLASS_BYTES
                        or total_class_bytes + info.file_size > MAX_TOTAL_CLASS_BYTES
                    ):
                        skipped_classes += 1
                        continue
                    total_class_bytes += info.file_size
                    refs = class_file_references(archive.read(name))
                    class_count += 1
                    for ref in refs:
                        for marker in _CLIENT_MARKERS:
                            if marker in ref:
                                client_references[marker] = (
                                    client_references.get(marker, 0) + 1
                                )
                        for guard in _CLIENT_GUARDS:
                            if guard in ref:
                                guard_references.add(guard)
                except (ValueError, OSError, KeyError):
                    malformed_classes += 1
                    continue
    except (OSError, zipfile.BadZipFile, EOFError) as exc:
        evidence.append(
            {
                "source": "archive_supporting_inspection",
                "detail": f"Supporting archive inspection failed: {exc}",
            }
        )

    if manifest:
        main_class = manifest.get("main-class", "")
        if main_class:
            entrypoints.append(
                {
                    "source": "META-INF/MANIFEST.MF",
                    "kind": "Main-Class",
                    "value": main_class,
                }
            )
    if entrypoints:
        evidence.append(
            {
                "source": "loader entrypoint metadata",
                "detail": f"Found {len(entrypoints)} declared entrypoint/mixin metadata record(s).",
            }
        )
    if services:
        evidence.append(
            {
                "source": "META-INF/services",
                "detail": f"Found {len(services)} service declaration file(s).",
            }
        )
    if client_references:
        evidence.append(
            {
                "source": "Java class constant-pool analysis",
                "detail": (
                    "Client API references were found in class files; this is a warning only, "
                    "not proof of client-only compatibility. Counts by namespace: "
                    + json.dumps(client_references, sort_keys=True)
                ),
            }
        )
    if guard_references:
        evidence.append(
            {
                "source": "Java class constant-pool analysis",
                "detail": "Distribution guard/annotation references found: "
                + ", ".join(sorted(guard_references)),
            }
        )
    if malformed_classes:
        evidence.append(
            {
                "source": "Java class constant-pool analysis",
                "detail": f"{malformed_classes} class file(s) could not be parsed; no conclusion was drawn from them.",
            }
        )

    result["entrypoints"] = entrypoints
    result["service_declarations"] = services
    if skipped_classes:
        evidence.append(
            {
                "source": "Java class constant-pool analysis",
                "detail": f"Analysis limits left {skipped_classes} class file(s) unscanned.",
            }
        )
    result["class_analysis"] = {
        "classes_scanned": class_count,
        "class_bytes_scanned": total_class_bytes,
        "malformed_classes": malformed_classes,
        "skipped_classes": skipped_classes,
        "client_reference_counts": client_references,
        "distribution_guard_references": sorted(guard_references),
        "client_references_are_not_a_verdict": True,
        "analysis_complete": class_count < MAX_CLASS_FILES
        and total_class_bytes < MAX_TOTAL_CLASS_BYTES
        and skipped_classes == 0,
    }
    result["evidence"] = evidence
    result["unknown_reason_category"] = classify_unknown_cause(result)
    return result


def classify_unknown_cause(details: dict) -> str:
    """Group UNKNOWN evidence by actionable missing/ambiguous evidence."""
    if details.get("loader") in ("", "unknown", None):
        return "missing_loader_metadata"
    if not details.get("metadata_files"):
        return "missing_mod_metadata"
    if details.get("minecraft_version_requirement") and not details.get(
        "minecraft_version"
    ):
        return "missing_minecraft_target_evidence"
    analysis = details.get("class_analysis", {})
    if analysis.get("skipped_classes") or analysis.get("analysis_complete") is False:
        return "incomplete_static_analysis"
    if analysis.get("client_reference_counts") and not analysis.get(
        "distribution_guard_references"
    ):
        return "ambiguous_client_class_references"
    if details.get("embedded_dependencies") and not details.get("embedded_mods"):
        return "embedded_library_without_mod_identity"
    return "no_authoritative_distribution_declaration"


class InspectionEvidenceCache:
    """Persistent cache keyed by exact archive SHA-256 and CurseForge identity."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._data = {"schema_version": CACHE_SCHEMA_VERSION, "entries": {}}
        self.stats = {"hits": 0, "misses": 0, "invalidated": 0}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if payload.get("schema_version") == CACHE_SCHEMA_VERSION and isinstance(
                payload.get("entries"), dict
            ):
                self._data = payload
        except (OSError, ValueError, AttributeError):
            pass

    def inspect(
        self,
        archive_path: str | Path,
        project_id: int | None,
        file_id: int | None,
        inspector: Callable[[], dict],
    ) -> tuple[dict, bool]:
        archive_hash = sha256_file(archive_path)
        identity = (
            f"{project_id}:{file_id}"
            if project_id is not None and file_id is not None
            else "unidentified"
        )
        cache_key = hashlib.sha256(
            f"{identity}|{archive_hash}|{INSPECTION_ENGINE_VERSION}|{METADATA_PARSER_VERSION}".encode()
        ).hexdigest()
        cached = self._data["entries"].get(cache_key)
        if cached is None:
            stale_keys = [
                key
                for key, record in self._data["entries"].items()
                if isinstance(record, dict)
                and record.get("project_id") == project_id
                and record.get("file_id") == file_id
                and record.get("archive_sha256") == archive_hash
                and (
                    record.get("inspection_engine_version") != INSPECTION_ENGINE_VERSION
                    or record.get("metadata_parser_version") != METADATA_PARSER_VERSION
                )
            ]
            for stale_key in stale_keys:
                self._data["entries"].pop(stale_key, None)
                self.stats["invalidated"] += 1
        if (
            isinstance(cached, dict)
            and cached.get("archive_sha256") == archive_hash
            and cached.get("project_id") == project_id
            and cached.get("file_id") == file_id
            and cached.get("inspection_engine_version") == INSPECTION_ENGINE_VERSION
            and cached.get("metadata_parser_version") == METADATA_PARSER_VERSION
            and isinstance(cached.get("details"), dict)
        ):
            self.stats["hits"] += 1
            return dict(cached["details"]), True
        if cached is not None:
            self.stats["invalidated"] += 1
        self.stats["misses"] += 1
        details = inspector()
        details["archive_sha256"] = archive_hash
        record = {
            "project_id": project_id,
            "file_id": file_id,
            "archive_sha256": archive_hash,
            "archive_filename": Path(archive_path).name,
            "inspection_engine_version": INSPECTION_ENGINE_VERSION,
            "metadata_parser_version": METADATA_PARSER_VERSION,
            "details": details,
        }
        self._data["entries"][cache_key] = record
        self._save()
        return dict(details), False

    def update_details(
        self,
        project_id: int | None,
        file_id: int | None,
        archive_hash: str,
        details: dict,
    ) -> bool:
        """Persist newly collected external evidence with the exact archive record."""
        identity = (
            f"{project_id}:{file_id}"
            if project_id is not None and file_id is not None
            else "unidentified"
        )
        cache_key = hashlib.sha256(
            f"{identity}|{archive_hash}|{INSPECTION_ENGINE_VERSION}|{METADATA_PARSER_VERSION}".encode()
        ).hexdigest()
        record = self._data["entries"].get(cache_key)
        if not isinstance(record, dict) or record.get("archive_sha256") != archive_hash:
            return False
        record["details"] = dict(details)
        self._save()
        return True

    def record_decision(
        self,
        project_id: int | None,
        file_id: int | None,
        archive_hash: str,
        decision: str,
        rationale: str,
        evidence: list[dict] | None = None,
        dependency_provider_information: dict | None = None,
    ) -> bool:
        identity = (
            f"{project_id}:{file_id}"
            if project_id is not None and file_id is not None
            else "unidentified"
        )
        cache_key = hashlib.sha256(
            f"{identity}|{archive_hash}|{INSPECTION_ENGINE_VERSION}|{METADATA_PARSER_VERSION}".encode()
        ).hexdigest()
        record = self._data["entries"].get(cache_key)
        if not isinstance(record, dict):
            return False
        record["compatibility_decision"] = decision
        record["decision_rationale"] = rationale
        record["decision_evidence"] = list(evidence or [])
        record["dependency_provider_information"] = dict(
            dependency_provider_information or {}
        )
        self._save()
        return True

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=".inspection-", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self._data, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
