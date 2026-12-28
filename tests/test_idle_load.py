"""Lintask must stay cheap while it only sits there: hidden tabs read nothing, the GPU
clients are read once for every worker, and the process list reads /proc directly."""
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QTabWidget, QWidget  # noqa: E402

from app import system_info, tcp_diag  # noqa: E402
from app.system_info import (  # noqa: E402
    DrmClientCache, ProcessNetworkSampler, ProcessWorker, SharedDrmReading, StoppableWorker,
    _read_process_stat, process_and_thread_count,
)


def amd_client(client_id, gfx_ns=0, pdev="0000:03:00.0"):
    return (f"pos:\t0\ndrm-driver:\tamdgpu\ndrm-pdev:\t{pdev}\n"
            f"drm-client-id:\t{client_id}\ndrm-engine-gfx:\t{gfx_ns} ns\n")


class TestPause(unittest.TestCase):
    def test_resuming_ends_the_wait_at_once(self):
        worker = StoppableWorker()
        worker.set_paused(True)
        threading.Timer(0.05, worker.set_paused, args=(False,)).start()
        start = time.monotonic()
        self.assertFalse(worker._wait_turn(5.0))
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertFalse(worker.is_paused())

    def test_stop_ends_the_wait(self):
        worker = StoppableWorker()
        worker._stop_event.set()
        worker._wake.set()
        self.assertTrue(worker._wait_turn(5.0))

    def test_paused_process_list_sends_only_the_counts(self):
        worker = ProcessWorker(interval=0.01)
        worker.set_paused(True)
        counts, rows = [], []
        worker.countsReady.connect(lambda *values: counts.append(values))
        worker.rowsReady.connect(rows.append)
        with mock.patch.object(worker, "_collect_rows") as collect, \
                mock.patch.object(worker, "_wait_turn",
                                  side_effect=lambda seconds: len(counts) >= 2):
            worker.run()
        collect.assert_not_called()
        self.assertEqual(rows, [])
        self.assertGreater(counts[0][0], 0)


class TestHiddenTabs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_process_list_runs_only_while_its_tab_is_shown(self):
        from pages.processes_page import ProcessesPage
        from tests.test_processes_page import FakeSettings
        tabs = QTabWidget()
        page = ProcessesPage(FakeSettings())
        try:
            tabs.addTab(page, "Processes")
            tabs.addTab(QWidget(), "Other")
            self.assertTrue(page.worker.is_paused())  # built before the window shows
            tabs.show()
            self.assertFalse(page.worker.is_paused())
            tabs.setCurrentIndex(1)
            self.assertTrue(page.worker.is_paused())
            tabs.setCurrentIndex(0)
            self.assertFalse(page.worker.is_paused())
        finally:
            page._stop_worker()
            tabs.close()

    def test_sensors_are_read_only_while_shown(self):
        from pages.sensors_page import SensorsPage
        with mock.patch("pages.sensors_page.list_hardware_sensors", return_value=[]):
            tabs = QTabWidget()
            page = SensorsPage()
            tabs.addTab(QWidget(), "Other")
            tabs.addTab(page, "Sensors")
            tabs.show()
            self.assertFalse(page.timer.isActive())
            tabs.setCurrentIndex(1)
            self.assertTrue(page.timer.isActive())
            tabs.setCurrentIndex(0)
            self.assertFalse(page.timer.isActive())
            tabs.close()


class TestCounts(unittest.TestCase):
    def test_processes_and_threads_without_reading_each_process(self):
        with tempfile.TemporaryDirectory() as proc:
            for name in ("1", "42", "self", "sys"):
                os.mkdir(os.path.join(proc, name))
            with open(os.path.join(proc, "loadavg"), "w") as loadavg:
                loadavg.write("0.52 0.41 0.30 3/1234 5678\n")
            self.assertEqual(process_and_thread_count(proc), (2, 1234))


class TestProcessStat(unittest.TestCase):
    def read(self, content):
        with mock.patch("builtins.open", mock.mock_open(read_data=content.encode())):
            return _read_process_stat(7)

    def test_name_with_spaces_and_brackets(self):
        fields = ["S", "1", "7", "7", "0", "-1", "4194304", "10", "0", "0", "0",
                  "250", "50", "0", "0", "20", "0", "3", "0", "12345", "1000", "256"]
        stat = self.read("7 (Web (Content) x) " + " ".join(fields) + "\n")
        name, status, cpu_seconds, start, rss = stat
        self.assertEqual(name, "Web (Content) x")
        self.assertEqual(status, "sleeping")
        self.assertAlmostEqual(cpu_seconds, 300 / system_info._CLOCK_TICKS)
        self.assertEqual(start, 12345)
        self.assertEqual(rss, 256 * system_info._PAGE_SIZE)

    def test_a_gone_process(self):
        with mock.patch("builtins.open", side_effect=FileNotFoundError):
            self.assertIsNone(_read_process_stat(7))

    def test_matches_psutil_for_this_process(self):
        import psutil
        name, status, cpu_seconds, _start, _rss = _read_process_stat(os.getpid())
        process = psutil.Process()
        self.assertEqual(name, process.name()[:15])
        self.assertEqual(status, process.status())
        self.assertAlmostEqual(cpu_seconds, sum(process.cpu_times()[:2]), delta=0.1)

    def test_cpu_percent_starts_over_for_a_new_process_with_the_same_pid(self):
        worker = ProcessWorker()
        with mock.patch.object(system_info.time, "monotonic", side_effect=[10.0, 11.0, 12.0]):
            self.assertEqual(worker._cpu_percent(5, 1.0, start_ticks=100), 0.0)
            self.assertAlmostEqual(worker._cpu_percent(5, 1.5, start_ticks=100), 50.0)
            self.assertEqual(worker._cpu_percent(5, 0.1, start_ticks=900), 0.0)


