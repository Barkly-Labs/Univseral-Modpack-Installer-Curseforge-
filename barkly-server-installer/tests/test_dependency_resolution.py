import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from installer.forge_metadata import (
    build_provider_index,
    read_mod_metadata,
    validate_mod_dependencies,
    version_satisfies,
)
from installer.java_manager import recommended_java_version
from installer.server_controller import (
    build_server_command,
    classify_startup_output,
    validate_server_startup,
)
from installer.server_installer import (
    MissingModDownloads,
    _commit_mod_file,
    _embedded_jarjar_providers_for_project,
    _find_installed_mod_provider,
    _configure_java_memory,
    install_curseforge_server_pack,
    resolve_curseforge_mods,
    resolve_missing_forge_dependencies,
)
from unittest.mock import patch


def mod_jar_bytes():
    import io

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        archive.writestr("example/Mod.class", b"\xca\xfe\xba\xbe")
    return output.getvalue()


def forge_mod_jar_bytes(mod_id, declared_dependencies, version="1.0"):
    import io

    metadata = [
        'modLoader="javafml"',
        'loaderVersion="[47,)"',
        'license="MIT"',
        "[[mods]]",
        f"modId={json.dumps(mod_id)}",
        f"version={json.dumps(version)}",
    ]
    for dependency in declared_dependencies:
        metadata.extend(
            [
                f"[[dependencies.{mod_id}]]",
                f"modId={json.dumps(dependency['modId'])}",
                f"mandatory={'true' if dependency.get('mandatory', True) else 'false'}",
                f"versionRange={json.dumps(dependency.get('versionRange', '[1.0,)'))}",
                f"side={json.dumps(dependency.get('side', 'BOTH'))}",
            ]
        )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        archive.writestr("META-INF/mods.toml", "\n".join(metadata))
    return output.getvalue()


def jarjar_mod_jar_bytes(
    mod_id,
    declared_dependencies,
    embedded_mod_id="mixinextras",
    embedded_version="0.4.1",
    embedded_range="[0.4.1,0.5.0)",
    group="io.github.llamalad7",
    artifact="mixinextras-common",
    version="1.0",
):
    import io

    nested = forge_mod_jar_bytes(embedded_mod_id, [], version=embedded_version)
    metadata = [
        'modLoader="javafml"',
        'loaderVersion="[47,)"',
        'license="MIT"',
        "[[mods]]",
        f"modId={json.dumps(mod_id)}",
        f"version={json.dumps(version)}",
    ]
    for dependency in declared_dependencies:
        metadata.extend(
            [
                f"[[dependencies.{mod_id}]]",
                f"modId={json.dumps(dependency['modId'])}",
                f"mandatory={'true' if dependency.get('mandatory', True) else 'false'}",
                f"versionRange={json.dumps(dependency.get('versionRange', '[1.0,)'))}",
                f"side={json.dumps(dependency.get('side', 'BOTH'))}",
            ]
        )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("META-INF/mods.toml", "\n".join(metadata))
        archive.writestr("META-INF/jarjar/mixinextras.jar", nested)
        archive.writestr(
            "META-INF/jarjar/metadata.json",
            json.dumps(
                {
                    "jars": [
                        {
                            "identifier": {
                                "group": group,
                                "artifact": artifact,
                            },
                            "version": {
                                "range": embedded_range,
                                "artifactVersion": embedded_version,
                            },
                            "path": "META-INF/jarjar/mixinextras.jar",
                            "isObfuscated": False,
                        }
                    ],
                }
            ),
        )
    return output.getvalue()


