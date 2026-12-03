import shutil
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree
from unittest.mock import Mock, patch

from installer.browser_download import (
    MultipleJarDownloadsError,
    MultipleValidArchivesError,
    curseforge_file_page_url,
    complete_zip_candidates,
    open_download_page,
    validate_jar_archive,
    validate_zip_archive,
    wait_for_jar_download,
    wait_for_server_pack,
)
from installer.download_manager import _click_curseforge_file_download
from installer.java_manager import ensure_compatible_java
from installer.namecheap_ddns import update as update_namecheap_ddns
from installer.network_manager import ensure_firewall_rule, possible_double_nat, public_ipv4
from installer.server_controller import ServerController, build_server_command
from installer.world_manager import install_world
from installer.upnp_manager import add_tcp_mapping
from installer.server_installer import validate_server_pack


def create_zip(path: Path, contents=None):
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in (contents or {"run.bat": "echo server"}).items():
            archive.writestr(name, value)


class BrowserWorkflowTests(unittest.TestCase):
    def test_curseforge_file_page_url_uses_project_and_file_ids(self):
        verified_pages = {
            (79616, 7092533): "https://www.curseforge.com/minecraft/mc-mods/decocraft/files/7092533",
            (1700252, 9307455): "https://www.curseforge.com/minecraft/mc-mods/power-generators/files/9307455",
            (1600514, 9307053): "https://www.curseforge.com/minecraft/mc-mods/create-quarry/files/9307053",
            (1303234, 6748857): "https://www.curseforge.com/minecraft/mc-mods/deadout-medical-supplies/files/6748857",
        }
        for (project_id, file_id), expected_url in verified_pages.items():
            with self.subTest(project_id=project_id, file_id=file_id):
                self.assertEqual(curseforge_file_page_url(project_id, file_id), expected_url)

        self.assertEqual(
            curseforge_file_page_url(123, 456, verified_slug="verified-project"),
            "https://www.curseforge.com/minecraft/mc-mods/verified-project/files/456",
        )
        with self.assertRaisesRegex(ValueError, "No verified CurseForge file page"):
            curseforge_file_page_url(123, 456)
        with self.assertRaises(ValueError):
            curseforge_file_page_url(0, 1)

    def test_manual_jar_monitor_detects_valid_expected_download(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expected = "decocraft-3.0.4-1.20.1-slim.jar"

            def open_page():
                create_zip(root / expected, {"META-INF/MANIFEST.MF": "valid jar"})

            result = wait_for_jar_download(
                root,
                expected,
                timeout=1,
                poll_interval=0.005,
                on_start=open_page,
            )
            self.assertEqual(result.name, expected)
            self.assertEqual(validate_jar_archive(result, expected), result.resolve())

    def test_manual_jar_monitor_selects_duplicate_and_rejects_bad_jar(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expected = "mod.jar"

            def create_duplicates():
                create_zip(root / expected, {"META-INF/MANIFEST.MF": "first"})
                create_zip(root / "mod (1).jar", {"META-INF/MANIFEST.MF": "second"})

            with self.assertRaises(MultipleJarDownloadsError):
                wait_for_jar_download(
                    root,
                    expected,
                    timeout=1,
                    poll_interval=0.005,
                    on_start=create_duplicates,
                )

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def create_duplicates():
                create_zip(root / "mod.jar", {"META-INF/MANIFEST.MF": "first"})
                create_zip(root / "mod (1).jar", {"META-INF/MANIFEST.MF": "second"})

            selected = wait_for_jar_download(
                root,
                "mod.jar",
                timeout=1,
                poll_interval=0.005,
                on_start=create_duplicates,
                selection_callback=lambda candidates: next(
                    candidate for candidate in candidates if candidate.name == "mod (1).jar"
                ),
            )
            self.assertEqual(selected.name, "mod (1).jar")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, "Invalid or incomplete JAR"):
                wait_for_jar_download(
                    root,
                    "mod.jar",
                    timeout=1,
                    poll_interval=0.005,
                    on_start=lambda: (root / "mod.jar").write_bytes(b"not a jar"),
                )

    def test_manual_jar_monitor_rejects_wrong_name_and_honors_cancel(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(TimeoutError, "wrong-version.jar"):
                wait_for_jar_download(
                    root,
                    "expected.jar",
                    timeout=0.02,
                    poll_interval=0.005,
                    on_start=lambda: create_zip(
                        root / "wrong-version.jar",
                        {"META-INF/MANIFEST.MF": "wrong"},
                    ),
                )

            cancelled = threading.Event()
            cancelled.set()
            on_start = Mock()
            with self.assertRaises(InterruptedError):
                wait_for_jar_download(
                    root,
                    "expected.jar",
                    cancel_event=cancelled,
                    on_start=on_start,
                )
            on_start.assert_not_called()

    def test_manual_jar_monitor_ignores_incomplete_download_suffix(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "expected.jar.crdownload").write_bytes(b"partial")
            with self.assertRaises(TimeoutError):
                wait_for_jar_download(
                    root,
                    "expected.jar",
                    timeout=0.02,
                    poll_interval=0.005,
                )

    def test_browser_clicks_download_inside_requested_file_card_not_orange_project_cta(self):
        class Candidate:
            def __init__(self, background, belongs):
                self.background = background
                self.belongs = belongs
                self.clicked = False

            @property
            def first(self):
                return self

            def wait_for(self, **_kwargs):
                return None

            def count(self):
                return 1

            def nth(self, _index):
                return self

            def is_visible(self):
                return True

            def is_enabled(self):
                return True

            def evaluate(self, _script, _expected):
                return {
                    "belongsToRequestedFile": self.belongs,
                    "backgroundColor": self.background,
                }

            def click(self, **_kwargs):
                self.clicked = True

        class Empty:
            @property
            def first(self):
                return self

            def wait_for(self, **_kwargs):
                from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
                raise PlaywrightTimeoutError("not found")

            def count(self):
                return 0

        class Page:
            def __init__(self):
                self.orange_project_download = Candidate("rgb(242, 132, 32)", False)
                self.file_card_download = Candidate("rgb(55, 55, 55)", True)

            def get_by_role(self, role, name):
                if role == "button" and name.pattern == r"^\s*download\s*$":
                    return self.file_card_download
                return Empty()

        page = Page()
        self.assertTrue(_click_curseforge_file_download(
            page, "Ad-Astra-Giselle-Addon-forge-1.20.1-6.27.jar", 9106214
        ))
        self.assertTrue(page.file_card_download.clicked)
        self.assertFalse(page.orange_project_download.clicked)

    def test_browser_does_not_click_download_without_requested_file_card_match(self):
        class Candidate:
            first = None
            def __init__(self):
                self.first = self
            def wait_for(self, **_kwargs):
                return None
            def count(self):
                return 1
            def nth(self, _index):
                return self
            def is_visible(self):
                return True
            def is_enabled(self):
                return True
            def evaluate(self, *_args):
                return {"belongsToRequestedFile": False, "backgroundColor": "rgb(55, 55, 55)"}
            def click(self, **_kwargs):
                raise AssertionError("Must not click a button outside the requested file card")

        class Empty:
            first = None
            def __init__(self):
                self.first = self
            def wait_for(self, **_kwargs):
                from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
                raise PlaywrightTimeoutError("not found")
            def count(self):
                return 0

        class Page:
            def get_by_role(self, _role, name=None):
                return Candidate() if name else Empty()

        self.assertFalse(_click_curseforge_file_download(Page(), "expected.jar", 12345))

    def test_browser_launches_configured_page(self):
        with patch("installer.browser_download.webbrowser.open", return_value=True) as open_browser:
            open_download_page("https://example.test/download")
        open_browser.assert_called_once_with("https://example.test/download", new=2)

    def test_browser_launch_rejects_bad_url_and_launch_failure(self):
        with self.assertRaises(ValueError):
            open_download_page("not-a-url")
        with patch("installer.browser_download.webbrowser.open", return_value=False):
            with self.assertRaises(RuntimeError):
                open_download_page("https://example.test/download")

    def test_zip_validation_accepts_valid_and_rejects_corrupted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            valid = root / "valid.zip"
            create_zip(valid)
            self.assertEqual(validate_zip_archive(valid), valid.resolve())
            corrupted = root / "corrupted.zip"
            corrupted.write_bytes(b"<html>not an archive</html>")
            with self.assertRaises(ValueError):
                validate_zip_archive(corrupted)

    def test_client_only_archive_is_not_accepted_as_server_pack(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "client.zip"
            create_zip(archive, {"manifest.json": "{}\n", "mods/example.jar": "client"})
            with self.assertRaisesRegex(ValueError, "client-only"):
                validate_server_pack(archive)

    def test_incomplete_download_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "server.zip.crdownload").write_bytes(b"partial")
            with self.assertRaises(TimeoutError):
                wait_for_server_pack(root, timeout=0.02, poll_interval=0.005)

    def test_monitor_detects_completed_download(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            created = False

            def finish_download(_interval):
                nonlocal created
                if not created:
                    create_zip(root / "server.zip")
                    created = True

            with patch("installer.browser_download.time.sleep", side_effect=finish_download):
                result = wait_for_server_pack(root, timeout=1, poll_interval=0.001)
            self.assertEqual(result.name, "server.zip")

    def test_duplicate_archives_allow_user_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            candidates = []
            created = False

            def finish_download(_interval):
                nonlocal created
                if not created:
                    create_zip(root / "server.zip")
                    create_zip(root / "server (1).zip")
                    created = True

            def select_archive(found):
                candidates.extend(found)
                return found[1]

            with patch("installer.browser_download.time.sleep", side_effect=finish_download):
                selected = wait_for_server_pack(
                    root,
                    timeout=1,
                    poll_interval=0.001,
                    selection_callback=select_archive,
                )
            self.assertEqual(len(candidates), 2)
            self.assertEqual(selected.name, "server.zip")

    def test_multiple_archives_without_selector_are_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("server-a.zip", "server-b.zip"):
                create_zip(root / name)
            self.assertEqual(len(complete_zip_candidates(root)), 2)
            with patch("installer.browser_download.time.sleep",
                       side_effect=lambda _interval: (
                           create_zip(root / "new-a.zip"),
                           create_zip(root / "new-b.zip"),
                       )):
                with self.assertRaises(MultipleValidArchivesError):
                    wait_for_server_pack(root, timeout=1, poll_interval=0.001)

    def test_missing_or_incompatible_java_has_clear_error(self):
        with self.assertRaisesRegex(RuntimeError, "Java was not found"):
            ensure_compatible_java(None, "1.20.1")
        with patch("installer.java_manager.java_version", return_value=8):
            with self.assertRaisesRegex(RuntimeError, "requires Java 17"):
                ensure_compatible_java("java.exe", "1.20.1")

    def test_server_command_uses_available_jar_and_prevents_invalid_ram(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "server.jar").touch()
            command = build_server_command(root, "java.exe", 4096)
            self.assertIn("server.jar", command)
            with self.assertRaises(ValueError):
                build_server_command(root, "java.exe", 256)

    def test_server_controller_starts_once_and_stops_gracefully(self):
        class FakeProcess:
            def __init__(self):
                from io import StringIO
                self.stdout = StringIO("")
                self.stdin = StringIO()
                self.returncode = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                self.returncode = 0
                return self.returncode

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "server.jar").touch()
            fake = FakeProcess()
            with patch("installer.server_controller.subprocess.Popen", return_value=fake) as popen:
                controller = ServerController(root, "java.exe")
                controller.start()
                controller.start()
                self.assertEqual(popen.call_count, 1)
                controller.stop()
            self.assertIn("stop", fake.stdin.getvalue())

    def test_world_install_backs_up_before_explicit_replace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server_dir = root / "server"
            world = server_dir / "world"
            world.mkdir(parents=True)
            (world / "level.dat").write_text("old")
            archive_template = root / "download.zip"
            create_zip(archive_template, {"world/level.dat": "new"})

            def fake_download(_url, destination):
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(archive_template, destination)
                return destination

            with patch("installer.world_manager.download", side_effect=fake_download):
                with self.assertRaises(FileExistsError):
                    install_world("https://example.test/world.zip", server_dir, root / "world.zip")
                self.assertEqual((world / "level.dat").read_text(), "old")
                install_world(
                    "https://example.test/world.zip",
                    server_dir,
                    root / "world.zip",
                    replace_existing=True,
                )

            self.assertEqual((world / "level.dat").read_text(), "new")
            backups = list((root / "backups").iterdir())
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "level.dat").read_text(), "old")

    def test_network_lookup_failures_and_double_nat_detection(self):
        with patch("installer.network_manager.requests.get", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                public_ipv4()
        self.assertTrue(possible_double_nat("100.64.0.2", "8.8.8.8"))
        self.assertFalse(possible_double_nat("8.8.8.8", "8.8.8.8"))

    def test_upnp_requires_confirmed_mapping(self):
        mapping_xml = ElementTree.fromstring(
            "<Response><NewInternalClient>192.168.1.20</NewInternalClient>"
            "<NewInternalPort>25565</NewInternalPort></Response>"
        )
        external_xml = ElementTree.fromstring(
            "<Response><NewExternalIPAddress>8.8.8.8</NewExternalIPAddress></Response>"
        )
        with patch("installer.upnp_manager.miniupnpc", None), patch(
            "installer.upnp_manager._discover_gateway",
            return_value={"control_url": "http://router/control", "service_type": "WANIPConnection"},
        ), patch("installer.upnp_manager._soap", side_effect=[ElementTree.Element("Added"), mapping_xml, external_xml]):
            result = add_tcp_mapping(25565, "192.168.1.20")
        self.assertEqual(result["status"], "mapped")
        self.assertEqual(result["external_ip"], "8.8.8.8")

    def test_firewall_configuration_failure_is_reported(self):
        from subprocess import CalledProcessError

        with patch("sys.platform", "win32"), patch(
            "installer.network_manager.subprocess.run",
            side_effect=[
                type("Result", (), {"stdout": "No rules match", "returncode": 0})(),
                CalledProcessError(1, ["netsh"]),
            ],
        ):
            with self.assertRaises(CalledProcessError):
                ensure_firewall_rule(25565)

    def test_namecheap_update_uses_token_without_leaking_it_on_failure(self):
        class FakeResponse:
            status_code = 200
            text = "<ErrCount>0</ErrCount>"

        with patch("installer.namecheap_ddns.public_ipv4", return_value="198.51.100.10"), patch(
            "installer.namecheap_ddns.requests.get", return_value=FakeResponse()
        ) as request:
            address = update_namecheap_ddns("play.example.com", "secret-token")
        self.assertEqual(address, "198.51.100.10")
        self.assertEqual(request.call_args.kwargs["params"]["password"], "secret-token")

        with patch("installer.namecheap_ddns.public_ipv4", return_value="198.51.100.10"), patch(
            "installer.namecheap_ddns.requests.get",
            side_effect=__import__("requests").ConnectionError("request failed with secret-token"),
        ):
            with self.assertRaises(RuntimeError) as error:
                update_namecheap_ddns("play.example.com", "secret-token")
        self.assertNotIn("secret-token", str(error.exception))


if __name__ == "__main__":
    unittest.main()

class BrowserMetadataFallbackTests(unittest.TestCase):
    def test_api_403_followed_by_successful_exact_file_browser_extraction(self):
        from installer.browser_metadata import extract_page_evidence
        from installer.server_installer import _curseforge_file_page_environment

        html = '''<html><body><div>Environment: Client &amp; Server</div><div>Game Version: 1.20.1</div></body></html>'''
        expected = extract_page_evidence(
            html,
            "https://www.curseforge.com/minecraft/mc-mods/example/files/123",
            "exact_file",
        )

        response = Mock(status_code=403, text="Forbidden", content=b"Forbidden")
        client = Mock()
        client.get.return_value = response
        with patch("installer.server_installer.retrieve_page_evidence", return_value=expected) as browser:
            result = _curseforge_file_page_environment(client, 99, 123, "example")

        browser.assert_called_once_with(
            "https://www.curseforge.com/minecraft/mc-mods/example/files/123",
            "exact_file",
            cache=None,
        )
        self.assertEqual(result["environment"], "client & server")
        self.assertEqual(result["evidence_scope"], "exact_file")
        self.assertEqual(result["retrieval_method"], "playwright_browser")
        self.assertEqual(result["supported_minecraft_versions"], ["1.20.1"])

    def test_api_403_followed_by_project_page_environment_fallback(self):
        from installer.server_installer import _curseforge_project_page_environment
        response = Mock(status_code=403, text="Forbidden", content=b"Forbidden")
        client = Mock()
        client.get.return_value = response
        expected = {
            "source_url": "https://www.curseforge.com/minecraft/mc-mods/example",
            "compatibility_page_url": "https://www.curseforge.com/minecraft/mc-mods/example",
            "retrieval_method": "playwright_browser",
            "evidence_scope": "project",
            "environment": "client & server",
            "lookup_status": "success",
        }
        with patch("installer.server_installer.retrieve_page_evidence", return_value=expected) as browser:
            result = _curseforge_project_page_environment(client, 99, "example")

        browser.assert_called_once_with(
            "https://www.curseforge.com/minecraft/mc-mods/example",
            "project",
            cache=None,
        )
        self.assertEqual(result["environment"], "client & server")
        self.assertEqual(result["evidence_scope"], "project")

    def test_both_browser_attempts_failing_does_not_create_compatibility(self):
        from installer.server_installer import _curseforge_file_page_environment, _curseforge_project_page_environment
        response = Mock(status_code=403, text="Forbidden", content=b"Forbidden")
        client = Mock()
        client.get.return_value = response
        with patch(
            "installer.server_installer.retrieve_page_evidence",
            side_effect=RuntimeError("browser unavailable"),
        ):
            with self.assertRaises(RuntimeError):
                _curseforge_file_page_environment(client, 99, 123, "example")
            with self.assertRaises(RuntimeError):
                _curseforge_project_page_environment(client, 99, "example")

    def test_browser_page_loading_without_environment_remains_unknown(self):
        from installer.browser_metadata import extract_page_evidence
        from installer.server_installer import _classify_curseforge_metadata
        evidence = extract_page_evidence(
            "<html><body><div>Game Version: 1.20.1</div><p>Welcome to the project.</p></body></html>",
            "https://www.curseforge.com/minecraft/mc-mods/example/files/123",
            "exact_file",
        )
        classification, reason = _classify_curseforge_metadata(evidence)
        self.assertEqual(evidence["lookup_status"], "loaded_without_environment")
        self.assertEqual(evidence["environment"], "Not Set")
        self.assertEqual(classification, "UNKNOWN")
        self.assertIn("does not establish server compatibility", reason)

    def test_conflicting_exact_file_and_project_evidence_prefers_exact_file(self):
        from installer.server_installer import _classify_curseforge_metadata, _merge_compatibility_signals
        exact = {"environment": "client & server", "evidence_scope": "exact_file"}
        project = {"environment": "client", "evidence_scope": "project"}
        exact_classification, _ = _classify_curseforge_metadata(exact)
        project_classification, _ = _classify_curseforge_metadata(project)
        merged, reason = _merge_compatibility_signals(exact_classification, "exact-file evidence", {
            "classification": "BOTH_SIDES",
            "reason": "independently inspected archive supports both sides",
        })
        self.assertEqual(exact_classification, "BOTH_SIDES")
        self.assertEqual(project_classification, "CLIENT_ONLY")
        self.assertEqual(merged, "BOTH_SIDES")
        self.assertIn("exact-file", reason)

    def test_browser_evidence_cache_replaces_changed_page_content(self):
        from installer.browser_metadata import BrowserMetadataCache, extract_page_evidence
        with tempfile.TemporaryDirectory() as temp:
            cache = BrowserMetadataCache(Path(temp) / "browser.json", ttl_seconds=3600)
            url = "https://www.curseforge.com/minecraft/mc-mods/example/files/123"
            first = extract_page_evidence(
                "<html><body>Environment: Client</body></html>", url, "exact_file"
            )
            second = extract_page_evidence(
                "<html><body>Environment: Client &amp; Server</body></html>", url, "exact_file"
            )
            cache.put(first)
            replaced = cache.put(second)
            self.assertEqual(replaced["environment"], "client & server")
            self.assertEqual(replaced["cache_invalidated_reason"], "browser_page_content_changed")
            self.assertEqual(replaced["cache_replaced_previous_hash"], first["page_content_sha256"])
            cached = cache.get(url, "exact_file")
            self.assertEqual(cached["environment"], "client & server")
