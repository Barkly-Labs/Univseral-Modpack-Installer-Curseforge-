import hashlib
import json
import logging
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("barkly")
MANIFEST_NAME = ".backup-manifest.json"


class BackupError(RuntimeError):
    """Raised when a backup cannot be created safely."""


def _directory_size(source: Path) -> int:
    total = 0
    for root, dirs, files in os.walk(source):
        dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
        for name in files:
            path = Path(root) / name
            if path.is_symlink():
                continue
            try:
                total += path.stat().st_size
            except OSError as exc:
                raise BackupError(
                    f"Could not inspect '{path}' during backup: {exc}"
                ) from exc
    return total


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_manifest(source: Path, backup: Path) -> dict[str, Any]:
    files: dict[str, str] = {}
    directories: list[str] = []
    for root, dirs, names in os.walk(backup):
        root_path = Path(root)
        relative_root = root_path.relative_to(backup)
        if relative_root != Path("."):
            directories.append(relative_root.as_posix())
        for name in dirs:
            relative = (root_path / name).relative_to(backup)
            if relative.as_posix() not in directories:
                directories.append(relative.as_posix())
        for name in names:
            if name == MANIFEST_NAME:
                continue
            path = root_path / name
            relative = path.relative_to(backup).as_posix()
            files[relative] = _sha256(path)
    manifest = {
        "source": source.name,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "files": files,
        "directories": sorted(directories),
    }
    (backup / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    return manifest


def verify_backup(backup: Path) -> bool:
    if not backup.is_dir():
        raise BackupError(f"Backup directory does not exist: {backup}")
    manifest_path = backup / MANIFEST_NAME
    if not manifest_path.is_file():
        raise BackupError(f"Backup integrity manifest is missing: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BackupError(f"Backup integrity manifest is unreadable: {exc}") from exc
    for relative, expected_hash in manifest.get("files", {}).items():
        path = backup / relative
        if not path.is_file():
            raise BackupError(f"Backup file is missing: {relative}")
        try:
            actual_hash = _sha256(path)
        except OSError as exc:
            raise BackupError(
                f"Could not verify backup file '{relative}': {exc}"
            ) from exc
        if actual_hash != expected_hash:
            raise BackupError(f"Backup integrity check failed for '{relative}'")
    for relative in manifest.get("directories", []):
        if not (backup / relative).is_dir():
            raise BackupError(f"Backup directory is missing: {relative}")
    return True


def backup_directory(
    source: os.PathLike[str] | str,
    backup_root: os.PathLike[str] | str,
    label: str | None = None,
) -> Path:
    """Create a timestamped, integrity-verified copy of source."""
    source_path = Path(source).expanduser()
    backup_path = Path(backup_root).expanduser()

    if not source_path.exists():
        raise FileNotFoundError(
            f"Backup source directory does not exist: {source_path}"
        )
    if not source_path.is_dir():
        raise NotADirectoryError(f"Backup source is not a directory: {source_path}")
    if not os.access(source_path, os.R_OK):
        raise PermissionError(f"Backup source is not readable: {source_path}")

    backup_path.mkdir(parents=True, exist_ok=True)
    required_bytes = _directory_size(source_path)
    try:
        free_bytes = shutil.disk_usage(backup_path).free
    except OSError as exc:
        raise BackupError(
            f"Could not determine available backup disk space: {exc}"
        ) from exc
    if free_bytes <= required_bytes:
        raise BackupError(
            f"Insufficient disk space for backup: need {required_bytes} bytes, "
            f"only {free_bytes} bytes available"
        )

    backup_label = label or source_path.name or "backup"
    safe_label = "".join(
        char if char.isalnum() or char in ("-", "_") else "-" for char in backup_label
    )
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    final_path = backup_path / f"{safe_label}-{timestamp}-{uuid.uuid4().hex[:8]}"
    staging_path = backup_path / f".{final_path.name}.tmp"

    if final_path.exists() or staging_path.exists():
        raise BackupError(
            f"Refusing to overwrite an existing backup target: {final_path}"
        )

    LOGGER.info("Creating backup of %s in %s", source_path, final_path)
    try:
        staging_path.mkdir(parents=False, exist_ok=False)
        staged_source = staging_path / "content"
        shutil.copytree(source_path, staged_source, copy_function=shutil.copy2)
        staged_source.rename(final_path)
        staging_path.rmdir()
        _write_manifest(source_path, final_path)
        verify_backup(final_path)
    except (OSError, shutil.Error) as exc:
        if staging_path.exists():
            shutil.rmtree(staging_path, ignore_errors=True)
        if final_path.exists():
            shutil.rmtree(final_path, ignore_errors=True)
        LOGGER.exception("Failed to create backup from %s", source_path)
        raise BackupError(
            f"Failed to copy backup source '{source_path}': {exc}"
        ) from exc
    except Exception:
        if staging_path.exists():
            shutil.rmtree(staging_path, ignore_errors=True)
        if final_path.exists():
            shutil.rmtree(final_path, ignore_errors=True)
        raise

    LOGGER.info("Backup created and verified: %s", final_path)
    return final_path


def rollback(backup: os.PathLike[str] | str, target: os.PathLike[str] | str) -> None:
    backup_path = Path(backup).expanduser()
    target_path = Path(target).expanduser()
    verify_backup(backup_path)
    if target_path.exists():
        if not target_path.is_dir():
            raise BackupError(f"Rollback target is not a directory: {target_path}")
        shutil.rmtree(target_path)
    try:
        shutil.copytree(backup_path, target_path)
        (target_path / MANIFEST_NAME).unlink(missing_ok=True)
    except (OSError, shutil.Error) as exc:
        LOGGER.exception(
            "Failed to roll back backup %s to %s", backup_path, target_path
        )
        raise BackupError(f"Failed to restore backup '{backup_path}': {exc}") from exc
    LOGGER.info("Backup restored: %s -> %s", backup_path, target_path)
