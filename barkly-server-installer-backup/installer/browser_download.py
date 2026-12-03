import logging
import re
import threading
import time
import webbrowser
import zipfile
from pathlib import Path
from urllib.parse import urlparse

LOGGER = logging.getLogger("barkly")
INCOMPLETE_SUFFIXES = (".crdownload", ".part", ".tmp", ".download")
VERIFIED_CURSEFORGE_FILE_PAGES = {
    (
        79616,
        7092533,
    ): "https://www.curseforge.com/minecraft/mc-mods/decocraft/files/7092533",
    (
        1700252,
        9307455,
    ): "https://www.curseforge.com/minecraft/mc-mods/power-generators/files/9307455",
    (
        1600514,
        9307053,
    ): "https://www.curseforge.com/minecraft/mc-mods/create-quarry/files/9307053",
    (
        1303234,
        6748857,
    ): "https://www.curseforge.com/minecraft/mc-mods/deadout-medical-supplies/files/6748857",
}


def _file_snapshot(path: Path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _modified_time(path: Path) -> int:
    snapshot = _file_snapshot(path)
    return snapshot[1] if snapshot else 0


class MultipleValidArchivesError(RuntimeError):
    def __init__(self, candidates: list[Path]):
        self.candidates = candidates
        super().__init__(
            "More than one complete server-pack ZIP was found. Select the correct archive."
        )


class MultipleJarDownloadsError(RuntimeError):
    def __init__(self, candidates: list[Path]):
        self.candidates = candidates
        super().__init__(
            "More than one matching mod JAR was downloaded. Select the correct file."
        )


def curseforge_file_page_url(
    project_id: int,
    file_id: int,
    verified_file_pages: dict[str, str] | None = None,
    verified_slug: str | None = None,
) -> str:
    if project_id < 1 or file_id < 1:
        raise ValueError("CurseForge project and file IDs must be positive integers.")
    page_url = VERIFIED_CURSEFORGE_FILE_PAGES.get((project_id, file_id))
    if page_url is None and verified_file_pages:
        page_url = verified_file_pages.get(f"{project_id}:{file_id}")
    if page_url is not None:
        if not isinstance(page_url, str):
            raise ValueError(
                f"Verified CurseForge file page for {project_id}:{file_id} must be a URL string."
            )
        parsed = urlparse(page_url)
        parts = parsed.path.strip("/").split("/")
        if (
            parsed.scheme != "https"
            or parsed.hostname != "www.curseforge.com"
            or len(parts) != 5
            or parts[:2] != ["minecraft", "mc-mods"]
            or parts[3] != "files"
            or parts[4] != str(file_id)
        ):
            raise ValueError(
                f"Verified CurseForge file page for {project_id}:{file_id} must use the official "
                "minecraft/mc-mods/<slug>/files/<fileID> URL."
            )
        return page_url
    if verified_slug and re.fullmatch(r"[a-z0-9][a-z0-9-]*", verified_slug):
        return f"https://www.curseforge.com/minecraft/mc-mods/{verified_slug}/files/{file_id}"
    raise ValueError(
        f"No verified CurseForge file page metadata is available for project {project_id}, file {file_id}."
    )


def open_download_page(url: str) -> None:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Enter a valid server-pack download page URL (http or https).")
    if not webbrowser.open(url.strip(), new=2):
        raise RuntimeError("The default browser could not be opened.")
    LOGGER.info("Opened configured server pack download page.")


def validate_jar_archive(
    path: str | Path, expected_filename: str | None = None
) -> Path:
    archive = Path(path).expanduser()
    if (
        archive.is_symlink()
        or not archive.is_file()
        or archive.suffix.lower() != ".jar"
    ):
        raise ValueError(f"Not a JAR archive: {archive}")
    if expected_filename and not _matches_expected_jar_name(
        archive.name, expected_filename
    ):
        raise ValueError(
            f"Downloaded filename '{archive.name}' does not match expected mod file '{expected_filename}'."
        )
    try:
        with zipfile.ZipFile(archive) as jar:
            bad_member = jar.testzip()
            if bad_member:
                raise ValueError(
                    f"JAR integrity check failed for '{bad_member}' in {archive.name}."
                )
            entries = {name.replace("\\", "/").casefold() for name in jar.namelist()}
            if not (
                "meta-inf/manifest.mf" in entries
                or "meta-inf/mods.toml" in entries
                or "fabric.mod.json" in entries
                or "quilt.mod.json" in entries
                or "mcmod.info" in entries
                or any(name.endswith(".class") for name in entries)
            ):
                raise ValueError(
                    f"JAR archive '{archive.name}' does not contain a Java manifest, "
                    "mod metadata, or class files."
                )
    except (zipfile.BadZipFile, EOFError, OSError) as exc:
        LOGGER.exception("Downloaded JAR validation failed: %s", archive)
        raise ValueError(
            f"Invalid or incomplete JAR archive '{archive}': {exc}"
        ) from exc
    return archive.resolve()


def _matches_expected_jar_name(name: str, expected_filename: str) -> bool:
    if name.casefold() == expected_filename.casefold():
        return True
    expected = Path(expected_filename)
    pattern = rf"{re.escape(expected.stem)} \(\d+\){re.escape(expected.suffix)}"
    return re.fullmatch(pattern, name, flags=re.IGNORECASE) is not None


def wait_for_jar_download(
    download_dir: str | Path,
    expected_filename: str,
    timeout: float = 900,
    poll_interval: float = 2,
    cancel_event: threading.Event | None = None,
    selection_callback=None,
    on_start=None,
) -> Path:
    """Wait for a new, stable JAR matching the requested CurseForge filename."""
    directory = Path(download_dir).expanduser()
    expected = Path(expected_filename).name
    if not expected or Path(expected).suffix.lower() != ".jar":
        raise ValueError(
            f"Expected mod filename must be a JAR name, got: {expected_filename!r}"
        )
    if timeout <= 0 or poll_interval <= 0:
        raise ValueError(
            "Download monitoring timeout and poll interval must be positive."
        )
    if not directory.is_dir():
        raise FileNotFoundError(f"Downloads folder does not exist: {directory}")

    seen = {
        path.resolve(): _file_snapshot(path)
        for path in directory.iterdir()
        if path.is_file() and _file_snapshot(path) is not None
    }
    if cancel_event and cancel_event.is_set():
        raise InterruptedError("CurseForge mod download monitoring was cancelled.")
    if on_start is not None:
        on_start()

    start = time.monotonic()
    stable_sizes: dict[Path, tuple[tuple[int, int], int]] = {}
    while time.monotonic() - start < timeout:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("CurseForge mod download monitoring was cancelled.")
        candidates = []
        for path in directory.iterdir():
            if (
                path.is_symlink()
                or not path.is_file()
                or not _matches_expected_jar_name(path.name, expected)
            ):
                continue
            snapshot = _file_snapshot(path)
            if snapshot is None or snapshot[0] <= 0:
                continue
            previous_snapshot, stable_count = stable_sizes.get(path, (None, 0))
            stable_count = stable_count + 1 if snapshot == previous_snapshot else 0
            stable_sizes[path] = (snapshot, stable_count)
            if stable_count < 1:
                continue
            if path.resolve() in seen and snapshot == seen[path.resolve()]:
                continue
            candidates.append(path.resolve())

        candidates.sort(key=_modified_time, reverse=True)
        if candidates:
            valid = []
            invalid = []
            for candidate in candidates:
                try:
                    validate_jar_archive(candidate, expected)
                    valid.append(candidate)
                except ValueError as exc:
                    invalid.append(f"{candidate.name}: {exc}")
            if invalid and not valid:
                raise ValueError(
                    "Downloaded mod file failed validation: " + "; ".join(invalid)
                )
            if len(valid) == 1:
                return valid[0]
            if selection_callback is None:
                raise MultipleJarDownloadsError(valid)
            selected = Path(selection_callback(valid)).expanduser().resolve()
            if selected not in valid:
                raise ValueError(
                    "Selected mod JAR was not one of the validated downloads."
                )
            return selected
        if cancel_event:
            cancel_event.wait(poll_interval)
        else:
            time.sleep(poll_interval)

    unexpected = []
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".jar":
            continue
        if _matches_expected_jar_name(path.name, expected):
            continue
        snapshot = _file_snapshot(path)
        if snapshot is not None and (
            path.resolve() not in seen or snapshot != seen[path.resolve()]
        ):
            unexpected.append(path.name)
    detail = (
        " New JAR(s) had unexpected names: " + ", ".join(sorted(unexpected)) + "."
        if unexpected
        else ""
    )
    raise TimeoutError(
        f"No complete '{expected}' JAR was detected in {directory} within {timeout:g} seconds.{detail}"
    )


def validate_zip_archive(path: str | Path) -> Path:
    archive = Path(path)
    if not archive.is_file() or archive.suffix.lower() != ".zip":
        raise ValueError(f"Not a ZIP archive: {archive}")
    try:
        with zipfile.ZipFile(archive) as zip_file:
            bad_member = zip_file.testzip()
            if bad_member:
                raise ValueError(
                    f"Corrupted ZIP archive; CRC check failed for '{bad_member}'."
                )
    except (zipfile.BadZipFile, EOFError, OSError) as exc:
        LOGGER.exception("Server pack archive validation failed: %s", archive)
        raise ValueError(
            f"Invalid or incomplete ZIP archive '{archive}': {exc}"
        ) from exc
    except ValueError:
        LOGGER.exception("Server pack archive validation failed: %s", archive)
        raise
    return archive.resolve()


def complete_zip_candidates(download_dir: str | Path) -> list[Path]:
    directory = Path(download_dir).expanduser()
    if not directory.is_dir():
        raise FileNotFoundError(f"Downloads folder does not exist: {directory}")
    candidates = []
    for path in directory.iterdir():
        if not path.is_file() or path.suffix.lower() != ".zip":
            continue
        if any(path.name.lower().endswith(suffix) for suffix in INCOMPLETE_SUFFIXES):
            continue
        try:
            validate_zip_archive(path)
            candidates.append(path.resolve())
        except ValueError:
            LOGGER.info("Ignoring incomplete or invalid ZIP candidate: %s", path)
    return sorted(candidates, key=_modified_time, reverse=True)


def wait_for_server_pack(
    download_dir: str | Path,
    timeout: float = 900,
    poll_interval: float = 2,
    selection_callback=None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Wait for a complete ZIP; ask the callback when multiple valid ZIPs exist."""
    directory = Path(download_dir).expanduser()
    if timeout <= 0 or poll_interval <= 0:
        raise ValueError(
            "Download monitoring timeout and poll interval must be positive."
        )
    if not directory.is_dir():
        raise FileNotFoundError(f"Downloads folder does not exist: {directory}")

    start = time.monotonic()
    stable_sizes: dict[Path, tuple[int, int]] = {}
    seen = {}
    for path in directory.iterdir():
        if path.is_file():
            snapshot = _file_snapshot(path)
            if snapshot is not None:
                seen[path.resolve()] = snapshot
    LOGGER.info(
        "Monitoring Downloads folder for a completed server-pack ZIP: %s", directory
    )

    while time.monotonic() - start < timeout:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Server pack download monitoring was cancelled.")
        candidates = []
        for path in directory.iterdir():
            if not path.is_file() or path.suffix.lower() != ".zip":
                continue
            if any(
                path.name.lower().endswith(suffix) for suffix in INCOMPLETE_SUFFIXES
            ):
                continue
            snapshot = _file_snapshot(path)
            if snapshot is None:
                continue
            size = snapshot[0]
            previous_size, stable_count = stable_sizes.get(path, (-1, 0))
            stable_count = stable_count + 1 if size == previous_size and size > 0 else 0
            stable_sizes[path] = (size, stable_count)
            if stable_count < 1:
                continue
            try:
                validate_zip_archive(path)
            except ValueError:
                continue
            candidates.append(path.resolve())

        candidates.sort(key=_modified_time, reverse=True)
        candidates = [
            path
            for path in candidates
            if path not in seen or _file_snapshot(path) != seen[path]
        ]
        if len(candidates) == 1:
            LOGGER.info("Detected completed server-pack archive: %s", candidates[0])
            return candidates[0]
        if len(candidates) > 1:
            if selection_callback is None:
                raise MultipleValidArchivesError(candidates)
            selected = Path(selection_callback(candidates)).expanduser().resolve()
            if selected not in candidates:
                raise ValueError(
                    "Selected archive was not one of the validated ZIP candidates."
                )
            LOGGER.info("User selected server-pack archive: %s", selected)
            return selected
        if cancel_event:
            cancel_event.wait(poll_interval)
        else:
            time.sleep(poll_interval)

    raise TimeoutError(
        f"No complete server-pack ZIP was detected in {directory} within {timeout:g} seconds."
    )
