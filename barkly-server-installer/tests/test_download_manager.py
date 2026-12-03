import hashlib
import inspect
import io
import json
import sys
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import requests

from installer.download_manager import (
    DownloadManager,
    DownloadJob,
    DownloadRequest,
    setup_playwright,
    validate_download,
    is_internal_cached_filename,
)


def archive_bytes(entries=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, value in (entries or {"META-INF/MANIFEST.MF": "valid mod"}).items():
            archive.writestr(name, value)
    return output.getvalue()


def resource_pack_bytes(description="Test"):
    return archive_bytes(
        {
            "pack.mcmeta": json.dumps(
                {
                    "pack": {"pack_format": 15, "description": description},
                }
            ),
            "assets/minecraft/textures/block/test.png": b"texture",
        }
    )


class InternalCachedFilenameTests(unittest.TestCase):
    def test_exact_internal_cached_names_match_all_four_affected_curseforge_files(self):
        affected = (
            (79616, 7092533),
            (1700252, 9307455),
            (1600514, 9307053),
            (1303234, 6748857),
        )
        for project_id, file_id in affected:
            with self.subTest(project_id=project_id, file_id=file_id):
                name = f".{project_id}-{file_id}.1cfc1fa44c6e482c8b645fc20995cb45.cached.jar"
                self.assertTrue(is_internal_cached_filename(name, project_id, file_id))
                self.assertFalse(
                    is_internal_cached_filename(name, project_id, file_id + 1)
                )

    def test_unrecognized_or_non_hidden_names_are_not_internal_cache_names(self):
        self.assertFalse(
            is_internal_cached_filename("79616-7092533.jar", 79616, 7092533)
        )
        self.assertFalse(
            is_internal_cached_filename(".79616-7092533.bad.cached.jar", 79616, 7092533)
        )
        self.assertFalse(
            is_internal_cached_filename(
                ".79616-7092533.1cfc1fa44c6e482c8b645fc20995cb45.cached.jar",
                79616,
                7092534,
            )
        )


class FakeResponse:
    def __init__(
        self,
        content,
        content_type="application/java-archive",
        status=200,
        url=None,
        headers=None,
    ):
        self.content = content
        self.status_code = status
        self.url = url
        self.headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(content)),
            **(headers or {}),
        }

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(
                f"HTTP {self.status_code}",
                response=type("Response", (), {"status_code": self.status_code})(),
            )

    def iter_content(self, chunk_size):
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset : offset + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if response.url is None:
            response.url = url
        return response

    def close(self):
        pass


class FakePlaywrightError(Exception):
    pass


class FakePlaywrightTimeoutError(FakePlaywrightError):
    pass


class FakeBrowserDownload:
    def __init__(
        self,
        filename,
        content=None,
        failure=None,
        save_error=None,
        url=None,
    ):
        self.suggested_filename = filename
        self.url = url or "https://www.curseforge.com/downloads/" + filename
        self.content = content if content is not None else archive_bytes()
        self.failure_message = failure
        self.save_error = save_error
        self.cancelled = False

    def save_as(self, path):
        if self.save_error:
            raise FakePlaywrightError(self.save_error)
        Path(path).write_bytes(self.content)

    def failure(self):
        return self.failure_message

    def cancel(self):
        self.cancelled = True


class FakePlaywrightPage:
    def __init__(self, downloads=(), on_goto=None, on_wait=None):
        self.download_events = list(downloads)
        self.on_goto = on_goto
        self.on_wait = on_wait
        self.callbacks = {}
        self.captured_downloads = []
        self.callback_is_function = False
        self.expect_download_timeouts = []

    def on(self, event_name, callback):
        self.callbacks[event_name] = callback
        self.callback_is_function = inspect.isfunction(callback)

    def goto(self, *_args, **_kwargs):
        callback = self.callbacks["download"]
        for download in self.download_events:
            callback(download)
            self.captured_downloads.append(download)
        if self.on_goto:
            self.on_goto()

    def wait_for_timeout(self, _milliseconds):
        if self.on_wait:
            callback, self.on_wait = self.on_wait, None
            callback()

    def expect_download(self, timeout):
        self.expect_download_timeouts.append(timeout)
        return FakeDownloadExpectation(self)


class FakeDownloadExpectation:
    def __init__(self, page):
        self.page = page
        self.start_count = 0

    def __enter__(self):
        self.start_count = len(self.page.captured_downloads)
        return self

    def __exit__(self, exception_type, _exception, _traceback):
        if (
            exception_type is None
            and len(self.page.captured_downloads) == self.start_count
        ):
            raise FakePlaywrightTimeoutError("download event timed out")
        return False

    @property
    def value(self):
        return self.page.captured_downloads[-1]


class FakePlaywrightContext:
    def __init__(self, page):
        self.page = page
        self.closed = False

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


class FakePlaywrightBrowser:
    def __init__(self, context):
        self.context = context
        self.closed = False

    def new_context(self, **_kwargs):
        return self.context

    def close(self):
        self.closed = True


