import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

LOGGER = logging.getLogger("barkly")
RESOURCE_PACK_REPORT = "resource_pack_report.json"
KNOWN_SHADER_IDENTIFIERS = (
    "astralex",
    "bliss-shader",
    "bsl-shaders",
    "chocapic",
    "complementary",
    "continuum-shader",
    "insanity-shader",
    "kappa-shader",
    "makeup-ultra-fast",
    "nostalgia-shader",
    "projectluma",
    "seus",
    "sildurs",
)
SHADER_MARKERS = {
    "shader.properties",
    "shaders.properties",
    "shaderpack.properties",
    "shaderpack.json",
}


class ResourcePackError(ValueError):
    pass


class ShaderPackError(ResourcePackError):
    pass


@dataclass(frozen=True)
class ResourcePackInfo:
    path: Path
    filename: str
    valid_zip: bool
    is_shader_pack: bool
    size_bytes: int
    sha1: str
    pack_format: int | None
    description: str
    reason: str = ""


@dataclass(frozen=True)
class ResourcePackInstallResult:
    info: ResourcePackInfo
    status: str


def _sha1_file(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_member_path(member: zipfile.ZipInfo) -> PurePosixPath:
    normalized = member.filename.replace("\\", "/")
    path = PurePosixPath(normalized)
    mode = (member.external_attr >> 16) & 0xFFFF
    if (
        not normalized
        or path.is_absolute()
        or ".." in path.parts
        or (
            path.parts
            and len(path.parts[0]) >= 2
            and path.parts[0][1] == ":"
            and path.parts[0][0].isalpha()
        )
        or stat.S_ISLNK(mode)
    ):
        raise ResourcePackError(f"Unsafe resource-pack ZIP entry: {member.filename}")
    return path


def _pack_root(files: set[str]) -> str | None:
    possible_roots = {""}
    possible_roots.update(
        name[: -len("pack.mcmeta")] for name in files if name.endswith("/pack.mcmeta")
    )
    for root in sorted(possible_roots, key=lambda value: (value != "", value)):
        has_metadata = f"{root}pack.mcmeta" in files
        has_assets = any(name.startswith(f"{root}assets/") for name in files)
        if has_metadata and has_assets:
            return root
    return None


def _shader_reason(
    path: Path,
    entries: set[str],
    pack_data: dict | None,
    exclusion_rules: tuple[str, ...],
    has_resource_structure: bool,
) -> str:
    paths = {name.casefold() for name in entries}

    def is_shader_path(name: str) -> bool:
        parts = PurePosixPath(name).parts
        if not parts:
            return False
        if parts[0] in {"shaders", "shaderpacks"}:
            return True
        return (
            len(parts) > 1
            and parts[0] not in {"assets", "data"}
            and parts[1] in {"shaders", "shaderpacks"}
        )

    def is_shader_marker(name: str) -> bool:
        parts = PurePosixPath(name).parts
        return name in SHADER_MARKERS or (
            len(parts) == 2
            and parts[0] not in {"assets", "data"}
            and parts[1] in SHADER_MARKERS
        )

    if any(is_shader_marker(name) or is_shader_path(name) for name in paths):
        return "ZIP entries contain shader-pack metadata or a shader directory."

    pack = pack_data.get("pack", {}) if isinstance(pack_data, dict) else {}
    metadata_text = (
        json.dumps(pack_data, ensure_ascii=False).casefold() if pack_data else ""
    )
    if isinstance(pack, dict) and any(
        key.casefold() in {"shader", "shaderpack", "shader_pack"}
        and value not in (False, None, "", 0)
        for key, value in pack.items()
    ):
        return "pack.mcmeta explicitly identifies shader-pack content."

    searchable = " ".join((path.name.casefold(), metadata_text, *paths))
    for rule in exclusion_rules:
        if rule.casefold() in searchable:
            return f"Matched configured shader exclusion rule '{rule}'."

    if not has_resource_structure:
        name = re.sub(r"[^a-z0-9]+", "", path.name.casefold())
        for identifier in KNOWN_SHADER_IDENTIFIERS:
            normalized_identifier = re.sub(r"[^a-z0-9]+", "", identifier.casefold())
            if normalized_identifier in name:
                return f"Filename matches known shader-pack identifier '{identifier}'."
    return ""


def inspect_resource_pack(
    path: str | Path,
    exclusion_rules: list[str] | tuple[str, ...] = (),
) -> ResourcePackInfo:
    candidate = Path(path).expanduser()
    if candidate.is_symlink() or not candidate.is_file():
        raise ResourcePackError(f"Resource pack must be a regular file: {candidate}")
    if candidate.suffix.casefold() != ".zip":
        raise ResourcePackError(
            f"Unsupported resource-pack format '{candidate.suffix or '(no extension)'}'; only ZIP archives are accepted."
        )
    if not isinstance(exclusion_rules, (list, tuple)) or any(
        not isinstance(rule, str) or not rule.strip() for rule in exclusion_rules
    ):
        raise ResourcePackError("Shader exclusion rules must be non-empty strings.")
    normalized_rules = tuple(rule.strip().casefold() for rule in exclusion_rules)
    try:
        with zipfile.ZipFile(candidate) as archive:
            members = archive.infolist()
            files: set[str] = set()
            for member in members:
                member_path = _safe_member_path(member)
                if not member.is_dir():
                    files.add(member_path.as_posix())
            bad_member = archive.testzip()
            if bad_member:
                raise ResourcePackError(
                    f"Resource-pack ZIP failed its CRC check at '{bad_member}'."
                )
            root = _pack_root(files)
            metadata_name = f"{root}pack.mcmeta" if root is not None else "pack.mcmeta"
            pack_data = None
            if metadata_name in files:
                try:
                    pack_data = json.loads(
                        archive.read(metadata_name).decode("utf-8-sig")
                    )
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ResourcePackError(f"Invalid pack.mcmeta: {exc}") from exc
            shader_reason = _shader_reason(
                candidate,
                files,
                pack_data if isinstance(pack_data, dict) else None,
                normalized_rules,
                root is not None,
            )
            size_bytes = candidate.stat().st_size
            sha1 = _sha1_file(candidate)
            if shader_reason:
                return ResourcePackInfo(
                    candidate.resolve(),
                    candidate.name,
                    False,
                    True,
                    size_bytes,
                    sha1,
                    None,
                    "",
                    shader_reason,
                )
            if root is None:
                raise ResourcePackError(
                    "ZIP is not a resource pack: expected pack.mcmeta and an assets/ directory at the archive root."
                )
            pack = pack_data.get("pack") if isinstance(pack_data, dict) else None
            pack_format = pack.get("pack_format") if isinstance(pack, dict) else None
            if (
                not isinstance(pack_format, int)
                or isinstance(pack_format, bool)
                or pack_format < 1
            ):
                raise ResourcePackError(
                    "pack.mcmeta must contain a positive integer pack.pack_format."
                )
            description = str(pack.get("description", ""))
            return ResourcePackInfo(
                candidate.resolve(),
                candidate.name,
                True,
                False,
                size_bytes,
                sha1,
                pack_format,
                description,
            )
    except ResourcePackError:
        raise
    except (zipfile.BadZipFile, EOFError, OSError) as exc:
        raise ResourcePackError(
            f"Invalid or incomplete resource-pack ZIP '{candidate}': {exc}"
        ) from exc


def _read_report(library: Path) -> dict:
    report_path = library / RESOURCE_PACK_REPORT
    if not report_path.exists():
        return {"events": []}
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ResourcePackError(
            f"Could not read resource-pack report '{report_path}': {exc}"
        ) from exc
    if (
        not isinstance(report, dict)
        or not isinstance(report.get("events"), list)
        or any(not isinstance(event, dict) for event in report["events"])
    ):
        raise ResourcePackError(
            f"Resource-pack report has an invalid structure: {report_path}"
        )
    return report


def read_resource_pack_report(library: str | Path) -> dict:
    library_path = Path(library).expanduser()
    if not library_path.exists():
        return {"events": []}
    if library_path.is_symlink() or not library_path.is_dir():
        raise ResourcePackError(
            f"Resource-pack library is not a regular directory: {library_path}"
        )
    return _read_report(library_path)


def _record_event(library: Path, event: dict) -> None:
    library.mkdir(parents=True, exist_ok=True)
    report_path = library / RESOURCE_PACK_REPORT
    if report_path.is_symlink():
        raise ResourcePackError(
            f"Refusing to write through a symbolic link: {report_path}"
        )
    report = _read_report(library)
    report["events"].append(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **event,
        }
    )
    temporary = library / f".{RESOURCE_PACK_REPORT}.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(temporary, report_path)
    finally:
        temporary.unlink(missing_ok=True)


