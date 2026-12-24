"""Server mode shows the server's hardware: its disks (with SSD/HDD, activity and SMART),
its network adapter and address, its RAM speed and its memory modules, never this PC's.
"""
import os
import threading
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app import system_info  # noqa: E402
from app.i18n import language_override  # noqa: E402
from app.memory_info import (  # noqa: E402
    MemoryOverview,
    memory_data_sections,
    remote_memory_data,
)
from app.remote_server import HardwareCache  # noqa: E402
from app.system_info import ram_speed_from_dmi  # noqa: E402
from tests.test_gpu_multi import FakeMonitor  # noqa: E402

class EnglishTestCase(unittest.TestCase):
    def setUp(self):
        override = language_override("en")
        override.__enter__()
        self.addCleanup(override.__exit__, None, None, None)


LOCAL_DISKS = [{
    "device": "sda", "model": "Local SSD", "kind": "SSD", "interface": "SATA",
    "size_bytes": 500 * 1024 ** 3, "used_bytes": 0, "total_bytes": 500 * 1024 ** 3,
    "temp_c": None, "mountpoints": ["/"],
}]
REMOTE_SNAPSHOT_DISKS = [
    {"device": "sda", "model": "Server HDD", "kind": "HDD", "interface": "SATA",
     "used_bytes": 100 * 1024 ** 3, "total_bytes": 2000 * 1024 ** 3, "temp_c": 35.0,
     "mountpoints": ["/srv"], "smart": {"power_on_hours": 1234.0, "power_cycles": 56.0}},
    {"device": "nvme0n1", "model": "Server NVMe", "kind": "NVMe SSD", "interface": "NVMe",
     "used_bytes": 1, "total_bytes": 2, "temp_c": None, "mountpoints": ["/"], "smart": {}},
]


class TestHardwareCache(unittest.TestCase):
    def test_reads_smart_per_disk_and_the_memory_modules(self):
        def read_smart(device):
            if device == "broken":
                raise OSError("gone")
            return {"temp_c": 40.0}

        cache = HardwareCache(["sda", "broken"], read_smart, lambda: "dmi text", lambda: True)
        self.assertFalse(cache.ready)
        self.assertEqual(cache.smart("sda"), {})
        cache.refresh()
        self.assertEqual(cache.smart("sda"), {"temp_c": 40.0})
        self.assertEqual(cache.smart("broken"), {})
        self.assertEqual(cache.smart("unknown"), {})
        self.assertEqual(cache.dmi_text, "dmi text")
        self.assertTrue(cache.ready)

    def test_a_failing_dmidecode_leaves_no_modules(self):
        def read_dmi():
            raise OSError("no sudo")

        cache = HardwareCache([], lambda _d: {}, read_dmi, lambda: False)
        cache.refresh()
        self.assertIsNone(cache.dmi_text)
        self.assertFalse(cache.ready)

    def test_the_thread_reads_at_once_and_stops(self):
        done = threading.Event()
        cache = HardwareCache([], lambda _d: {}, lambda: (done.set(), "x")[1], lambda: True,
                              interval=60)
        cache.start()
        self.assertTrue(done.wait(5))
        cache.stop()
        cache._thread.join(5)
        self.assertFalse(cache._thread.is_alive())


class TestRamSpeed(unittest.TestCase):
    def test_configured_speed_wins_over_the_rated_one(self):
        text = "\tSpeed: 3200 MT/s\n\tConfigured Memory Speed: 2933 MT/s\n"
        self.assertEqual(ram_speed_from_dmi(text), 2933)

    def test_rated_speed_without_a_configured_one(self):
        self.assertEqual(ram_speed_from_dmi("\tSpeed: 2400 MHz\n\tSpeed: Unknown\n"), 2400)

    def test_nothing_readable(self):
        self.assertIsNone(ram_speed_from_dmi(None))
        self.assertIsNone(ram_speed_from_dmi(""))


class TestRemoteMemoryData(EnglishTestCase):
    def test_reads_what_the_server_sent(self):
        meminfo, swaps, hardware = remote_memory_data({
            "meminfo": {"MemFree": 1024, "Bad": "x"},
            "swaps": [{"name": "/swapfile", "type": "file", "size": 10, "used": 2},
                      {"name": "broken"}],
            "memory_hardware": {
                "max_capacity": 64, "error_correction": "None", "slots_total": 4,
                "modules": [{"locator": "DIMM_A1", "size": 8, "speed": "3200 MT/s",
                             "unknown_field": "ignored"}],
            },
        })
        self.assertEqual(meminfo, {"MemFree": 1024})
        self.assertEqual([swap.name for swap in swaps], ["/swapfile"])
        self.assertEqual(hardware.slots_total, 4)
        self.assertEqual(hardware.modules[0].locator, "DIMM_A1")
        self.assertEqual(hardware.modules[0].speed, "3200 MT/s")

    def test_an_older_server_or_garbage_gives_nothing(self):
        self.assertEqual(remote_memory_data({}), ({}, [], None))
        self.assertEqual(remote_memory_data(
            {"meminfo": [], "swaps": "x", "memory_hardware": {"modules": [1]}}), ({}, [], None))

    def test_a_server_without_the_setup_asks_for_it_there(self):
        overview = MemoryOverview(total=1, used=1, available=0, cached=0)
        sections = dict(memory_data_sections(overview, {}, [], None, [], remote="needs_setup"))
        self.assertIn("server", dict(sections["Hardware"])["Modules"])


