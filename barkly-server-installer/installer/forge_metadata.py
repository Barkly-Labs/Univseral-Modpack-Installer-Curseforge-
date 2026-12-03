import io
import json
import re
import zipfile
from pathlib import Path

try:
    import tomllib
except ImportError:
    import tomli as tomllib


_VERSION_TOKEN = re.compile(r"\d+|[a-z]+", re.IGNORECASE)
_VERSION_QUALIFIERS = {
    "snapshot": -5,
    "alpha": -4,
    "a": -4,
    "beta": -3,
    "b": -3,
    "milestone": -2,
    "m": -2,
    "rc": -1,
    "cr": -1,
    "preview": -1,
    "pre": -1,
    "": 0,
    "final": 1,
    "ga": 1,
    "release": 1,
    "sp": 2,
}


def _version_key(value: str) -> tuple:
    value = value.strip().casefold().split("+", 1)[0]
    tokens = _VERSION_TOKEN.findall(value)
    key = []
    for token in tokens:
        if token.isdecimal():
            key.append((1, int(token)))
        else:
            qualifier = _VERSION_QUALIFIERS.get(token)
            key.append(
                (0, (0, qualifier)) if qualifier is not None else (0, (1, token))
            )
    while key and key[-1] == (1, 0):
        key.pop()
    return tuple(key)


def _compare_versions(left: str, right: str) -> int:
    left_key = list(_version_key(left))
    right_key = list(_version_key(right))
    length = max(len(left_key), len(right_key))
    for index in range(length):
        left_token = left_key[index] if index < len(left_key) else (1, 0)
        right_token = right_key[index] if index < len(right_key) else (1, 0)
        if left_token == right_token:
            continue
        if left_token[0] == right_token[0]:
            return 1 if left_token[1] > right_token[1] else -1
        return 1 if left_token[0] > right_token[0] else -1
    return 0


def version_satisfies(version: str, version_range: str) -> bool | None:
    version = version.strip()
    constraint = version_range.strip()
    if not constraint or constraint.casefold() in {"*", "any"}:
        return True
    ranges = re.findall(r"[\[(][^\])]*[\])]", constraint)
    if not ranges:
        if constraint.startswith((">=", "<=", ">", "<", "=")):
            match = re.fullmatch(r"(>=|<=|>|<|=)\s*(\S+)", constraint)
            if not match:
                return None
            operator, target = match.groups()
            comparison = _compare_versions(version, target)
            return {
                ">=": comparison >= 0,
                "<=": comparison <= 0,
                ">": comparison > 0,
                "<": comparison < 0,
                "=": comparison == 0,
            }[operator]
        if not re.fullmatch(r"[A-Za-z0-9._+-]+", constraint):
            return None
        return _compare_versions(version, constraint) == 0
    remainder = re.sub(r"[\[(][^\])]*[\])]", "", constraint)
    if remainder.strip(" ,"):
        return None
    for interval in ranges:
        opening, closing = interval[0], interval[-1]
        parts = interval[1:-1].split(",", 1)
        if len(parts) == 1:
            if (
                opening == "["
                and closing == "]"
                and _compare_versions(version, parts[0]) == 0
            ):
                return True
            continue
        lower, upper = (part.strip() for part in parts)
        if lower:
            comparison = _compare_versions(version, lower)
            if comparison < 0 or (comparison == 0 and opening == "("):
                continue
        if upper:
            comparison = _compare_versions(version, upper)
            if comparison > 0 or (comparison == 0 and closing == ")"):
                continue
        return True
    return False


def _read_manifest_version(archive: zipfile.ZipFile) -> str:
    try:
        manifest = archive.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
    except KeyError:
        return ""
    for line in manifest.replace("\r\n", "\n").splitlines():
        key, separator, value = line.partition(":")
        if separator and key.casefold() in {
            "implementation-version",
            "specification-version",
            "bundle-version",
        }:
            return value.strip()
    return ""