def install_resource_pack(
    source: str | Path,
    library: str | Path,
    exclusion_rules: list[str] | tuple[str, ...] = (),
    replace_filename: str | None = None,
    overwrite_confirmed: bool = False,
    install_filename: str | None = None,
) -> ResourcePackInstallResult:
    source_path = Path(source).expanduser()
    library_path = Path(library).expanduser()
    try:
        info = inspect_resource_pack(source_path, exclusion_rules)
    except ResourcePackError as exc:
        _record_event(
            library_path,
            {
                "filename": source_path.name,
                "status": "rejected",
                "reason": str(exc),
            },
        )
        raise
    if info.is_shader_pack:
        _record_event(
            library_path,
            {
                "filename": info.filename,
                "status": "shader_excluded",
                "sha1": info.sha1,
                "reason": info.reason,
            },
        )
        raise ShaderPackError(info.reason)

    library_path.mkdir(parents=True, exist_ok=True)
    target_filename = replace_filename or install_filename or source_path.name
    if (
        not target_filename
        or Path(target_filename).name != target_filename
        or Path(target_filename).suffix.casefold() != ".zip"
    ):
        raise ResourcePackError(
            "The installed resource-pack filename must be a ZIP basename."
        )
    for existing in library_path.glob("*.zip"):
        if existing.is_symlink() or not existing.is_file():
            continue
        if _sha1_file(existing) == info.sha1:
            existing_info = inspect_resource_pack(existing, exclusion_rules)
            _record_event(
                library_path,
                {
                    "filename": existing.name,
                    "status": "duplicate",
                    "sha1": info.sha1,
                    "reason": f"Identical resource pack is already installed as '{existing.name}'.",
                },
            )
            return ResourcePackInstallResult(existing_info, "duplicate")

    target = library_path / target_filename
    if target.is_symlink():
        raise ResourcePackError(f"Refusing to replace a symbolic link: {target}")
    if target.exists() and not overwrite_confirmed:
        raise FileExistsError(
            f"A different resource pack named '{target_filename}' already exists; confirm replacement first."
        )

    temporary = library_path / f".resource-pack-{uuid.uuid4().hex}.tmp"
    try:
        shutil.copy2(source_path, temporary)
        copied_sha1 = _sha1_file(temporary)
        if copied_sha1 != info.sha1:
            raise ResourcePackError(
                "Resource pack changed while it was being copied; installation was cancelled."
            )
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)

    installed = inspect_resource_pack(target, exclusion_rules)
    status = (
        "replaced"
        if target_filename == replace_filename and overwrite_confirmed
        else "installed"
    )
    _record_event(
        library_path,
        {
            "filename": installed.filename,
            "status": status,
            "size_bytes": installed.size_bytes,
            "sha1": installed.sha1,
            "pack_format": installed.pack_format,
            "reason": installed.reason
            or "Validated resource pack stored in the server's resource-pack library.",
        },
    )
    LOGGER.info(
        "Resource pack %s: %s (%s).", status, installed.filename, installed.sha1
    )
    return ResourcePackInstallResult(installed, status)