class FakePlaywrightRuntime:
    def __init__(self, page):
        self.page = page
        self.context = FakePlaywrightContext(page)
        self.browser = FakePlaywrightBrowser(self.context)
        self.launch_options = None
        self.closed = False
        self.chromium = self

    def launch(self, **kwargs):
        self.launch_options = kwargs
        return self.browser

    def __enter__(self):
        return types.SimpleNamespace(chromium=self.chromium)

    def __exit__(self, *_args):
        self.closed = True


def use_fake_playwright(runtime):
    playwright = types.ModuleType("playwright")
    playwright.__path__ = []
    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.Error = FakePlaywrightError
    sync_api.TimeoutError = FakePlaywrightTimeoutError
    sync_api.sync_playwright = lambda: runtime
    return patch.dict(
        sys.modules,
        {"playwright": playwright, "playwright.sync_api": sync_api},
    )


class DownloadManagerTests(unittest.TestCase):
    def test_valid_cached_archive_survives_installation_policy_conflict(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            downloads = root / "Downloads"
            cache = downloads / ".barkly-cache"
            cache.mkdir(parents=True)
            content = archive_bytes()
            cached = cache / "704113-5486070.jar"
            cached.write_bytes(content)
            request = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/botarium.jar",
                kind="jar",
                expected_filename="botarium-forge-1.20.1-2.3.4.jar",
                project_id=704113,
                file_id=5486070,
                expected_sha1=hashlib.sha1(content).hexdigest(),
                destination=str(root / "server" / "mods"),
                allowed_hosts=("curseforge.com",),
                retryable=False,
            )
            manager = DownloadManager(downloads, retries=0)
            try:
                with self.assertRaisesRegex(ValueError, "duplicate mod ID"):
                    manager.download_http(
                        request,
                        commit=lambda _source: (_ for _ in ()).throw(
                            ValueError(
                                "Refusing to install duplicate mod ID 'botarium'."
                            )
                        ),
                        session=FakeSession([]),
                    )
            finally:
                manager.close()
            self.assertTrue(cached.is_file())
            self.assertEqual(cached.read_bytes(), content)

    def test_http_download_validates_hash_and_routes_to_destination(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            destination = root / "server" / "mods"
            request = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/example.jar",
                kind="jar",
                expected_filename="example-1.2.3.jar",
                project_id=12,
                file_id=34,
                version="1.2.3",
                expected_sha1=hashlib.sha1(content).hexdigest(),
                destination=str(destination),
                allowed_hosts=("curseforge.com",),
            )
            updates = []
            manager = DownloadManager(root / "Downloads", on_update=updates.append)
            session = FakeSession([FakeResponse(content)])
            installed = manager.download_http(
                request,
                commit=lambda source: self._copy_to(
                    source, destination / request.expected_filename
                ),
                session=session,
            )
            job = manager.jobs()[0]
            manager.close()

            self.assertEqual(installed, destination / request.expected_filename)
            self.assertEqual(installed.read_bytes(), content)
            self.assertEqual((job["project_id"], job["file_id"]), (12, 34))
            self.assertEqual(job["version"], "1.2.3")
            self.assertEqual(job["status"], "installed")
            self.assertEqual(job["progress"], 100)
            self.assertTrue(any(update["progress"] is not None for update in updates))
            self.assertEqual(session.calls[0][1]["allow_redirects"], True)

    def test_http_content_disposition_filename_is_verified_then_canonicalized(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            generated_name = (
                "0cf79028b69b49189dd1c510ee223bc9-"
                "827f716d99654f22b7fc840be400d92a.zip"
            )
            request = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/file.zip",
                kind="server_zip",
                expected_filename="authoritative-file.zip",
                project_id=72,
                file_id=91,
                expected_sha1=hashlib.sha1(content).hexdigest(),
                expected_size=len(content),
                destination=str(root / "assets"),
                allowed_hosts=("curseforge.com",),
                allow_generated_filename=True,
            )
            response = FakeResponse(
                content,
                content_type="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{generated_name}"'
                },
            )
            manager = DownloadManager(root / "Downloads", retries=0)
            result = manager.download_http(request, session=FakeSession([response]))
            manager.close()

            self.assertEqual(result.name, "authoritative-file.zip")
            self.assertEqual(result.read_bytes(), content)

    def test_http_content_disposition_mismatch_still_requires_matching_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            generated_name = (
                "0cf79028b69b49189dd1c510ee223bc9-"
                "827f716d99654f22b7fc840be400d92a.zip"
            )
            request = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/file.zip",
                kind="server_zip",
                expected_filename="authoritative-file.zip",
                project_id=72,
                file_id=92,
                expected_sha1="0" * 40,
                destination=str(root / "assets"),
                allowed_hosts=("curseforge.com",),
                allow_generated_filename=True,
            )
            response = FakeResponse(
                content,
                content_type="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{generated_name}"'
                },
            )
            manager = DownloadManager(root / "Downloads", retries=0)
            with self.assertRaisesRegex(ValueError, "SHA-1"):
                manager.download_http(request, session=FakeSession([response]))
            manager.close()

    @staticmethod
    def _copy_to(source, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(source.read_bytes())
        return destination

    def test_http_download_reuses_verified_curseforge_cache_without_network(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            destination = root / "server" / "mods"
            request = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/cached.jar",
                kind="jar",
                expected_filename="cached-1.0.jar",
                project_id=812,
                file_id=3456,
                expected_sha1=hashlib.sha1(content).hexdigest(),
                destination=str(destination),
                allowed_hosts=("curseforge.com",),
            )
            manager = DownloadManager(root / "Downloads", retries=0)
            first_session = FakeSession([FakeResponse(content)])
            first = manager.download_http(
                request,
                commit=lambda source: self._copy_to(
                    source, destination / request.expected_filename
                ),
                session=first_session,
            )
            second_session = FakeSession([])
            second = manager.download_http(
                request,
                commit=lambda source: self._copy_to(
                    source, destination / request.expected_filename
                ),
                session=second_session,
            )
            cache_file = root / "Downloads" / ".barkly-cache" / "812-3456.jar"
            self.assertTrue(cache_file.is_file())
            self.assertEqual(first.read_bytes(), content)
            self.assertEqual(second.read_bytes(), content)
            self.assertEqual(len(first_session.calls), 1)
            self.assertEqual(len(second_session.calls), 0)
            manager.close()

    def test_transient_http_error_retries_but_invalid_html_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            request = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/mod.jar",
                kind="jar",
                expected_filename="mod.jar",
                project_id=2,
                file_id=3,
                allowed_hosts=("curseforge.com",),
            )
            session = FakeSession(
                [
                    requests.Timeout("temporary timeout"),
                    FakeResponse(content),
                ]
            )
            manager = DownloadManager(root / "Downloads", retries=1)
            result = manager.download_http(request, session=session)
            self.assertTrue(result.is_file())
            self.assertEqual(len(session.calls), 2)

            html = FakeSession([FakeResponse(b"<html>not a JAR</html>", "text/html")])
            bad_request = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/bad.jar",
                kind="jar",
                expected_filename="bad.jar",
                project_id=4,
                file_id=5,
                allowed_hosts=("curseforge.com",),
            )
            with self.assertRaisesRegex(ValueError, "HTML"):
                manager.download_http(bad_request, session=html)
            failed = next(job for job in manager.jobs() if job["file_id"] == 5)
            self.assertEqual(failed["status"], "failed")
            manager.close()

    def test_http_download_rejects_hash_mismatch_and_zip_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            jar = archive_bytes()
            manager = DownloadManager(root / "Downloads", retries=0)
            wrong_hash = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/mod.jar",
                kind="jar",
                expected_filename="mod.jar",
                project_id=10,
                file_id=11,
                expected_sha1="0" * 40,
                allowed_hosts=("curseforge.com",),
            )
            with self.assertRaisesRegex(ValueError, "SHA-1"):
                manager.download_http(
                    wrong_hash,
                    session=FakeSession([FakeResponse(jar)]),
                )

            unsafe = archive_bytes({"../outside.txt": "unsafe"})
            zip_request = DownloadRequest(
                source="Server pack page",
                url="https://packs.example.org/server.zip",
                kind="server_zip",
                expected_filename="server.zip",
                allowed_hosts=("example.org",),
            )
            with self.assertRaisesRegex(ValueError, "Unsafe ZIP entry"):
                manager.download_http(
                    zip_request,
                    session=FakeSession(
                        [
                            FakeResponse(unsafe, "application/zip"),
                        ]
                    ),
                )
            manager.close()

    def test_invalid_jar_and_interrupted_downloads_are_not_committed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = DownloadManager(root / "Downloads", retries=0)

            def request(filename, file_id):
                return DownloadRequest(
                    source="CurseForge API",
                    url=f"https://download.curseforge.com/{filename}",
                    kind="jar",
                    expected_filename=filename,
                    project_id=22,
                    file_id=file_id,
                    allowed_hosts=("curseforge.com",),
                )

            with self.assertRaises(ValueError):
                manager.download_http(
                    request("invalid.jar", 1),
                    session=FakeSession(
                        [
                            FakeResponse(b"not a JAR", "application/java-archive"),
                        ]
                    ),
                )

            interrupted = FakeResponse(archive_bytes())
            interrupted.headers["Content-Length"] = str(len(interrupted.content) + 10)
            with self.assertRaises(requests.ConnectionError):
                manager.download_http(
                    request("interrupted.jar", 2),
                    session=FakeSession([interrupted]),
                )

            self.assertEqual(
                list((root / "Downloads" / ".barkly-downloads").glob("*.jar")), []
            )
            self.assertEqual(
                list((root / "Downloads" / ".barkly-downloads").glob("*.part")), []
            )
            self.assertEqual(
                {job["status"] for job in manager.jobs()},
                {"failed"},
            )
            manager.close()

    def test_manual_browser_download_monitors_incomplete_files_and_routes_valid_jar(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            downloads = root / "Downloads"
            destination = root / "server" / "mods"
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                project_id=12,
                file_id=34,
                destination=str(destination),
                allowed_hosts=("curseforge.com",),
            )
            manager = DownloadManager(downloads, browser_timeout=1)
            jar_path = downloads / "expected.jar"
            expected_jar = archive_bytes()
            with patch(
                "installer.download_manager.playwright_status",
                return_value=(False, "missing"),
            ):
                with patch(
                    "installer.download_manager.webbrowser.open", return_value=True
                ) as opened:

                    def download_after_open(*_args, **_kwargs):
                        (downloads / "expected.jar.crdownload").write_bytes(b"partial")
                        threading.Timer(
                            0.08,
                            lambda: jar_path.write_bytes(expected_jar),
                        ).start()
                        return True

                    opened.side_effect = download_after_open
                    result = manager.download_browser(
                        request,
                        commit=lambda source: self._copy_to(
                            source, destination / "expected.jar"
                        ),
                    )

            self.assertEqual(result.read_bytes(), expected_jar)
            self.assertEqual(manager.jobs()[0]["status"], "installed")
            manager.close()

    def test_manual_browser_download_selects_duplicate_filename_by_manifest_identity(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            downloads = root / "Downloads"
            selected_bytes = archive_bytes({"META-INF/MANIFEST.MF": "selected"})
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                project_id=12,
                file_id=34,
                allowed_hosts=("curseforge.com",),
            )
            manager = DownloadManager(downloads, browser_timeout=1)

            def open_page(*_args, **_kwargs):
                (downloads / "expected.jar").write_bytes(
                    archive_bytes({"META-INF/MANIFEST.MF": "first"})
                )
                (downloads / "expected (1).jar").write_bytes(selected_bytes)
                return True

            with patch(
                "installer.download_manager.playwright_status",
                return_value=(False, "missing"),
            ):
                with patch(
                    "installer.download_manager.webbrowser.open", side_effect=open_page
                ):
                    result = manager.download_browser(
                        request,
                        selection_callback=lambda candidates: next(
                            path
                            for path in candidates
                            if path.name == "expected (1).jar"
                        ),
                    )
            self.assertEqual(result.name, "expected (1).jar")
            self.assertEqual(result.read_bytes(), selected_bytes)
            manager.close()

    def test_direct_cdn_zip_uses_http_streaming_without_browser_navigation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            downloads = root / "Downloads"
            content = archive_bytes({"server.properties": "motd=test"})
            request = DownloadRequest(
                source="Configured server pack page",
                url="https://cdn.example.org/packs/server-pack.zip?download=1",
                kind="server_zip",
                destination=str(downloads),
                allowed_hosts=("example.org",),
            )
            session = FakeSession([FakeResponse(content, "application/zip")])
            manager = DownloadManager(downloads)
            with patch(
                "installer.download_manager.requests.Session", return_value=session
            ):
                with patch(
                    "installer.download_manager.playwright_status",
                    side_effect=AssertionError(
                        "direct CDN files must not use page.goto"
                    ),
                ):
                    result = manager.download_browser(request)

            self.assertEqual(result, downloads / "server-pack.zip")
            self.assertEqual(result.read_bytes(), content)
            self.assertEqual(manager.jobs()[0]["status"], "validated")
            manager.close()

    def test_direct_cdn_browser_fallback_uses_expect_download(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes({"server.properties": "motd=test"})
            request = DownloadRequest(
                source="Configured server pack page",
                url="https://cdn.example.org/packs/server-pack.zip",
                kind="server_zip",
                destination=str(root / "Downloads"),
                allowed_hosts=("example.org",),
            )
            http_error = requests.HTTPError(
                "HTTP 403",
                response=types.SimpleNamespace(status_code=403),
            )
            session = FakeSession([http_error])
            download = FakeBrowserDownload(
                "server-pack.zip",
                content,
                url=request.url,
            )

            def navigation_starts_download():
                raise FakePlaywrightError("Page.goto: Download is starting")

            page = FakePlaywrightPage(
                [download],
                on_goto=navigation_starts_download,
            )
            runtime = FakePlaywrightRuntime(page)
            manager = DownloadManager(root / "Downloads", browser_timeout=1)
            with patch(
                "installer.download_manager.requests.Session", return_value=session
            ):
                with patch(
                    "installer.download_manager.playwright_status",
                    return_value=(True, "ready"),
                ):
                    with use_fake_playwright(runtime):
                        result = manager.download_browser(request)

            self.assertEqual(result.name, "server-pack.zip")
            self.assertEqual(result.read_bytes(), content)
            self.assertTrue(page.expect_download_timeouts)
            self.assertTrue(runtime.context.closed)
            self.assertTrue(runtime.browser.closed)
            manager.close()

    def test_playwright_adapter_handles_download_event_and_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                project_id=12,
                file_id=34,
                expected_sha1=hashlib.sha1(content).hexdigest(),
                destination=str(root / "mods"),
                allowed_hosts=("curseforge.com",),
            )

            def fake_capture(
                req, job, temp_directory, commit, selection, timeout, emit
            ):
                self.assertEqual(req.file_id, 34)
                self.assertGreater(timeout, 0)
                staged = temp_directory / "captured.jar"
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged.write_bytes(content)
                validate_download(staged, req, "expected.jar")
                return commit(staged)

            manager = DownloadManager(
                root / "Downloads",
                browser_capture=fake_capture,
                on_update=lambda _snapshot: None,
            )
            with patch(
                "installer.download_manager.playwright_status",
                return_value=(True, "ready"),
            ):
                installed = manager.download_browser(
                    request,
                    commit=lambda source: self._copy_to(
                        source, root / "mods" / "expected.jar"
                    ),
                )
            self.assertEqual(installed.read_bytes(), content)
            manager.close()

    def _capture_with_fake_playwright(
        self, root, request, downloads=(), job=None, on_goto=None, on_wait=None
    ):
        page = FakePlaywrightPage(downloads, on_goto, on_wait)
        runtime = FakePlaywrightRuntime(page)
        job = job or DownloadJob("playwright-test", request)
        staging = root / ".barkly-downloads"
        with use_fake_playwright(runtime):
            result = DownloadManager._capture_with_playwright(
                request,
                job,
                staging,
                None,
                None,
                0.1,
                lambda _job: None,
            )
        return result, runtime, page, job

    def test_playwright_registers_python_callback_and_saves_to_requested_destination(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            destination = root / "server" / "mods"
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                destination=str(destination),
                allowed_hosts=("curseforge.com",),
            )
            download = FakeBrowserDownload("expected.jar", content)
            result, runtime, page, _job = self._capture_with_fake_playwright(
                root, request, [download]
            )

            self.assertTrue(page.callback_is_function)
            self.assertEqual(page.captured_downloads, [download])
            self.assertEqual(result, destination / "expected.jar")
            self.assertEqual(result.read_bytes(), content)
            self.assertEqual(
                runtime.launch_options["downloads_path"],
                str(root / ".barkly-downloads"),
            )
            self.assertTrue(runtime.context.closed)
            self.assertTrue(runtime.browser.closed)
            self.assertTrue(runtime.closed)
            self.assertEqual(list((root / ".barkly-downloads").glob("*.jar")), [])

    def test_playwright_handles_multiple_events_and_selects_expected_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes({"META-INF/MANIFEST.MF": "expected"})
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                destination=str(root / "mods"),
                allowed_hosts=("curseforge.com",),
            )
            unrelated = FakeBrowserDownload("advertisement.jar")
            expected = FakeBrowserDownload("expected.jar", content)

            def goto_raises_download_starting():
                raise FakePlaywrightError("Page.goto: Download is starting")

            result, runtime, page, _job = self._capture_with_fake_playwright(
                root,
                request,
                [unrelated, expected],
                on_goto=goto_raises_download_starting,
            )

            self.assertEqual(page.captured_downloads, [unrelated, expected])
            self.assertTrue(unrelated.cancelled)
            self.assertFalse(expected.cancelled)
            self.assertEqual(result.name, "expected.jar")
            self.assertEqual(result.read_bytes(), content)
            self.assertTrue(runtime.context.closed)
            self.assertTrue(runtime.browser.closed)

    def test_playwright_generated_filename_uses_authoritative_name_after_hash_validation(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            generated_name = (
                "0cf79028b69b49189dd1c510ee223bc9-"
                "827f716d99654f22b7fc840be400d92a.jar"
            )
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="authoritative-mod.jar",
                project_id=12,
                file_id=34,
                expected_sha1=hashlib.sha1(content).hexdigest(),
                expected_size=len(content),
                destination=str(root / "mods"),
                allowed_hosts=("curseforge.com",),
                allow_generated_filename=True,
            )
            result, runtime, _page, _job = self._capture_with_fake_playwright(
                root,
                request,
                [FakeBrowserDownload(generated_name, content)],
            )

            self.assertEqual(result, root / "mods" / "authoritative-mod.jar")
            self.assertEqual(result.read_bytes(), content)
            self.assertTrue(runtime.context.closed)
            self.assertTrue(runtime.browser.closed)

    def test_curseforge_project_file_generated_filename_is_verified_by_exact_identity(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            path = root / "candidate.jar"
            path.write_bytes(content)
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/7092533",
                kind="jar",
                expected_filename="decocraft-3.0.4-1.20.1-slim.jar",
                project_id=796167,
                file_id=7092533,
                expected_size=len(content),
                allow_generated_filename=True,
            )

            validate_download(path, request, "796167-7092533.jar")
            with self.assertRaisesRegex(
                ValueError, "does not match authoritative metadata"
            ):
                validate_download(path, request, "796167-7092534.jar")

            unverified = DownloadRequest(
                source=request.source,
                url=request.url,
                kind="jar",
                expected_filename=request.expected_filename,
                project_id=796167,
                file_id=7092533,
                allow_generated_filename=True,
            )
            with self.assertRaisesRegex(ValueError, "cannot be verified"):
                validate_download(path, unverified, "796167-7092533.jar")

    def test_generated_filename_requires_matching_hash_or_size(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "candidate.jar"
            content = archive_bytes()
            path.write_bytes(content)
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                project_id=12,
                file_id=34,
                expected_sha1="0" * 40,
                expected_size=len(content),
                allow_generated_filename=True,
            )
            with self.assertRaisesRegex(ValueError, "SHA-1"):
                validate_download(
                    path,
                    request,
                    "0cf79028b69b49189dd1c510ee223bc9-827f716d99654f22b7fc840be400d92a.jar",
                )

            unverified = DownloadRequest(
                source="CurseForge file page",
                url=request.url,
                kind="jar",
                expected_filename="expected.jar",
                project_id=12,
                file_id=34,
                allow_generated_filename=True,
            )
            with self.assertRaisesRegex(ValueError, "cannot be verified"):
                validate_download(
                    path,
                    unverified,
                    "0cf79028b69b49189dd1c510ee223bc9-827f716d99654f22b7fc840be400d92a.jar",
                )

            wrong_size = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/mod.jar",
                kind="jar",
                expected_filename="expected.jar",
                expected_size=len(content) + 1,
            )
            with self.assertRaisesRegex(ValueError, "Expected .* bytes"):
                validate_download(path, wrong_size, "expected.jar")

    def test_playwright_normal_page_waits_for_user_initiated_download_event(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                destination=str(root / "mods"),
                allowed_hosts=("curseforge.com",),
            )
            download = FakeBrowserDownload("expected.jar", content)
            page = FakePlaywrightPage()

            def user_clicks_download():
                page.callbacks["download"](download)
                page.captured_downloads.append(download)

            page.on_wait = user_clicks_download
            runtime = FakePlaywrightRuntime(page)
            with use_fake_playwright(runtime):
                result = DownloadManager._capture_with_playwright(
                    request,
                    DownloadJob("normal-page", request),
                    root / ".barkly-downloads",
                    None,
                    None,
                    0.1,
                    lambda _job: None,
                )

            self.assertEqual(result.read_bytes(), content)
            self.assertEqual(page.captured_downloads, [download])
            self.assertTrue(runtime.context.closed)
            self.assertTrue(runtime.browser.closed)

    def test_playwright_download_timeout_closes_browser_resources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                allowed_hosts=("curseforge.com",),
            )
            runtime = FakePlaywrightRuntime(FakePlaywrightPage())
            with use_fake_playwright(runtime):
                with self.assertRaises(TimeoutError):
                    DownloadManager._capture_with_playwright(
                        request,
                        DownloadJob("timeout", request),
                        root / ".barkly-downloads",
                        None,
                        None,
                        0.01,
                        lambda _job: None,
                    )

            self.assertTrue(runtime.context.closed)
            self.assertTrue(runtime.browser.closed)
            self.assertTrue(runtime.closed)

    def test_playwright_interrupted_download_cleans_staging_and_browser_resources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                destination=str(root / "mods"),
                allowed_hosts=("curseforge.com",),
            )
            interrupted = FakeBrowserDownload(
                "expected.jar",
                failure="download interrupted",
            )
            page = FakePlaywrightPage([interrupted])
            runtime = FakePlaywrightRuntime(page)
            staging = root / ".barkly-downloads"
            with use_fake_playwright(runtime):
                with self.assertRaisesRegex(RuntimeError, "download interrupted"):
                    DownloadManager._capture_with_playwright(
                        request,
                        DownloadJob("interrupted", request),
                        staging,
                        None,
                        None,
                        0.1,
                        lambda _job: None,
                    )

            self.assertTrue(runtime.context.closed)
            self.assertTrue(runtime.browser.closed)
            self.assertTrue(runtime.closed)
            self.assertEqual(list(staging.glob("*.jar")), [])
            self.assertFalse((root / "mods" / "expected.jar").exists())

    def test_playwright_save_error_cleans_staging_and_browser_resources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                destination=str(root / "mods"),
                allowed_hosts=("curseforge.com",),
            )
            download = FakeBrowserDownload(
                "expected.jar",
                save_error="download stream ended unexpectedly",
            )
            runtime = FakePlaywrightRuntime(FakePlaywrightPage([download]))
            staging = root / ".barkly-downloads"
            with use_fake_playwright(runtime):
                with self.assertRaisesRegex(RuntimeError, "ended unexpectedly"):
                    DownloadManager._capture_with_playwright(
                        request,
                        DownloadJob("save-error", request),
                        staging,
                        None,
                        None,
                        0.1,
                        lambda _job: None,
                    )

            self.assertTrue(runtime.context.closed)
            self.assertTrue(runtime.browser.closed)
            self.assertTrue(runtime.closed)
            self.assertEqual(list(staging.glob("*.jar")), [])
            self.assertFalse((root / "mods" / "expected.jar").exists())

    def test_playwright_cancellation_cancels_download_and_closes_resources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            request = DownloadRequest(
                source="CurseForge file page",
                url="https://www.curseforge.com/minecraft/mc-mods/example/files/34",
                kind="jar",
                expected_filename="expected.jar",
                destination=str(root / "mods"),
                allowed_hosts=("curseforge.com",),
            )
            download = FakeBrowserDownload("expected.jar")
            page = FakePlaywrightPage([download])
            runtime = FakePlaywrightRuntime(page)
            job = DownloadJob("cancelled", request)
            staging = root / ".barkly-downloads"

            def cancel_after_navigation():
                job.cancel_event.set()

            page.on_goto = cancel_after_navigation
            with use_fake_playwright(runtime):
                with self.assertRaises(InterruptedError):
                    DownloadManager._capture_with_playwright(
                        request,
                        job,
                        staging,
                        None,
                        None,
                        0.1,
                        lambda _job: None,
                    )

            self.assertTrue(download.cancelled)
            self.assertTrue(runtime.context.closed)
            self.assertTrue(runtime.browser.closed)
            self.assertTrue(runtime.closed)
            self.assertFalse((root / "mods" / "expected.jar").exists())

    def test_multiple_jobs_run_concurrently_and_duplicate_identity_is_deduplicated(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = DownloadManager(root / "Downloads", max_workers=3, retries=0)
            barrier = threading.Barrier(3)

            def operation(job):
                barrier.wait(timeout=2)
                target = root / f"{job.request.file_id}.jar"
                target.write_bytes(archive_bytes())
                return target

            jobs = [
                manager.submit(
                    DownloadRequest(
                        source="test",
                        url=f"https://example.org/{file_id}.jar",
                        kind="jar",
                        expected_filename=f"{file_id}.jar",
                        project_id=1,
                        file_id=file_id,
                    ),
                    operation,
                    max_attempts=1,
                )
                for file_id in (1, 2, 3)
            ]
            duplicate = manager.submit(jobs[0].request, operation, max_attempts=1)
            self.assertEqual(duplicate.job_id, jobs[0].job_id)
            for job in jobs:
                job.future.result(timeout=3)
            self.assertEqual(
                [job.snapshot()["status"] for job in jobs], ["installed"] * 3
            )
            manager.close()

    def test_same_curseforge_file_uses_distinct_destination_jobs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            manager = DownloadManager(root / "Downloads", retries=0)

            def request(destination):
                return DownloadRequest(
                    source="CurseForge API",
                    url="https://download.curseforge.com/file.zip",
                    kind="server_zip",
                    expected_filename="file.zip",
                    project_id=72,
                    file_id=93,
                    expected_sha1=hashlib.sha1(content).hexdigest(),
                    destination=str(destination),
                    allowed_hosts=("curseforge.com",),
                )

            first_session = FakeSession([FakeResponse(content, "application/zip")])
            second_session = FakeSession([FakeResponse(content, "application/zip")])
            first = manager.download_http(
                request(root / "first"), session=first_session
            )
            second = manager.download_http(
                request(root / "second"), session=second_session
            )
            manager.close()

            self.assertNotEqual(first, second)
            self.assertTrue(first.is_file())
            self.assertTrue(second.is_file())
            self.assertEqual(len(first_session.calls), 1)
            self.assertEqual(len(second_session.calls), 1)

    def test_completed_job_is_retried_if_its_result_was_removed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            content = archive_bytes()
            request = DownloadRequest(
                source="CurseForge API",
                url="https://download.curseforge.com/file.jar",
                kind="jar",
                expected_filename="file.jar",
                project_id=72,
                file_id=94,
                destination=str(root / "mods"),
                allowed_hosts=("curseforge.com",),
            )
            manager = DownloadManager(root / "Downloads", retries=0)
            first = manager.download_http(
                request, session=FakeSession([FakeResponse(content)])
            )
            first.unlink()
            second_session = FakeSession([FakeResponse(content)])
            second = manager.download_http(request, session=second_session)
            manager.close()

            self.assertTrue(second.is_file())
            self.assertEqual(second.read_bytes(), content)
            self.assertEqual(len(second_session.calls), 1)

    def test_download_pause_resume_cancel_and_retry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = DownloadManager(root / "Downloads", max_workers=1, retries=0)
            request = DownloadRequest(
                source="test",
                url="https://example.org/retry.jar",
                kind="jar",
                expected_filename="retry.jar",
                project_id=8,
                file_id=9,
            )
            attempts = {"count": 0}

            def flaky(_job):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise ValueError("permanent first failure")
                target = root / "retry.jar"
                target.write_bytes(archive_bytes())
                return target

            failed_job = manager.submit(request, flaky, max_attempts=1)
            with self.assertRaisesRegex(ValueError, "permanent"):
                failed_job.future.result(timeout=2)
            retried = manager.retry(failed_job.job_id)
            self.assertEqual(retried.job_id, failed_job.job_id)
            retried.future.result(timeout=2)
            self.assertEqual(retried.snapshot()["status"], "installed")
            self.assertEqual(len(manager.jobs()), 1)

            started = threading.Event()

            def pausable(job):
                started.set()
                while True:
                    job.check_control()
                    time.sleep(0.01)

            pausable_job = manager.submit(
                DownloadRequest(
                    source="test",
                    url="https://example.org/pause.jar",
                    kind="jar",
                    expected_filename="pause.jar",
                    project_id=8,
                    file_id=10,
                ),
                pausable,
                max_attempts=1,
            )
            self.assertTrue(started.wait(1))
            manager.pause(pausable_job.job_id)
            self.assertEqual(pausable_job.snapshot()["status"], "paused")
            manager.resume(pausable_job.job_id)
            manager.cancel(pausable_job.job_id)
            with self.assertRaises(InterruptedError):
                pausable_job.future.result(timeout=2)
            self.assertEqual(pausable_job.snapshot()["status"], "cancelled")
            manager.close()

    def test_multiple_consecutive_retries_reuse_one_job(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = DownloadManager(root / "Downloads", retries=0)
            request = DownloadRequest(
                source="test",
                url="https://example.org/repeated.jar",
                kind="jar",
                expected_filename="repeated.jar",
                project_id=30,
                file_id=40,
            )
            attempts = {"count": 0}

            def eventually_succeeds(_job):
                attempts["count"] += 1
                if attempts["count"] < 3:
                    raise ValueError(f"attempt {attempts['count']} failed")
                target = root / "repeated.jar"
                target.write_bytes(archive_bytes())
                return target

            job = manager.submit(request, eventually_succeeds, max_attempts=1)
            for expected_attempt in (1, 2):
                with self.assertRaisesRegex(
                    ValueError, f"attempt {expected_attempt} failed"
                ):
                    job.future.result(timeout=2)
                retried = manager.retry(job.job_id)
                self.assertIs(retried, job)
                self.assertEqual(retried.job_id, job.job_id)

            job.future.result(timeout=2)
            self.assertEqual(job.snapshot()["status"], "installed")
            self.assertEqual(attempts["count"], 3)
            self.assertEqual(len(manager.jobs()), 1)
            manager.close()

    def test_resource_pack_download_routes_through_library_and_rejects_shaders(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manager = DownloadManager(root / "Downloads", retries=0)
            library = root / "server" / "resource-pack-library"
            pack = resource_pack_bytes()
            request = DownloadRequest(
                source="Resource pack CDN",
                url="https://cdn.example.org/test.zip",
                kind="resource_pack_zip",
                expected_filename="test.zip",
            )
            installed = manager.download_resource_pack(
                request,
                library,
                session=FakeSession([FakeResponse(pack, "application/zip")]),
            )
            self.assertTrue(installed.is_file())
            self.assertEqual(installed.parent, library)

            shader_bytes = archive_bytes(
                {
                    "shaders/shaders.properties": "profile=high",
                    "shaders/composite.fsh": "void main() {}",
                }
            )
            shader_request = DownloadRequest(
                source="Resource pack CDN",
                url="https://cdn.example.org/shader.zip",
                kind="resource_pack_zip",
                expected_filename="shader.zip",
            )
            with self.assertRaises(ValueError):
                manager.download_http(
                    shader_request,
                    session=FakeSession(
                        [FakeResponse(shader_bytes, "application/zip")]
                    ),
                    commit=lambda source: self._copy_to(source, root / "shader.zip"),
                )
            self.assertEqual(len(list(library.glob("*.zip"))), 1)
            manager.close()

    def test_playwright_setup_installs_dependency_and_chromium(self):
        with tempfile.TemporaryDirectory() as temp:
            requirements = Path(temp) / "requirements.txt"
            requirements.write_text("playwright>=1.50,<2\n", encoding="utf-8")
            with patch(
                "installer.download_manager.importlib.util.find_spec", return_value=None
            ):
                with patch("installer.download_manager.subprocess.check_call") as run:
                    setup_playwright("python.exe", requirements)
            self.assertEqual(run.call_count, 2)
            self.assertIn("install", run.call_args_list[0].args[0])
            self.assertEqual(
                run.call_args_list[1].args[0][-2:], ["install", "chromium"]
            )


if __name__ == "__main__":
    unittest.main()
