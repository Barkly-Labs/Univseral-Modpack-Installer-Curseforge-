import os
import shutil
import subprocess
import sys
from pathlib import Path
import socket
import psutil
import platform


def windows_display_version():
    if sys.platform != "win32":
        return {"name": platform.system(), "build": platform.release()}
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
        ) as key:
            product, _ = winreg.QueryValueEx(key, "ProductName")
            build, _ = winreg.QueryValueEx(key, "CurrentBuild")
        return {"name": product, "build": build}
    except Exception:
        return {"name": platform.platform(), "build": platform.version()}


def detect():
    return {
        "os": windows_display_version(),
        "architecture": platform.machine(),
        "ram_bytes": psutil.virtual_memory().total,
        "disk_bytes": psutil.disk_usage(str(Path.home().anchor)).free,
        "python": sys.version,
        "java": shutil.which("java"),
        "lan_ipv4": lan_ipv4(),
    }


def lan_ipv4():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
