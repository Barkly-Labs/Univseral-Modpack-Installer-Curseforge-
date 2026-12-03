"""Centralized asynchronous console/file logging for Barkly Server Installer."""

from __future__ import annotations

import logging
import os
import queue
import re
import sys
import threading
from logging.handlers import QueueHandler, QueueListener
from pathlib import Path
from typing import TextIO

try:  # Colorama is optional so logging still works in minimal environments.
    from colorama import Fore, Style, just_fix_windows_console
except ImportError:  # pragma: no cover - exercised on systems without Colorama
    Fore = Style = None
    just_fix_windows_console = None


_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_COLORAMA_LOCK = threading.Lock()
_COLORAMA_INITIALIZED = False

# ANSI fallback keeps color support useful if Colorama is unavailable.
_ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "gray": "\033[90m",
    "cyan": "\033[96m",
    "green": "\033[92m",
    "yellow": "\033[93m",
    "red": "\033[91m",
    "blue": "\033[94m",
    "purple": "\033[95m",
    "magenta": "\033[95m",
    "pink": "\033[95m",
}

_CATEGORY_COLORS = {
    "DEBUG": "gray",
    "INFO": "cyan",
    "SUCCESS": "green",
    "WARNING": "yellow",
    "ERROR": "red",
    "CRITICAL": "red_bold",
    "DOWNLOAD": "blue",
    "CACHE": "purple",
    "INSPECT": "magenta",
    "DEPENDENCY": "cyan",
    "COMPAT": "pink",
    "FORGE": "yellow",
    "STARTUP": "green",
    "INSTALL": "green",
    "MANIFEST": "cyan",
    "SERVER": "green",
}


def strip_ansi(value: str) -> str:
    """Remove ANSI escape sequences before writing messages to disk."""
    return _ANSI_RE.sub("", str(value))


def _category(record: logging.LogRecord) -> str:
    explicit = getattr(record, "category", None)
    if explicit:
        return str(explicit).upper()[:12]
    if record.levelno >= logging.CRITICAL:
        return "CRITICAL"
    if record.levelno >= logging.ERROR:
        return "ERROR"
    if record.levelno >= logging.WARNING:
        return "WARNING"
    if record.levelno <= logging.DEBUG:
        return "DEBUG"

    message = record.getMessage().casefold()
    rules = (
        ("DOWNLOAD", ("files processed", "downloads processed", "download progress")),
        ("INSPECT", ("archives inspected", "jars inspected", "files inspected")),
        (
            "INSTALL",
            ("mods approved for installation", "mods installed", "files installed"),
        ),
        ("CACHE", ("cache hit", "cached", "reusing verified cached", "cache entry")),
        ("DOWNLOAD", ("download", "downloading", "downloaded", "browser-assisted")),
        (
            "INSPECT",
            (
                "inspect",
                "inspection",
                "archive metadata",
                "mods.toml",
                "fabric.mod.json",
            ),
        ),
        (
            "COMPAT",
            (
                "compatibility",
                "client-only",
                "both-side",
                "server-only",
                "server compatible",
            ),
        ),
        (
            "DEPENDENCY",
            ("dependenc", "jar-in-jar", "embedded provider", "required mod"),
        ),
        ("MANIFEST", ("manifest", "modpack metadata", "pack discovery")),
        ("STARTUP", ("startup", "server process", "server started", "server stopped")),
        ("FORGE", ("forge", "eula", "server properties")),
        (
            "SUCCESS",
            (
                "successfully",
                "completed successfully",
                "validated successfully",
                "approved for server",
                "installation complete",
                " ready",
            ),
        ),
        (
            "INSTALL",
            (
                " installed",
                "installing",
                "installation stage",
                "mods approved for installation",
                "mods installed",
                "files installed",
            ),
        ),
    )
    for category, needles in rules:
        if any(needle in message for needle in needles):
            return category
    return "INFO"


def _color_code(name: str) -> str:
    if Fore is not None and Style is not None:
        color_map = {
            "gray": Fore.LIGHTBLACK_EX,
            "cyan": Fore.LIGHTCYAN_EX,
            "green": Fore.LIGHTGREEN_EX,
            "yellow": Fore.LIGHTYELLOW_EX,
            "red": Fore.LIGHTRED_EX,
            "blue": Fore.LIGHTBLUE_EX,
            "purple": Fore.MAGENTA,
            "magenta": Fore.LIGHTMAGENTA_EX,
            "pink": Fore.LIGHTMAGENTA_EX,
        }
        if name == "red_bold":
            return Style.BRIGHT + Fore.LIGHTRED_EX
        return color_map.get(name, Fore.WHITE)
    if name == "red_bold":
        return _ANSI["bold"] + _ANSI["red"]
    return _ANSI.get(name, "")


