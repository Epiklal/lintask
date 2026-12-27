"""The live graphs keep their last minute while the pages are gone (panel, language change)."""
import os
import unittest
from collections import namedtuple
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from app import live_history as live_module, system_info  # noqa: E402
from app.live_history import LiveHistory  # noqa: E402
from tests.test_gpu_multi import FakeMonitor  # noqa: E402

Memory = namedtuple("Memory", "total available percent")
Swap = namedtuple("Swap", "total used")
Net = namedtuple("Net", "bytes_sent bytes_recv")
MIB = 1024 * 1024


class TestLiveHistory(unittest.TestCase):
    def test_a_series_starts_full_of_zeros_and_stays_the_same_buffer(self):
        live = LiveHistory(points=5)
        self.assertEqual(list(live.series("cpu")), [0.0] * 5)
        self.assertIs(live.series("cpu"), live.series("cpu"))

    def test_reset_keeps_the_buffer_the_charts_draw(self):
        live = LiveHistory(points=3)
        cpu, ccd = live.series("cpu"), live.series("ccd:0")
        cpu.append(50.0)
        ccd.append(70.0)
        live.reset("ccd:")
        self.assertIs(live.series("ccd:0"), ccd)
        self.assertEqual(list(ccd), [0.0] * 3)
        self.assertEqual(cpu[-1], 50.0)

    def test_only_what_the_panel_sampling_cannot_continue_is_reset(self):
        live = LiveHistory(points=2)
        kept = ("cpu", "memory", "memory:ram", "core:3", "ccd:1", "disk:sda", "network",
                "network:send")
        for key in (*kept, "gpu:0", "gpu:0:3D", "gpu:1:vram"):
            live.series(key).append(42.0)
        live.reset_unsampled()
        for key in kept:
            self.assertEqual(live.series(key)[-1], 42.0, key)
        for key in ("gpu:0", "gpu:0:3D", "gpu:1:vram"):
            self.assertEqual(list(live.series(key)), [0.0, 0.0], key)

    def test_network_rates_in_kbit_per_second(self):
        live = LiveHistory()
        self.assertIsNone(live.network_rates(1000, 2000, 0.5))
        self.assertEqual(live.network_rates(1000 + 125, 2000 + 250, 0.5), (2.0, 4.0))
        # A counter that went down (device reset) gives 0, not a negative rate.
        self.assertEqual(live.network_rates(0, 0, 0.5), (0.0, 0.0))

    def test_disk_rates(self):
        live = LiveHistory()
        first = {"busy_time_ms": 100, "read_bytes": 0, "write_bytes": 0}
        self.assertEqual(live.disk_rates("sda", first, 0.5), (0.0, 0.0, 0.0))
        second = {"busy_time_ms": 350, "read_bytes": MIB, "write_bytes": 2 * MIB}
        self.assertEqual(live.disk_rates("sda", second, 0.5), (50.0, 2.0, 4.0))
        self.assertEqual(live.disk_rates("sdb", None, 0.5), (0.0, 0.0, 0.0))

    def sample(self, live, now, per_core=(10.0, 30.0, 90.0, 70.0), busy=0, sent=0):
        with mock.patch.object(live_module.psutil, "cpu_percent",
                               side_effect=lambda interval=None, percpu=False:
                               list(per_core) if percpu else 50.0), \
                mock.patch.object(live_module.psutil, "virtual_memory",
                                  return_value=Memory(16 * MIB, 12 * MIB, 25.0)), \
                mock.patch.object(live_module.psutil, "swap_memory",
                                  return_value=Swap(4 * MIB, MIB)), \
                mock.patch.object(live_module.psutil, "net_io_counters",
                                  return_value=Net(sent, 0)), \
                mock.patch.object(system_info, "disk_io_counters_per_device", return_value={
                    "sda": {"busy_time_ms": busy, "read_bytes": 0, "write_bytes": 0}}):
            live.sample(0.5, now=now)

    def test_sample_continues_every_cheap_graph(self):
        live = LiveHistory()
        live.disk_devices = ["sda"]
        live.ccd_groups = [[0, 1], [2, 3]]
        self.sample(live, now=100.0)
        self.sample(live, now=100.5, busy=250, sent=125)
        self.assertEqual(live.series("cpu")[-1], 50.0)
        self.assertEqual([live.series(f"core:{i}")[-1] for i in range(4)],
                         [10.0, 30.0, 90.0, 70.0])
        self.assertEqual([live.series(f"ccd:{i}")[-1] for i in range(2)], [20.0, 80.0])
        self.assertEqual(live.series("memory")[-1], 25.0)
        self.assertEqual(live.series("disk:sda")[-1], 50.0)
        self.assertEqual(live.series("network:send")[-1], 2.0)
        self.assertEqual(live.series("network")[-1], 0.0)

    def test_the_memory_page_graph_gets_one_point_a_second(self):
        live = LiveHistory(points=5)
        live.disk_devices = ["sda"]
        for now in (100.0, 100.5, 101.0, 101.5):
            self.sample(live, now=now)
        self.assertEqual(list(live.series("memory:ram")), [0.0, 0.0, 0.0, 25.0, 25.0])
        self.assertEqual(live.series("memory:swap")[-1], 25.0)

    def test_a_restarted_server_gives_no_negative_rates(self):
        live = LiveHistory()
        before = {"read_bytes": 10 ** 9, "write_bytes": 10 ** 9, "busy_time_ms": 10 ** 6}
        live.disk_rates("sda", before, 1.0)
        after = {"read_bytes": 0, "write_bytes": 0, "busy_time_ms": 0}
        self.assertEqual(live.disk_rates("sda", after, 1.0), (0.0, 0.0, 0.0))


