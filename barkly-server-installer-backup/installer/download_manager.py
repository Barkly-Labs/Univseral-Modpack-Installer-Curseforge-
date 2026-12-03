import hashlib
import importlib.util
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field, replace
from email.message import Message
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import urlsplit
import webbrowser

import requests

from .browser_download import validate_jar_archive, validate_zip_archive
from .resource_pack_manager import (
    ShaderPackError,
    inspect_resource_pack,
    install_resource_pack,
)

LOGGER = logging.getLogger("barkly")
INCOMPLETE_SUFFIXES = (".crdownload", ".part", ".tmp", ".download")
DOWNLOAD_KINDS = {"jar", "server_zip", "resource_pack_zip"}
_BROWSER_GENERATED_FILENAME = re.compile(
    r"^(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
    r"(?:-(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}))?"
    r"\.(?:jar|zip)$",
    re.IGNORECASE,
)


class DownloadPageResponseError(ValueError):
    """HTTP response was a page rather than the requested archive."""


@dataclass(frozen=True)
class DownloadRequest:
    source: str
    url: str
    kind: str
    expected_filename: str = ""
    project_id: int | None = None
    file_id: int | None = None
    version: str = ""
    expected_sha1: str = ""
    expected_sha256: str = ""
    expected_size: int | None = None
    destination: str = ""
    allowed_hosts: tuple[str, ...] = ()
    compatibility: str = ""
    retryable: bool = True
    allow_generated_filename: bool = False

    def identity(self) -> tuple:
        destination = (
            os.path.normcase(os.path.abspath(os.path.expanduser(self.destination)))
            if self.destination
            else ""
        )
        if self.project_id is not None and self.file_id is not None:
            return (
                "curseforge",
                self.project_id,
                self.file_id,
                self.expected_filename.casefold(),
                self.expected_sha1.casefold(),
                self.expected_sha256.casefold(),
                self.expected_size,
                self.allow_generated_filename,
                destination,
            )
        return (
            self.source.casefold(),
            self.url,
            self.kind,
            self.expected_filename.casefold(),
            self.allow_generated_filename,
            destination,
        )


@dataclass
class DownloadJob:
    job_id: str
    request: DownloadRequest
    status: str = "queued"
    progress: float | None = 0.0
    validation_result: str = "Waiting"
    destination: str = ""
    error: str = ""
    attempt: int = 0
    result: Path | None = None
    future: object = None
    operation: Callable | None = None
    max_attempts: int = 1
    download_directory: Path | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    pause_event: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self):
        self.pause_event.set()

    def snapshot(self) -> dict:
        request = self.request
        with self._lock:
            return {
                "job_id": self.job_id,
                "file_name": request.expected_filename or f"{request.kind} download",
                "source": request.source,
                "project_id": request.project_id,
                "file_id": request.file_id,
                "version": request.version,
                "status": self.status,
                "progress": self.progress,
                "validation_result": self.validation_result,
                "destination": self.destination or request.destination,
                "error": self.error,
                "attempt": self.attempt,
                "retryable": request.retryable,
            }

    def update(
        self,
        *,
        status=None,
        progress=None,
        validation=None,
        destination=None,
        error=None,
        attempt=None,
    ):
        with self._lock:
            if status is not None:
                self.status = status
            if progress is not None:
                self.progress = max(0.0, min(100.0, float(progress)))
            if validation is not None:
                self.validation_result = validation
            if destination is not None:
                self.destination = str(destination)
            if error is not None:
                self.error = str(error)
            if attempt is not None:
                self.attempt = attempt

    def check_control(self):
        if self.cancel_event.is_set():
            raise InterruptedError("Download was cancelled.")
        if not self.pause_event.is_set():
            self.update(status="paused")
            while not self.pause_event.wait(0.1):
                if self.cancel_event.is_set():
                    raise InterruptedError("Download was cancelled.")
            self.update(status="downloading")

    def report_progress(self, current: int, total: int | None):
        if total and total > 0:
            self.update(status="downloading", progress=100.0 * current / total)
        else:
            self.update(status="downloading", progress=0.0)


def _is_retryable(exc: Exception) -> bool:
    if isinstance(
        exc, (requests.Timeout, requests.ConnectionError, ConnectionError, TimeoutError)
    ):
        return True
    return (
        isinstance(exc, requests.HTTPError)
        and exc.response is not None
        and (exc.response.status_code == 429 or exc.response.status_code >= 500)
    )


def playwright_status() -> tuple[bool, str]:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False, "Playwright is not installed."
    try:
        with sync_playwright() as playwright:
            executable = Path(playwright.chromium.executable_path)
    except (OSError, RuntimeError, PlaywrightError) as exc:
        return False, f"Playwright Chromium could not be located: {exc}"
    if not executable.is_file():
        return (
            False,
            "Playwright is installed, but Chromium is not. Use Set up Browser.",
        )
    return True, "Playwright Chromium is ready."


def setup_playwright(
    python_executable: str | Path, requirements: str | Path | None = None
):
    python = str(python_executable)
    if importlib.util.find_spec("playwright") is None:
        if requirements is not None and Path(requirements).is_file():
            subprocess.check_call(
                [python, "-m", "pip", "install", "-r", str(requirements)]
            )
        else:
            subprocess.check_call(
                [python, "-m", "pip", "install", "playwright>=1.50,<2"]
            )
    subprocess.check_call([python, "-m", "playwright", "install", "chromium"])


