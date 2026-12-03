import subprocess
import threading
import json
from datetime import datetime, timezone
from pathlib import Path
from collections import deque
from queue import Empty, Queue
import time


def build_server_command(
    server_dir: Path, java: str, max_ram_mb: int = 4096
) -> list[str]:
    if max_ram_mb < 512:
        raise ValueError("Server memory allocation must be at least 512 MB.")
    argument_files = sorted(
        (server_dir / "libraries" / "net" / "minecraftforge" / "forge").glob(
            "*/win_args.txt"
        )
    )
    if argument_files:
        return [
            java,
            "@user_jvm_args.txt",
            "@" + str(argument_files[-1].relative_to(server_dir)),
            "nogui",
        ]

    for script_name in (
        "run.bat",
        "startserver.bat",
        "start-server.bat",
        "server-start.bat",
        "start.bat",
        "launch.bat",
    ):
        run_script = server_dir / script_name
        if run_script.is_file():
            return ["cmd.exe", "/c", str(run_script), "nogui"]

    jars = [
        server_dir / "forge-server.jar",
        *sorted(server_dir.glob("forge-*-server.jar")),
        *sorted(server_dir.glob("forge-*-universal.jar")),
        server_dir / "fabric-server-launch.jar",
        server_dir / "fabric-server-launch.jar",
        server_dir / "quilt-server-launch.jar",
        server_dir / "server.jar",
    ]
    server_jar = next((path for path in jars if path.is_file()), None)
    if server_jar:
        return [
            java,
            f"-Xms{min(1024, max_ram_mb)}M",
            f"-Xmx{max_ram_mb}M",
            "-jar",
            str(server_jar.name),
            "nogui",
        ]
    raise FileNotFoundError(
        f"No supported Minecraft server startup files found in {server_dir}"
    )


def classify_startup_output(
    output: list[str] | tuple[str, ...],
    exit_code: int | None,
    timed_out: bool = False,
    process_alive: bool | None = None,
) -> str:
    text = "\n".join(output).casefold()
    if "you need to agree to the eula" in text or "eula.txt for more info" in text:
        return "eula_required"
    if any(
        marker in text
        for marker in (
            "missing or unsupported mandatory dependencies",
            "modloadingexception",
            "failed to load mods",
            "mod loading has failed",
        )
    ):
        return "mod_loading_failure"
    if any(
        marker in text
        for marker in (
            "failed to start the minecraft server",
            "exception during server loading",
            "fatal server initialization",
            "errors in currently selected datapacks prevented",
            "server failed to load",
        )
    ):
        return "fatal_initialization_error"
    if "for help, type" in text or "done (" in text:
        return "startup_success"
    if timed_out:
        if process_alive is None:
            return "timeout"  # Backward-compatible generic classification when liveness is unknown.
        return (
            "startup_timeout_process_alive"
            if process_alive
            else "startup_timeout_process_exited"
        )
    if exit_code is not None:
        return "unexpected_exit" if exit_code == 0 else "unexpected_crash"
    return "startup_incomplete"