class TestPagesKeepTheirGraphs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_page(self, live):
        from pages import performance_page

        real = performance_page.system_snapshot()
        snap = {**real, "cpu_per_core": [10.0, 30.0, 90.0, 70.0], "ccd_cpus": [[0, 1], [2, 3]]}
        patcher = mock.patch.object(performance_page, "system_snapshot", return_value=snap)
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.object(system_info, "list_gpus", return_value=[]), \
                mock.patch.object(system_info, "GpuSystemMonitor", FakeMonitor):
            page = performance_page.PerformancePage(live_history=live)
        page.shutdown()
        self.addCleanup(page.deleteLater)
        return page

    def test_a_rebuilt_page_shows_the_last_minute(self):
        live = LiveHistory()
        first = self.make_page(live)
        for key in ("cpu", "memory", "core:2", "ccd:1"):
            live.series(key).extend([33.0] * 10)
        second = self.make_page(live)
        # The tile on the left and the large graph draw the same buffer.
        self.assertIs(second.tiles["cpu"].chart._data, second._history["cpu"])
        self.assertIs(second.detail_chart._data, second._history["cpu"])
        self.assertIs(second._history["cpu"], first._history["cpu"])
        self.assertEqual(second._history["memory"][-2], 33.0)
        self.assertEqual(second._core_histories[2][-2], 33.0)
        self.assertEqual(second._ccd_histories[1][-2], 33.0)

    def test_the_tiles_get_one_point_per_tick(self):
        live = LiveHistory()
        page = self.make_page(live)
        before = list(live.series("cpu"))
        page._tick()
        self.assertEqual(list(live.series("cpu"))[:-1], before[1:])

    def test_other_ccds_start_their_graphs_anew(self):
        live = LiveHistory()
        page = self.make_page(live)
        live.series("ccd:0").append(55.0)
        page._rebuild_ccd_charts([[0, 2], [1, 3]])
        self.assertEqual(list(page._ccd_histories[0]), [0.0] * 60)


class TestThePanelKeepsTheGraphsGoing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_a_window_back_from_the_panel_shows_what_happened_meanwhile(self):
        from app.main_window import MainWindow
        from app.settings import Settings

        local = mock.patch.object(Settings, "remote_enabled", new_callable=mock.PropertyMock,
                                  return_value=False)
        local.start()
        self.addCleanup(local.stop)
        window = MainWindow()
        window.show()
        live = window.live_history
        live.series("gpu:0").append(80.0)

        window.hide()
        window._free_hidden_ui()
        self.assertIsNone(window.performance_page)
        self.assertTrue(window._live_timer.isActive())
        # Not measured in the panel: an old value must not look like a current one.
        self.assertEqual(live.series("gpu:0")[-1], 0.0)
        live.series("cpu").append(77.0)
        window._sample_live_history()

        window.show_from_tray()
        self.assertFalse(window._live_timer.isActive())
        self.assertIn(77.0, list(window.performance_page._history["cpu"])[-4:])
        self.assertIs(window.performance_page.tiles["cpu"].chart._data, live.series("cpu"))
        window._quitting = True
        window.close()


if __name__ == "__main__":
    unittest.main()