def diag_message(inode, received, sent, info_size=232):
    """One SOCK_DIAG_BY_FAMILY reply as the kernel sends it."""
    info = bytearray(info_size)
    struct.pack_into("=Q", info, tcp_diag._BYTES_RECEIVED, received)
    if info_size >= tcp_diag._BYTES_SENT + 8:
        struct.pack_into("=Q", info, tcp_diag._BYTES_SENT, sent)
    else:
        struct.pack_into("=Q", info, tcp_diag._BYTES_ACKED, sent)
    attr = struct.pack("=HH", 4 + len(info), tcp_diag.INET_DIAG_INFO) + bytes(info)
    attr += b"\0" * (-len(attr) % 4)
    body = struct.pack("=BBBB48xIIIII", socket.AF_INET, 1, 0, 0, 0, 0, 0, 1000, inode) + attr
    return struct.pack("=IHHII", 16 + len(body), tcp_diag.SOCK_DIAG_BY_FAMILY, 2, 1, 0) + body


DONE = struct.pack("=IHHII", 20, tcp_diag.NLMSG_DONE, 2, 1, 0) + b"\0\0\0\0"


class TestTcpDiag(unittest.TestCase):
    def test_parses_the_byte_counters(self):
        sockets = {}
        complete = tcp_diag.parse_dump(diag_message(77, 900, 100) + DONE, sockets)
        self.assertTrue(complete)
        self.assertEqual(sockets, {77: 1000})

    def test_old_kernels_without_bytes_sent_use_bytes_acked(self):
        sockets = {}
        tcp_diag.parse_dump(diag_message(5, 10, 20, info_size=140), sockets)
        self.assertEqual(sockets, {5: 30})

    def test_reads_this_computer(self):
        try:
            sockets = tcp_diag.tcp_socket_bytes()
        except OSError:
            self.skipTest("no sock_diag here")
        self.assertIsInstance(sockets, dict)

    def test_finds_the_owner_of_a_socket(self):
        with socket.socket() as own:
            inode = os.fstat(own.fileno()).st_ino
            self.assertEqual(tcp_diag.socket_owners().get(inode), os.getpid())

    def test_an_owner_found_late_counts_only_what_moved_since(self):
        sampler = ProcessNetworkSampler()
        reader = mock.Mock()
        sampler._netlink = reader
        reader.read.side_effect = [{9: (None, 1_000_000)}, {9: (42, 1_125_000)}]
        with mock.patch.object(system_info.time, "monotonic", side_effect=[10.0, 11.0]):
            self.assertEqual(sampler.poll(), {})
            self.assertEqual(sampler.poll(), {42: 1.0})  # 125000 bytes in 1 s

    def test_falls_back_to_ss_when_netlink_fails(self):
        sampler = ProcessNetworkSampler()
        sampler._netlink = mock.Mock()
        sampler._netlink.read.side_effect = OSError
        sampler._ss = None
        self.assertEqual(sampler.poll(), {})
        self.assertIsNone(sampler._netlink)


class TestSharedDrmReading(unittest.TestCase):
    def test_workers_share_one_reading(self):
        reading = SharedDrmReading(max_age=10.0)
        fd_map = {"10": ["3"]}
        with mock.patch.object(system_info, "_find_drm_fds", return_value=fd_map), \
                mock.patch.object(system_info, "_read_text",
                                  return_value=amd_client(1)) as read:
            first = reading.read()
            second = reading.read()
        self.assertIs(first, second)
        read.assert_called_once()

    def test_a_client_on_several_fds_is_read_through_one(self):
        cache = DrmClientCache()
        texts = {"/proc/10/fdinfo/3": amd_client(1), "/proc/10/fdinfo/4": amd_client(1),
                 "/proc/10/fdinfo/5": amd_client(2)}
        with mock.patch.object(system_info, "_find_drm_fds",
                               return_value={"10": ["3", "4", "5"]}), \
                mock.patch.object(system_info, "_read_text", side_effect=texts.get):
            fdinfo = list(system_info._drm_fdinfo_by_pid(cache.fd_map()))
            cache.forget_duplicates(fdinfo)
            self.assertEqual(cache.fd_map(), {"10": ["3", "5"]})

    def test_process_gpu_percent_uses_the_time_of_the_reading(self):
        monitor = system_info.GpuMonitor.__new__(system_info.GpuMonitor)
        monitor._nvidia = None
        monitor._prev_busy = {}
        reading = mock.Mock()
        monitor._drm_reading = reading
        reading.read.side_effect = [
            (100.0, [("10", [("3", amd_client(1, gfx_ns=0))])]),
            (102.0, [("10", [("3", amd_client(1, gfx_ns=500_000_000))])]),
        ]
        monitor._poll_drm_fdinfo()
        self.assertAlmostEqual(monitor._poll_drm_fdinfo()[10]["gpu_percent"], 25.0)


if __name__ == "__main__":
    unittest.main()