def list_resource_packs(
    library: str | Path,
    exclusion_rules: list[str] | tuple[str, ...] = (),
) -> list[ResourcePackInfo]:
    library_path = Path(library).expanduser()
    if not library_path.exists():
        return []
    if library_path.is_symlink() or not library_path.is_dir():
        raise ResourcePackError(
            f"Resource-pack library is not a regular directory: {library_path}"
        )
    results = []
    for candidate in sorted(
        library_path.iterdir(), key=lambda item: item.name.casefold()
    ):
        if (
            candidate.name == RESOURCE_PACK_REPORT
            or candidate.suffix.casefold() != ".zip"
        ):
            continue
        try:
            results.append(inspect_resource_pack(candidate, exclusion_rules))
        except ResourcePackError as exc:
            if candidate.is_symlink() or not candidate.is_file():
                results.append(
                    ResourcePackInfo(
                        candidate,
                        candidate.name,
                        False,
                        False,
                        0,
                        "",
                        None,
                        "",
                        str(exc),
                    )
                )
            else:
                results.append(
                    ResourcePackInfo(
                        candidate.resolve(),
                        candidate.name,
                        False,
                        False,
                        candidate.stat().st_size,
                        _sha1_file(candidate),
                        None,
                        "",
                        str(exc),
                    )
                )
    return results


