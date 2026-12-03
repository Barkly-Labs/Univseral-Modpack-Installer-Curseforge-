import hashlib
import logging
import shutil
import zipfile
from pathlib import Path
import requests
import re
from collections.abc import Callable

LOGGER = logging.getLogger("barkly")


def safe_extract(
    archive_path: str | Path,
    destination: str | Path,
    include: Callable[[zipfile.ZipInfo], bool] | None = None,
) -> Path:
    """Safely extract a ZIP archive without overwriting existing files."""
    archive = Path(archive_path)
    destination_path = Path(destination)
    destination_path.mkdir(parents=True, exist_ok=True)
    root = destination_path.resolve()
    created_files: list[Path] = []
    created_directories: list[Path] = []

    def remove_partial_output() -> None:
        for path in reversed(created_files):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                LOGGER.exception("Could not remove partial extracted file: %s", path)
        for path in reversed(created_directories):
            try:
                path.rmdir()
            except OSError:
                LOGGER.exception(
                    "Could not remove partial extracted directory: %s", path
                )

    try:
        with zipfile.ZipFile(archive) as zip_file:
            members = zip_file.infolist()
            validated: list[tuple[zipfile.ZipInfo, Path]] = []

            for member in members:
                # ZIP names use forward slashes; normalize backslashes as separators
                # too so Windows-style traversal is rejected on every platform.
                name = member.filename.replace("\\", "/")
                path = Path(name)
                if (
                    path.is_absolute()
                    or (path.parts and path.parts[0].endswith(":"))
                    or ".." in path.parts
                ):
                    raise ValueError(f"Unsafe ZIP entry path: {member.filename}")

                target = (root / Path(*path.parts)).resolve()
                if target != root and root not in target.parents:
                    raise ValueError(f"Unsafe ZIP entry path: {member.filename}")

                current = root
                for part in path.parts[:-1] if not member.is_dir() else path.parts:
                    current = current / part
                    if current.is_symlink():
                        raise ValueError(
                            f"ZIP entry traverses a symbolic link: {member.filename}"
                        )

                if include is not None and not include(member):
                    continue
                if member.is_dir():
                    if target.exists() and not target.is_dir():
                        raise FileExistsError(
                            f"Cannot create directory over an existing file: {target}"
                        )
                elif target.exists():
                    raise FileExistsError(
                        f"Refusing to overwrite existing file: {target}"
                    )
                validated.append((member, target))

            for member, target in validated:
                if member.is_dir():
                    if not target.exists():
                        target.mkdir(parents=True, exist_ok=False)
                        created_directories.append(target)
                    LOGGER.info("Created archive directory: %s", target)
                    continue

                parent = target.parent
                missing_parents = []
                while parent != root and not parent.exists():
                    missing_parents.append(parent)
                    parent = parent.parent
                for directory in reversed(missing_parents):
                    directory.mkdir()
                    created_directories.append(directory)
                with zip_file.open(member, "r") as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                created_files.append(target)
                if len(created_files) % 100 == 0:
                    LOGGER.info(
                        "Extracted %d files so far into %s", len(created_files), root
                    )

        LOGGER.info("Extracted %d files into %s", len(created_files), root)
        return root
    except (zipfile.BadZipFile, EOFError) as exc:
        LOGGER.exception("Invalid or corrupted ZIP archive: %s", archive)
        remove_partial_output()
        raise ValueError(
            f"Invalid or corrupted ZIP archive '{archive}': {exc}"
        ) from exc
    except Exception:
        LOGGER.exception("Failed to extract ZIP archive %s into %s", archive, root)
        remove_partial_output()
        raise


def download(url: str, destination: Path, expected_sha256: str = "") -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not url:
        raise ValueError("The dedicated server pack download URL is not configured.")
    headers = {}
    mode = "wb"
    if destination.exists():
        size = destination.stat().st_size
        if size:
            headers["Range"] = f"bytes={size}-"
            mode = "ab"

    def save_response(response, write_mode: str) -> None:
        if response.status_code not in (200, 206):
            raise RuntimeError(
                f"Server pack download failed: HTTP {response.status_code}"
            )
        if write_mode == "ab" and response.status_code == 200:
            write_mode = "wb"
        with destination.open(write_mode) as output:
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    output.write(chunk)

    with requests.Session() as session:
        with session.get(
            url, stream=True, headers=headers, timeout=60, allow_redirects=True
        ) as response:
            content_type = response.headers.get("Content-Type", "")
            if "drive.google.com" in response.url and "text/html" in content_type:
                token_match = re.search(r"confirm=([0-9A-Za-z_-]+)", response.text)
                if not token_match:
                    raise RuntimeError(
                        "Google Drive returned a confirmation page; the file may require access approval."
                    )
                confirmed_url = (
                    url
                    + ("&" if "?" in url else "?")
                    + "confirm="
                    + token_match.group(1)
                )
                with session.get(
                    confirmed_url,
                    stream=True,
                    headers=headers,
                    timeout=60,
                    allow_redirects=True,
                ) as confirmed_response:
                    if "text/html" in confirmed_response.headers.get(
                        "Content-Type", ""
                    ):
                        raise RuntimeError(
                            "Google Drive confirmation did not return an archive."
                        )
                    save_response(confirmed_response, mode)
            else:
                save_response(response, mode)
    if zipfile.is_zipfile(destination) is False and "drive.google.com" in url:
        raise RuntimeError(
            "Google Drive returned an invalid archive. The file may require access approval or the share link is unavailable."
        )
    if expected_sha256:
        digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        if digest.lower() != expected_sha256.lower():
            raise RuntimeError("SHA-256 mismatch for downloaded server pack.")
    return destination