class ConsoleFormatter(logging.Formatter):
    """Compact, semantic ANSI formatter for interactive terminals."""

    def __init__(self, stream: TextIO, *, force_color: bool | None = None):
        super().__init__()
        self.stream = stream
        if force_color is None:
            force_color = (
                bool(getattr(stream, "isatty", lambda: False)())
                and "NO_COLOR" not in os.environ
            )
        self.use_color = bool(force_color)

    def format(self, record: logging.LogRecord) -> str:
        timestamp = self.formatTime(record, "%H:%M:%S")
        category = _category(record)
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + self.formatException(record.exc_info)
        if not self.use_color:
            return f"[{timestamp}] [{category:<10}] {message}"

        reset = Style.RESET_ALL if Style is not None else _ANSI["reset"]
        timestamp_color = _color_code("gray")
        category_color = _color_code(_CATEGORY_COLORS.get(category, "cyan"))
        message_color = category_color
        return (
            f"{timestamp_color}[{timestamp}]{reset} "
            f"{category_color}[{category:<10}]{reset} "
            f"{message_color}{message}{reset}"
        )


class PlainFormatter(logging.Formatter):
    """Timestamped file formatter that never persists terminal escapes."""

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return strip_ansi(rendered)


def color_tag_for_message(message: str) -> str:
    """Return a semantic Tk text tag for a log line (GUI compatibility)."""
    value = str(message).strip().lower()
    if any(
        token in value
        for token in (
            "error",
            "failed",
            "failure",
            "exception",
            "traceback",
            "could not",
            "cannot",
        )
    ):
        return "error"
    if any(
        token in value
        for token in ("warning", "warn:", "skipped", "optional dependency")
    ):
        return "warning"
    if any(
        token in value
        for token in (
            "success",
            "completed",
            "validated",
            "installed",
            "ready",
            "finished",
        )
    ):
        return "success"
    if any(
        token in value
        for token in (
            "download",
            "downloading",
            "cached",
            "cache hit",
            "curseforge",
            "browser",
        )
    ):
        return "download"
    if any(
        token in value
        for token in ("dependency", "mod id", "forge", "minecraft", "modpack")
    ):
        return "dependency"
    if any(token in value for token in ("server", "started", "stopped", "console")):
        return "server"
    return "normal"


def log_event(
    logger: logging.Logger,
    category: str,
    message: str,
    *args,
    level: int = logging.INFO,
    **kwargs,
) -> None:
    """Emit an explicitly categorized event through the shared Barkly logger."""
    logger.log(level, message, *args, extra={"category": category}, **kwargs)


def _initialize_colorama_once() -> None:
    global _COLORAMA_INITIALIZED
    if _COLORAMA_INITIALIZED:
        return
    with _COLORAMA_LOCK:
        if _COLORAMA_INITIALIZED:
            return
        if just_fix_windows_console is not None:
            try:
                just_fix_windows_console()
            except Exception:
                # A broken console host must not prevent installation.
                pass
        _COLORAMA_INITIALIZED = True


def setup(
    log_dir: Path,
    *,
    console_stream: TextIO | None = None,
    force_color: bool | None = None,
) -> logging.Logger:
    """Configure the one shared logger with queued console and plain file sinks.

    Queueing keeps slow terminal/file writes off the download and installation
    worker threads. Repeated calls replace only handlers owned by this setup.
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    _initialize_colorama_once()

    logger = logging.getLogger("barkly")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    previous_listener = getattr(logger, "_barkly_listener", None)
    if previous_listener is not None:
        previous_listener.stop()
    for sink in getattr(logger, "_barkly_sinks", ()):
        try:
            sink.flush()
            sink.close()
        except Exception:
            pass
    logger._barkly_sinks = ()
    for handler in list(logger.handlers):
        if getattr(handler, "_barkly_owned", False):
            logger.removeHandler(handler)
            handler.close()

    stream = console_stream if console_stream is not None else sys.stderr
    console_handler = logging.StreamHandler(stream)
    console_handler.setLevel(logging.DEBUG)
    console_handler.setFormatter(ConsoleFormatter(stream, force_color=force_color))

    file_handler = logging.FileHandler(
        log_dir / "barkly-installer.log", encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        PlainFormatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    )

    log_queue: queue.Queue[logging.LogRecord] = queue.Queue(-1)
    queue_handler = QueueHandler(log_queue)
    queue_handler.setLevel(logging.DEBUG)
    queue_handler._barkly_owned = True
    listener = QueueListener(
        log_queue, console_handler, file_handler, respect_handler_level=True
    )
    listener.start()
    logger.addHandler(queue_handler)
    logger._barkly_listener = listener
    logger._barkly_sinks = (console_handler, file_handler)
    return logger


def shutdown(logger: logging.Logger | None = None) -> None:
    """Flush and stop the asynchronous sinks during orderly application exit."""
    logger = logger or logging.getLogger("barkly")
    listener = getattr(logger, "_barkly_listener", None)
    if listener is not None:
        listener.stop()
        logger._barkly_listener = None
    for sink in getattr(logger, "_barkly_sinks", ()):
        try:
            sink.flush()
            sink.close()
        except Exception:
            pass
    logger._barkly_sinks = ()
