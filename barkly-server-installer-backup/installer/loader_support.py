"""Shared loader detection, metadata, installation, and dependency validation.

The compatibility engine deliberately relies on declared loader metadata. It does
not scan bytecode/class references to infer physical side compatibility.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from .forge_metadata import version_satisfies

SUPPORTED_LOADERS = {"forge", "fabric", "neoforge", "quilt"}


@dataclass(frozen=True)
class LoaderTarget:
    family: str
    version: str
    minecraft: str

    @property
    def id(self) -> str:
        return f"{self.family}-{self.version}" if self.version else self.family


def parse_loader_id(loader_id: str) -> tuple[str, str]:
    value = str(loader_id or "").strip().casefold()
    if not value:
        return "", ""
    family, sep, version = value.partition("-")
    return family, version if sep else ""


def target_from_manifest(manifest: dict) -> LoaderTarget:
    minecraft = str((manifest.get("minecraft") or {}).get("version", "")).strip()
    loaders = (manifest.get("minecraft") or {}).get("modLoaders", [])
    if not isinstance(loaders, list):
        raise ValueError("CurseForge manifest minecraft.modLoaders must be a list.")
    primary = next(
        (x for x in loaders if isinstance(x, dict) and x.get("primary")), None
    )
    primary = primary or next((x for x in loaders if isinstance(x, dict)), None)
    loader_id = str((primary or {}).get("id", "")).strip()
    family, version = parse_loader_id(loader_id)
    if not minecraft or not family:
        raise ValueError(
            "CurseForge manifest must declare Minecraft and a primary mod loader."
        )
    if family not in SUPPORTED_LOADERS:
        raise ValueError(f"Unsupported Minecraft mod loader: {loader_id}.")
    return LoaderTarget(family, version, minecraft)


def _normalise_environment(value: Any) -> str:
    value = str(value or "").strip().casefold()
    return value if value in {"client", "server", "*", "both"} else ""


def _classify_environment(environment: str) -> tuple[str, str]:
    # Fabric/Quilt's explicit environment declaration is authoritative. An
    # omitted environment means the mod is not proven client-only or server-only.
    return {
        "client": (
            "CLIENT_ONLY",
            "Loader metadata explicitly declares a client environment.",
        ),
        "server": (
            "SERVER_ONLY",
            "Loader metadata explicitly declares a server environment.",
        ),
        "*": (
            "BOTH_SIDES",
            "Loader metadata explicitly declares support for both environments.",
        ),
        "both": (
            "BOTH_SIDES",
            "Loader metadata explicitly declares support for both environments.",
        ),
    }.get(
        environment,
        (
            "UNKNOWN",
            "Loader metadata does not explicitly establish dedicated-server compatibility.",
        ),
    )


def _fabric_dependencies(data: dict, source: str) -> list[dict]:
    result = []
    for field, relation in (
        ("depends", "required"),
        ("recommends", "optional"),
        ("suggests", "optional"),
        ("breaks", "incompatible"),
        ("conflicts", "incompatible"),
    ):
        values = data.get(field, {})
        if isinstance(values, dict):
            for mod_id, version_range in values.items():
                result.append(
                    {
                        "mod_id": str(mod_id).casefold(),
                        "version_range": str(version_range),
                        "relation": relation,
                        "source": source,
                    }
                )
        elif isinstance(values, list):
            for value in values:
                if isinstance(value, dict):
                    mod_id = value.get("id", value.get("modId", ""))
                    if mod_id:
                        result.append(
                            {
                                "mod_id": str(mod_id).casefold(),
                                "version_range": str(
                                    value.get("versions", value.get("version", ""))
                                ),
                                "relation": relation,
                                "source": source,
                            }
                        )
    return result


def inspect_loader_metadata(archive: Path | bytes) -> dict:
    """Return normalized compatibility/dependency evidence for one mod JAR."""
    if isinstance(archive, bytes):
        source = archive
        archive_sha256 = __import__("hashlib").sha256(source).hexdigest()
        zf = zipfile.ZipFile(__import__("io").BytesIO(source))
    else:
        data = Path(archive).read_bytes()
        archive_sha256 = __import__("hashlib").sha256(data).hexdigest()
        zf = zipfile.ZipFile(__import__("io").BytesIO(data))
    with zf:
        names = {n.replace("\\", "/").casefold(): n for n in zf.namelist()}
        result = {
            "classification": "UNKNOWN",
            "reason": "No authoritative loader metadata established dedicated-server compatibility.",
            "loader": "unknown",
            "loader_version_requirement": "",
            "mod_ids": [],
            "mod_versions": {},
            "mod_names": [],
            "minecraft_version_requirement": "",
            "metadata_files": [],
            "declared_dependencies": [],
            "dependency_side_declarations": [],
            "entrypoints": [],
            "archive_sha256": archive_sha256,
        }
        fabric_name = names.get("fabric.mod.json")
        quilt_name = names.get("quilt.mod.json")
        if fabric_name or quilt_name:
            actual = fabric_name or quilt_name
            data = json.loads(zf.read(actual).decode("utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError(f"{actual} is not a JSON object")
            loader = "fabric" if fabric_name else "quilt"
            payload = data.get("quilt_loader", {}) if loader == "quilt" else data
            if not isinstance(payload, dict):
                payload = {}
            mod_id = str(payload.get("id", data.get("id", ""))).strip().casefold()
            version = str(payload.get("version", data.get("version", ""))).strip()
            result.update({"loader": loader, "metadata_files": [actual]})
            if mod_id:
                result["mod_ids"].append(mod_id)
                result["mod_versions"][mod_id] = version
                result["mod_names"].append(
                    str(payload.get("name", data.get("name", mod_id)))
                )
            env = _normalise_environment(
                payload.get("environment", data.get("environment", ""))
            )
            result["classification"], result["reason"] = _classify_environment(env)
            result["evidence"] = [
                {"source": actual, "detail": f"environment={env or '(unspecified)'}"}
            ]
            depends = payload.get("depends", data.get("depends", {}))
            if isinstance(depends, dict) and "minecraft" in depends:
                result["minecraft_version_requirement"] = str(depends["minecraft"])
            result["declared_dependencies"] = _fabric_dependencies(payload, actual)
            if isinstance(payload.get("entrypoints"), dict):
                result["entrypoints"].append(
                    {
                        "source": actual,
                        "kind": "entrypoints",
                        "value": payload["entrypoints"],
                    }
                )
            return result

        forge_name = names.get("meta-inf/mods.toml")
        neo_name = names.get("meta-inf/neoforge.mods.toml")
        if forge_name or neo_name:
            actual = forge_name or neo_name
            data = tomllib.loads(zf.read(actual).decode("utf-8-sig"))
            loader = "forge" if forge_name else "neoforge"
            result.update(
                {
                    "loader": loader,
                    "metadata_files": [actual],
                    "loader_version_requirement": str(data.get("loaderVersion", "")),
                }
            )
            mods = data.get("mods", [])
            dependencies = data.get("dependencies", {})
            for mod in mods if isinstance(mods, list) else []:
                if not isinstance(mod, dict):
                    continue
                mod_id = str(mod.get("modId", "")).strip().casefold()
                if not mod_id:
                    continue
                version = str(mod.get("version", "")).strip()
                result["mod_ids"].append(mod_id)
                result["mod_versions"][mod_id] = (
                    "" if version.startswith("${") else version
                )
                result["mod_names"].append(str(mod.get("displayName", mod_id)))
                entries = (
                    dependencies.get(mod_id, [])
                    if isinstance(dependencies, dict)
                    else []
                )
                for dep in entries if isinstance(entries, list) else []:
                    if not isinstance(dep, dict) or not dep.get("modId"):
                        continue
                    dep_id = str(dep["modId"]).casefold()
                    side = str(dep.get("side", "BOTH")).upper()
                    relation = (
                        "required"
                        if dep.get("mandatory", True) is not False
                        else "optional"
                    )
                    result["declared_dependencies"].append(
                        {
                            "mod_id": dep_id,
                            "version_range": str(dep.get("versionRange", "")),
                            "relation": relation,
                            "mandatory": dep.get("mandatory", True),
                            "side": side,
                            "parent_mod_id": mod_id,
                            "source": actual,
                        }
                    )
                    result["dependency_side_declarations"].append(
                        {
                            "parent_mod_id": mod_id,
                            "dependency_mod_id": dep_id,
                            "side": side,
                            "mandatory": dep.get("mandatory", True),
                        }
                    )
                    if dep_id == "minecraft":
                        result["minecraft_version_requirement"] = str(
                            dep.get("versionRange", "")
                        )
            result["evidence"] = [
                {
                    "source": actual,
                    "detail": "Loader metadata identifies the mod and loader; dependency side declarations are recorded separately.",
                }
            ]
            return result
        return result


def dependency_required_on_server(dependency: dict) -> bool:
    if str(dependency.get("relation", "required")).casefold() != "required":
        return False
    side = str(dependency.get("side", "BOTH")).upper()
    return side != "CLIENT"


def loader_archive_matches_target(
    details: dict, target: LoaderTarget
) -> tuple[bool, str]:
    loader = str(details.get("loader", "unknown")).casefold()
    if loader not in {target.family, "unknown"}:
        return (
            False,
            f"Mod loader mismatch: archive declares {loader}, target is {target.family}.",
        )
    requirement = str(details.get("minecraft_version_requirement", "")).strip()
    if requirement:
        match = version_satisfies(target.minecraft, requirement)
        if match is False:
            return (
                False,
                f"Minecraft version requirement {requirement!r} does not match target {target.minecraft}.",
            )
    return True, ""


def _download(url: str, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, stream=True, timeout=90) as response:
        response.raise_for_status()
        with target.open("wb") as output:
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    output.write(chunk)
    return target


def install_loader_server(server_dir: Path, target: LoaderTarget, java: str) -> Path:
    """Install a dedicated server launcher for the manifest's loader."""
    server_dir.mkdir(parents=True, exist_ok=True)
    if target.family == "forge":
        raise ValueError(
            "Forge installation is handled by the existing Forge installer path."
        )
    if target.family == "neoforge":
        installer = server_dir / f"neoforge-{target.version}-installer.jar"
        url = f"https://maven.neoforged.net/releases/net/neoforged/neoforge/{target.version}/neoforge-{target.version}-installer.jar"
        _download(url, installer)
        result = subprocess.run(
            [java, "-jar", str(installer), "--installServer"],
            cwd=server_dir,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "NeoForge installation failed:\n" + result.stdout + result.stderr
            )
        return server_dir
    if target.family in {"fabric", "quilt"}:
        base = (
            "https://meta.fabricmc.net/v2"
            if target.family == "fabric"
            else "https://meta.quiltmc.org/v3"
        )
        installer_versions_url = f"{base}/versions/installer"
        versions = requests.get(installer_versions_url, timeout=30).json()
        if not isinstance(versions, list) or not versions:
            raise RuntimeError(
                f"Could not discover a {target.family} server installer version."
            )
        stable = next(
            (v for v in versions if isinstance(v, dict) and v.get("stable")),
            versions[0],
        )
        installer_version = str(stable.get("version", ""))
        if not installer_version:
            raise RuntimeError(
                f"{target.family} installer metadata did not contain a version."
            )
        url = f"{base}/versions/loader/{target.minecraft}/{target.version}/{installer_version}/server/jar"
        launcher = server_dir / f"{target.family}-server-launch.jar"
        _download(url, launcher)
        return server_dir
    raise ValueError(f"Unsupported loader: {target.family}")
