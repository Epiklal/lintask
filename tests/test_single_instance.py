"""A second Lintask hands over to the first one instead of running next to it."""
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import single_instance  # noqa: E402
from app.single_instance import SingleInstance  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


def process_events_until(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.01)


class SingleInstanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = os.path.join(tmp.name, "run")
        os.mkdir(self.directory, 0o700)

    def first(self):
        instance = SingleInstance(self.directory)
        self.assertTrue(instance.acquire())
        self.addCleanup(instance.release)
        return instance

    def ask_in_thread(self, second, token=None):
        result = {}
        env = {single_instance.TOKEN_VARIABLE: token} if token else {}

        def ask():
            with mock.patch.dict(os.environ, env):
                if not token:
                    os.environ.pop(single_instance.TOKEN_VARIABLE, None)
                result["answered"] = second.ask_running_to_show()

        thread = threading.Thread(target=ask)
        thread.start()
        return thread, result

    def test_second_start_asks_the_first_to_show_its_window(self):
        first = self.first()
        requests = []
        first.showRequested.connect(requests.append)
        second = SingleInstance(self.directory)
        self.assertFalse(second.acquire())
        thread, result = self.ask_in_thread(second, token="kde-token-42")
        process_events_until(lambda: requests)
        thread.join(5)
        self.assertTrue(result["answered"])
        self.assertEqual(requests, ["kde-token-42"])

    def test_without_activation_token_the_request_carries_none(self):
        first = self.first()
        requests = []
        first.showRequested.connect(requests.append)
        thread, result = self.ask_in_thread(SingleInstance(self.directory))
        process_events_until(lambda: requests)
        thread.join(5)
        self.assertEqual(requests, [""])

    def test_socket_is_private(self):
        first = self.first()
        self.assertEqual(os.stat(first.socket_path).st_mode & 0o777, 0o600)

    def test_no_answer_when_nobody_listens(self):
        with mock.patch.object(single_instance, "_CONNECT_SECONDS", 0.2):
            self.assertFalse(SingleInstance(self.directory).ask_running_to_show())

    def test_after_release_the_next_start_is_the_first(self):
        first = SingleInstance(self.directory)
        self.assertTrue(first.acquire())
        first.release()
        self.assertFalse(os.path.exists(first.socket_path))
        self.first()

    def test_lock_of_a_killed_lintask_is_taken_over(self):
        code = ("import sys, time; sys.path.insert(0, sys.argv[2]);"
                "from PySide6.QtCore import QCoreApplication; app = QCoreApplication([]);"
                "from app.single_instance import SingleInstance;"
                "s = SingleInstance(sys.argv[1]); print(s.acquire(), flush=True); time.sleep(60)")
        child = subprocess.Popen([sys.executable, "-c", code, self.directory, str(REPO)],
                                 stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "True")
            self.assertFalse(SingleInstance(self.directory).acquire())
        finally:
            child.send_signal(signal.SIGKILL)
            child.wait(5)
            child.stdout.close()
        # The socket file of the killed Lintask is still there and must not get in the way.
        first = self.first()
        requests = []
        first.showRequested.connect(requests.append)
        thread, _ = self.ask_in_thread(SingleInstance(self.directory))
        process_events_until(lambda: requests)
        thread.join(5)
        self.assertEqual(requests, [""])

    def test_directory_others_can_enter_is_not_used(self):
        os.chmod(self.directory, 0o777)
        first = SingleInstance(self.directory)
        second = SingleInstance(self.directory)
        self.assertTrue(first.acquire())
        self.assertTrue(second.acquire())
        self.assertEqual(os.listdir(self.directory), [])

    def test_runtime_dir_too_long_for_a_socket_path(self):
        self.directory = os.path.join(self.directory, "x" * 120)
        os.mkdir(self.directory, 0o700)
        short_tmp = os.path.dirname(os.path.dirname(self.directory))
        with mock.patch.object(single_instance.tempfile, "gettempdir", return_value=short_tmp):
            first = self.first()
            second = SingleInstance(self.directory)
        self.assertLess(len(first.socket_path), 108)
        self.assertEqual(first.socket_path, second.socket_path)
        requests = []
        first.showRequested.connect(requests.append)
        thread, result = self.ask_in_thread(second)
        process_events_until(lambda: requests)
        thread.join(5)
        self.assertTrue(result["answered"])

    def test_window_comes_back_hidden_or_minimized(self):
        from app.main_window import MainWindow

        window = MainWindow()
        self.addCleanup(window.close)
        with mock.patch.dict(os.environ):
            window.show_from_second_start("token-1")
            self.assertTrue(window.isVisible())
            # Qt takes the token on the next activation (Wayland); offscreen leaves it.
            self.assertIn(os.environ.get(single_instance.TOKEN_VARIABLE), ("token-1", None))
        window.showMinimized()
        QCoreApplication.processEvents()
        window.show_from_second_start()
        self.assertFalse(window.isMinimized())

    def test_runtime_dir_falls_back_to_a_per_user_temp_folder(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}):
            self.assertEqual(single_instance.runtime_dir(),
                             os.path.join(tempfile.gettempdir(), f"lintask-{os.getuid()}"))


if __name__ == "__main__":
    unittest.main()