def _safe_filename(filename: str, kind: str) -> str:
    suffix = ".jar" if kind == "jar" else ".zip"
    if filename:
        path = Path(filename.replace("\\", "/"))
        if path.name != filename or path.suffix.casefold() != suffix:
            raise ValueError(f"Expected a {suffix} filename, got {filename!r}.")
        if any(ord(character) < 32 for character in filename):
            raise ValueError("Download filenames must not contain control characters.")
        return filename
    return f"download{suffix}"


def _click_curseforge_file_download(
    page, expected_filename: str, file_id: int | None, timeout_ms: int = 12_000
) -> bool:
    """Click the dark Download control belonging to the requested file card.

    CurseForge's file page can contain two controls named "Download": the
    large orange project CTA and the smaller per-file action.  Only click a
    control whose containing file card identifies the requested filename or
    file ID, and reject orange styling as a second safeguard.
    """
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    if not hasattr(page, "get_by_role") or (not expected_filename and not file_id):
        return False

    exact_download = re.compile(r"^\s*download\s*$", re.I)
    inspect_card = r"""(element, expected) => {
        const normalize = value => (value || '').replace(/\s+/g, ' ').trim().toLowerCase();
        const filename = normalize(expected.filename);
        const fileId = expected.fileId == null ? '' : String(expected.fileId);
        let node = element;
        for (let depth = 0; node && depth < 12; depth++, node = node.parentElement) {
            const text = normalize(node.innerText || node.textContent);
            const filenameMatch = filename && text.includes(filename);
            const idMatch = fileId && new RegExp('\\bfile\\s*id\\s*:?\\s*' + fileId + '\\b', 'i').test(text);
            if (filenameMatch || idMatch) {
                return {
                    belongsToRequestedFile: true,
                    backgroundColor: getComputedStyle(element).backgroundColor
                };
            }
        }
        return {
            belongsToRequestedFile: false,
            backgroundColor: getComputedStyle(element).backgroundColor
        };
    }"""

    expected = {"filename": expected_filename, "fileId": file_id}
    for role in ("button", "link"):
        candidates = page.get_by_role(role, name=exact_download)
        try:
            candidates.first.wait_for(
                state="visible", timeout=timeout_ms if role == "button" else 2_000
            )
        except PlaywrightTimeoutError:
            continue

        for index in range(min(candidates.count(), 12)):
            candidate = candidates.nth(index)
            if not candidate.is_visible() or not candidate.is_enabled():
                continue
            try:
                details = candidate.evaluate(inspect_card, expected)
            except Exception as exc:
                LOGGER.debug(
                    "Could not verify CurseForge Download button's file card: %s", exc
                )
                continue
            if not isinstance(details, dict) or not details.get(
                "belongsToRequestedFile"
            ):
                continue

            background = str(details.get("backgroundColor") or "")
            match = re.fullmatch(
                r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*[\d.]+)?\s*\)",
                background,
                flags=re.I,
            )
            if match:
                red, green, blue = (int(value) for value in match.groups())
                if (
                    red >= 180
                    and 55 <= green <= 190
                    and blue <= 100
                    and red > green * 1.15
                ):
                    continue
            candidate.click(timeout=5_000)
            LOGGER.info(
                "Automatically clicked the per-file CurseForge Download control "
                "for file ID %s (%s).",
                file_id,
                expected_filename,
            )
            return True

    LOGGER.info(
        "No Download control was verified inside the requested CurseForge file card "
        "(file ID %s, filename %s); no generic project CTA was clicked.",
        file_id,
        expected_filename,
    )
    return False


def _filename_matches(actual: str, expected: str) -> bool:
    if not expected or actual.casefold() == expected.casefold():
        return True
    path = Path(expected)
    prefix = f"{path.stem} ("
    suffix = f"){path.suffix}"
    if not actual.casefold().startswith(
        prefix.casefold()
    ) or not actual.casefold().endswith(suffix.casefold()):
        return False
    duplicate_number = actual[len(prefix) : -len(suffix)]
    return duplicate_number.isdecimal()


def is_internal_cached_filename(
    filename: str, project_id: int | None = None, file_id: int | None = None
) -> bool:
    """Recognize only this installer's hidden staging name for one exact CF file."""
    if project_id is None or file_id is None:
        return False
    name = Path(filename).name
    return (
        re.fullmatch(
            rf"\.{re.escape(str(project_id))}-{re.escape(str(file_id))}\."
            rf"[0-9a-f]{{32}}\.cached\.jar",
            name,
            flags=re.IGNORECASE,
        )
        is not None
    )


def is_generated_browser_filename(
    filename: str, project_id: int | None = None, file_id: int | None = None
) -> bool:
    name = Path(filename).name
    if _BROWSER_GENERATED_FILENAME.fullmatch(name):
        return True
    # Some CurseForge browser download paths replace the original archive name
    # with the stable project-file identity. Accept only the exact requested IDs.
    return bool(
        project_id is not None
        and file_id is not None
        and re.fullmatch(
            rf"{re.escape(str(project_id))}-{re.escape(str(file_id))}\.jar",
            name,
            flags=re.IGNORECASE,
        )
    )


def _filename_mismatch_has_metadata(request: DownloadRequest, filename: str) -> bool:
    if not request.allow_generated_filename:
        return False
    if request.expected_sha1 or request.expected_sha256:
        return True
    return bool(
        request.expected_size
        and is_generated_browser_filename(filename, request.project_id, request.file_id)
    )