class TestPerformancePageShowsTheServer(EnglishTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_page(self):
        from pages import performance_page

        with mock.patch.object(system_info, "list_gpus", return_value=[]), \
                mock.patch.object(system_info, "GpuSystemMonitor", FakeMonitor), \
                mock.patch.object(performance_page, "list_physical_disks",
                                  return_value=[dict(disk) for disk in LOCAL_DISKS]):
            page = performance_page.PerformancePage()
        page.shutdown()
        self.addCleanup(page.deleteLater)
        return page

    def remote_payload(self, **extra):
        payload = {
            "system": system_info.system_snapshot(),
            "disks": [dict(disk) for disk in REMOTE_SNAPSHOT_DISKS],
            "disk_io": {"sda": {"read_bytes": 0, "write_bytes": 0, "busy_time_ms": 0}},
            "network": {"name": "enp3s0", "speed_mbps": 1000, "ipv4": "192.168.178.161"},
            "ram_speed_mhz": 2400,
            "ram_temp_c": None,
            "ram_temp_sensor_count": 0,
            "hardware_ready": True,
        }
        payload.update(extra)
        return payload

    def test_disks_network_and_ram_come_from_the_server(self):
        from pages import performance_page

        page = self.make_page()
        page._ram_speed_mhz = 6000  # this PC's
        page._remote_enabled = True
        page._on_remote_snapshot_ready(self.remote_payload())
        self.assertEqual(len(page._disk_keys), 2)
        self.assertFalse(page.tiles[page._disk_keys[1]].isHidden())

        local_io = mock.Mock(return_value={"sda": {"read_bytes": 10 ** 12, "write_bytes": 0,
                                                   "busy_time_ms": 10 ** 9}})
        with mock.patch.object(performance_page, "disk_io_counters_per_device", local_io), \
                mock.patch.object(performance_page, "get_primary_network_info",
                                  return_value={"name": "eth-local", "speed_mbps": 10,
                                                "ipv4": "10.0.0.1"}):
            page._tick()
            page._tick()
        local_io.assert_not_called()

        first, second = page._disk_keys
        self.assertEqual(page._subtitles[first], "Server HDD (SATA, HDD)")
        self.assertEqual(page._subtitles[second], "Server NVMe (NVMe, NVMe SSD)")
        self.assertEqual(page.tiles[first].detail_label.text(), "Server HDD")
        self.assertIn("1234 h", page._last_text[first])
        self.assertIn("100/2000 GB", page._last_text[first])
        self.assertEqual(page._subtitles["network"], "enp3s0")
        self.assertIn("192.168.178.161", page._last_text["network"])
        self.assertNotIn("10.0.0.1", page._last_text["network"])
        self.assertIn("2400 MT/s", page._last_text["memory"])
        self.assertNotIn("6000", page._last_text["memory"])

        # Back to this PC: its one disk and its own names again.
        page._select(second)
        page.set_remote_connection(False, "", 0, "")
        self.assertTrue(page.tiles[second].isHidden())
        self.assertEqual(page._selected, "cpu")
        self.assertEqual(page.tiles[first].detail_label.text(), "sda")

    def test_a_server_without_the_setup_says_so_at_its_disks(self):
        page = self.make_page()
        page._remote_enabled = True
        page._on_remote_snapshot_ready(self.remote_payload(hardware_ready=False))
        page._tick()
        self.assertIn("on the server", page._last_text[page._disk_keys[0]])

    def test_an_older_server_shows_no_address_of_this_pc(self):
        from pages import performance_page

        page = self.make_page()
        page._remote_enabled = True
        payload = self.remote_payload()
        del payload["network"]
        page._on_remote_snapshot_ready(payload)
        with mock.patch.object(performance_page, "get_primary_network_info",
                               return_value={"name": "eth-local", "speed_mbps": 10,
                                             "ipv4": "10.0.0.1"}):
            page._tick()
            page._tick()
        self.assertNotIn("10.0.0.1", page._last_text["network"])


    def test_an_intel_server_shows_no_ccds_of_this_pc(self):
        """An AMD PC with two CCDs watching an Intel server: the server's 16 threads are
        not split into this PC's CCDs, and its extra disks get the normal disk colour."""
        from pages import performance_page

        local = dict(system_info.system_snapshot(), cpu_per_core=[1.0] * 32, cpu_sockets=1,
                     ccd_temps_c=[50.0, 51.0],
                     ccd_cpus=[[*range(0, 8), *range(16, 24)], [*range(8, 16), *range(24, 32)]])
        server = dict(system_info.system_snapshot(), cpu_per_core=[2.0] * 16, cpu_sockets=1,
                      ccd_temps_c=[], ccd_cpus=[])
        page = self.make_page()
        with mock.patch.object(performance_page, "system_snapshot", return_value=local):
            page._tick()
        self.assertEqual(len(page._ccd_charts), 2)
        self.assertIn("CCD", page._core_charts[0]._overlay_text)

        page._remote_enabled = True
        page._on_remote_snapshot_ready(self.remote_payload(system=server))
        page._tick()
        self.assertEqual(page._ccd_groups, [])
        self.assertEqual(page._ccd_charts, [])
        self.assertEqual(len(page._core_charts), 16)
        self.assertEqual([chart._overlay_text for chart in page._core_charts],
                         [f"CPU {i}" for i in range(16)])
        self.assertEqual(page._ccd_separators, [])
        disk_color = page._color_for("disk")
        for key in page._disk_keys:
            self.assertEqual(page.tiles[key].chart._line_color.name(), disk_color)

        # Back to this PC: its 32 threads in its two CCDs again.
        page.set_remote_connection(False, "", 0, "")
        with mock.patch.object(performance_page, "system_snapshot", return_value=local):
            page._tick()
        self.assertEqual(len(page._core_charts), 32)
        self.assertEqual(len(page._ccd_charts), 2)

    def test_rates_follow_the_answers_and_not_the_ticks(self):
        from pages import performance_page

        page = self.make_page()
        with mock.patch.object(performance_page, "RemoteSnapshotWorker"):
            page.set_remote_connection(True, "server", 8765, "secret")
        self.addCleanup(setattr, page, "_remote_worker", None)
        clock = mock.Mock(return_value=100.0)
        received = []
        with mock.patch.object(performance_page.time, "monotonic", clock):
            for second in (0, 1, 2):
                clock.return_value = 100.0 + second
                system = dict(system_info.system_snapshot(), net_sent=0,
                              net_recv=5 * 10 ** 12 + second * 125_000)
                page._on_remote_snapshot_ready(self.remote_payload(
                    system=system, disk_io={"sda": {"read_bytes": second * 1024 ** 2,
                                                    "write_bytes": 0, "busy_time_ms": 0}}))
                for _ in range(2):  # two ticks per answer
                    page._tick()
                    received.append(page._history["network"][-1])
        # 1 Mbit/s all the time: no zeros in between, no peak from this PC's counters.
        self.assertEqual(received[2:], [1000.0] * 4)
        self.assertEqual(max(page._history["network"]), 1000.0)
        self.assertIn("Read: 1.0 MB/s", page._last_text[page._disk_keys[0]])

    def test_an_unreachable_server_is_named_instead_of_values(self):
        from pages import performance_page

        page = self.make_page()
        page._remote_enabled = True
        samples = mock.Mock(side_effect=AssertionError("this PC must not be shown"))
        with mock.patch.object(performance_page, "system_snapshot", samples):
            page._tick()  # nothing received yet
            page._on_remote_error("timed out")
            with mock.patch.object(page.detail_info, "set_text") as set_text:
                page._tick()
            set_text.assert_called_once_with("Remote server unreachable: timed out")
        page._on_remote_snapshot_ready(self.remote_payload())
        page._tick()
        self.assertEqual(page._remote_error, "")

    def test_an_answer_after_disconnecting_is_dropped(self):
        from app.remote_client import RemoteSnapshotWorker

        page = self.make_page()
        worker = RemoteSnapshotWorker("server", 8765, parent=page)
        worker.snapshotReady.connect(page._on_remote_snapshot_ready, Qt.QueuedConnection)
        page._remote_worker = worker
        page._remote_enabled = True
        worker.snapshotReady.emit(self.remote_payload())
        page.set_remote_connection(False, "", 0, "")
        QApplication.processEvents()
        self.assertIsNone(page._remote_snapshot)

    def test_disk_details_list_the_mount_points(self):
        page = self.make_page()
        page._remote_enabled = True
        disks = [dict(disk) for disk in REMOTE_SNAPSHOT_DISKS]
        disks[0]["mountpoints"] = ["/srv", "/srv/media dir", "/backup", "/a", "/b"]
        disks[1]["mountpoints"] = []
        page._on_remote_snapshot_ready(self.remote_payload(disks=disks))
        page._tick()
        first, second = page._disk_keys
        self.assertIn("Mounted at: /srv, /srv/media dir, /backup +2 more",
                      page._last_text[first])
        self.assertIn("Mounted at: Not mounted", page._last_text[second])


class TestSetupFromTheCommandLine(EnglishTestCase):
    """`lintask --setup-hardware` for a server without a desktop."""

    def run_setup(self, euid, env=None, user="alice"):
        from app import hardware_setup

        calls = []
        with mock.patch.object(hardware_setup.os, "geteuid", return_value=euid), \
                mock.patch.dict(hardware_setup.os.environ, env or {}, clear=False), \
                mock.patch.object(hardware_setup.shutil, "which", return_value="/usr/bin/sudo"), \
                mock.patch.object(hardware_setup.getpass, "getuser", return_value=user), \
                mock.patch.object(hardware_setup.grp, "getgrgid",
                                  return_value=mock.Mock(gr_name="staff")), \
                mock.patch.object(hardware_setup.pwd, "getpwnam",
                                  return_value=mock.Mock(pw_gid=100)), \
                mock.patch.object(hardware_setup, "package_install_command", return_value=None):
            code = hardware_setup.run_setup_from_cli(run=lambda argv: calls.append(argv) or 0)
        return code, calls

    def test_sets_up_the_calling_user_in_this_terminal(self):
        code, calls = self.run_setup(1000)
        self.assertEqual(code, 0)
        self.assertEqual(calls[0][:2], ["bash", "-c"])
        script = calls[0][2]
        self.assertIn("alice ALL=(root) NOPASSWD:", script)
        # Nothing waits for Enter: the terminal stays open anyway.
        self.assertNotIn("read -r -p", script)

    def test_under_sudo_it_sets_up_the_user_who_called_sudo(self):
        with mock.patch.dict(os.environ, {"SUDO_USER": "bob"}):
            code, calls = self.run_setup(0)
        self.assertEqual(code, 0)
        self.assertIn("bob ALL=(root) NOPASSWD:", calls[0][2])

    def test_plain_root_is_refused(self):
        env = dict(os.environ)
        env.pop("SUDO_USER", None)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("sys.stderr"):
            code, calls = self.run_setup(0)
        self.assertEqual(code, 1)
        self.assertEqual(calls, [])

    def test_root_reads_the_hardware_without_the_setup(self):
        from app import hardware_setup

        with mock.patch.object(hardware_setup.os, "geteuid", return_value=0), \
                mock.patch.object(hardware_setup, "smart_helper", return_value=None):
            self.assertTrue(hardware_setup.hardware_readable())
        with mock.patch.object(hardware_setup.os, "geteuid", return_value=1000), \
                mock.patch.object(hardware_setup, "smart_helper", return_value=None):
            self.assertFalse(hardware_setup.hardware_readable())

    def test_the_settings_button_still_waits_for_enter(self):
        from app import hardware_setup

        with mock.patch.object(hardware_setup, "package_install_command", return_value=None):
            script = hardware_setup.setup_script("/src/helper", "alice", "alice")
        self.assertIn("read -r -p", script)


class TestNetworkAddressOfABridgedCard(unittest.TestCase):
    """Proxmox: the busy card nic0 has no address, the bridge vmbr0 it is in has one."""

    def info(self, masters):
        import socket
        from types import SimpleNamespace as NS

        counters = {"nic0": NS(bytes_sent=10 ** 9, bytes_recv=10 ** 9),
                    "vmbr0": NS(bytes_sent=10, bytes_recv=10),
                    "lo": NS(bytes_sent=10 ** 12, bytes_recv=10 ** 12)}
        stats = {name: NS(isup=True, speed=1000 if name == "nic0" else 0) for name in counters}
        addrs = {"vmbr0": [NS(family=socket.AF_INET6, address="fe80::1"),
                           NS(family=socket.AF_INET, address="192.168.178.174")],
                 "lo": [NS(family=socket.AF_INET, address="127.0.0.1")]}
        with mock.patch.object(system_info.psutil, "net_io_counters", return_value=counters), \
                mock.patch.object(system_info.psutil, "net_if_stats", return_value=stats), \
                mock.patch.object(system_info.psutil, "net_if_addrs", return_value=addrs), \
                mock.patch.object(system_info, "_master_interface", side_effect=masters.get):
            return system_info.get_primary_network_info()

    def test_the_bridge_gives_the_address(self):
        info = self.info({"nic0": "vmbr0"})
        self.assertEqual((info["name"], info["ipv4"], info["speed_mbps"]),
                         ("nic0", "192.168.178.174", 1000))

    def test_a_card_outside_any_bridge_has_no_address(self):
        self.assertIsNone(self.info({})["ipv4"])

    def test_a_loop_of_masters_ends(self):
        self.assertIsNone(self.info({"nic0": "bond0", "bond0": "nic0"})["ipv4"])


if __name__ == "__main__":
    unittest.main()