def _jarjar_metadata_by_path(archive: zipfile.ZipFile) -> dict[str, dict]:
    """Read Forge's Jar-in-Jar artifact coordinates and negotiated versions."""
    try:
        metadata_name = next(
            (
                name
                for name in archive.namelist()
                if name.casefold() == "meta-inf/jarjar/metadata.json"
            ),
            None,
        )
        if not metadata_name:
            return {}
        payload = json.loads(archive.read(metadata_name).decode("utf-8-sig"))
    except (OSError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    jars = payload.get("jars", []) if isinstance(payload, dict) else []
    result = {}
    for item in jars if isinstance(jars, list) else []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path", "")).replace("\\", "/").lstrip("/").casefold()
        identifier = item.get("identifier", {})
        if not path or not isinstance(identifier, dict):
            continue
        version = item.get("version", {})
        if not isinstance(version, dict):
            version = {}
        result[path] = {
            "group": str(identifier.get("group", "")).strip().casefold(),
            "artifact": str(identifier.get("artifact", "")).strip().casefold(),
            "version_range": str(version.get("range", "")).strip(),
            "artifact_version": str(version.get("artifactVersion", "")).strip(),
        }
    return result


def _embedded_providers_compatible(left: dict, right: dict) -> bool:
    """Return whether all embedded providers can satisfy Forge JarJar negotiation.

    Two ordinary standalone mods with the same mod ID are never compatible here.
    Embedded copies are compatible only when they describe the same artifact and
    at least one bundled artifact version satisfies every declared JarJar range.
    If no ranges are present, all bundled versions must be identical and known.
    """

    def providers(entry):
        values = entry.get("embedded_providers")
        return values if isinstance(values, list) and values else [entry]

    all_providers = providers(left) + providers(right)
    if any(not provider.get("embedded") for provider in all_providers):
        return False
    coordinates = set()
    ranges = []
    artifact_versions = []
    mod_versions = []
    for provider in all_providers:
        jarjar = (
            provider.get("jarjar", {})
            if isinstance(provider.get("jarjar"), dict)
            else {}
        )
        group, artifact = jarjar.get("group", ""), jarjar.get("artifact", "")
        if group or artifact:
            if not group or not artifact:
                return False
            coordinates.add((group, artifact))
        if jarjar.get("version_range"):
            ranges.append(jarjar["version_range"])
        if jarjar.get("artifact_version"):
            artifact_versions.append(jarjar["artifact_version"])
        if provider.get("version"):
            mod_versions.append(provider["version"])
    if len(coordinates) > 1:
        return False
    if not ranges:
        versions = artifact_versions or mod_versions
        return bool(versions) and len(set(versions)) == 1
    versions = artifact_versions or mod_versions
    return any(
        all(version_satisfies(version, constraint) is True for constraint in ranges)
        for version in dict.fromkeys(versions)
    )


def _read_jarjar_libraries(
    archive: zipfile.ZipFile,
    parent_name: str,
    depth: int = 0,
) -> list[dict]:
    """Collect JarJar artifact records, including libraries that are not mods."""
    if depth >= 3:
        return []
    try:
        names = archive.namelist()
    except (OSError, zipfile.BadZipFile):
        return []
    names_by_key = {name.casefold(): name for name in names}
    records = []
    for embedded_path, metadata in _jarjar_metadata_by_path(archive).items():
        actual_path = names_by_key.get(embedded_path)
        if not actual_path or not isinstance(metadata, dict):
            continue
        group, artifact = metadata.get("group", ""), metadata.get("artifact", "")
        if not group or not artifact:
            continue
        records.append(
            {
                **metadata,
                "group": group,
                "artifact": artifact,
                "file": parent_name,
                "embedded_path": actual_path,
                "embedded": True,
            }
        )
        try:
            info = archive.getinfo(actual_path)
            if info.file_size > 64 * 1024 * 1024:
                continue
            with zipfile.ZipFile(io.BytesIO(archive.read(actual_path))) as nested:
                records.extend(_read_jarjar_libraries(nested, parent_name, depth + 1))
        except (OSError, zipfile.BadZipFile, EOFError):
            continue
    return records


def _jarjar_library_conflicts(libraries: list[dict]) -> list[dict]:
    """Find coordinate groups with no bundled version satisfying all ranges."""
    grouped: dict[tuple[str, str], list[dict]] = {}
    for library in libraries:
        if not isinstance(library, dict):
            continue
        coordinate = (
            str(library.get("group", "")).strip().casefold(),
            str(library.get("artifact", "")).strip().casefold(),
        )
        if all(coordinate):
            grouped.setdefault(coordinate, []).append(library)
    conflicts = []
    for (group, artifact), providers in grouped.items():
        ranges = [
            str(item.get("version_range", "")).strip()
            for item in providers
            if item.get("version_range")
        ]
        versions = list(
            dict.fromkeys(
                str(item.get("artifact_version", "")).strip()
                for item in providers
                if item.get("artifact_version")
            )
        )
        if ranges:
            compatible = bool(versions) and any(
                all(
                    version_satisfies(version, constraint) is True
                    for constraint in ranges
                )
                for version in versions
            )
        else:
            compatible = bool(versions) and len(versions) == 1
        if not compatible:
            conflicts.append(
                {
                    "type": "jarjar_version_conflict",
                    "coordinate": f"{group}:{artifact}",
                    "providers": [
                        {
                            "file": item.get("file"),
                            "version": item.get("artifact_version") or None,
                            "version_range": item.get("version_range") or None,
                            "path": item.get("embedded_path"),
                        }
                        for item in providers
                    ],
                    "detail": (
                        f"Jar-in-Jar library {group}:{artifact} has no bundled version "
                        "that satisfies every declared version range."
                    ),
                }
            )
    return conflicts


def read_jarjar_libraries(
    source: str | Path,
    exclude_files: set[str | Path] | None = None,
) -> list[dict]:
    """Read JarJar library metadata without inventing Forge mod IDs for libraries."""
    path = Path(source)
    excluded = {Path(item).expanduser().resolve() for item in (exclude_files or set())}
    if path.is_file():
        jar_paths = [path] if path.suffix.casefold() == ".jar" else []
    elif path.is_dir():
        jar_paths = [
            item
            for item in sorted(path.glob("*.jar"))
            if item.resolve() not in excluded
        ]
    else:
        jar_paths = []
    libraries = []
    for jar_path in jar_paths:
        try:
            with zipfile.ZipFile(jar_path) as archive:
                libraries.extend(_read_jarjar_libraries(archive, jar_path.name))
        except (OSError, zipfile.BadZipFile, EOFError):
            continue
    return libraries


def _read_embedded_mods(
    archive: zipfile.ZipFile, parent_name: str, depth: int = 0
) -> list[dict]:
    """Read actual Forge mod IDs from nested JARs; libraries without mods.toml
    remain JarJar artifacts, not synthetic independent mods.
    """
    if depth >= 3:
        return []
    try:
        names = archive.namelist()
    except (OSError, zipfile.BadZipFile):
        return []
    jarjar_metadata = _jarjar_metadata_by_path(archive)
    # Forge only loads nested archives listed by its JarJar metadata file.
    # A random JAR under META-INF/jarjar is not automatically an installed mod.
    embedded_names = [
        name
        for name in names
        if name.casefold() in jarjar_metadata
        and name.casefold().endswith(".jar")
        and not name.endswith("/")
    ]
    found: list[dict] = []
    for embedded_name in embedded_names:
        try:
            info = archive.getinfo(embedded_name)
            if info.file_size > 64 * 1024 * 1024:
                continue
            payload = archive.read(embedded_name)
            with zipfile.ZipFile(io.BytesIO(payload)) as nested:
                metadata_name = next(
                    (
                        name
                        for name in (
                            "META-INF/mods.toml",
                            "META-INF/neoforge.mods.toml",
                        )
                        if name in nested.namelist()
                    ),
                    None,
                )
                if metadata_name:
                    metadata = tomllib.loads(
                        nested.read(metadata_name).decode("utf-8-sig")
                    )
                    mods = metadata.get("mods", [])
                    dependencies = metadata.get("dependencies", {})
                    if isinstance(mods, list) and isinstance(dependencies, dict):
                        for mod in mods:
                            if not isinstance(mod, dict):
                                continue
                            mod_id = str(mod.get("modId", "")).strip().casefold()
                            if not mod_id:
                                continue
                            version = str(mod.get("version", "")).strip()
                            if version.startswith("${"):
                                version = ""
                            jarjar = jarjar_metadata.get(embedded_name.casefold(), {})
                            found.append(
                                {
                                    "mod_id": mod_id,
                                    "version": version
                                    or jarjar.get("artifact_version", ""),
                                    "dependencies": dependencies.get(mod_id, [])
                                    or dependencies.get(str(mod.get("modId", "")), []),
                                    "file": parent_name,
                                    "embedded": True,
                                    "embedded_path": embedded_name,
                                    "jarjar": jarjar,
                                }
                            )
                found.extend(_read_embedded_mods(nested, parent_name, depth + 1))
        except (OSError, zipfile.BadZipFile, EOFError, UnicodeDecodeError, ValueError):
            continue
    return found


def read_mod_metadata(
    mods_directory: str | Path,
    exclude_files: set[str | Path] | None = None,
) -> tuple[dict[str, dict], list[dict]]:
    installed: dict[str, dict] = {}
    issues: list[dict] = []
    source = Path(mods_directory)
    excluded = {Path(path).expanduser().resolve() for path in (exclude_files or set())}
    if source.is_file():
        if source.suffix.casefold() != ".jar":
            return installed, issues
        jar_paths = [source]
    elif source.is_dir():
        jar_paths = [
            path
            for path in sorted(source.glob("*.jar"))
            if path.resolve() not in excluded
        ]
    else:
        return installed, issues

    for jar_path in jar_paths:
        try:
            with zipfile.ZipFile(jar_path) as archive:
                # Forge Jar-in-Jar libraries are already shipped inside this
                # selected mod. Count their mod IDs as installed before checking
                # dependencies, so we never search/download a second copy.
                for embedded in _read_embedded_mods(archive, jar_path.name):
                    mod_id = embedded.pop("mod_id")
                    previous = installed.get(mod_id)
                    if previous is None:
                        installed[mod_id] = embedded
                    elif _embedded_providers_compatible(previous, embedded):
                        providers = previous.get("embedded_providers")
                        if not isinstance(providers, list):
                            providers = [
                                {
                                    key: value
                                    for key, value in previous.items()
                                    if key != "embedded_providers"
                                }
                            ]
                        providers.append(embedded)
                        previous["embedded_providers"] = providers
                    else:
                        issues.append(
                            {
                                "type": "duplicate_mod_id",
                                "file": jar_path.name,
                                "detail": (
                                    f"Conflicting providers for mod ID '{mod_id}' are present in "
                                    f"{previous['file']} and {jar_path.name}; embedded library "
                                    "versions or Jar-in-Jar ranges do not permit a common provider, "
                                    "or a standalone mod ID is duplicated."
                                ),
                            }
                        )
                metadata_name = next(
                    (
                        name
                        for name in (
                            "META-INF/mods.toml",
                            "META-INF/neoforge.mods.toml",
                        )
                        if name in archive.namelist()
                    ),
                    None,
                )
                if metadata_name:
                    try:
                        metadata = tomllib.loads(
                            archive.read(metadata_name).decode("utf-8-sig")
                        )
                    except (UnicodeDecodeError, ValueError) as exc:
                        issues.append(
                            {
                                "type": "metadata_parse_error",
                                "file": jar_path.name,
                                "detail": f"{metadata_name}: {exc}",
                            }
                        )
                        continue
                    mods = metadata.get("mods", [])
                    dependencies = metadata.get("dependencies", {})
                    if not isinstance(mods, list) or not isinstance(dependencies, dict):
                        issues.append(
                            {
                                "type": "metadata_shape_error",
                                "file": jar_path.name,
                                "detail": f"{metadata_name} has invalid mods/dependencies tables.",
                            }
                        )
                        continue
                    fallback_version = _read_manifest_version(archive)
                    for mod in mods:
                        if not isinstance(mod, dict):
                            continue
                        mod_id_raw = str(mod.get("modId", "")).strip()
                        if not mod_id_raw:
                            continue
                        # Forge mod IDs are case-insensitive for dependency matching.
                        # Canonicalize at ingestion so a dependency declared as
                        # "geckolib" finds a JAR declaring "GeckoLib".
                        mod_id = mod_id_raw.casefold()
                        version = str(mod.get("version", "")).strip()
                        if version.startswith("${") or not version:
                            version = fallback_version
                        details = {
                            "version": version,
                            "file": jar_path.name,
                            "dependencies": (
                                dependencies.get(mod_id_raw, [])
                                or dependencies.get(mod_id, [])
                            ),
                        }
                        previous = installed.get(mod_id)
                        if previous is not None:
                            issues.append(
                                {
                                    "type": "duplicate_mod_id",
                                    "file": jar_path.name,
                                    "detail": (
                                        f"Duplicate mod ID '{mod_id}' is present in "
                                        f"{previous['file']} and {jar_path.name}."
                                    ),
                                }
                            )
                        else:
                            installed[mod_id] = details
                    continue

                try:
                    legacy = json.loads(archive.read("mcmod.info").decode("utf-8"))
                except KeyError:
                    continue
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    issues.append(
                        {
                            "type": "metadata_parse_error",
                            "file": jar_path.name,
                            "detail": f"mcmod.info: {exc}",
                        }
                    )
                    continue
                entries = legacy if isinstance(legacy, list) else [legacy]
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    mod_id = (
                        str(entry.get("modid", entry.get("modId", "")))
                        .strip()
                        .casefold()
                    )
                    if mod_id:
                        details = {
                            "version": str(entry.get("version", "")).strip(),
                            "file": jar_path.name,
                            "dependencies": [],
                        }
                        previous = installed.get(mod_id)
                        if previous is not None:
                            issues.append(
                                {
                                    "type": "duplicate_mod_id",
                                    "file": jar_path.name,
                                    "detail": (
                                        f"Duplicate mod ID '{mod_id}' is present in "
                                        f"{previous['file']} and {jar_path.name}."
                                    ),
                                }
                            )
                        else:
                            installed[mod_id] = details
        except (OSError, zipfile.BadZipFile, EOFError) as exc:
            issues.append(
                {
                    "type": "archive_read_error",
                    "file": jar_path.name,
                    "detail": str(exc),
                }
            )
    issues.extend(
        _jarjar_library_conflicts(read_jarjar_libraries(source, exclude_files))
    )
    return installed, issues


def build_provider_index(mods_directory: str | Path) -> dict:
    """Build a provider index separating standalone mods from Jar-in-Jar artifacts."""
    mods, issues = read_mod_metadata(mods_directory)
    return {
        "mods": mods,
        "standalone_mods": {
            mod_id: provider
            for mod_id, provider in mods.items()
            if not provider.get("embedded")
        },
        "embedded_mods": {
            mod_id: provider
            for mod_id, provider in mods.items()
            if provider.get("embedded")
        },
        "jarjar_libraries": read_jarjar_libraries(mods_directory),
        "issues": issues,
    }


def validate_mod_dependencies(
    mods_directory: str | Path,
    minecraft_version: str,
    forge_version: str,
) -> dict:
    installed, issues = read_mod_metadata(mods_directory)
    report = {
        "minecraft_version": minecraft_version,
        "forge_version": forge_version,
        "installed_mod_ids": {
            mod_id: {
                "version": details["version"],
                "file": details["file"],
            }
            for mod_id, details in sorted(installed.items())
        },
        "required_dependencies": [],
        "optional_dependencies": [],
        "cycles": [],
        "issues": issues,
        "errors": [],
    }
    report["errors"].extend(
        issue["detail"]
        for issue in issues
        if issue.get("type") in {"duplicate_mod_id", "jarjar_version_conflict"}
    )

    edges: dict[str, set[str]] = {}
    for mod_id, mod in installed.items():
        for dependency in mod["dependencies"]:
            if not isinstance(dependency, dict):
                continue
            dependency_id = str(dependency.get("modId", "")).strip().casefold()
            if not dependency_id:
                continue
            side = str(dependency.get("side", "BOTH")).strip().upper()
            if side == "CLIENT":
                continue
            mandatory = dependency.get("mandatory", True) is not False
            version_range = str(dependency.get("versionRange", "")).strip()
            if (
                dependency_id not in {"minecraft", "forge"}
                and dependency_id in installed
            ):
                edges.setdefault(mod_id, set()).add(dependency_id)
            dependency_installed = (
                dependency_id in {"minecraft", "forge"} or dependency_id in installed
            )
            available = (
                minecraft_version
                if dependency_id == "minecraft"
                else (
                    forge_version
                    if dependency_id == "forge"
                    else installed.get(dependency_id, {}).get("version", "")
                )
            )
            result = {
                "mod": mod_id,
                "file": mod["file"],
                "dependency": dependency_id,
                "required": mandatory,
                "side": side,
                "version_range": version_range,
                "installed_version": available or None,
            }
            if not mandatory:
                report["optional_dependencies"].append(result)
                continue
            report["required_dependencies"].append(result)
            if not dependency_installed:
                result["status"] = "missing"
                report["errors"].append(
                    f"{mod_id} ({mod['file']}) requires missing mod '{dependency_id}' "
                    f"with version range '{version_range or 'any'}'."
                )
                continue
            if not available:
                result["status"] = "unverified_version"
                report["issues"].append(
                    {
                        "type": "unverified_installed_version",
                        "file": mod["file"],
                        "detail": f"Installed version is not available for {mod_id} -> {dependency_id}.",
                    }
                )
                report["errors"].append(
                    f"{mod_id} ({mod['file']}) requires '{dependency_id}' "
                    f"{version_range or 'any'}, but its installed version could not be verified."
                )
                continue
            compatible = version_satisfies(available, version_range)
            if compatible is False:
                result["status"] = "incompatible"
                report["errors"].append(
                    f"{mod_id} ({mod['file']}) requires '{dependency_id}' "
                    f"{version_range or 'any'}, but {available} is installed."
                )
            elif compatible is None:
                result["status"] = "unverified_range"
                report["issues"].append(
                    {
                        "type": "unverified_version_range",
                        "file": mod["file"],
                        "detail": f"Could not interpret version range {version_range!r} for {mod_id} -> {dependency_id}.",
                    }
                )
                report["errors"].append(
                    f"{mod_id} ({mod['file']}) has an unverified version range "
                    f"'{version_range}' for '{dependency_id}'."
                )
            else:
                result["status"] = "satisfied"

    visited: set[str] = set()
    active: list[str] = []
    cycles: set[tuple[str, ...]] = set()

    def visit(mod_id: str):
        if mod_id in active:
            cycle = active[active.index(mod_id) :] + [mod_id]
            canonical = min(
                tuple(cycle[index:-1] + cycle[:index] + [cycle[index]])
                for index in range(len(cycle) - 1)
            )
            cycles.add(canonical)
            return
        if mod_id in visited:
            return
        active.append(mod_id)
        for dependency_id in sorted(edges.get(mod_id, ())):
            visit(dependency_id)
        active.pop()
        visited.add(mod_id)

    for mod_id in sorted(installed):
        visit(mod_id)
    report["cycles"] = [list(cycle) for cycle in sorted(cycles)]
    return report