def _response_filename(headers, final_url: str, fallback: str) -> str:
    disposition = headers.get("Content-Disposition", "")
    if disposition:
        message = Message()
        message["Content-Disposition"] = disposition
        filename = message.get_filename()
        if filename:
            filename = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
            if filename:
                return filename
    return fallback or Path(urlsplit(final_url).path).name


def _url_allowed(url: str, allowed_hosts: tuple[str, ...] = ()) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold()
    if (
        parsed.scheme.casefold() != "https"
        or not host
        or parsed.username
        or parsed.password
    ):
        return False
    if not allowed_hosts:
        return True
    return any(
        host == domain.casefold() or host.endswith("." + domain.casefold())
        for domain in allowed_hosts
    )


def _is_direct_download_url(request: DownloadRequest) -> bool:
    expected_suffix = ".jar" if request.kind == "jar" else ".zip"
    return Path(urlsplit(request.url).path).suffix.casefold() == expected_suffix


def _validate_archive_paths(archive_path: Path):
    with zipfile.ZipFile(archive_path) as archive:
        for member in archive.infolist():
            name = member.filename.replace("\\", "/")
            path = PurePosixPath(name)
            mode = (member.external_attr >> 16) & 0xFFFF
            is_drive_path = (
                bool(path.parts)
                and len(path.parts[0]) >= 2
                and path.parts[0][1] == ":"
                and path.parts[0][0].isalpha()
            )
            if (
                not name
                or path.is_absolute()
                or ".." in path.parts
                or is_drive_path
                or stat.S_ISLNK(mode)
            ):
                raise ValueError(f"Unsafe ZIP entry path: {member.filename}")


def validate_download(
    path: str | Path,
    request: DownloadRequest,
    actual_filename: str | None = None,
) -> Path:
    archive = Path(path)
    if archive.is_symlink() or not archive.is_file():
        raise ValueError(f"Downloaded file is not a regular file: {archive}")
    actual_size = archive.stat().st_size
    if actual_size <= 0:
        raise ValueError(f"Downloaded file is empty: {archive.name}")
    filename = actual_filename if actual_filename is not None else archive.name
    if request.expected_filename and not _filename_matches(
        filename, request.expected_filename
    ):
        identity = (
            f"CurseForge project {request.project_id}, file {request.file_id}: "
            if request.project_id is not None and request.file_id is not None
            else ""
        )
        verifiable_metadata = bool(
            request.expected_sha1 or request.expected_sha256 or request.expected_size
        )
        if not _filename_mismatch_has_metadata(request, filename):
            reason = (
                "browser-generated filename cannot be verified without a trusted hash or file size"
                if request.allow_generated_filename
                and is_generated_browser_filename(
                    filename, request.project_id, request.file_id
                )
                and not verifiable_metadata
                else "download filename does not match authoritative metadata"
            )
            raise ValueError(
                f"{identity}Expected '{request.expected_filename}', received '{filename}'; "
                f"{reason}."
            )
    if request.expected_size is not None and actual_size != request.expected_size:
        identity = (
            f"CurseForge project {request.project_id}, file {request.file_id}: "
            if request.project_id is not None and request.file_id is not None
            else ""
        )
        raise ValueError(
            f"{identity}Expected {request.expected_size} bytes, received {actual_size} "
            f"for '{request.expected_filename or filename}'."
        )

    if request.kind == "jar":
        validate_jar_archive(archive)
    elif request.kind == "resource_pack_zip":
        info = inspect_resource_pack(archive)
        if info.is_shader_pack:
            raise ShaderPackError(info.reason)
        if not info.valid_zip:
            raise ValueError("ZIP is not a valid Minecraft resource pack.")
    elif request.kind == "server_zip":
        validate_zip_archive(archive)
        _validate_archive_paths(archive)
    else:
        raise ValueError(f"Unsupported download kind: {request.kind}")

    if request.expected_sha1:
        digest = _hash_file(archive, "sha1")
        if digest.casefold() != request.expected_sha1.casefold():
            identity = (
                f"CurseForge project {request.project_id}, file {request.file_id}: "
                if request.project_id is not None and request.file_id is not None
                else ""
            )
            raise ValueError(
                f"{identity}SHA-1 validation failed for "
                f"'{request.expected_filename or filename}'."
            )
    if request.expected_sha256:
        digest = _hash_file(archive, "sha256")
        if digest.casefold() != request.expected_sha256.casefold():
            identity = (
                f"CurseForge project {request.project_id}, file {request.file_id}: "
                if request.project_id is not None and request.file_id is not None
                else ""
            )
            raise ValueError(
                f"{identity}SHA-256 validation failed for '{request.expected_filename or filename}'."
            )
    return archive.resolve()


def _hash_file(path: Path, algorithm: str) -> str:
    digest = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _choose_target(
    directory: Path, filename: str, request: DownloadRequest, source: Path
):
    target = directory / filename
    if not target.exists():
        return target, False
    if _hash_file(target, "sha256") == _hash_file(source, "sha256"):
        return target, True
    if request.project_id is not None and request.file_id is not None:
        target = directory / f"{request.project_id}-{request.file_id}-{filename}"
        if not target.exists():
            return target, False
        if _hash_file(target, "sha256") == _hash_file(source, "sha256"):
            return target, True
        raise FileExistsError(f"Refusing to overwrite a different download: {target}")
    path = Path(filename)
    index = 1
    while True:
        target = directory / f"{path.stem} ({index}){path.suffix}"
        if not target.exists():
            return target, False
        if _hash_file(target, "sha256") == _hash_file(source, "sha256"):
            return target, True
        index += 1


