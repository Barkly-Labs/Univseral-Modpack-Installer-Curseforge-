import io
import logging
import tempfile
import unittest
from pathlib import Path

from installer.logging_setup import (
    ConsoleFormatter,
    PlainFormatter,
    color_tag_for_message,
    setup,
    shutdown,
    strip_ansi,
)


class LoggingSetupTests(unittest.TestCase):
    def test_console_formatter_uses_semantic_categories_and_ansi(self):
        stream = io.StringIO()
        formatter = ConsoleFormatter(stream, force_color=True)
        record = logging.LogRecord(
            "barkly", logging.INFO, __file__, 1, "Downloading Create 6.0.8", (), None
        )
        rendered = formatter.format(record)
        self.assertIn("[DOWNLOAD  ]", strip_ansi(rendered))
        self.assertIn("Downloading Create 6.0.8", rendered)
        self.assertIn("\x1b[", rendered)

    def test_console_formatter_classifies_major_installation_stages(self):
        formatter = ConsoleFormatter(io.StringIO(), force_color=False)
        cases = {
            "Loading CurseForge manifest": "MANIFEST",
            "Downloading Create 6.0.8": "DOWNLOAD",
            "Cache hit: Architectury API": "CACHE",
            "Inspecting META-INF/mods.toml": "INSPECT",
            "Dedicated-server compatibility: BOTH": "COMPAT",
            "Resolving required dependency": "DEPENDENCY",
            "Installing Forge server": "FORGE",
            "Starting server process": "STARTUP",
            "Mod approved for server installation": "SUCCESS",
        }
        for message, category in cases.items():
            with self.subTest(message=message):
                record = logging.LogRecord(
                    "barkly", logging.INFO, __file__, 1, message, (), None
                )
                self.assertIn(f"[{category:<10}]", formatter.format(record))

    def test_console_formatter_supports_explicit_categories(self):
        stream = io.StringIO()
        formatter = ConsoleFormatter(stream, force_color=False)
        record = logging.LogRecord(
            "barkly",
            logging.INFO,
            __file__,
            1,
            "Dedicated-server compatibility: BOTH",
            (),
            None,
        )
        record.category = "COMPAT"
        self.assertIn("[COMPAT    ]", formatter.format(record))

    def test_file_formatter_strips_ansi(self):
        formatter = PlainFormatter("%(message)s")
        record = logging.LogRecord(
            "barkly", logging.INFO, __file__, 1, "\x1b[92minstalled\x1b[0m", (), None
        )
        self.assertEqual(formatter.format(record), "installed")

    def test_strip_ansi_removes_color_sequences(self):
        self.assertEqual(strip_ansi("\x1b[91mERROR\x1b[0m plain"), "ERROR plain")

    def test_setup_is_idempotent_and_writes_file_without_ansi(self):
        with tempfile.TemporaryDirectory() as temp:
            stream = io.StringIO()
            logger = setup(Path(temp), console_stream=stream, force_color=True)
            logger.info("Cache hit: Architectury API")
            # QueueListener is asynchronous; shutdown drains its queue.
            shutdown(logger)
            self.assertEqual(
                len([h for h in logger.handlers if getattr(h, "_barkly_owned", False)]),
                1,
            )
            text = (Path(temp) / "barkly-installer.log").read_text(encoding="utf-8")
            self.assertIn("Cache hit: Architectury API", text)
            self.assertNotIn("\x1b[", text)
            self.assertIn("[CACHE     ]", strip_ansi(stream.getvalue()))

            logger = setup(Path(temp), console_stream=stream, force_color=False)
            logger.info("Second run")
            shutdown(logger)
            self.assertEqual(
                len([h for h in logger.handlers if getattr(h, "_barkly_owned", False)]),
                1,
            )
            text = (Path(temp) / "barkly-installer.log").read_text(encoding="utf-8")
            self.assertIn("Second run", text)

    def test_existing_gui_semantic_tags_remain_available(self):
        self.assertEqual(color_tag_for_message("ERROR: download failed"), "error")
        self.assertEqual(
            color_tag_for_message("Downloading CurseForge file"), "download"
        )
        self.assertEqual(
            color_tag_for_message("Server installation completed successfully"),
            "success",
        )


if __name__ == "__main__":
    unittest.main()
