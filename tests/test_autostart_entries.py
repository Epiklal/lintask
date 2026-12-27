"""The Autostart tab: reading the entries and switching them on and off."""
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from app import system_info  # noqa: E402
from app.system_info import list_autostart_entries, set_autostart_enabled  # noqa: E402
from pages.autostart_page import AutostartPage  # noqa: E402
from tests.test_processes_page import FakeSettings  # noqa: E402

ENTRY = "[Desktop Entry]\nType=Application\nName=App\nExec=app\n"


class AutostartTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.user_dir = os.path.join(tmp.name, "user", "autostart")
        self.first = os.path.join(tmp.name, "first")
        self.second = os.path.join(tmp.name, "second")
        for folder in (self.user_dir, f"{self.first}/autostart", f"{self.second}/autostart"):
            os.makedirs(folder)
        for patch in (mock.patch.object(system_info, "_AUTOSTART_USER_DIR", self.user_dir),
                      mock.patch.dict(os.environ,
                                      XDG_CONFIG_DIRS=f"{self.first}:{self.second}")):
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, folder, text, name="app.desktop"):
        path = os.path.join(folder, name)
        with open(path, "wb") as file:
            file.write(text if isinstance(text, bytes) else text.encode())
        return path

    def read(self, path):
        with open(path, "rb") as file:
            return file.read().decode("utf-8", "surrogateescape")

    def entry(self):
        entries = list_autostart_entries()
        self.assertEqual(len(entries), 1)
        return entries[0]


class SwitchTest(AutostartTestCase):
    def test_off_sets_the_key_every_desktop_follows(self):
        path = self.write(self.user_dir, ENTRY)
        self.assertEqual(set_autostart_enabled(self.entry(), False), (True, ""))
        # KDE, Xfce and systemd's generator ignore X-GNOME-Autostart-enabled.
        self.assertIn("\nHidden=true\n", self.read(path))
        self.assertFalse(self.entry().enabled)
        self.assertEqual(set_autostart_enabled(self.entry(), True), (True, ""))
        self.assertNotIn("Hidden", self.read(path))
        self.assertTrue(self.entry().enabled)

    def test_keys_go_into_the_desktop_entry_section(self):
        path = self.write(self.user_dir,
                          ENTRY + "Hidden = false\n\n[Desktop Action New]\nName=New\nExec=app -n")
        self.assertEqual(set_autostart_enabled(self.entry(), False), (True, ""))
        self.assertFalse(self.entry().enabled)
        main, action = self.read(path).split("[Desktop Action New]")
        self.assertIn("Hidden=true\n", main)
        self.assertNotIn("Hidden = false", main)
        self.assertEqual(action, "\nName=New\nExec=app -n")

    def test_a_system_entry_gets_a_copy_for_the_user(self):
        system_path = self.write(f"{self.second}/autostart", ENTRY)
        self.assertEqual(self.entry().source, "system")
        self.assertEqual(set_autostart_enabled(self.entry(), False), (True, ""))
        self.assertEqual(self.read(system_path), ENTRY)
        self.assertEqual((self.entry().source, self.entry().enabled), ("user", False))

    def test_other_bytes_are_kept(self):
        path = self.write(self.user_dir, ENTRY.encode() + b"Comment[de]=Gr\xfc\xdfe\n")
        self.assertEqual(set_autostart_enabled(self.entry(), False), (True, ""))
        with open(path, "rb") as file:
            self.assertIn(b"Comment[de]=Gr\xfc\xdfe\n", file.read())

    def test_a_file_without_an_entry_is_refused(self):
        path = self.write(self.user_dir, "nothing\n")
        self.assertEqual(set_autostart_enabled(self.entry(), False)[0], False)
        self.assertEqual(self.read(path), "nothing\n")


class ListTest(AutostartTestCase):
    def test_the_first_system_folder_wins(self):
        self.write(f"{self.first}/autostart", ENTRY.replace("App", "First"))
        self.write(f"{self.second}/autostart", ENTRY.replace("App", "Second"))
        self.assertEqual(self.entry().name, "First")


class RemoteTest(AutostartTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def names(self, page):
        return [page.table.item(row, 0).text() for row in range(page.table.rowCount())]

    def test_leaving_the_server_shows_this_pc_again(self):
        self.write(self.user_dir, ENTRY)
        page = AutostartPage(FakeSettings())
        self.addCleanup(page.shutdown)
        page.worker.wait()
        remote = {"filename": "srv.desktop", "name": "Server app", "command": "x", "comment": "",
                  "enabled": True, "source": "user", "path": "/home/x/.config/autostart/srv.desktop"}
        page.set_remote_autostart([remote])
        page.refresh()  # the button works on the server's entries too
        page.search_box.setText("server")
        self.assertEqual(self.names(page), ["Server app"])
        page.search_box.setText("")
        page.set_remote_autostart(None)
        self.assertEqual(self.names(page), [])
        page.worker.wait()
        QApplication.processEvents()
        self.assertEqual(self.names(page), ["App"])


if __name__ == "__main__":
    unittest.main()
