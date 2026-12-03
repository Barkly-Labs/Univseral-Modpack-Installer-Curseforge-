import shutil
import zipfile
import tempfile
from pathlib import Path
from .modpack_downloader import download, safe_extract
from .backup_manager import backup_directory


def find_world_root(extract_dir: Path):
    for path in [extract_dir, *extract_dir.rglob("*")]:
        if path.is_dir() and (path / "level.dat").exists():
            return path
    raise ValueError(
        "Downloaded archive does not contain a valid Minecraft world (level.dat was not found)."
    )


def install_world(
    url: str, server_dir: Path, archive: Path, replace_existing: bool = False
) -> Path:
    download(url, archive)
    if not zipfile.is_zipfile(archive):
        raise ValueError("The downloaded world is not a valid ZIP archive.")
    server_dir.mkdir(parents=True, exist_ok=True)
    target = server_dir / "world"
    with tempfile.TemporaryDirectory(
        prefix=".barkly-world-", dir=server_dir
    ) as temporary:
        workspace = Path(temporary)
        extract_dir = workspace / "extracted"
        safe_extract(archive, extract_dir)
        source = find_world_root(extract_dir)
        staged_world = workspace / "world"
        shutil.copytree(source, staged_world)
        if target.exists():
            if not replace_existing:
                raise FileExistsError(
                    "An existing world was kept. Explicit replacement approval is required."
                )
            backup_directory(target, server_dir.parent / "backups", label="world")
            old_world = workspace / "previous-world"
            target.rename(old_world)
            try:
                staged_world.rename(target)
            except OSError:
                old_world.rename(target)
                raise
        else:
            staged_world.rename(target)
    return target