def remove_resource_pack(library: str | Path, filename: str) -> Path:
    library_path = Path(library).expanduser().resolve()
    if Path(filename).name != filename or Path(filename).suffix.casefold() != ".zip":
        raise ResourcePackError(
            "Select a ZIP resource pack from the resource-pack library."
        )
    target = library_path / filename
    if target.is_symlink():
        raise ResourcePackError(f"Refusing to remove a symbolic link: {target}")
    if not target.is_file() or target.resolve().parent != library_path:
        raise FileNotFoundError(
            f"Resource pack is not installed in the library: {filename}"
        )
    digest = _sha1_file(target)
    target.unlink()
    _record_event(
        library_path,
        {
            "filename": filename,
            "status": "removed",
            "sha1": digest,
            "reason": "Removed from the resource-pack library at the user's request.",
        },
    )
    return target


def _validate_distribution_url(url: str) -> str:
    if not isinstance(url, str):
        raise ValueError("Resource-pack distribution URL must be a string.")
    value = url.strip()
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(
            "Resource-pack distribution URL must not contain control characters."
        )
    parsed = urlsplit(value)
    hostname = (parsed.hostname or "").casefold()
    if (
        parsed.scheme.casefold() != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError(
            "Resource-pack distribution requires a public HTTPS URL without embedded credentials."
        )
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(
        (".local", ".internal", ".localhost")
    ):
        raise ValueError(
            "Resource-pack distribution URL must use a publicly reachable host."
        )
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        if "." not in hostname:
            raise ValueError(
                "Resource-pack distribution URL must use a public DNS hostname."
            )
    else:
        if not address.is_global:
            raise ValueError(
                "Resource-pack distribution URL must not use a private or reserved IP address."
            )
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid resource-pack distribution URL port: {exc}") from exc
    return value


def configure_resource_pack_distribution(
    server_dir: str | Path,
    enabled: bool,
    url: str = "",
    resource_pack_path: str | Path | None = None,
    exclusion_rules: list[str] | tuple[str, ...] = (),
) -> dict:
    if not isinstance(enabled, bool):
        raise ValueError("Resource-pack distribution enabled state must be a boolean.")
    server_path = Path(server_dir).expanduser()
    properties_path = server_path / "server.properties"
    if properties_path.is_symlink():
        raise ResourcePackError(
            f"Refusing to update symbolic-link server properties: {properties_path}"
        )
    if not properties_path.is_file():
        raise FileNotFoundError(f"Server properties do not exist: {properties_path}")

    distribution_url = ""
    sha1 = ""
    filename = ""
    if enabled:
        distribution_url = _validate_distribution_url(url)
        if resource_pack_path is None:
            raise ValueError(
                "Select an installed resource pack before enabling distribution."
            )
        info = inspect_resource_pack(resource_pack_path, exclusion_rules)
        if info.is_shader_pack:
            raise ShaderPackError(info.reason)
        if not info.valid_zip:
            raise ResourcePackError(
                "Selected ZIP is not a valid Minecraft resource pack."
            )
        filename = info.filename
        sha1 = info.sha1

    values = {
        "resource-pack": distribution_url,
        "resource-pack-sha1": sha1,
    }
    lines = properties_path.read_text(encoding="utf-8").splitlines()
    output = []
    written = set()
    for line in lines:
        if "=" not in line or line.lstrip().startswith("#"):
            output.append(line)
            continue
        key = line.split("=", 1)[0].strip()
        if key in values:
            if key not in written:
                output.append(f"{key}={values[key]}")
                written.add(key)
            continue
        output.append(line)
    for key, value in values.items():
        if key not in written:
            output.append(f"{key}={value}")
    properties_path.write_text("\n".join(output) + "\n", encoding="utf-8")
    return {
        "enabled": enabled,
        "url": distribution_url,
        "sha1": sha1,
        "filename": filename,
    }
