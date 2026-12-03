import os
import shutil
import subprocess
import re


def java_version(java: str | None = None):
    executable = java or shutil.which("java")
    if not executable:
        return None
    try:
        result = subprocess.run(
            [executable, "-version"], capture_output=True, text=True, timeout=15
        )
        text = (result.stderr or "") + (result.stdout or "")
        import re

        match = re.search(r'version "?(\d+)(?:[._])', text)
        return int(match.group(1)) if match else None
    except (OSError, subprocess.SubprocessError):
        return None


def required_java_version(minecraft_version: str) -> int:
    """Return the minimum runtime line required by common Minecraft versions."""
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", minecraft_version)
    if not match:
        raise ValueError(f"Unrecognized Minecraft version: {minecraft_version}")
    major, minor = int(match.group(1)), int(match.group(2))
    if major > 1 or (
        major == 1 and minor >= 20 and (minor > 20 or int(match.group(3) or 0) >= 5)
    ):
        return 21
    if major == 1 and minor >= 18:
        return 17
    if major == 1 and minor >= 17:
        return 16
    if major == 1 and minor >= 12:
        return 8
    return 8


def recommended_java_version(minecraft_version: str) -> int:
    """Return the recommended Java runtime line for the selected Minecraft version."""
    return required_java_version(minecraft_version)


def ensure_compatible_java(java: str | None, minecraft_version: str = "") -> int:
    if not java:
        raise RuntimeError(
            "Java was not found. Install the required Java runtime from https://adoptium.net/ and try again."
        )
    detected = java_version(java)
    if detected is None:
        raise RuntimeError(f"Could not determine the Java version at '{java}'.")
    if minecraft_version:
        required = required_java_version(minecraft_version)
        if detected < required:
            raise RuntimeError(
                f"Minecraft {minecraft_version} requires Java {required} or newer; "
                f"detected Java {detected}. Install the compatible runtime from https://adoptium.net/."
            )
    return detected