class DownloadManager:
    """Concurrent, identity-aware download queue with validation before routing."""

    def __init__(
        self,
        download_dir: str | Path,
        on_update: Callable[[dict], None] | None = None,
        max_workers: int = 3,
        retries: int = 2,
        browser_timeout: float = 900,
        browser_capture: Callable | None = None,
    ):
        if max_workers < 1 or retries < 0 or browser_timeout <= 0:
            raise ValueError(
                "Download manager worker, retry, and timeout settings are invalid."
            )
        self.download_dir = Path(download_dir).expanduser()
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.on_update = on_update
        self.max_workers = max_workers
        self.retries = retries
        self.browser_timeout = browser_timeout
        self.browser_capture = browser_capture or self._capture_with_playwright
        from concurrent.futures import ThreadPoolExecutor

        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="barkly-download"
        )
        self._lock = threading.RLock()
        self._jobs: dict[str, DownloadJob] = {}
        self._deduplicated: dict[tuple, str] = {}

    def set_download_dir(self, download_dir: str | Path):
        new_directory = Path(download_dir).expanduser()
        new_directory.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if any(
                job.status
                in {"queued", "downloading", "waiting_for_user", "paused", "retrying"}
                for job in self._jobs.values()
            ):
                raise RuntimeError(
                    "Cannot change the Downloads folder while jobs are active."
                )
            self.download_dir = new_directory

    def jobs(self) -> list[dict]:
        with self._lock:
            jobs = list(self._jobs.values())
        return [job.snapshot() for job in jobs]

    def get_job(self, job_id: str) -> DownloadJob:
        with self._lock:
            try:
                return self._jobs[job_id]
            except KeyError as exc:
                raise KeyError(f"Download job does not exist: {job_id}") from exc

    def _emit(self, job: DownloadJob):
        if self.on_update is not None:
            try:
                self.on_update(job.snapshot())
            except Exception:
                LOGGER.exception(
                    "Download queue UI update failed for job %s.", job.job_id
                )

    def _validate_request(self, request: DownloadRequest):
        if request.kind not in DOWNLOAD_KINDS:
            raise ValueError(f"Unsupported download kind: {request.kind}")
        if not request.source.strip():
            raise ValueError("Download source must be specified.")
        _safe_filename(request.expected_filename, request.kind)
        if request.expected_size is not None and (
            not isinstance(request.expected_size, int)
            or isinstance(request.expected_size, bool)
            or request.expected_size <= 0
        ):
            raise ValueError("Expected download size must be a positive integer.")
        if not isinstance(request.allow_generated_filename, bool):
            raise ValueError("allow_generated_filename must be a boolean.")
        if bool(request.project_id) != bool(request.file_id):
            raise ValueError(
                "CurseForge downloads require both project ID and file ID."
            )
        if request.project_id is not None and request.project_id < 1:
            raise ValueError("CurseForge project ID must be positive.")
        if request.file_id is not None and request.file_id < 1:
            raise ValueError("CurseForge file ID must be positive.")

    def submit(
        self,
        request: DownloadRequest,
        operation: Callable[[DownloadJob], Path],
        max_attempts: int | None = None,
    ) -> DownloadJob:
        self._validate_request(request)
        attempts = self.retries + 1 if max_attempts is None else max_attempts
        if attempts < 1:
            raise ValueError("Download attempts must be positive.")
        key = request.identity()
        with self._lock:
            previous_id = self._deduplicated.get(key)
            if previous_id:
                previous = self._jobs[previous_id]
                if previous.status not in {
                    "failed",
                    "cancelled",
                    "installed",
                    "validated",
                }:
                    return previous
                if (
                    previous.status in {"installed", "validated"}
                    and previous.result is not None
                    and previous.result.is_file()
                ):
                    return previous
            job = DownloadJob(
                job_id=uuid.uuid4().hex,
                request=request,
                operation=operation,
                max_attempts=attempts,
                download_directory=self.download_dir,
            )
            self._jobs[job.job_id] = job
            self._deduplicated[key] = job.job_id
            job.future = self._executor.submit(self._run_job, job)
        self._emit(job)
        return job

    def run(
        self,
        request: DownloadRequest,
        operation: Callable[[DownloadJob], Path],
        max_attempts: int | None = None,
    ) -> Path:
        job = self.submit(request, operation, max_attempts)
        if job.future is None:
            raise RuntimeError("Download job was not scheduled.")
        return job.future.result()

    def _run_job(self, job: DownloadJob):
        for attempt in range(1, job.max_attempts + 1):
            job.check_control()
            job.update(status="downloading", attempt=attempt, error="")
            self._emit(job)
            try:
                result = Path(job.operation(job)).resolve()
                job.check_control()
                if not result.is_file():
                    raise ValueError(
                        f"Download operation did not produce a file: {result}"
                    )
                final_status = (
                    "validated" if job.request.kind == "server_zip" else "installed"
                )
                job.update(
                    status=final_status,
                    progress=100,
                    validation="Validated",
                    destination=result,
                )
                job.result = result
                self._emit(job)
                return result
            except InterruptedError as exc:
                job.update(status="cancelled", error=str(exc))
                self._emit(job)
                raise
            except Exception as exc:
                is_retryable = _is_retryable(exc)
                if is_retryable and attempt < job.max_attempts:
                    delay = min(2 ** (attempt - 1), 8)
                    job.update(
                        status="retrying",
                        error=f"Attempt {attempt} failed; retrying: {exc}",
                    )
                    self._emit(job)
                    if job.cancel_event.wait(delay):
                        job.update(status="cancelled", error="Download was cancelled.")
                        self._emit(job)
                        raise InterruptedError("Download was cancelled.") from exc
                    continue
                job.update(
                    status="failed",
                    validation=(
                        "Rejected"
                        if isinstance(exc, ValueError)
                        else job.validation_result
                    ),
                    error=str(exc),
                )
                self._emit(job)
                raise
        raise RuntimeError("Download retry loop exited unexpectedly.")

    def pause(self, job_id: str):
        job = self.get_job(job_id)
        if job.status not in {"queued", "downloading", "waiting_for_user"}:
            raise RuntimeError(f"Cannot pause a {job.status} download.")
        job.pause_event.clear()
        job.update(status="paused")
        self._emit(job)

    def resume(self, job_id: str):
        job = self.get_job(job_id)
        if job.status != "paused":
            raise RuntimeError(f"Cannot resume a {job.status} download.")
        job.pause_event.set()
        job.update(status="downloading")
        self._emit(job)

    def cancel(self, job_id: str):
        job = self.get_job(job_id)
        if job.status in {"installed", "validated", "failed", "cancelled"}:
            raise RuntimeError(f"Cannot cancel a {job.status} download.")
        job.cancel_event.set()
        job.pause_event.set()
        if job.future is not None and job.future.cancel():
            job.update(
                status="cancelled", error="Download was cancelled before it started."
            )
        self._emit(job)

    def cancel_active(self):
        with self._lock:
            active = [
                job.job_id
                for job in self._jobs.values()
                if job.status
                in {"queued", "downloading", "waiting_for_user", "paused", "retrying"}
            ]
        for job_id in active:
            self.cancel(job_id)

    def retry(self, job_id: str) -> DownloadJob:
        with self._lock:
            job = self.get_job(job_id)
            if not job.request.retryable:
                raise RuntimeError(
                    "This download belongs to a completed installation; restart that installation to retry it."
                )
            if job.status != "failed" or job.operation is None:
                raise RuntimeError(f"Cannot retry a {job.status} download.")
            job.cancel_event.clear()
            job.pause_event.set()
            job.result = None
            job.update(
                status="queued",
                progress=0,
                validation="Waiting",
                destination="",
                error="",
                attempt=0,
            )
            try:
                job.future = self._executor.submit(self._run_job, job)
            except RuntimeError as exc:
                job.update(status="failed", error=str(exc))
                raise
        self._emit(job)
        return job

    def _persistent_cache_path(self, request: DownloadRequest) -> Path | None:
        """Return a stable cache path for an authoritative CurseForge file identity."""
        if request.project_id is None or request.file_id is None:
            return None
        suffix = ".jar" if request.kind == "jar" else ".zip"
        cache = self.download_dir / ".barkly-cache"
        cache.mkdir(parents=True, exist_ok=True)
        return cache / f"{request.project_id}-{request.file_id}{suffix}"

    def _cached_or_download(
        self, request: DownloadRequest, commit, operation, default_commit
    ) -> Path:
        # The installer supplies a commit callback when routing CurseForge mods into
        # the staged mods directory. Keep the download manager's legacy destination
        # behavior untouched for standalone/browser downloads without that callback.
        if commit is None:
            return Path(operation(None))
        cache_path = self._persistent_cache_path(request)
        if cache_path is not None and cache_path.is_file():
            # Archive integrity/hash validation is a download concern. The commit
            # callback applies installation policy (duplicate IDs, JarJar ranges,
            # filename placement). A valid cached archive must survive a policy
            # conflict so a later installation can reuse it without redownloading.
            try:
                validate_download(
                    cache_path, request, request.expected_filename or cache_path.name
                )
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                LOGGER.warning(
                    "Discarding invalid cached CurseForge archive %s: %s",
                    cache_path,
                    exc,
                )
                cache_path.unlink(missing_ok=True)
            else:
                LOGGER.info(
                    "Reusing verified cached CurseForge file: project=%s file=%s path=%s",
                    request.project_id,
                    request.file_id,
                    cache_path,
                )
                # Commit callbacks may move their input into the staged mods
                # directory. Never hand them the persistent cache object itself.
                cached_staging = cache_path.with_name(
                    f".{cache_path.stem}.{uuid.uuid4().hex}.cached{cache_path.suffix}"
                )
                try:
                    shutil.copy2(cache_path, cached_staging)
                    return Path(commit(cached_staging))
                finally:
                    cached_staging.unlink(missing_ok=True)

        def cache_then_commit(source: Path) -> Path:
            if cache_path is not None:
                temporary = cache_path.with_name(
                    f".{cache_path.stem}.{uuid.uuid4().hex}.tmp{cache_path.suffix}"
                )
                try:
                    shutil.copy2(source, temporary)
                    validate_download(
                        temporary, request, request.expected_filename or temporary.name
                    )
                    os.replace(temporary, cache_path)
                finally:
                    temporary.unlink(missing_ok=True)
            return Path(commit(source))

        return Path(operation(cache_then_commit))

    def download_http(
        self,
        request: DownloadRequest,
        commit: Callable[[Path], Path] | None = None,
        session=None,
    ) -> Path:
        return self._cached_or_download(
            request,
            commit,
            lambda wrapped_commit: self.run(
                request,
                lambda job: self._http_operation(job, request, wrapped_commit, session),
            ),
            lambda source: self._commit_to_downloads(source, request),
        )

    def _http_operation(self, job, request, commit, session):
        if not _url_allowed(request.url, request.allowed_hosts):
            raise ValueError(
                "Automated downloads require an approved HTTPS source URL."
            )
        temp_directory = self.download_dir / ".barkly-downloads"
        temp_directory.mkdir(parents=True, exist_ok=True)
        suffix = ".jar" if request.kind == "jar" else ".zip"
        partial = temp_directory / f"{job.job_id}.part"
        complete = temp_directory / f"{job.job_id}{suffix}"
        client = session or requests.Session()
        owns_client = session is None
        try:
            response_context = client.get(
                request.url, stream=True, timeout=(15, 60), allow_redirects=True
            )
            with response_context as response:
                response.raise_for_status()
                final_url = getattr(response, "url", request.url)
                if not _url_allowed(final_url, request.allowed_hosts):
                    raise ValueError(
                        "Download redirected outside its approved HTTPS source."
                    )
                actual_filename = _response_filename(
                    response.headers, final_url, request.expected_filename
                )
                content_type = response.headers.get("Content-Type", "").casefold()
                if "text/html" in content_type or "application/xhtml" in content_type:
                    raise DownloadPageResponseError(
                        "Download source returned an HTML page instead of the requested archive."
                    )
                total_header = response.headers.get("Content-Length")
                total = (
                    int(total_header)
                    if total_header and total_header.isdigit()
                    else None
                )
                received = 0
                with partial.open("xb") as output:
                    for chunk in response.iter_content(1024 * 128):
                        job.check_control()
                        if chunk:
                            output.write(chunk)
                            received += len(chunk)
                            job.report_progress(received, total)
                            self._emit(job)
                if received <= 0:
                    raise ValueError("Download source returned an empty file.")
                if total is not None and received != total:
                    raise requests.ConnectionError(
                        f"Interrupted download: expected {total} bytes, received {received}."
                    )
            os.replace(partial, complete)
            job.check_control()
            job.update(
                status="validating", validation="Checking archive and trusted hashes"
            )
            self._emit(job)
            validate_download(complete, request, actual_filename)
            job.check_control()
            result = (
                commit(complete)
                if commit
                else self._commit_to_downloads(complete, request)
            )
            return Path(result)
        finally:
            partial.unlink(missing_ok=True)
            complete.unlink(missing_ok=True)
            if owns_client:
                client.close()

    def _commit_to_downloads(self, source: Path, request: DownloadRequest) -> Path:
        directory = (
            Path(request.destination).expanduser()
            if request.destination
            else self.download_dir
        )
        directory.mkdir(parents=True, exist_ok=True)
        filename = request.expected_filename or source.name
        target, identical = _choose_target(directory, filename, request, source)
        if identical or target.resolve() == source.resolve():
            return target.resolve()
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            shutil.copy2(source, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return target.resolve()

    def download_browser(
        self,
        request: DownloadRequest,
        commit: Callable[[Path], Path] | None = None,
        selection_callback: Callable[[list[Path]], Path] | None = None,
    ) -> Path:
        return self._cached_or_download(
            request,
            commit,
            lambda wrapped_commit: self.run(
                request,
                lambda job: self._browser_operation(
                    job, request, wrapped_commit, selection_callback
                ),
                max_attempts=1,
            ),
            lambda source: (
                self._commit_to_downloads(source, request)
                if _is_direct_download_url(request)
                else self._commit_default(
                    source, request, request.expected_filename or source.name
                )
            ),
        )

    def _browser_operation(self, job, request, commit, selection_callback):
        if not _url_allowed(request.url, request.allowed_hosts):
            raise ValueError("Browser downloads require an approved HTTPS source page.")
        if _is_direct_download_url(request):
            direct_request = request
            filename = Path(urlsplit(request.url).path).name
            if not request.expected_filename and filename:
                direct_request = replace(request, expected_filename=filename)
            job.update(
                status="downloading",
                validation="Direct file URL; streaming download",
            )
            self._emit(job)
            try:
                return self._http_operation(job, direct_request, commit, session=None)
            except (requests.RequestException, DownloadPageResponseError) as exc:
                LOGGER.info(
                    "Direct HTTP download was unavailable; opening the approved browser source: %s",
                    exc,
                )
        ready, reason = playwright_status()
        if not ready:
            job.update(
                status="waiting_for_user",
                progress=0,
                validation=reason
                + " Using the default browser and Downloads-folder monitor.",
            )
            self._emit(job)
            baseline = self._directory_snapshot(self.download_dir)
            if not webbrowser.open(request.url, new=2):
                raise RuntimeError(
                    "Neither Playwright Chromium nor the default browser could be opened."
                )
            return self._wait_for_external_file(
                job, request, commit, selection_callback, baseline
            )
        return self.browser_capture(
            request,
            job,
            self.download_dir / ".barkly-downloads",
            commit,
            selection_callback,
            self.browser_timeout,
            self._emit,
        )

    @staticmethod
    def _capture_with_playwright(
        request, job, temp_directory, commit, selection_callback, timeout, emit
    ):
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright

        temp_directory.mkdir(parents=True, exist_ok=True)
        external_directory = job.download_directory or temp_directory
        baseline = DownloadManager._directory_snapshot(external_directory)
        external_seen = {}
        downloads = []
        job.update(
            status="waiting_for_user",
            progress=0,
            validation="Waiting for browser download",
        )
        emit(job)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=False, downloads_path=str(temp_directory)
            )
            context = None
            try:
                context = browser.new_context(accept_downloads=True)
                page = context.new_page()

                def handle_download(download):
                    downloads.append(download)

                page.on("download", handle_download)
                if _is_direct_download_url(request):
                    deadline = time.monotonic() + timeout
                    navigated = False
                    while not downloads and time.monotonic() < deadline:
                        job.check_control()
                        wait_ms = max(
                            1,
                            min(250, int((deadline - time.monotonic()) * 1000)),
                        )
                        try:
                            with page.expect_download(timeout=wait_ms) as download_info:
                                if not navigated:
                                    try:
                                        page.goto(
                                            request.url,
                                            wait_until="domcontentloaded",
                                            timeout=60_000,
                                        )
                                    except PlaywrightError as exc:
                                        if (
                                            "download is starting"
                                            not in str(exc).casefold()
                                        ):
                                            raise
                                        navigated = True
                                    else:
                                        navigated = True
                            captured = download_info.value
                            if captured not in downloads:
                                downloads.append(captured)
                        except PlaywrightTimeoutError:
                            if not navigated:
                                raise
                            continue
                    if not downloads:
                        raise TimeoutError(
                            f"No completed download was received from {request.url} "
                            f"within {timeout:g} seconds."
                        )
                else:
                    try:
                        page.goto(
                            request.url, wait_until="domcontentloaded", timeout=60_000
                        )
                    except PlaywrightError:
                        if not downloads:
                            raise
                    if not downloads:
                        # Start the file transfer automatically from CurseForge's
                        # dedicated Download control. Do not click the orange Install CTA.
                        try:
                            with page.expect_download(timeout=15_000) as download_info:
                                _click_curseforge_file_download(
                                    page, request.expected_filename, request.file_id
                                )
                            captured = download_info.value
                            if captured not in downloads:
                                downloads.append(captured)
                        except PlaywrightTimeoutError:
                            # Some pages open a download in a new tab or begin it
                            # asynchronously; the normal event/external-folder watcher
                            # below remains active for those cases.
                            LOGGER.info(
                                "No immediate browser download event after clicking Download; continuing to monitor."
                            )
                end_time = time.monotonic() + timeout
                while time.monotonic() < end_time:
                    job.check_control()
                    if downloads:
                        break
                    external = DownloadManager._external_candidates(
                        job, request, external_directory, baseline, external_seen
                    )
                    if external:
                        return DownloadManager._select_and_commit(
                            external, request, commit, selection_callback, job, emit
                        )
                    page.wait_for_timeout(200)
                if not downloads:
                    raise TimeoutError(
                        f"No completed download was received from {request.url} within {timeout:g} seconds."
                    )
                matching_downloads = [
                    download
                    for download in downloads
                    if not request.expected_filename
                    or _filename_matches(
                        Path(download.suggested_filename).name,
                        request.expected_filename,
                    )
                    or _filename_mismatch_has_metadata(
                        request, Path(download.suggested_filename).name
                    )
                ]
                for download in downloads:
                    if download not in matching_downloads:
                        download.cancel()
                if not matching_downloads:
                    raise ValueError(
                        "Browser did not offer the expected file "
                        f"'{request.expected_filename}'."
                    )
                staged_files = []
                try:
                    for download in matching_downloads:
                        if request.allowed_hosts and not _url_allowed(
                            download.url, request.allowed_hosts
                        ):
                            download.cancel()
                            raise ValueError(
                                "Browser download redirected outside its approved source."
                            )
                        suggested = Path(download.suggested_filename).name
                        suffix = ".jar" if request.kind == "jar" else ".zip"
                        staged = temp_directory / (
                            f"{job.job_id}-{uuid.uuid4().hex}{suffix}"
                        )
                        staged_files.append((download, staged, suggested))
                        job.update(
                            status="downloading",
                            progress=0,
                            validation="Browser is transferring the file",
                        )
                        emit(job)
                        try:
                            job.check_control()
                            download.save_as(str(staged))
                            job.check_control()
                        except InterruptedError:
                            raise
                        except PlaywrightError as exc:
                            raise RuntimeError(
                                f"Browser download failed: {exc}"
                            ) from exc
                        failure = download.failure()
                        if failure:
                            raise RuntimeError(f"Browser download failed: {failure}")
                        job.update(
                            status="validating",
                            validation="Checking archive and trusted hashes",
                        )
                        emit(job)
                        LOGGER.info(
                            "Validating CurseForge browser download: project=%s file=%s "
                            "expected=%s actual=%s",
                            request.project_id,
                            request.file_id,
                            request.expected_filename,
                            suggested,
                        )
                        validate_download(staged, request, suggested)

                    if len(staged_files) > 1:
                        if selection_callback is None:
                            raise ValueError(
                                "Several browser downloads match the expected file; "
                                "select the correct download before installation."
                            )
                        job.update(
                            status="waiting_for_user",
                            validation="Multiple valid downloads; waiting for selection",
                        )
                        emit(job)
                        candidates = [staged for _, staged, _ in staged_files]
                        selected = (
                            Path(selection_callback(candidates)).expanduser().resolve()
                        )
                        if selected not in candidates:
                            raise ValueError(
                                "Selected file was not one of the validated browser downloads."
                            )
                        chosen = next(
                            item for item in staged_files if item[1] == selected
                        )
                    else:
                        chosen = staged_files[0]
                    _, staged, suggested = chosen
                    job.check_control()
                    result = (
                        commit(staged)
                        if commit
                        else DownloadManager._commit_default(
                            staged, request, request.expected_filename or suggested
                        )
                    )
                    LOGGER.info(
                        "Validated CurseForge browser download: project=%s file=%s "
                        "expected=%s actual=%s destination=%s",
                        request.project_id,
                        request.file_id,
                        request.expected_filename,
                        suggested,
                        result,
                    )
                    return Path(result)
                finally:
                    for _, staged, _ in staged_files:
                        staged.unlink(missing_ok=True)
            except InterruptedError:
                for download in downloads:
                    try:
                        download.cancel()
                    except PlaywrightError as exc:
                        LOGGER.warning("Could not cancel browser download: %s", exc)
                raise
            finally:
                try:
                    if context is not None:
                        context.close()
                finally:
                    browser.close()

    @staticmethod
    def _directory_snapshot(directory: Path) -> dict[Path, tuple[int, int]]:
        snapshot = {}
        if not directory.is_dir():
            return snapshot
        for path in directory.iterdir():
            try:
                if path.is_file() and not path.is_symlink():
                    stat_result = path.stat()
                    snapshot[path.resolve()] = (
                        stat_result.st_size,
                        stat_result.st_mtime_ns,
                    )
            except OSError:
                continue
        return snapshot

    def _wait_for_external_file(
        self, job, request, commit, selection_callback, baseline=None
    ):
        directory = self.download_dir
        if baseline is None:
            baseline = self._directory_snapshot(directory)
        seen: dict[Path, tuple[tuple[int, int], int]] = {}
        start = time.monotonic()
        job.update(
            status="waiting_for_user",
            validation="Monitoring configured Downloads folder",
        )
        self._emit(job)
        while time.monotonic() - start < self.browser_timeout:
            job.check_control()
            candidates = self._external_candidates(
                job, request, directory, baseline, seen
            )
            if candidates:
                return self._select_and_commit(
                    candidates, request, commit, selection_callback, job, self._emit
                )
            time.sleep(0.25)
        raise TimeoutError(
            f"No complete '{request.expected_filename or request.kind}' download was detected in "
            f"{directory} within {self.browser_timeout:g} seconds."
        )

    @staticmethod
    def _external_candidates(job, request, directory, baseline, seen=None):
        if not directory.is_dir():
            return []
        seen = seen if seen is not None else {}
        candidates = []
        suffix = ".jar" if request.kind == "jar" else ".zip"
        for path in directory.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix.casefold() != suffix:
                continue
            if any(
                path.name.casefold().endswith(value) for value in INCOMPLETE_SUFFIXES
            ):
                continue
            if (
                request.expected_filename
                and not _filename_matches(path.name, request.expected_filename)
                and not _filename_mismatch_has_metadata(request, path.name)
            ):
                continue
            try:
                stat_result = path.stat()
            except OSError:
                continue
            snapshot = (stat_result.st_size, stat_result.st_mtime_ns)
            resolved = path.resolve()
            if snapshot[0] <= 0 or baseline.get(resolved) == snapshot:
                continue
            previous, count = seen.get(resolved, (None, 0))
            count = count + 1 if previous == snapshot else 0
            seen[resolved] = (snapshot, count)
            if count < 1:
                continue
            try:
                validate_download(resolved, request)
            except (OSError, ValueError, zipfile.BadZipFile):
                continue
            candidates.append(resolved)
        return sorted(
            candidates, key=lambda path: path.stat().st_mtime_ns, reverse=True
        )

    @staticmethod
    def _select_and_commit(candidates, request, commit, selection_callback, job, emit):
        if len(candidates) > 1:
            if selection_callback is None:
                raise ValueError(
                    "Several completed files match this download; select the correct file before installation."
                )
            job.update(
                status="waiting_for_user",
                validation="Multiple valid candidates; waiting for selection",
            )
            emit(job)
            selected = Path(selection_callback(candidates)).expanduser().resolve()
            if selected not in candidates:
                raise ValueError(
                    "Selected file was not one of the validated download candidates."
                )
        else:
            selected = candidates[0]
        job.check_control()
        validate_download(selected, request)
        job.update(
            status="validating", validation="Validated archive and trusted hashes"
        )
        emit(job)
        job.check_control()
        return Path(
            commit(selected)
            if commit
            else DownloadManager._commit_default(selected, request, selected.name)
        )

    @staticmethod
    def _commit_default(
        source: Path, request: DownloadRequest, filename_override: str | None = None
    ) -> Path:
        directory = (
            Path(request.destination).expanduser()
            if request.destination
            else source.parent
        )
        directory.mkdir(parents=True, exist_ok=True)
        filename = filename_override or request.expected_filename or source.name
        target = directory / filename
        if source.resolve() == target.resolve():
            return target.resolve()
        target, identical = _choose_target(directory, filename, request, source)
        if identical or target.resolve() == source.resolve():
            return target.resolve()
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            shutil.copy2(source, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return target.resolve()

    def download_resource_pack(
        self,
        request: DownloadRequest,
        library: str | Path,
        exclusion_rules: list[str] | tuple[str, ...] = (),
        session=None,
    ) -> Path:
        if request.kind != "resource_pack_zip":
            raise ValueError(
                "Resource-pack routing requires a resource_pack_zip request."
            )
        filename = request.expected_filename or Path(urlsplit(request.url).path).name
        if not filename or Path(filename).suffix.casefold() != ".zip":
            raise ValueError(
                "A resource-pack download must have an expected .zip filename."
            )
        request = replace(request, expected_filename=filename)

        def install(source):
            result = install_resource_pack(
                source,
                library,
                exclusion_rules,
                install_filename=filename,
            )
            return Path(result.info.path)

        return self.download_http(request, commit=install, session=session)

    def close(self, wait: bool = False):
        self._executor.shutdown(wait=wait, cancel_futures=True)
