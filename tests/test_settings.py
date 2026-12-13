"""Settings file: taking it over from before the rename, and its permissions."""
import os
import stat
import tempfile
import unittest

from PySide6.QtCore import QSettings, QStandardPaths

from app.settings import APP, LEGACY_ORG, ORG, Settings

LEGACY_CONTENT = "[General]\ntheme=dark\nremote_token=old-token\n"


def _mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class TestTestRunIsolation(unittest.TestCase):
    def test_settings_do_not_touch_the_real_config(self):
        real_config = os.path.join(os.path.expanduser("~"), ".config") + os.sep
        self.assertFalse(QSettings(ORG, APP).fileName().startswith(real_config))
        self.assertTrue(os.environ["XDG_CONFIG_HOME"].startswith(tempfile.gettempdir()))


class TestLegacyMigration(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(self._restore_settings_path)
        self.config = directory.name
        for settings_format in (QSettings.IniFormat, QSettings.NativeFormat):
            QSettings.setPath(settings_format, QSettings.UserScope, self.config)
        self.legacy_folder = os.path.join(self.config, LEGACY_ORG)
        self.legacy = os.path.join(self.legacy_folder, f"{APP}.conf")
        self.path = os.path.join(self.config, ORG, f"{APP}.conf")

    @staticmethod
    def _restore_settings_path():
        config = QStandardPaths.writableLocation(QStandardPaths.GenericConfigLocation)
        for settings_format in (QSettings.IniFormat, QSettings.NativeFormat):
            QSettings.setPath(settings_format, QSettings.UserScope, config)

    def _write(self, path: str, content: str, mode: int = 0o644) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            file.write(content)
        os.chmod(path, mode)

    def test_moved_values_can_be_read(self):
        self._write(self.legacy, LEGACY_CONTENT)
        settings = Settings()
        self.assertEqual(settings.theme, "dark")
        self.assertEqual(settings.remote_token, "old-token")

    def test_file_is_moved_and_locked_down(self):
        self._write(self.legacy, LEGACY_CONTENT)
        Settings()
        self.assertTrue(os.path.exists(self.path))
        self.assertEqual(_mode(self.path), 0o600)
        self.assertFalse(os.path.exists(self.legacy_folder))

    def test_moved_values_survive_saving_and_the_next_start(self):
        self._write(self.legacy, LEGACY_CONTENT)
        settings = Settings()
        settings.theme = "light"
        settings._store.sync()
        self.assertEqual(_mode(self.path), 0o600)
        reopened = Settings()
        self.assertEqual(reopened.theme, "light")
        self.assertEqual(reopened.remote_token, "old-token")

    def test_existing_new_file_is_not_overwritten(self):
        self._write(self.legacy, LEGACY_CONTENT)
        self._write(self.path, "[General]\ntheme=light\n", 0o600)
        self.assertEqual(Settings().theme, "light")
        with open(self.legacy, encoding="utf-8") as file:
            self.assertEqual(file.read(), LEGACY_CONTENT)

    def test_other_files_in_the_old_folder_stay(self):
        self._write(self.legacy, LEGACY_CONTENT)
        other = os.path.join(self.legacy_folder, "other.conf")
        self._write(other, "keep")
        self.assertEqual(Settings().theme, "dark")
        self.assertTrue(os.path.exists(other))

    def test_first_start_without_old_file_creates_private_file(self):
        Settings()
        self.assertEqual(_mode(self.path), 0o600)
        self.assertFalse(os.path.exists(self.legacy_folder))



class TestCpuGraph(unittest.TestCase):
    """The CPU graph choice; older versions only stored cpu_per_core."""

    setUp = TestLegacyMigration.setUp
    _restore_settings_path = staticmethod(TestLegacyMigration._restore_settings_path)
    _write = TestLegacyMigration._write

    def test_default_is_overall(self):
        self.assertEqual(Settings().cpu_graph, "overall")

    def test_old_per_core_setting_is_kept(self):
        self._write(self.path, "[General]\ncpu_per_core=true\n", 0o600)
        self.assertEqual(Settings().cpu_graph, "cores")

    def test_saved_choice_wins(self):
        self._write(self.path, "[General]\ncpu_per_core=true\n", 0o600)
        settings = Settings()
        settings.cpu_graph = "ccds"
        self.assertEqual(settings.cpu_graph, "ccds")


class TestRemoteServers(unittest.TestCase):
    """The list of saved servers to switch between."""

    setUp = TestLegacyMigration.setUp
    _restore_settings_path = staticmethod(TestLegacyMigration._restore_settings_path)
    _write = TestLegacyMigration._write

    def test_nothing_saved_at_first(self):
        self.assertEqual(Settings().remote_servers, [])

    def test_connection_from_before_the_list_is_its_only_entry(self):
        self._write(self.path, "[General]\nremote_host=10.0.0.9\nremote_port=8800\n"
                               "remote_token=old-token\n", 0o600)
        self.assertEqual(Settings().remote_servers, [
            {"name": "10.0.0.9", "host": "10.0.0.9", "port": 8800, "token": "old-token"}])

    def test_servers_are_kept_for_the_next_start(self):
        settings = Settings()
        settings.save_remote_server("Proxmox", "10.0.0.1", 8765, "a,b \"c\"")
        settings.save_remote_server("", "10.0.0.2", 8765, "second")
        self.assertEqual(Settings().remote_servers, [
            {"name": "Proxmox", "host": "10.0.0.1", "port": 8765, "token": "a,b \"c\""},
            {"name": "10.0.0.2", "host": "10.0.0.2", "port": 8765, "token": "second"}])
        self.assertEqual(_mode(self.path), 0o600)

    def test_saving_the_same_address_again_updates_it(self):
        settings = Settings()
        settings.save_remote_server("old", "10.0.0.1", 8765, "one")
        settings.save_remote_server("other port", "10.0.0.1", 8800, "two")
        settings.save_remote_server("new", "10.0.0.1", 8765, "three")
        self.assertEqual([(s["name"], s["port"], s["token"]) for s in settings.remote_servers],
                         [("new", 8765, "three"), ("other port", 8800, "two")])

    def test_removed_server_is_gone_and_the_old_connection_does_not_come_back(self):
        self._write(self.path, "[General]\nremote_host=10.0.0.9\nremote_token=old\n", 0o600)
        settings = Settings()
        settings.remove_remote_server("10.0.0.9", 8765)
        self.assertEqual(Settings().remote_servers, [])

    def test_broken_entries_are_skipped(self):
        settings = Settings()
        settings.set_remote_servers([
            "text", {"host": "", "port": 8765}, {"host": "10.0.0.1", "port": "8765"},
            {"host": "10.0.0.1", "port": 70000}, {"host": "10.0.0.1", "port": True},
            {"host": "10.0.0.3", "port": 8765, "name": 5, "token": None}])
        self.assertEqual(settings.remote_servers, [
            {"name": "10.0.0.3", "host": "10.0.0.3", "port": 8765, "token": ""}])
        settings._store.setValue("remote_servers", "{not json")
        self.assertEqual(settings.remote_servers, [])
        settings._store.setValue("remote_servers", "{}")
        self.assertEqual(settings.remote_servers, [])


if __name__ == "__main__":
    unittest.main()
