import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from installer.main import BarklyInstaller


def job_snapshot(job_id="stable-job"):
    return {
        "job_id": job_id,
        "file_name": "server.zip",
        "source": "Direct CDN",
        "project_id": None,
        "file_id": None,
        "version": "",
        "status": "queued",
        "progress": 0.0,
        "validation_result": "Waiting",
        "destination": "",
        "error": "",
    }


class FakeTreeview:
    def __init__(self):
        self.items = {}
        self.selected = None
        self.focused = None
        self.insert_count = 0
        self.mutation_threads = []

    def exists(self, item_id):
        return item_id in self.items

    def insert(self, _parent, _index, iid, values):
        self.mutation_threads.append(threading.get_ident())
        if iid in self.items:
            raise AssertionError(f"duplicate Treeview item: {iid}")
        self.items[iid] = values
        self.insert_count += 1

    def item(self, item_id, values):
        self.mutation_threads.append(threading.get_ident())
        self.items[item_id] = values

    def selection_set(self, item_id):
        if not self.exists(item_id):
            raise AssertionError(f"cannot select missing item: {item_id}")
        self.selected = item_id

    def focus(self, item_id):
        if not self.exists(item_id):
            raise AssertionError(f"cannot focus missing item: {item_id}")
        self.focused = item_id


class DownloadQueueUiTests(unittest.TestCase):
    def _retry_ui(self, queue, retry_job):
        ui = SimpleNamespace()
        ui.download_queue = queue
        ui.download_manager = SimpleNamespace(retry=retry_job)
        ui._selected_download_job = lambda: queue.selected
        ui._render_download_job = lambda snapshot: BarklyInstaller._render_download_job(
            ui, snapshot
        )
        return ui

    def test_retry_updates_existing_tree_item_using_stable_job_id(self):
        queue = FakeTreeview()
        queue.insert("", "end", iid="stable-job", values=("old",))
        replacement = SimpleNamespace(
            job_id="stable-job",
            snapshot=lambda: job_snapshot(),
        )
        ui = self._retry_ui(queue, lambda _job_id: replacement)
        queue.selected = "stable-job"

        with patch("installer.main.messagebox.showerror") as showerror:
            BarklyInstaller._retry_download(ui)

        self.assertEqual(len(queue.items), 1)
        self.assertEqual(queue.items["stable-job"][3], "queued")
        self.assertEqual(queue.selected, "stable-job")
        self.assertEqual(queue.focused, "stable-job")
        showerror.assert_not_called()

    def test_retry_reinserts_a_missing_tree_item_before_selecting(self):
        queue = FakeTreeview()
        replacement = SimpleNamespace(
            job_id="stable-job",
            snapshot=lambda: job_snapshot(),
        )
        ui = self._retry_ui(queue, lambda _job_id: replacement)
        queue.selected = "stable-job"

        with patch("installer.main.messagebox.showerror") as showerror:
            BarklyInstaller._retry_download(ui)

        self.assertEqual(queue.insert_count, 1)
        self.assertEqual(queue.selected, "stable-job")
        self.assertTrue(queue.exists("stable-job"))
        showerror.assert_not_called()

    def test_consecutive_retries_keep_a_single_queue_item(self):
        queue = FakeTreeview()
        queue.insert("", "end", iid="stable-job", values=("failed",))
        replacement = SimpleNamespace(
            job_id="stable-job",
            snapshot=lambda: job_snapshot(),
        )
        calls = []

        def retry(job_id):
            calls.append(job_id)
            return replacement

        ui = self._retry_ui(queue, retry)
        queue.selected = "stable-job"

        with patch("installer.main.messagebox.showerror") as showerror:
            BarklyInstaller._retry_download(ui)
            BarklyInstaller._retry_download(ui)

        self.assertEqual(calls, ["stable-job", "stable-job"])
        self.assertEqual(len(queue.items), 1)
        self.assertEqual(queue.insert_count, 1)
        self.assertEqual(queue.selected, "stable-job")
        showerror.assert_not_called()

    def test_background_queue_updates_are_scheduled_for_tk_thread(self):
        scheduled = []
        rendered_threads = []
        worker_threads = []
        ui = SimpleNamespace(
            after=lambda delay, callback, *args: scheduled.append(
                (threading.get_ident(), delay, callback, args)
            ),
            logger=SimpleNamespace(info=lambda *_args: None),
        )
        ui._render_download_job = lambda _snapshot: rendered_threads.append(
            threading.get_ident()
        )
        snapshot = job_snapshot()

        def notify():
            worker_threads.append(threading.get_ident())
            BarklyInstaller._download_job_updated(ui, snapshot)

        thread = threading.Thread(target=notify)
        thread.start()
        thread.join(timeout=2)

        self.assertFalse(thread.is_alive())
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][1], 0)
        self.assertIs(scheduled[0][2], ui._render_download_job)
        self.assertEqual(scheduled[0][3], (snapshot,))
        self.assertEqual(scheduled[0][0], worker_threads[0])
        self.assertEqual(rendered_threads, [])


if __name__ == "__main__":
    unittest.main()