def validate_server_startup(
    server_dir: Path,
    java: str,
    max_ram_mb: int = 4096,
    timeout: float = 180,
    shutdown_timeout: float = 20,
) -> dict:
    if timeout <= 0 or shutdown_timeout <= 0:
        raise ValueError("Startup validation timeouts must be positive.")
    process = subprocess.Popen(
        build_server_command(server_dir, java, max_ram_mb),
        cwd=server_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    if process.stdout is None:
        process.kill()
        process.wait()
        raise RuntimeError("Could not capture server output during startup validation.")

    lines: list[str] = []
    output_buffer = deque(maxlen=20000)
    output_queue: Queue[str | None] = Queue()
    reader_finished = threading.Event()
    queue_capture_enabled = threading.Event()
    queue_capture_enabled.set()
    log_path = server_dir / "startup_validation.log"
    exit_info_path = server_dir / "startup_validation_exit.json"

    def capture_output():
        try:
            with log_path.open("w", encoding="utf-8", errors="replace") as log_file:
                for line in process.stdout:
                    captured = line.rstrip()
                    output_buffer.append(captured)
                    log_file.write(captured + "\n")
                    log_file.flush()
                    if queue_capture_enabled.is_set():
                        output_queue.put(captured)
        finally:
            if queue_capture_enabled.is_set():
                output_queue.put(None)
            reader_finished.set()

    reader = threading.Thread(target=capture_output, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    status = "startup_incomplete"
    timed_out = False
    startup_reached = False
    process_pid = getattr(process, "pid", None)

    def collect_available(wait_seconds: float = 0.0):
        try:
            first = (
                output_queue.get(timeout=wait_seconds)
                if wait_seconds
                else output_queue.get_nowait()
            )
        except Empty:
            return False
        if first is None:
            return True
        lines.append(first)
        while True:
            try:
                item = output_queue.get_nowait()
            except Empty:
                break
            if item is None:
                return True
            lines.append(item)
        return True

    def graceful_stop():
        if process.poll() is None and process.stdin is not None:
            try:
                process.stdin.write("stop\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
        try:
            process.wait(timeout=shutdown_timeout)
        except subprocess.TimeoutExpired:
            # Only force-stop after a confirmed startup/fatal result. A mere
            # validation deadline is not permission to kill a still-starting server.
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=shutdown_timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    while time.monotonic() < deadline:
        collect_available(min(0.2, max(0.01, deadline - time.monotonic())))
        status = classify_startup_output(lines, None)
        if status in {
            "startup_success",
            "eula_required",
            "mod_loading_failure",
            "fatal_initialization_error",
        }:
            startup_reached = status == "startup_success"
            if process.poll() is None:
                graceful_stop()
            break
        if process.poll() is not None:
            # Drain to EOF so reports contain the complete final process output.
            reader.join(timeout=shutdown_timeout)
            while collect_available():
                pass
            status = classify_startup_output(lines, process.returncode)
            break
    else:
        timed_out = True
        queue_capture_enabled.clear()
        process_alive_at_timeout = process.poll() is None
        status = classify_startup_output(
            lines,
            process.returncode,
            timed_out=True,
            process_alive=process_alive_at_timeout,
        )
        if not process_alive_at_timeout:
            reader.join(timeout=shutdown_timeout)
            while collect_available():
                pass
            status = classify_startup_output(lines, process.returncode)

    # On timeout, deliberately leave a live server running. The report records
    # that the output is a point-in-time capture; the reader remains attached so
    # the process is not killed merely because loot-table/data-pack work is slow.
    if status != "startup_timeout_process_alive":
        if process.poll() is not None:
            reader.join(timeout=shutdown_timeout)
            while collect_available():
                pass

    alive_after_validation = process.poll() is None
    if status == "startup_timeout_process_alive":

        def record_eventual_exit():
            exit_code = process.wait()
            reader_finished.wait()
            exit_info_path.write_text(
                json.dumps(
                    {
                        "process_id": process_pid,
                        "exit_code": exit_code,
                        "exited_at": datetime.now(timezone.utc).isoformat(),
                        "output_complete": reader_finished.is_set(),
                        "log_file": str(log_path),
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

        threading.Thread(target=record_eventual_exit, daemon=True).start()
    return {
        "status": status,
        "exit_code": process.returncode,
        "process_id": process_pid,
        "process_alive": alive_after_validation,
        "process_alive_at_timeout": (alive_after_validation if timed_out else None),
        "timeout_seconds": timeout,
        "output": list(output_buffer),
        "log_file": str(log_path),
        "exit_info_file": (
            str(exit_info_path) if status == "startup_timeout_process_alive" else None
        ),
        "output_complete": reader_finished.is_set(),
        "timed_out": timed_out,
        "cleanup_action": (
            "left_running_after_timeout"
            if status == "startup_timeout_process_alive"
            else (
                "graceful_stop_or_exit"
                if startup_reached
                else "process_exited_or_failure_cleanup"
            )
        ),
        "_process": process if status == "startup_timeout_process_alive" else None,
        "_output_buffer": (
            output_buffer if status == "startup_timeout_process_alive" else None
        ),
    }


class ServerController:
    def __init__(self, server_dir: Path, java: str, max_ram_mb: int = 4096):
        self.server_dir = server_dir
        self.java = java
        self.max_ram_mb = max_ram_mb
        self.process = None
        self.output = deque(maxlen=2000)
        self.started_at = None

    def command(self):
        return build_server_command(self.server_dir, self.java, self.max_ram_mb)

    def adopt(self, process, output_buffer=None):
        """Take ownership of a still-running process created by startup validation."""
        if process is None or process.poll() is not None:
            raise ValueError("Cannot adopt a server process that is not running.")
        self.process = process
        if output_buffer is not None:
            self.output = output_buffer
        self.started_at = time.time()

    def start(self):
        if self.process and self.process.poll() is None:
            return
        self.process = subprocess.Popen(
            self.command(),
            cwd=self.server_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.started_at = time.time()
        threading.Thread(target=self._capture, daemon=True).start()

    def _capture(self):
        if not self.process or not self.process.stdout:
            return
        for line in iter(self.process.stdout.readline, ""):
            self.output.append(line.rstrip())

    def stop(self):
        if self.process and self.process.poll() is None:
            try:
                if self.process.stdin:
                    self.process.stdin.write("stop\n")
                    self.process.stdin.flush()
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def is_running(self):
        return bool(self.process and self.process.poll() is None)