def jarjar_library_only_mod_jar_bytes(
    mod_id,
    embedded_version,
    embedded_range,
    group="io.github.llamalad7",
    artifact="mixinextras-forge",
):
    import io

    nested = io.BytesIO()
    with zipfile.ZipFile(nested, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        archive.writestr("com/llamalad7/mixinextras/Library.class", b"\xca\xfe\xba\xbe")
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as archive:
        archive.writestr(
            "META-INF/mods.toml",
            'modLoader="javafml"\nloaderVersion="[47,)"\nlicense="MIT"\n'
            f'[[mods]]\nmodId={json.dumps(mod_id)}\nversion="1.0"\n',
        )
        archive.writestr("META-INF/jarjar/mixinextras.jar", nested.getvalue())
        archive.writestr(
            "META-INF/jarjar/metadata.json",
            json.dumps(
                {
                    "jars": [
                        {
                            "identifier": {"group": group, "artifact": artifact},
                            "version": {
                                "range": embedded_range,
                                "artifactVersion": embedded_version,
                            },
                            "path": "META-INF/jarjar/mixinextras.jar",
                            "isObfuscated": False,
                        }
                    ],
                }
            ),
        )
    return outer.getvalue()


class FakeResponse:
    def __init__(self, data=None, content=b"", status=200):
        self.status_code = status
        self.data = data or {}
        self.content = content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.data

    def iter_content(self, _chunk_size):
        yield self.content

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class DependencySession:
    def __init__(self, metadata):
        self.metadata = metadata
        self.downloads = []
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if kwargs.get("stream"):
            self.downloads.append(url)
            return FakeResponse(content=mod_jar_bytes())
        file_id = int(url.rsplit("/", 1)[-1])
        return FakeResponse({"data": self.metadata[file_id]})


class CurseForgeFileListSession:
    def __init__(
        self,
        metadata,
        project_files=None,
        filtered_files=None,
        projects=None,
        fail_file_list=False,
        download_contents=None,
    ):
        self.metadata = metadata
        self.project_files = project_files or {}
        self.filtered_files = filtered_files or {}
        self.projects = projects or {}
        self.fail_file_list = fail_file_list
        self.download_contents = download_contents or {}
        self.calls = []
        self.downloads = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if kwargs.get("stream"):
            self.downloads.append(url)
            return FakeResponse(
                content=self.download_contents.get(url, mod_jar_bytes())
            )
        parts = url.rstrip("/").split("/")
        if parts[-1] == "files":
            if self.fail_file_list:
                raise ValueError("simulated CurseForge file-list failure")
            project_id = int(parts[-2])
            params = kwargs.get("params", {})
            files = (
                self.filtered_files.get(project_id, [])
                if "gameVersion" in params or "modLoaderType" in params
                else self.project_files.get(project_id, [])
            )
            index = params.get("index", 0)
            page_size = params.get("pageSize", 50)
            page = files[index : index + page_size]
            return FakeResponse(
                {
                    "data": page,
                    "pagination": {
                        "index": index,
                        "pageSize": page_size,
                        "totalCount": len(files),
                    },
                }
            )
        if len(parts) >= 2 and parts[-2] == "files":
            file_id = int(parts[-1])
            return FakeResponse({"data": self.metadata[file_id]})
        project_id = int(parts[-1])
        return FakeResponse({"data": self.projects.get(project_id, {})})


class ForgeDependencyDiscoverySession:
    def __init__(self, projects, files, downloads):
        self.projects = projects
        self.files = files
        self.download_contents = downloads
        self.calls = []
        self.downloads = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if kwargs.get("stream"):
            self.downloads.append(url)
            return FakeResponse(content=self.download_contents[url])
        parts = url.rstrip("/").split("/")
        if parts[-1] == "search":
            mod_id = kwargs.get("params", {}).get("searchFilter", "").casefold()
            return FakeResponse(
                {
                    "data": self.projects.get(mod_id, []),
                    "pagination": {"totalCount": len(self.projects.get(mod_id, []))},
                }
            )
        if parts[-1] == "files":
            project_id = int(parts[-2])
            records = self.files.get(project_id, {})
            return FakeResponse(
                {
                    "data": records.get("listing", []),
                    "pagination": {
                        "totalCount": len(records.get("listing", [])),
                    },
                }
            )
        if len(parts) >= 2 and parts[-2] == "files":
            file_id = int(parts[-1])
            for records in self.files.values():
                if file_id in records.get("metadata", {}):
                    return FakeResponse(
                        {
                            "data": records["metadata"][file_id],
                        }
                    )
            return FakeResponse({"data": None}, status=404)
        project_id = int(parts[-1])
        project = next(
            (
                project
                for projects in self.projects.values()
                for project in projects
                if project.get("id") == project_id
            ),
            {"id": project_id, "name": str(project_id)},
        )
        return FakeResponse({"data": project})


def curseforge_file(filename, **metadata):
    return {
        "fileName": filename,
        "downloadUrl": f"https://cdn.example/{filename}",
        "serverSide": "required",
        **metadata,
    }


def manifest(files):
    return {
        "minecraft": {
            "version": "1.20.1",
            "modLoaders": [{"id": "forge-47.4.28", "primary": True}],
        },
        "files": files,
    }


def jarjar_project_library_jar_bytes(
    parent_mod_id="estrogen",
    artifact="botarium-forge",
    embedded_version="2.3.4",
    embedded_range="[2.3.4,2.4.0)",
    group="com.teamresourceful",
):
    import io

    nested = io.BytesIO()
    with zipfile.ZipFile(nested, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        archive.writestr(
            "com/teamresourceful/botarium/Library.class", b"\xca\xfe\xba\xbe"
        )
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as archive:
        archive.writestr(
            "META-INF/mods.toml",
            'modLoader="javafml"\nloaderVersion="[47,)"\nlicense="MIT"\n'
            f'[[mods]]\nmodId={json.dumps(parent_mod_id)}\nversion="5.0.8"\n',
        )
        archive.writestr("META-INF/jarjar/botarium.jar", nested.getvalue())
        archive.writestr(
            "META-INF/jarjar/metadata.json",
            json.dumps(
                {
                    "jars": [
                        {
                            "identifier": {"group": group, "artifact": artifact},
                            "version": {
                                "range": embedded_range,
                                "artifactVersion": embedded_version,
                            },
                            "path": "META-INF/jarjar/botarium.jar",
                            "isObfuscated": False,
                        }
                    ],
                }
            ),
        )
    return outer.getvalue()


class DependencyResolutionTests(unittest.TestCase):
    def test_embedded_botarium_from_estrogen_satisfies_compatible_required_dependency(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "estrogen-5.0.8_1.20.1-forge.jar").write_bytes(
                jarjar_project_library_jar_bytes()
            )
            matched, rejected = _embedded_jarjar_providers_for_project(
                mods,
                {"slug": "botarium", "name": "Botarium"},
                {"modId": 704113, "fileId": 5486070, "name": "Botarium"},
                "Botarium",
                ["[2.3.4,2.4.0)"],
            )
        self.assertFalse(rejected)
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["provider_file"], "estrogen-5.0.8_1.20.1-forge.jar")
        self.assertEqual(matched[0]["provider_version"], "2.3.4")
        self.assertEqual(matched[0]["provider_type"], "embedded")

    def test_provider_index_keeps_embedded_library_separate_from_mod_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "estrogen.jar").write_bytes(jarjar_project_library_jar_bytes())
            index = build_provider_index(mods)
        self.assertIn("estrogen", index["standalone_mods"])
        self.assertNotIn("botarium", index["mods"])
        self.assertEqual(len(index["jarjar_libraries"]), 1)
        self.assertEqual(index["jarjar_libraries"][0]["artifact"], "botarium-forge")

    def test_embedded_flywheel_artifact_satisfies_project_dependency(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "estrogen.jar").write_bytes(
                jarjar_project_library_jar_bytes(
                    artifact="flywheel-forge",
                    embedded_version="0.6.11",
                    embedded_range="[0.6.11,0.7)",
                    group="com.jozufozu.flywheel",
                )
            )
            matched, rejected = _embedded_jarjar_providers_for_project(
                mods,
                {"slug": "flywheel", "name": "Flywheel"},
                {"modId": 123, "name": "Flywheel"},
                "Flywheel",
                ["[0.6.11,0.7)"],
            )
        self.assertEqual(len(matched), 1)
        self.assertFalse(rejected)
        self.assertEqual(matched[0]["provider_version"], "0.6.11")

    def test_estrogen_embedded_botarium_prevents_redundant_curseforge_download(self):
        parent_name = "botarium-dependent-mod.jar"
        estrogen_name = "estrogen-5.0.8_1.20.1-forge.jar"
        parent_url = f"https://cdn.example/{parent_name}"
        estrogen_url = f"https://cdn.example/{estrogen_name}"
        session = CurseForgeFileListSession(
            {
                101: curseforge_file(
                    parent_name,
                    dependencies=[
                        {
                            "modId": 704113,
                            "fileId": 5486070,
                            "relationType": 3,
                            "name": "Botarium",
                        }
                    ],
                ),
                7531004: curseforge_file(estrogen_name),
            },
            projects={704113: {"id": 704113, "slug": "botarium", "name": "Botarium"}},
            download_contents={
                parent_url: forge_mod_jar_bytes(
                    "parent", [{"modId": "botarium", "versionRange": "[2.3.4,2.4.0)"}]
                ),
                estrogen_url: jarjar_project_library_jar_bytes(),
            },
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest(
                    [
                        {"projectID": 1001, "fileID": 101},
                        {"projectID": 850410, "fileID": 7531004},
                    ]
                ),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
        self.assertEqual(
            {path.name for path in installed}, {parent_name, estrogen_name}
        )
        self.assertEqual(session.downloads, [parent_url, estrogen_url])
        self.assertFalse(any("/files/5486070" in url for url, _ in session.calls))
        edge = next(
            edge
            for edge in report["dependency_graph"]["edges"]
            if edge["from"] == "1001:101"
        )
        self.assertEqual(edge["resolution"], "embedded_provider_found")
        self.assertEqual(edge["provider_file"], estrogen_name)
        self.assertEqual(edge["provider_version"], "2.3.4")
        self.assertEqual(
            report["embedded_dependency_providers"][0]["status"], "satisfied"
        )

    def test_deterministic_duplicate_conflict_does_not_retry_browser_download(self):
        parent_name = "parent.jar"
        existing_name = "existing-shared.jar"
        candidate_name = "candidate.jar"
        urls = {
            parent_name: f"https://cdn.example/{parent_name}",
            existing_name: f"https://cdn.example/{existing_name}",
            candidate_name: f"https://cdn.example/{candidate_name}",
        }
        session = CurseForgeFileListSession(
            {
                101: curseforge_file(
                    parent_name,
                    dependencies=[
                        {
                            "modId": 999,
                            "fileId": 202,
                            "relationType": 3,
                            "name": "Candidate Project",
                        }
                    ],
                ),
                102: curseforge_file(existing_name),
                202: curseforge_file(candidate_name),
            },
            projects={
                999: {
                    "id": 999,
                    "slug": "candidate-project",
                    "name": "Candidate Project",
                }
            },
            download_contents={
                urls[parent_name]: forge_mod_jar_bytes(
                    "parent",
                    [
                        {
                            "modId": "unrelated_parent_dependency",
                            "versionRange": "[1.0,)",
                        }
                    ],
                ),
                urls[existing_name]: forge_mod_jar_bytes("shared", []),
                urls[candidate_name]: forge_mod_jar_bytes("shared", [], version="2.0"),
            },
        )
        browser_calls = []
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(
                        [
                            {"projectID": 1, "fileID": 101},
                            {"projectID": 2, "fileID": 102},
                        ]
                    ),
                    Path(temp) / "mods",
                    "test-key",
                    session=session,
                    verified_file_pages={
                        "999:202": "https://www.curseforge.com/minecraft/mc-mods/candidate-project/files/202"
                    },
                    manual_download_callback=lambda *args: browser_calls.append(args),
                    filter_report=report,
                )
        self.assertEqual(browser_calls, [])
        self.assertEqual(
            session.downloads,
            [urls[parent_name], urls[existing_name], urls[candidate_name]],
        )
        self.assertTrue(report["installation_conflicts"])
        conflict = report["installation_conflicts"][0]
        self.assertEqual(conflict["archive_integrity"], "verified")
        self.assertTrue(conflict["retry_suppressed"])

    def test_incompatible_estrogen_embedded_botarium_keeps_parent_unresolved(self):
        parent_name = "botarium-dependent-mod.jar"
        estrogen_name = "estrogen-5.0.8_1.20.1-forge.jar"
        parent_url = f"https://cdn.example/{parent_name}"
        estrogen_url = f"https://cdn.example/{estrogen_name}"
        session = CurseForgeFileListSession(
            {
                101: curseforge_file(
                    parent_name,
                    dependencies=[
                        {
                            "modId": 704113,
                            "fileId": 5486070,
                            "relationType": 3,
                            "name": "Botarium",
                        }
                    ],
                ),
                7531004: curseforge_file(estrogen_name),
            },
            projects={704113: {"id": 704113, "slug": "botarium", "name": "Botarium"}},
            download_contents={
                parent_url: forge_mod_jar_bytes(
                    "parent", [{"modId": "botarium", "versionRange": "[2.3.4,2.4.0)"}]
                ),
                estrogen_url: jarjar_project_library_jar_bytes(
                    embedded_version="2.3.3", embedded_range="[2.3.3,2.4.0)"
                ),
            },
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest(
                        [
                            {"projectID": 1001, "fileID": 101},
                            {"projectID": 850410, "fileID": 7531004},
                        ]
                    ),
                    Path(temp) / "mods",
                    "test-key",
                    session=session,
                    filter_report=report,
                )
        self.assertEqual(session.downloads, [parent_url, estrogen_url])
        issue = next(
            item
            for item in report["dependency_issues"]
            if item.get("project_id") == 704113
        )
        self.assertEqual(issue["status"], "version_conflict")
        self.assertIn("2.3.3", issue["detail"])

    def test_incompatible_embedded_botarium_does_not_satisfy_dependency(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "estrogen.jar").write_bytes(
                jarjar_project_library_jar_bytes(embedded_version="2.3.3")
            )
            matched, rejected = _embedded_jarjar_providers_for_project(
                mods,
                {"slug": "botarium"},
                {"modId": 704113},
                "Botarium",
                ["[2.3.4,2.4.0)"],
            )
        self.assertFalse(matched)
        self.assertEqual(len(rejected), 1)
        self.assertIn(
            "does not satisfy required range [2.3.4,2.4.0)", rejected[0]["reason"]
        )

    def test_existing_provider_scan_prevents_duplicate_dependency_download(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            mods = Path(temp_dir)
            (mods / "geckolib-forge.jar").write_bytes(
                forge_mod_jar_bytes("GeckoLib", [], version="4.8.5")
            )
            installed, providers = _find_installed_mod_provider(mods, "geckolib")
            self.assertIsNotNone(installed)
            self.assertEqual(installed["version"], "4.8.5")
            self.assertEqual(
                [item["file"] for item in providers], ["geckolib-forge.jar"]
            )
            self.assertIsNone(
                _find_installed_mod_provider(mods, "sophisticatedcore")[0]
            )

    def test_mod_ids_are_matched_case_insensitively(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            mods = Path(temp_dir)
            (mods / "geckolib.jar").write_bytes(
                forge_mod_jar_bytes("GeckoLib", [], version="4.8.5")
            )
            (mods / "parent.jar").write_bytes(
                forge_mod_jar_bytes(
                    "ParentMod",
                    [{"modId": "geckolib", "versionRange": "[4.8.5,)"}],
                    version="1.0",
                )
            )
            installed, issues = read_mod_metadata(mods)
            self.assertIn("geckolib", installed)
            self.assertFalse(issues)
            report = validate_mod_dependencies(mods, "1.20.1", "47.4.28")
            dependency = next(
                item
                for item in report["required_dependencies"]
                if item["dependency"] == "geckolib"
            )
            self.assertEqual(dependency["status"], "satisfied")

    def test_jarjar_embedded_mod_satisfies_required_dependency_without_separate_download(
        self,
    ):
        import io

        nested = forge_mod_jar_bytes("ponder", [], version="1.0.91")
        outer = io.BytesIO()
        with zipfile.ZipFile(outer, "w") as archive:
            archive.writestr(
                "META-INF/mods.toml",
                'modLoader="javafml"\nloaderVersion="[47,)"\nlicense="MIT"\n'
                '[[mods]]\nmodId="create"\nversion="6.0.8"\n'
                '[[dependencies.create]]\nmodId="ponder"\nmandatory=true\n'
                'versionRange="[0.8,)"\nside="BOTH"\n',
            )
            archive.writestr("META-INF/jarjar/ponder.jar", nested)
            archive.writestr(
                "META-INF/jarjar/metadata.json",
                json.dumps(
                    {
                        "jars": [
                            {
                                "identifier": {
                                    "group": "net.createmod",
                                    "artifact": "Ponder-Forge",
                                },
                                "version": {
                                    "range": "[0.8,)",
                                    "artifactVersion": "1.0.91",
                                },
                                "path": "META-INF/jarjar/ponder.jar",
                                "isObfuscated": False,
                            }
                        ],
                    }
                ),
            )
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "create.jar").write_bytes(outer.getvalue())
            installed, issues = read_mod_metadata(mods)
            self.assertIn("ponder", installed)
            self.assertTrue(installed["ponder"].get("embedded"))
            self.assertEqual(installed["ponder"]["file"], "create.jar")
            report = validate_mod_dependencies(mods, "1.20.1", "47.4.28")
            self.assertFalse(report["errors"])

    def test_compatible_embedded_mixinextras_providers_can_coexist(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "fancymenu.jar").write_bytes(
                jarjar_mod_jar_bytes("fancymenu", [], version="3.11.0")
            )
            candidates = [
                ("modernfix", "modernfix.jar", 790626, 9791665, "5.28.8"),
                ("farmersdelight", "FarmersDelight.jar", 398521, 8765179, "1.3.4"),
                ("create", "create.jar", 328085, 7178761, "6.0.8"),
            ]
            for mod_id, filename, project_id, file_id, version in candidates:
                candidate = mods / f".{mod_id}.part.jar"
                candidate.write_bytes(jarjar_mod_jar_bytes(mod_id, [], version=version))
                installed = _commit_mod_file(
                    candidate, mods, filename, project_id, file_id
                )
                self.assertEqual(installed.name, filename)
            parsed, issues = read_mod_metadata(mods)
            self.assertIn("mixinextras", parsed)
            self.assertFalse(issues)
            self.assertTrue(parsed["mixinextras"].get("embedded"))

    def test_incompatible_embedded_library_versions_are_reported_and_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "fancymenu.jar").write_bytes(
                jarjar_mod_jar_bytes(
                    "fancymenu",
                    [],
                    embedded_version="0.4.1",
                    embedded_range="[0.4.1,0.5.0)",
                )
            )
            candidate = mods / ".modernfix.part.jar"
            candidate.write_bytes(
                jarjar_mod_jar_bytes(
                    "modernfix",
                    [],
                    embedded_version="0.5.0",
                    embedded_range="[0.5.0,0.6.0)",
                )
            )
            parsed, issues = read_mod_metadata(mods)
            self.assertTrue(
                any(
                    issue.get("type") == "duplicate_mod_id"
                    and "mixinextras" in issue.get("detail", "")
                    for issue in issues
                )
            )
            with self.assertRaisesRegex(
                ValueError, "compatible embedded Jar-in-Jar providers"
            ):
                _commit_mod_file(candidate, mods, "modernfix.jar", 790626, 9791665)

    def test_compatible_pure_jarjar_library_versions_negotiate_without_mod_duplicates(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "fancymenu.jar").write_bytes(
                jarjar_library_only_mod_jar_bytes("fancymenu", "0.4.1", "[0.4.1,0.5.0)")
            )
            candidate = mods / ".modernfix.part.jar"
            candidate.write_bytes(
                jarjar_library_only_mod_jar_bytes("modernfix", "0.4.2", "[0.4.1,0.5.0)")
            )
            installed = _commit_mod_file(
                candidate, mods, "modernfix.jar", 790626, 9791665
            )
            self.assertEqual(installed.name, "modernfix.jar")
            parsed, issues = read_mod_metadata(mods)
        self.assertEqual(set(parsed), {"fancymenu", "modernfix"})
        self.assertFalse(issues)

    def test_incompatible_pure_jarjar_library_versions_are_not_silently_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "fancymenu.jar").write_bytes(
                jarjar_library_only_mod_jar_bytes("fancymenu", "0.4.1", "[0.4.1,0.5.0)")
            )
            candidate = mods / ".modernfix.part.jar"
            candidate.write_bytes(
                jarjar_library_only_mod_jar_bytes("modernfix", "0.5.0", "[0.5.0,0.6.0)")
            )
            parsed, issues = read_mod_metadata(mods)
            self.assertTrue(
                any(
                    issue.get("type") == "jarjar_version_conflict"
                    and issue.get("coordinate")
                    == "io.github.llamalad7:mixinextras-forge"
                    for issue in issues
                )
            )
            with self.assertRaisesRegex(ValueError, "no bundled version"):
                _commit_mod_file(candidate, mods, "modernfix.jar", 790626, 9791665)

    def test_jarjar_library_without_mod_metadata_is_not_synthesized_as_a_mod(self):
        import io

        library = io.BytesIO()
        with zipfile.ZipFile(library, "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
            archive.writestr("com/example/Library.class", b"\xca\xfe\xba\xbe")
        outer = io.BytesIO()
        with zipfile.ZipFile(outer, "w") as archive:
            archive.writestr(
                "META-INF/mods.toml",
                'modLoader="javafml"\nloaderVersion="[47,)"\nlicense="MIT"\n[[mods]]\nmodId="parent"\nversion="1.0"\n',
            )
            archive.writestr("META-INF/jarjar/mixinextras.jar", library.getvalue())
            archive.writestr(
                "META-INF/jarjar/metadata.json",
                json.dumps(
                    {
                        "jars": [
                            {
                                "identifier": {
                                    "group": "io.github.llamalad7",
                                    "artifact": "mixinextras-common",
                                },
                                "version": {
                                    "range": "[0.4.1,0.5.0)",
                                    "artifactVersion": "0.4.1",
                                },
                                "path": "META-INF/jarjar/mixinextras.jar",
                            }
                        ]
                    }
                ),
            )
        with tempfile.TemporaryDirectory() as temp:
            jar = Path(temp) / "parent.jar"
            jar.write_bytes(outer.getvalue())
            parsed, issues = read_mod_metadata(jar)
        self.assertEqual(set(parsed), {"parent"})
        self.assertFalse(issues)

    def test_duplicate_standalone_mod_ids_are_still_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes("duplicate", [], version="1.0")
            )
            candidate = mods / ".beta.part.jar"
            candidate.write_bytes(forge_mod_jar_bytes("duplicate", [], version="2.0"))
            with self.assertRaisesRegex(ValueError, "duplicate mod ID 'duplicate'"):
                _commit_mod_file(candidate, mods, "beta.jar", 2, 202)

    def test_common_storage_lib_incompatible_required_dependency_blocks_parent(self):
        parent_url = "https://cdn.example/Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar"
        parent_metadata = curseforge_file(
            "Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar",
            dependencies=[
                {
                    "modId": 1028211,
                    "fileId": 8421542,
                    "relationType": 3,
                    "name": "Common Storage Lib",
                }
            ],
        )
        dependency_metadata = curseforge_file(
            "common-storage-lib-neoforge-1.21.1-0.0.10.jar",
            gameVersions=["1.21.1", "NeoForge"],
            modLoaderType=6,
        )
        session = CurseForgeFileListSession(
            {9106214: parent_metadata, 8421542: dependency_metadata},
            download_contents={
                parent_url: forge_mod_jar_bytes(
                    "ad_astra_giselle_addon",
                    [{"modId": "common_storage_lib", "versionRange": "[0.0.1,)"}],
                )
            },
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads) as error:
                resolve_curseforge_mods(
                    manifest([{"projectID": 714958, "fileID": 9106214}]),
                    Path(temp) / "mods",
                    "test-key",
                    session=session,
                    filter_report=report,
                )
            self.assertIn("714958:9106214", str(error.exception))
            self.assertIn("project 1028211", str(error.exception))
            self.assertEqual(
                {path.name for path in (Path(temp) / "mods").glob("*.jar")},
                {"Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar"},
            )
        issue = report["dependency_issues"][0]
        self.assertEqual(issue["parent"], "714958:9106214")
        self.assertEqual(issue["project_id"], 1028211)
        self.assertEqual(issue["file_id"], 8421542)
        self.assertEqual(len(session.downloads), 1)

    def test_transitive_create_dependency_uses_embedded_library_and_resolves_other_children(
        self,
    ):
        parent_name = "dependent-addon.jar"
        create_name = "create-1.20.1-6.0.8.jar"
        flywheel_name = "flywheel-forge-1.20.1.jar"
        flywheel_api_name = "flywheel-api-forge-1.20.1.jar"
        urls = {
            name: f"https://cdn.example/{name}"
            for name in (parent_name, create_name, flywheel_name, flywheel_api_name)
        }
        parent_archive = forge_mod_jar_bytes("dependent_addon", [])
        create_archive = jarjar_mod_jar_bytes(
            "create",
            [
                {"modId": "ponder", "versionRange": "[0.8,)"},
                {"modId": "flywheel", "versionRange": "[1.0,)"},
            ],
            embedded_mod_id="ponder",
            embedded_version="1.0.91",
            embedded_range="[0.8,)",
            group="net.createmod.ponder",
            artifact="Ponder-Forge",
        )
        flywheel_archive = forge_mod_jar_bytes(
            "flywheel", [{"modId": "flywheel_api", "versionRange": "[1.0,)"}]
        )
        flywheel_api_archive = forge_mod_jar_bytes("flywheel_api", [])
        metadata = {
            7715989: curseforge_file(
                parent_name,
                dependencies=[
                    {
                        "modId": 328085,
                        "fileId": 7178761,
                        "relationType": 3,
                        "name": "Create",
                    }
                ],
            ),
            7178761: curseforge_file(
                create_name,
                dependencies=[
                    {"modId": 555, "fileId": 505, "relationType": 3, "name": "Ponder"},
                    {
                        "modId": 666,
                        "fileId": 606,
                        "relationType": 3,
                        "name": "Flywheel",
                    },
                ],
            ),
            606: curseforge_file(
                flywheel_name,
                dependencies=[
                    {
                        "modId": 777,
                        "fileId": 707,
                        "relationType": 3,
                        "name": "Flywheel API",
                    }
                ],
            ),
            707: curseforge_file(flywheel_api_name),
            505: curseforge_file("ponder.jar"),
        }
        session = CurseForgeFileListSession(
            metadata,
            projects={
                555: {"id": 555, "slug": "ponder", "name": "Ponder"},
                666: {"id": 666, "slug": "flywheel", "name": "Flywheel"},
                777: {"id": 777, "slug": "flywheel-api", "name": "Flywheel API"},
            },
            download_contents={
                urls[parent_name]: parent_archive,
                urls[create_name]: create_archive,
                urls[flywheel_name]: flywheel_archive,
                urls[flywheel_api_name]: flywheel_api_archive,
            },
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest([{"projectID": 1272015, "fileID": 7715989}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
        self.assertEqual(
            {path.name for path in installed},
            {parent_name, create_name, flywheel_name, flywheel_api_name},
        )
        self.assertEqual(
            session.downloads,
            [
                urls[parent_name],
                urls[create_name],
                urls[flywheel_name],
                urls[flywheel_api_name],
            ],
        )
        self.assertFalse(any("ponder.jar" in url for url in session.downloads))
        self.assertIn(
            "328085:7178761",
            {node["id"] for node in report["dependency_graph"]["nodes"]},
        )
        self.assertIn(
            "777:707", {node["id"] for node in report["dependency_graph"]["nodes"]}
        )

    def test_exact_manifest_pinned_create_file_is_not_upgraded_by_dependency_metadata(
        self,
    ):
        parent_name = "dependent-addon.jar"
        pinned_name = "create-1.20.1-6.0.8.jar"
        parent_url = f"https://cdn.example/{parent_name}"
        pinned_url = f"https://cdn.example/{pinned_name}"
        session = CurseForgeFileListSession(
            {
                7715989: curseforge_file(
                    parent_name,
                    dependencies=[
                        {
                            "modId": 328085,
                            "fileId": 9999999,
                            "relationType": 3,
                            "name": "Create",
                        }
                    ],
                ),
                7178761: curseforge_file(pinned_name),
            },
            download_contents={
                parent_url: forge_mod_jar_bytes("dependent_addon", []),
                pinned_url: forge_mod_jar_bytes("create", []),
            },
        )
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest(
                    [
                        {"projectID": 1272015, "fileID": 7715989},
                        {"projectID": 328085, "fileID": 7178761},
                    ]
                ),
                Path(temp) / "mods",
                "test-key",
                session=session,
            )
        self.assertEqual({path.name for path in installed}, {parent_name, pinned_name})
        self.assertEqual(session.downloads, [parent_url, pinned_url])
        self.assertFalse(any("9999999" in url for url, _ in session.calls))

    @staticmethod
    def _discovery_file(
        project_id,
        file_id,
        mod_id,
        dependencies=(),
        loader="Forge",
        version="1.0",
        minecraft_version="1.20.1",
        file_date="2026-01-01T00:00:00Z",
        filename=None,
    ):
        filename = filename or f"{mod_id}.jar"
        download_url = f"https://cdn.example/{filename}"
        metadata = {
            "id": file_id,
            "fileName": filename,
            "downloadUrl": download_url,
            "gameVersions": [minecraft_version, loader],
            "modLoaderType": 1 if loader == "Forge" else 4,
            "serverSide": "required",
            "dependencies": [],
            "fileDate": file_date,
            "releaseType": 1,
        }
        return {
            "project_id": project_id,
            "file_id": file_id,
            "metadata": metadata,
            "download_url": download_url,
            "content": forge_mod_jar_bytes(
                mod_id,
                list(dependencies),
                version=version,
            ),
        }

    @staticmethod
    def _discovery_session(files_by_mod):
        projects = {}
        files = {}
        downloads = {}
        for mod_id, record in files_by_mod.items():
            records = record if isinstance(record, list) else [record]
            project_id = records[0]["project_id"]
            projects[mod_id] = [
                {
                    "id": project_id,
                    "name": mod_id,
                    "slug": mod_id,
                }
            ]
            files[project_id] = {
                "listing": [item["metadata"] for item in records],
                "metadata": {item["file_id"]: item["metadata"] for item in records},
            }
            downloads.update(
                {item["download_url"]: item["content"] for item in records}
            )
        return ForgeDependencyDiscoverySession(projects, files, downloads)

    def test_discovers_and_recursively_installs_missing_forge_dependencies(self):
        beta = self._discovery_file(
            2,
            202,
            "beta",
            [{"modId": "gamma", "versionRange": "[1.0,)"}],
        )
        gamma = self._discovery_file(3, 303, "gamma")
        session = self._discovery_session({"beta": beta, "gamma": gamma})

        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [{"modId": "beta", "versionRange": "[1.0,)"}],
                )
            )
            (mods / "delta.jar").write_bytes(
                forge_mod_jar_bytes(
                    "delta",
                    [{"modId": "beta", "versionRange": "[1.0,)"}],
                )
            )
            report = {}
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
                filter_report=report,
            )

            self.assertEqual(
                {path.name for path in mods.glob("*.jar")},
                {"alpha.jar", "delta.jar", "beta.jar", "gamma.jar"},
            )
            self.assertEqual(len(session.downloads), 2)
            self.assertEqual(set(result["discovered"]), {"beta", "gamma"})
            self.assertFalse(result["unresolved"])
            self.assertFalse(result["forge_validation"]["errors"])

    def test_discovers_multiple_missing_dependencies_in_one_validation_round(self):
        beta = self._discovery_file(2, 202, "beta")
        gamma = self._discovery_file(3, 303, "gamma")
        session = self._discovery_session({"beta": beta, "gamma": gamma})
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [
                        {"modId": "beta", "versionRange": "[1.0,)"},
                        {"modId": "gamma", "versionRange": "[1.0,)"},
                    ],
                )
            )
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
            )
            self.assertEqual(
                {path.name for path in mods.glob("*.jar")},
                {"alpha.jar", "beta.jar", "gamma.jar"},
            )
        self.assertEqual(len(session.downloads), 2)
        self.assertEqual(set(result["discovered"]), {"beta", "gamma"})
        self.assertFalse(result["unresolved"])

    def test_selects_one_version_matched_file_from_multiple_releases(self):
        older = self._discovery_file(
            2,
            201,
            "beta",
            version="1.1.0",
            file_date="2026-01-01T00:00:00Z",
            filename="beta-1.20.1-forge-1.1.0.jar",
        )
        newer = self._discovery_file(
            2,
            202,
            "beta",
            version="1.2.0",
            file_date="2026-02-01T00:00:00Z",
            filename="beta-1.20.1-forge-1.2.0.jar",
        )
        session = self._discovery_session({"beta": [older, newer]})
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [{"modId": "beta", "versionRange": "[1.1,)"}],
                )
            )
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
            )
            self.assertEqual(
                {path.name for path in mods.glob("*.jar")},
                {"alpha.jar", "beta-1.20.1-forge-1.2.0.jar"},
            )
        self.assertEqual(session.downloads, [newer["download_url"]])
        self.assertEqual(
            result["resolved_by_mod_id"]["beta"]["file_id"],
            newer["file_id"],
        )

    def test_rejects_similar_project_with_wrong_mod_id_then_uses_matching_project(self):
        ponderer_latest = self._discovery_file(
            1461949,
            9290348,
            "ponderer",
            version="1.11.0",
            filename="ponderer-1.20.1-forge-1.11.0-all.jar",
        )
        ponderer_older = self._discovery_file(
            1461949,
            8293535,
            "ponderer",
            version="1.10.4",
            file_date="2025-12-01T00:00:00Z",
            filename="ponderer-1.20.1-forge-1.10.4-all.jar",
        )
        ponder = self._discovery_file(
            555,
            777,
            "ponder",
            version="1.0.0",
            filename="ponder-forge-1.20.1-1.0.0.jar",
        )
        projects = {
            "ponder": [
                {
                    "id": 1461949,
                    "name": "Ponderer",
                    "slug": "ponderer",
                    "downloadCount": 1000,
                },
                {
                    "id": 555,
                    "name": "Ponder Forge",
                    "slug": "ponder-forge",
                    "downloadCount": 1,
                },
            ],
        }
        files = {
            1461949: {
                "listing": [ponderer_latest["metadata"], ponderer_older["metadata"]],
                "metadata": {
                    ponderer_latest["file_id"]: ponderer_latest["metadata"],
                    ponderer_older["file_id"]: ponderer_older["metadata"],
                },
            },
            555: {
                "listing": [ponder["metadata"]],
                "metadata": {ponder["file_id"]: ponder["metadata"]},
            },
        }
        downloads = {
            item["download_url"]: item["content"]
            for item in (ponderer_latest, ponderer_older, ponder)
        }
        session = ForgeDependencyDiscoverySession(projects, files, downloads)

        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "create.jar").write_bytes(
                forge_mod_jar_bytes(
                    "create",
                    [{"modId": "ponder", "versionRange": "[0.8,)"}],
                )
            )
            with self.assertLogs("barkly", level="WARNING") as captured:
                result = resolve_missing_forge_dependencies(
                    mods,
                    "1.20.1",
                    "47.4.28",
                    "test-key",
                    session=session,
                )
            self.assertEqual(
                {path.name for path in mods.glob("*.jar")},
                {"create.jar", "ponder-forge-1.20.1-1.0.0.jar"},
            )
        self.assertEqual(
            session.downloads,
            [ponderer_latest["download_url"], ponder["download_url"]],
        )
        self.assertIn("actual_mod_ids=['ponderer']", "\n".join(captured.output))
        self.assertEqual(
            result["resolved_by_mod_id"]["ponder"]["project_id"],
            555,
        )
        self.assertFalse(result["unresolved"])

    def test_optional_forge_dependency_does_not_trigger_download(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [
                        {
                            "modId": "optional_lib",
                            "mandatory": False,
                            "versionRange": "[1.0,)",
                        }
                    ],
                )
            )
            session = self._discovery_session({})
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
            )
        self.assertEqual(result["skipped_optional"], 1)
        self.assertFalse(session.downloads)
        self.assertFalse(result["unresolved"])

    def test_existing_compatible_dependency_is_not_searched_or_downloaded_again(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [{"modId": "beta", "versionRange": "[1.0,)"}],
                )
            )
            (mods / "beta.jar").write_bytes(
                forge_mod_jar_bytes("beta", [], version="1.2.0")
            )
            session = self._discovery_session({})
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
            )
        self.assertIn("beta", result["already_installed"])
        self.assertEqual(
            result["resolved_by_mod_id"]["beta"]["version"],
            "1.2.0",
        )
        self.assertFalse(session.calls)
        self.assertFalse(result["unresolved"])

    def test_manifest_selected_dependency_file_wins_before_newer_curseforge_file_lookup(
        self,
    ):
        parent_name = "parent-mod-1.20.1.jar"
        gecko_name = "geckolib-forge-1.20.1-4.8.5.jar"
        parent_url = f"https://cdn.example/{parent_name}"
        gecko_url = f"https://cdn.example/{gecko_name}"
        parent_archive = forge_mod_jar_bytes(
            "parent_mod",
            [{"modId": "geckolib", "versionRange": "[4.8.6,)"}],
        )
        gecko_archive = forge_mod_jar_bytes("geckolib", [], version="4.8.5")
        session = CurseForgeFileListSession(
            {
                9307053: curseforge_file(
                    parent_name,
                    dependencies=[{"modId": 388172, "relationType": 3}],
                ),
                9730442: curseforge_file(gecko_name),
            },
            download_contents={
                parent_url: parent_archive,
                gecko_url: gecko_archive,
            },
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertLogs("barkly", level="INFO") as logs:
                installed = resolve_curseforge_mods(
                    manifest(
                        [
                            {"projectID": 1600514, "fileID": 9307053},
                            {"projectID": 388172, "fileID": 9730442},
                        ]
                    ),
                    Path(temp) / "mods",
                    "test-key",
                    session=session,
                    filter_report=report,
                )
        self.assertEqual(
            {path.name for path in installed},
            {parent_name, gecko_name},
        )
        self.assertEqual(
            session.downloads,
            [parent_url, gecko_url],
            "The manifest-pinned GeckoLib 4.8.5 must be reused; file 9842853 must never download.",
        )
        self.assertFalse(
            any("/mods/388172/files/9842853" in url for url, _ in session.calls)
        )
        self.assertTrue(
            any(
                "selected in the manifest as file 9730442" in line
                for line in logs.output
            )
        )

    def test_commit_replaces_only_explicitly_authorized_dependency_provider(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            mods.mkdir()
            (mods / "geckolib-old.jar").write_bytes(
                forge_mod_jar_bytes("geckolib", [], version="4.8.5")
            )
            (mods / "unrelated.jar").write_bytes(
                forge_mod_jar_bytes("unrelated", [], version="1.0")
            )
            candidate = root / "geckolib-new.jar"
            candidate.write_bytes(forge_mod_jar_bytes("geckolib", [], version="4.8.6"))
            installed = _commit_mod_file(
                candidate,
                mods,
                "geckolib-new.jar",
                388172,
                9842853,
                replace_mod_ids={"geckolib"},
            )
            self.assertTrue(installed.is_file())
            self.assertEqual(
                {path.name for path in mods.glob("*.jar")},
                {"geckolib-new.jar", "unrelated.jar"},
            )

    def test_commit_rejects_a_second_installed_version_of_the_same_mod_id(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            mods.mkdir()
            (mods / "beta-old.jar").write_bytes(
                forge_mod_jar_bytes("beta", [], version="1.0")
            )
            candidate = root / "beta-new.jar"
            candidate.write_bytes(forge_mod_jar_bytes("beta", [], version="2.0"))
            with self.assertRaisesRegex(ValueError, "duplicate mod ID 'beta'"):
                _commit_mod_file(
                    candidate,
                    mods,
                    "beta-new.jar",
                    2,
                    202,
                )
            self.assertEqual(
                {path.name for path in mods.glob("*.jar")},
                {"beta-old.jar"},
            )

    def test_strict_manifest_mode_never_searches_unlisted_curseforge_projects(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "parent.jar").write_bytes(
                forge_mod_jar_bytes(
                    "parent",
                    [{"modId": "not_in_manifest_graph", "versionRange": "[1.0,)"}],
                )
            )
            with patch(
                "installer.server_installer._forge_dependency_candidates",
                side_effect=AssertionError("strict mode must not search CurseForge"),
            ):
                result = resolve_missing_forge_dependencies(
                    mods,
                    "1.20.1",
                    "47.4.28",
                    "test-key",
                    strict_manifest_dependencies=True,
                )
            self.assertEqual(result["discovered"], [])
            self.assertEqual(result["successfully_downloaded"], [])
            policy_unresolved = [
                item
                for item in result["unresolved"]
                if item.get("status") == "not_in_manifest_dependency_graph"
            ]
            self.assertEqual(len(policy_unresolved), 1)
            self.assertTrue((mods / "parent.jar").is_file())

    def test_rejects_dependency_files_for_an_incompatible_loader(self):
        beta = self._discovery_file(2, 202, "beta", loader="Fabric")
        session = self._discovery_session({"beta": beta})
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [{"modId": "beta", "versionRange": "[1.0,)"}],
                )
            )
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
            )
            self.assertEqual({path.name for path in mods.glob("*.jar")}, {"alpha.jar"})
        self.assertTrue(result["unresolved"])
        self.assertFalse(session.downloads)

    def test_rejects_dependency_files_for_an_incompatible_minecraft_version(self):
        beta = self._discovery_file(
            2,
            202,
            "beta",
            minecraft_version="1.21.1",
        )
        session = self._discovery_session({"beta": beta})
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [{"modId": "beta", "versionRange": "[1.0,)"}],
                )
            )
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
            )
            self.assertEqual({path.name for path in mods.glob("*.jar")}, {"alpha.jar"})
        self.assertTrue(result["unresolved"])
        self.assertFalse(session.downloads)

    def test_existing_incompatible_pack_mod_is_preserved_without_search_or_download(
        self,
    ):
        beta = self._discovery_file(2, 202, "beta", version="2.1")
        session = self._discovery_session({"beta": beta})
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [{"modId": "beta", "versionRange": "[2.0,3.0)"}],
                )
            )
            original_beta = mods / "beta.jar"
            original_beta.write_bytes(forge_mod_jar_bytes("beta", [], version="1.0"))
            original_bytes = original_beta.read_bytes()
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
            )
            self.assertEqual(original_beta.read_bytes(), original_bytes)
            self.assertEqual(
                {path.name for path in mods.glob("*.jar")},
                {"alpha.jar", "beta.jar"},
            )
        self.assertFalse(result["unresolved"])
        self.assertIn(
            "manifest_pinned_version_preserved",
            {item.get("status") for item in result["warnings"]},
        )
        self.assertFalse(result["forge_validation"]["errors"])
        self.assertFalse(session.calls)
        self.assertFalse(session.downloads)

    def test_case_insensitive_existing_mod_is_preserved_without_curseforge_lookup(self):
        session = self._discovery_session({})
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "parent.jar").write_bytes(
                forge_mod_jar_bytes(
                    "parent",
                    [{"modId": "geckolib", "versionRange": "[4.8.6,)"}],
                )
            )
            original = mods / "GeckoLib.jar"
            original.write_bytes(forge_mod_jar_bytes("GeckoLib", [], version="4.8.5"))
            original_bytes = original.read_bytes()
            result = resolve_missing_forge_dependencies(
                mods, "1.20.1", "47.4.28", "test-key", session=session
            )
            self.assertEqual(original.read_bytes(), original_bytes)
            self.assertEqual(
                {p.name for p in mods.glob("*.jar")}, {"parent.jar", "GeckoLib.jar"}
            )
        self.assertFalse(session.calls)
        self.assertFalse(session.downloads)
        self.assertFalse(result["unresolved"])
        self.assertFalse(result["forge_validation"]["errors"])
        self.assertIn(
            "manifest_pinned_version_preserved",
            {item.get("status") for item in result["warnings"]},
        )

    def test_replaces_installed_dependency_when_version_range_is_not_satisfied(self):
        beta = self._discovery_file(2, 202, "beta", version="2.1")
        session = self._discovery_session({"beta": beta})
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [{"modId": "beta", "versionRange": "[2.0,3.0)"}],
                )
            )
            (mods / "beta.jar").write_bytes(
                forge_mod_jar_bytes("beta", [], version="1.0")
            )
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
                preserve_existing_mods=False,
            )
            self.assertFalse(result["unresolved"])
            self.assertFalse(result["forge_validation"]["errors"])
            self.assertEqual(
                result["forge_validation"]["required_dependencies"][0][
                    "installed_version"
                ],
                "2.1",
            )
            self.assertIn("beta.jar", {path.name for path in mods.glob("*.jar")})
        self.assertEqual(len(session.downloads), 1)

    def test_replaces_all_single_mod_jars_when_duplicate_providers_exist(self):
        beta = self._discovery_file(2, 202, "beta", version="2.1")
        session = self._discovery_session({"beta": beta})
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [{"modId": "beta", "versionRange": "[2.0,3.0)"}],
                )
            )
            (mods / "beta-pinned.jar").write_bytes(
                forge_mod_jar_bytes("beta", [], version="1.0")
            )
            (mods / "beta-extra-copy.jar").write_bytes(
                forge_mod_jar_bytes("beta", [], version="1.0")
            )
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
                preserve_existing_mods=False,
            )
            installed, _ = __import__(
                "installer.forge_metadata", fromlist=["read_mod_metadata"]
            ).read_mod_metadata(mods)
            self.assertEqual(installed["beta"]["version"], "2.1")
            self.assertFalse(result["unresolved"])
            self.assertFalse(result["forge_validation"]["errors"])
            beta_providers = []
            for jar in mods.glob("*.jar"):
                metadata, _ = __import__(
                    "installer.forge_metadata", fromlist=["read_mod_metadata"]
                ).read_mod_metadata(jar)
                if "beta" in metadata:
                    beta_providers.append(jar.name)
            self.assertEqual(len(beta_providers), 1)
        self.assertEqual(len(session.downloads), 1)

    def test_rejects_invalid_dependency_archive(self):
        beta = self._discovery_file(2, 202, "beta")
        beta["content"] = b"not a jar"
        session = self._discovery_session({"beta": beta})
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp) / "mods"
            mods.mkdir()
            (mods / "alpha.jar").write_bytes(
                forge_mod_jar_bytes(
                    "alpha",
                    [{"modId": "beta", "versionRange": "[1.0,)"}],
                )
            )
            result = resolve_missing_forge_dependencies(
                mods,
                "1.20.1",
                "47.4.28",
                "test-key",
                session=session,
            )
            self.assertEqual({path.name for path in mods.glob("*.jar")}, {"alpha.jar"})
        self.assertTrue(result["unresolved"])
        self.assertTrue(result["unresolved"][0]["detail"])

    def test_recursively_installs_required_dependencies_once(self):
        session = DependencySession(
            {
                101: curseforge_file(
                    "alpha.jar",
                    dependencies=[
                        {
                            "modId": 2,
                            "fileId": 202,
                            "relationType": 3,
                        }
                    ],
                ),
                202: curseforge_file("beta.jar"),
            }
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest([{"projectID": 1, "fileID": 101}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
            self.assertEqual(
                {path.name for path in installed},
                {"alpha.jar", "beta.jar"},
            )
            self.assertEqual(
                {path.name for path in (Path(temp) / "mods").iterdir()},
                {"alpha.jar", "beta.jar"},
            )
        self.assertEqual(len(session.downloads), 2)
        self.assertEqual(
            report["dependency_graph"]["edges"],
            [
                {
                    "from": "1:101",
                    "to": "2:202",
                    "relation": "required",
                }
            ],
        )
        self.assertEqual(
            {node["id"] for node in report["dependency_graph"]["nodes"]},
            {"1:101", "2:202"},
        )

    def test_optional_dependencies_are_reported_but_not_installed(self):
        session = DependencySession(
            {
                101: curseforge_file(
                    "alpha.jar",
                    dependencies=[
                        {
                            "modId": 2,
                            "fileId": 202,
                            "relationType": 2,
                        }
                    ],
                ),
                202: curseforge_file("optional.jar"),
            }
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest([{"projectID": 1, "fileID": 101}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
        self.assertEqual([path.name for path in installed], ["alpha.jar"])
        self.assertEqual(len(session.downloads), 1)
        self.assertEqual(
            report["optional_dependencies"][0]["status"],
            "not_installed_unless_in_manifest",
        )

    def test_required_dependency_cycle_is_detected_without_duplicate_downloads(self):
        session = DependencySession(
            {
                101: curseforge_file(
                    "alpha.jar",
                    dependencies=[
                        {
                            "modId": 2,
                            "fileId": 202,
                            "relationType": 3,
                        }
                    ],
                ),
                202: curseforge_file(
                    "beta.jar",
                    dependencies=[
                        {
                            "modId": 1,
                            "fileId": 101,
                            "relationType": 3,
                        }
                    ],
                ),
            }
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest([{"projectID": 1, "fileID": 101}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
        self.assertEqual(len(installed), 2)
        self.assertEqual(len(session.downloads), 2)
        self.assertTrue(report["dependency_graph"]["cycles"])

    def test_shared_dependency_is_installed_once_for_multiple_server_mods(self):
        dependency = {
            "modId": 3,
            "fileId": 303,
            "relationType": 3,
        }
        session = DependencySession(
            {
                101: curseforge_file("alpha.jar", dependencies=[dependency]),
                202: curseforge_file("gamma.jar", dependencies=[dependency]),
                303: curseforge_file("shared.jar"),
            }
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest(
                    [
                        {"projectID": 1, "fileID": 101},
                        {"projectID": 2, "fileID": 202},
                    ]
                ),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
        self.assertEqual(len(installed), 3)
        self.assertEqual(len(session.downloads), 3)
        shared = next(
            node
            for node in report["dependency_graph"]["nodes"]
            if node["id"] == "3:303"
        )
        self.assertEqual(set(shared["required_by"]), {"1:101", "2:202"})

    def test_client_only_mod_does_not_expand_its_dependency_chain(self):
        session = DependencySession(
            {
                101: curseforge_file(
                    "client.jar",
                    clientSide="required",
                    serverSide="unsupported",
                    dependencies=[
                        {
                            "modId": 2,
                            "fileId": 202,
                            "relationType": 3,
                        }
                    ],
                ),
                202: curseforge_file("client-helper.jar"),
            }
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest([{"projectID": 1, "fileID": 101}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
        self.assertEqual(installed, [])
        self.assertEqual(session.downloads, ["https://cdn.example/client.jar"])
        self.assertEqual(
            report["dependency_graph"]["nodes"][0]["status"], "skipped_client_only"
        )
        self.assertTrue(report["mod_compatibility_decisions"][0]["archive_sha256"])

    def test_missing_required_dependency_blocks_resolution(self):
        session = DependencySession(
            {
                101: curseforge_file(
                    "alpha.jar",
                    dependencies=[
                        {
                            "modId": 2,
                            "fileId": 202,
                            "relationType": 3,
                        }
                    ],
                ),
                202: {
                    "fileName": "missing.jar",
                    "downloadUrl": None,
                    "serverSide": "required",
                },
            }
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads) as error:
                resolve_curseforge_mods(
                    manifest([{"projectID": 1, "fileID": 101}]),
                    Path(temp) / "mods",
                    "test-key",
                    session=session,
                    filter_report=report,
                )
        self.assertIn("requires an unresolved dependency", str(error.exception))
        self.assertEqual(len(report["dependency_issues"]), 1)

    def test_incompatible_required_dependency_file_blocks_resolution(self):
        session = DependencySession(
            {
                101: curseforge_file(
                    "alpha.jar",
                    dependencies=[
                        {
                            "modId": 2,
                            "fileId": 202,
                            "relationType": 3,
                        }
                    ],
                ),
                202: curseforge_file(
                    "beta.jar",
                    gameVersions=["1.19.4", "Forge"],
                    modLoaderType=1,
                ),
            }
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest([{"projectID": 1, "fileID": 101}]),
                    Path(temp) / "mods",
                    "test-key",
                    session=session,
                    filter_report=report,
                )
        self.assertEqual(
            report["dependency_graph"]["nodes"][1]["status"], "incompatible"
        )
        self.assertEqual(len(session.downloads), 1)

    def test_dependency_file_search_paginates_and_normalizes_version_tags(self):
        files = [
            {
                "id": 3000 + index,
                "fileName": f"older-{index}.jar",
                "downloadUrl": f"https://cdn.example/older-{index}.jar",
                "gameVersions": ["1.20.1", "Forge"],
                "modLoaderType": 1,
                "releaseType": 1,
                "fileDate": "2024-01-01",
                "serverSide": "required",
            }
            for index in range(50)
        ]
        files.append(
            {
                "id": 3999,
                "fileName": "newest.jar",
                "downloadUrl": "https://cdn.example/newest.jar",
                "gameVersions": ["Minecraft 1.20.1", "Forge"],
                "modLoaderType": "1",
                "releaseType": 1,
                "fileDate": "2025-01-01",
                "serverSide": "required",
            }
        )
        session = CurseForgeFileListSession(
            {
                101: curseforge_file(
                    "alpha.jar",
                    dependencies=[
                        {
                            "modId": 2,
                            "relationType": 3,
                        }
                    ],
                )
            },
            project_files={2: files},
            filtered_files={2: files},
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest([{"projectID": 1, "fileID": 101}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
        self.assertEqual(
            {path.name for path in installed},
            {"alpha.jar", "newest.jar"},
        )
        file_list_calls = [
            kwargs["params"]
            for url, kwargs in session.calls
            if url.endswith("/mods/2/files")
        ]
        self.assertEqual([call["index"] for call in file_list_calls], [0, 50])
        self.assertTrue(
            all(call["gameVersion"] == "1.20.1" for call in file_list_calls)
        )
        self.assertTrue(all(call["modLoaderType"] == 1 for call in file_list_calls))

    def test_filtered_file_result_with_sparse_metadata_is_accepted(self):
        sparse_file = {
            "id": 202,
            "fileName": "dependency.jar",
            "downloadUrl": "https://cdn.example/dependency.jar",
            "serverSide": "required",
        }
        session = CurseForgeFileListSession(
            {
                101: curseforge_file(
                    "alpha.jar",
                    dependencies=[
                        {
                            "modId": 2,
                            "relationType": 3,
                        }
                    ],
                ),
            },
            project_files={2: []},
            filtered_files={2: [sparse_file]},
        )
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest([{"projectID": 1, "fileID": 101}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
            )
        self.assertEqual(
            {path.name for path in installed},
            {"alpha.jar", "dependency.jar"},
        )

    def test_incompatible_curseforge_dependency_reports_name_relation_and_versions(
        self,
    ):
        parent = curseforge_file(
            "Ad-Astra-Giselle-Addon.jar",
            dependencies=[
                {
                    "modId": 1028211,
                    "relationType": 3,
                }
            ],
        )
        common_storage_files = [
            {
                "id": 8421542,
                "fileName": "common-storage-lib-neoforge-1.21.1.jar",
                "gameVersions": ["1.21.1", "NeoForge"],
                "modLoaderType": 6,
            },
            {
                "id": 8421543,
                "fileName": "common-storage-lib-fabric-1.21.1.jar",
                "gameVersions": ["1.21.1", "Fabric"],
                "modLoaderType": 4,
            },
            {
                "id": 5866200,
                "fileName": "common-storage-lib-neoforge-1.21.jar",
                "gameVersions": ["1.21", "NeoForge"],
                "modLoaderType": 6,
            },
            {
                "id": 5866201,
                "fileName": "common-storage-lib-fabric-1.21.jar",
                "gameVersions": ["1.21", "Fabric"],
                "modLoaderType": 4,
            },
        ]
        session = CurseForgeFileListSession(
            {9106214: parent},
            project_files={1028211: common_storage_files},
            filtered_files={1028211: []},
            projects={1028211: {"name": "Common Storage Lib"}},
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads) as error:
                resolve_curseforge_mods(
                    manifest([{"projectID": 714958, "fileID": 9106214}]),
                    Path(temp) / "mods",
                    "test-key",
                    session=session,
                    filter_report=report,
                )
        message = str(error.exception)
        self.assertIn("714958:9106214", message)
        self.assertIn("Common Storage Lib", message)
        self.assertIn("project 1028211", message)
        self.assertIn("Required dependency", message)
        self.assertIn("Minecraft 1.20.1", message)
        self.assertIn("Forge", message)
        issue = report["dependency_issues"][0]
        self.assertEqual(issue["status"], "unavailable")
        self.assertEqual(issue["dependency_name"], "Common Storage Lib")
        self.assertEqual(issue["relation"], "required")
        self.assertEqual(
            issue["availability"]["minecraft_versions"],
            ["1.21", "1.21.1"],
        )
        self.assertEqual(
            issue["availability"]["modloaders"],
            ["Fabric", "NeoForge"],
        )
        self.assertEqual(
            session.downloads, ["https://cdn.example/Ad-Astra-Giselle-Addon.jar"]
        )

    def test_exact_ad_astra_giselle_file_ignores_common_storage_lib_when_toml_omits_it(
        self,
    ):
        """CurseForge's project relation must not override this exact JAR's metadata."""
        parent_url = "https://cdn.example/Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar"
        parent = curseforge_file(
            "Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar",
            dependencies=[
                {
                    "modId": 1028211,
                    "relationType": 3,
                    "name": "Common Storage Lib",
                }
            ],
        )
        # Synthetic fixture reproduces the observed selected-file metadata shape:
        # valid Forge mods.toml, with only Minecraft and Forge dependencies.
        parent_archive = forge_mod_jar_bytes(
            "ad_astra_giselle_addon",
            [
                {"modId": "minecraft", "versionRange": "[1.20.1,)"},
                {"modId": "forge", "versionRange": "[47.1.47,)"},
            ],
        )
        session = CurseForgeFileListSession(
            {9106214: parent},
            projects={
                1028211: {"name": "Common Storage Lib", "slug": "common-storage-lib"}
            },
            # If the resolver wrongly queues the project, this compatible test
            # candidate would be looked up/downloaded. Correct behavior does neither.
            project_files={
                1028211: [
                    {
                        "id": 8421542,
                        "fileName": "common-storage-lib-forge-1.20.1.jar",
                        "gameVersions": ["1.20.1", "Forge"],
                        "modLoaderType": 1,
                    }
                ]
            },
            download_contents={parent_url: parent_archive},
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest([{"projectID": 714958, "fileID": 9106214}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
        self.assertEqual(
            [path.name for path in installed],
            ["Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar"],
        )
        self.assertEqual(session.downloads, [parent_url])
        discrepancies = report["dependency_metadata_discrepancies"]
        self.assertEqual(len(discrepancies), 1)
        discrepancy = discrepancies[0]
        self.assertEqual(discrepancy["parent"], "714958:9106214")
        self.assertEqual(discrepancy["dependency_project_id"], 1028211)
        self.assertEqual(discrepancy["curseforge_metadata"]["relation"], "required")
        self.assertFalse(discrepancy["jar_metadata"]["declared_required"])
        self.assertEqual(discrepancy["status"], "ignored_not_declared_by_selected_file")
        edge = next(
            edge
            for edge in report["dependency_graph"]["edges"]
            if edge.get("from") == "714958:9106214"
            and edge.get("to", "").startswith("1028211:")
        )
        self.assertEqual(edge["resolution"], "not_required_by_selected_file")
        self.assertEqual(
            edge["sources"],
            ["curseforge_file_metadata", "jar_mods_toml", "jarjar_metadata"],
        )
        self.assertFalse(
            discrepancy["jar_metadata"]["jarjar_metadata"]["matching_provider_found"]
        )

    def test_exact_ad_astra_giselle_file_embedded_common_storage_lib_satisfies_edge(
        self,
    ):
        parent_url = "https://cdn.example/Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar"
        parent = curseforge_file(
            "Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar",
            dependencies=[
                {
                    "modId": 1028211,
                    "relationType": 3,
                    "name": "Common Storage Lib",
                }
            ],
        )
        parent_archive = jarjar_mod_jar_bytes(
            "ad_astra_giselle_addon",
            [],
            embedded_mod_id="common_storage_lib",
            embedded_version="0.0.10",
            embedded_range="[0.0.10,0.1.0)",
            group="com.example",
            artifact="common-storage-lib",
        )
        session = CurseForgeFileListSession(
            {9106214: parent},
            projects={
                1028211: {"name": "Common Storage Lib", "slug": "common-storage-lib"}
            },
            download_contents={parent_url: parent_archive},
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            installed = resolve_curseforge_mods(
                manifest([{"projectID": 714958, "fileID": 9106214}]),
                Path(temp) / "mods",
                "test-key",
                session=session,
                filter_report=report,
            )
        self.assertEqual(
            [path.name for path in installed],
            ["Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar"],
        )
        self.assertEqual(session.downloads, [parent_url])
        provider = report["embedded_dependency_providers"][0]
        self.assertEqual(provider["dependency_project_id"], 1028211)
        self.assertEqual(provider["provider_version"], "0.0.10")
        self.assertEqual(provider["provider_type"], "embedded")
        self.assertEqual(provider["status"], "satisfied")
        self.assertFalse(report.get("dependency_metadata_discrepancies"))

    def test_curseforge_relation_still_blocks_when_selected_jar_declares_dependency(
        self,
    ):
        parent_url = "https://cdn.example/Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar"
        parent = curseforge_file(
            "Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar",
            dependencies=[{"modId": 1028211, "relationType": 3}],
        )
        session = CurseForgeFileListSession(
            {9106214: parent},
            project_files={
                1028211: [
                    {
                        "id": 8421542,
                        "fileName": "common-storage-lib-neoforge-1.21.1.jar",
                        "gameVersions": ["1.21.1", "NeoForge"],
                        "modLoaderType": 6,
                    }
                ],
            },
            filtered_files={1028211: []},
            projects={
                1028211: {
                    "name": "Common Storage Lib",
                    "slug": "common-storage-lib",
                },
            },
            download_contents={
                parent_url: forge_mod_jar_bytes(
                    "ad_astra_giselle_addon",
                    [{"modId": "common_storage_lib", "versionRange": "[1.0,)"}],
                ),
            },
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest([{"projectID": 714958, "fileID": 9106214}]),
                    Path(temp) / "mods",
                    "test-key",
                    session=session,
                    filter_report=report,
                )
        self.assertEqual(report["dependency_issues"][0]["status"], "unavailable")

    def test_dependency_file_lookup_failure_is_not_reported_as_unavailable(self):
        session = CurseForgeFileListSession(
            {
                101: curseforge_file(
                    "alpha.jar",
                    dependencies=[
                        {
                            "modId": 2,
                            "relationType": 3,
                        }
                    ],
                ),
            },
            projects={2: {"name": "Dependency Project"}},
            fail_file_list=True,
        )
        report = {}
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(MissingModDownloads):
                resolve_curseforge_mods(
                    manifest([{"projectID": 1, "fileID": 101}]),
                    Path(temp) / "mods",
                    "test-key",
                    session=session,
                    filter_report=report,
                )
        issue = report["dependency_issues"][0]
        self.assertEqual(issue["status"], "lookup_failed")
        self.assertEqual(issue["dependency_name"], "Dependency Project")
        self.assertIn("file lookup failed", issue["detail"])
        self.assertNotIn("No compatible", issue["detail"])

    def test_version_ranges_accept_inclusive_and_exclusive_bounds(self):
        self.assertTrue(version_satisfies("6.0.8", "[6.0.8,6.1.0)"))
        self.assertFalse(version_satisfies("6.1.0", "[6.0.8,6.1.0)"))
        self.assertFalse(version_satisfies("1.0-rc1", "[1.0,)"))
        self.assertTrue(version_satisfies("1.0", "[1.0,)"))
        self.assertIsNone(version_satisfies("1.0", "not a range"))

    def test_forge_minecraft_intervals_for_1201_backports_are_parsed_correctly(self):
        self.assertTrue(version_satisfies("1.20.1", "[1.20,1.20.6]"))
        self.assertTrue(version_satisfies("1.20.1", "[1.20,1.20.6)"))
        self.assertTrue(version_satisfies("1.20.1", "[1.20.1,1.20.1]"))
        self.assertFalse(version_satisfies("1.20.1", "[1.20.2,1.20.6]"))
        self.assertFalse(version_satisfies("1.20.6", "[1.20,1.20.6)"))

    def test_forge_metadata_validation_reports_missing_and_incompatible_mods(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            dependency_metadata = (
                'modLoader="javafml"\n'
                'loaderVersion="[47,)"\n'
                'license="All Rights Reserved"\n'
                '[[mods]]\nmodId="alpha"\nversion="1.0"\n'
                '[[dependencies.alpha]]\nmodId="beta"\nmandatory=true\n'
                'versionRange="[2.0,3.0)"\nside="BOTH"\n'
            )
            with zipfile.ZipFile(mods / "alpha.jar", "w") as archive:
                archive.writestr("META-INF/mods.toml", dependency_metadata)
            with zipfile.ZipFile(mods / "beta.jar", "w") as archive:
                archive.writestr(
                    "META-INF/mods.toml",
                    'modLoader="javafml"\nloaderVersion="[47,)"\n'
                    'license="All Rights Reserved"\n[[mods]]\n'
                    'modId="beta"\nversion="1.0"\n',
                )

            report = validate_mod_dependencies(mods, "1.20.1", "47.4.28")

        self.assertTrue(report["errors"])
        self.assertIn("beta", report["errors"][0])
        self.assertEqual(report["required_dependencies"][0]["status"], "incompatible")

    def test_forge_validator_detects_missing_dependency(self):
        with tempfile.TemporaryDirectory() as temp:
            mods = Path(temp)
            with zipfile.ZipFile(mods / "alpha.jar", "w") as archive:
                archive.writestr(
                    "META-INF/mods.toml",
                    'modLoader="javafml"\nloaderVersion="[47,)"\n'
                    'license="All Rights Reserved"\n[[mods]]\n'
                    'modId="alpha"\nversion="1.0"\n'
                    '[[dependencies.alpha]]\nmodId="beta"\nmandatory=true\n'
                    'versionRange="[1.0,)"\nside="BOTH"\n',
                )
            report = validate_mod_dependencies(mods, "1.20.1", "47.4.28")
        self.assertEqual(report["required_dependencies"][0]["status"], "missing")

    def test_missing_forge_dependency_blocks_install_and_persists_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive_path = root / "export.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(
                    "manifest.json",
                    json.dumps(
                        {
                            "manifestType": "minecraftModpack",
                            "manifestVersion": 1,
                            "name": "Dependency Test Server",
                            "version": "1.0",
                            "minecraft": {
                                "version": "1.20.1",
                                "modLoaders": [
                                    {
                                        "id": "forge-47.4.28",
                                        "primary": True,
                                    }
                                ],
                            },
                            "files": [],
                            "overrides": "overrides",
                        }
                    ),
                )
                archive.writestr("overrides/config/server.toml", "enabled=true")
            destination = root / "server"

            def fake_forge(server_dir, *_args):
                (server_dir / "run.bat").write_text("@echo off")
                mods = server_dir / "mods"
                mods.mkdir(exist_ok=True)
                with zipfile.ZipFile(mods / "alpha.jar", "w") as mod:
                    mod.writestr(
                        "META-INF/mods.toml",
                        'modLoader="javafml"\nloaderVersion="[47,)"\n'
                        'license="All Rights Reserved"\n[[mods]]\n'
                        'modId="alpha"\nversion="1.0"\n'
                        '[[dependencies.alpha]]\nmodId="beta"\nmandatory=true\n'
                        'versionRange="[1.0,)"\nside="BOTH"\n',
                    )

            with patch("installer.server_installer.resolve_curseforge_mods"), patch(
                "installer.server_installer.install_forge",
                side_effect=fake_forge,
            ), patch(
                "installer.server_installer.resolve_missing_forge_dependencies",
                side_effect=lambda mods, minecraft, forge, *_args, **_kwargs: {
                    "forge_validation": validate_mod_dependencies(
                        mods, minecraft, forge
                    ),
                    "unresolved": [],
                },
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "dependency validation is incomplete"
                ):
                    install_curseforge_server_pack(
                        archive_path,
                        destination,
                        "java.exe",
                        "test-key",
                        accept_eula=True,
                    )

            self.assertFalse(destination.exists())
            pending_builds = list(root.glob("server-pending-build-*"))
            self.assertEqual(len(pending_builds), 1)
            report_path = pending_builds[0] / "mod_filter_report.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertIn("beta", report["forge_dependency_validation"]["errors"][0])

    def test_startup_output_failure_is_detected_even_with_zero_exit(self):
        result = classify_startup_output(
            ["Missing or unsupported mandatory dependencies:"],
            0,
        )
        self.assertEqual(result, "mod_loading_failure")

    def test_successful_startup_output_is_detected(self):
        self.assertEqual(
            classify_startup_output(['Done (12.3s)! For help, type "help"'], None),
            "startup_success",
        )

    def test_eula_requirement_and_timeout_are_distinguished(self):
        self.assertEqual(
            classify_startup_output(
                ["You need to agree to the EULA in order to run the server."], 1
            ),
            "eula_required",
        )
        self.assertEqual(classify_startup_output([], None, timed_out=True), "timeout")
        self.assertEqual(classify_startup_output(["Exiting"], 0), "unexpected_exit")
        self.assertEqual(
            classify_startup_output(["Fatal error"], 1), "unexpected_crash"
        )

    def test_startup_timeout_keeps_live_process_running_and_reports_snapshot(self):
        from io import StringIO

        class FakeProcess:
            pid = 4242

            def __init__(self):
                self.stdout = StringIO("[Worker-Main] Loading loot tables\n")
                self.stdin = StringIO()
                self.returncode = None
                self.terminated = False
                self.killed = False

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                raise AssertionError(
                    "A live startup-timeout process must not be waited on or stopped"
                )

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.killed = True

        with tempfile.TemporaryDirectory() as temp:
            server_dir = Path(temp)
            (server_dir / "server.jar").touch()
            process = FakeProcess()
            with patch(
                "installer.server_controller.subprocess.Popen", return_value=process
            ):
                report = validate_server_startup(
                    server_dir, "java.exe", timeout=0.03, shutdown_timeout=0.03
                )
        self.assertEqual(report["status"], "startup_timeout_process_alive")
        self.assertTrue(report["process_alive"])
        self.assertTrue(report["process_alive_at_timeout"])
        self.assertEqual(report["process_id"], 4242)
        self.assertTrue(
            report["output_complete"]
        )  # Fake stdout is finite even though process remains alive.
        self.assertEqual(report["cleanup_action"], "left_running_after_timeout")
        self.assertIs(report["_process"], process)
        self.assertIsNotNone(report["_output_buffer"])
        self.assertFalse(process.terminated)
        self.assertFalse(process.killed)

    def test_server_controller_can_adopt_live_startup_validation_process(self):
        from installer.server_controller import ServerController

        class FakeProcess:
            stdin = None
            returncode = None

            def poll(self):
                return self.returncode

        process = FakeProcess()
        output = __import__("collections").deque(["Loading loot tables"])
        with tempfile.TemporaryDirectory() as temp:
            controller = ServerController(Path(temp), "java.exe")
            controller.adopt(process, output)
        self.assertIs(controller.process, process)
        self.assertTrue(controller.is_running())
        self.assertIs(controller.output, output)

    def test_fatal_initialization_error_has_distinct_startup_classification(self):
        self.assertEqual(
            classify_startup_output(
                ["Failed to start the Minecraft server", "Datapack validation failed"],
                1,
            ),
            "fatal_initialization_error",
        )

    def test_timeout_classification_distinguishes_exited_and_live_processes(self):
        self.assertEqual(
            classify_startup_output([], None, timed_out=True, process_alive=True),
            "startup_timeout_process_alive",
        )
        self.assertEqual(
            classify_startup_output([], 1, timed_out=True, process_alive=False),
            "startup_timeout_process_exited",
        )

    def test_startup_validation_launches_and_stops_a_successful_server(self):
        from io import StringIO

        class FakeProcess:
            def __init__(self):
                self.stdout = StringIO('Done (1.2s)! For help, type "help"\n')
                self.stdin = StringIO()
                self.returncode = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = 0
                return self.returncode

            def terminate(self):
                self.returncode = -15

            def kill(self):
                self.returncode = -9

        with tempfile.TemporaryDirectory() as temp:
            server_dir = Path(temp)
            (server_dir / "server.jar").touch()
            process = FakeProcess()
            with patch(
                "installer.server_controller.subprocess.Popen",
                return_value=process,
            ):
                report = validate_server_startup(
                    server_dir,
                    "java.exe",
                    timeout=1,
                    shutdown_timeout=1,
                )
        self.assertEqual(report["status"], "startup_success")
        self.assertIn("stop", process.stdin.getvalue())

    def test_forge_memory_arguments_are_not_duplicated(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = (
                root
                / "libraries"
                / "net"
                / "minecraftforge"
                / "forge"
                / "47"
                / "win_args.txt"
            )
            args.parent.mkdir(parents=True)
            args.touch()
            (root / "user_jvm_args.txt").write_text("-Xms2048M\n-Xmx4096M\n")
            command = build_server_command(root, "java.exe", 4096)
        self.assertEqual(command.count("@user_jvm_args.txt"), 1)
        self.assertFalse(any(value.startswith(("-Xms", "-Xmx")) for value in command))

    def test_java_memory_configuration_replaces_duplicate_flags_once(self):
        with tempfile.TemporaryDirectory() as temp:
            server_dir = Path(temp)
            args = server_dir / "user_jvm_args.txt"
            args.write_text("-Xms1024M\n-Xmx4096M\n-Xms2048M\n-Dexample=true\n")
            _configure_java_memory(server_dir, 4096)
            lines = args.read_text().splitlines()
        self.assertEqual(sum(line.startswith("-Xms") for line in lines), 1)
        self.assertEqual(sum(line.startswith("-Xmx") for line in lines), 1)
        self.assertIn("-Dexample=true", lines)

    def test_java_recommendation_matches_minecraft_runtime_line(self):
        self.assertEqual(recommended_java_version("1.20.1"), 17)
        self.assertEqual(recommended_java_version("1.21.1"), 21)


if __name__ == "__main__":
    unittest.main()
