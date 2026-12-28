"""Tests for the Processes tab: the RAM and swap columns and moving a program to swap."""
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from app.i18n import set_language
from app.memory_info import ERROR_NOT_SET_UP, MIB, PageOutResult
from app.system_info import (ProcessNetworkSampler, ProcessRow, ProcessWorker,
                             _process_swap_mb, parse_ss_sockets)
from pages import processes_page
from pages.processes_page import (COLUMNS, NOTE_ROLE, TOTAL_ROLE, ProcessesPage,
                                  ProcessTableModel, _remote_row)

CPU_COLUMN = 2
RAM_COLUMN = 3
SWAP_COLUMN = 4
DISK_COLUMN = 5
NETWORK_COLUMN = 6


def setUpModule():
    set_language("en")


def tearDownModule():
    set_language("system")


def make_row(pid=100, name="app", username="someone", memory_mb=10.0, swap_mb=0.0):
    return ProcessRow(pid=pid, name=name, username=username, status="running", cpu_percent=0.0,
                      memory_mb=memory_mb, num_threads=1, swap_mb=swap_mb)


def make_model(rows, **totals):
    model = ProcessTableModel()
    model._current_user = "someone"
    model.set_rows(rows, **totals)
    return model


def row_of(model, name):
    for row in range(model.rowCount()):
        text = model.index(row, 0).data(Qt.DisplayRole)
        if text and text.startswith(name):
            return row
    raise AssertionError(f"{name} is not in the list")


class FakeSettings:
    def column_widths(self, _key):
        return {}

    def set_column_widths(self, _key, _widths):
        pass

    def row_height(self, _key, default):
        return default

    def set_row_height(self, _key, _height):
        pass


class ProcessTableModelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_ram_and_swap_have_their_own_columns(self):
        self.assertEqual(COLUMNS[RAM_COLUMN], "RAM")
        self.assertEqual(COLUMNS[SWAP_COLUMN], "Swap")

    def test_shows_the_swap_of_a_process(self):
        model = make_model([make_row(swap_mb=12.5)])
        row = row_of(model, "app")
        self.assertIn("12", model.index(row, SWAP_COLUMN).data(Qt.DisplayRole))
        self.assertIn("MB", model.index(row, SWAP_COLUMN).data(Qt.DisplayRole))

    def test_unreadable_swap_shows_a_dash(self):
        model = make_model([make_row(swap_mb=None)])
        self.assertEqual(model.index(row_of(model, "app"), SWAP_COLUMN).data(Qt.DisplayRole), "–")

    def test_a_group_adds_up_its_processes(self):
        model = make_model([make_row(pid=1, swap_mb=10.0), make_row(pid=2, swap_mb=None),
                            make_row(pid=3, swap_mb=20.0)])
        members = model.rows_at(row_of(model, "app"))
        self.assertEqual({row.pid for row in members}, {1, 2, 3})
        self.assertIn("30", model.index(row_of(model, "app"), SWAP_COLUMN).data(Qt.DisplayRole))

    def test_sorting_by_swap_copes_with_unreadable_values(self):
        model = make_model([make_row(pid=1, name="small", swap_mb=1.0),
                            make_row(pid=2, name="unknown", swap_mb=None),
                            make_row(pid=3, name="large", swap_mb=50.0)])
        model.set_sort(SWAP_COLUMN, Qt.DescendingOrder)
        self.assertLess(row_of(model, "large"), row_of(model, "small"))
        self.assertLess(row_of(model, "small"), row_of(model, "unknown"))

    def test_header_totals_show_the_system_percentages(self):
        model = make_model([make_row()], memory_percent=42.0, swap_percent=7.0)
        self.assertIn("42", model.headerData(RAM_COLUMN, Qt.Horizontal, TOTAL_ROLE))
        self.assertIn("7", model.headerData(SWAP_COLUMN, Qt.Horizontal, TOTAL_ROLE))

    def test_a_row_without_a_process_has_no_rows(self):
        model = make_model([make_row()])
        self.assertEqual(model.rows_at(-1), [])


class MoveToSwapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        # One page without a running worker: a page dropped while its worker thread runs
        # can be collected on that thread, which Qt doesn't survive.
        cls.page = ProcessesPage(FakeSettings())
        cls.page.shutdown()

    def setUp(self):
        self.page._remote_enabled = False
        self.page.model._current_user = "someone"
        swap = mock.patch.object(processes_page.psutil, "swap_memory",
                                 return_value=mock.Mock(total=4 * 1024 * MIB))
        swap.start()
        self.addCleanup(swap.stop)

    def test_an_ordinary_program_can_be_moved(self):
        self.assertEqual(self.page._swap_block_reason([make_row()]), "")

    def test_refuses_in_the_remote_view(self):
        self.page._remote_enabled = True
        self.assertTrue(self.page._swap_block_reason([make_row()]))

    def test_refuses_its_own_process(self):
        reason = self.page._swap_block_reason([make_row(pid=os.getpid())])
        self.assertEqual(reason, "Lintask cannot move itself to swap.")

    def test_refuses_what_the_desktop_needs(self):
        with mock.patch.object(processes_page, "is_essential", return_value=True):
            reason = self.page._swap_block_reason([make_row()])
        self.assertEqual(reason, "The desktop needs this program, so it cannot be moved to swap.")

    def test_refuses_a_program_of_another_user(self):
        reason = self.page._swap_block_reason([make_row(username="other")])
        self.assertEqual(reason, "This program belongs to another user.")

    def test_refuses_without_swap(self):
        with mock.patch.object(processes_page.psutil, "swap_memory",
                               return_value=mock.Mock(total=0)):
            reason = self.page._swap_block_reason([make_row()])
        self.assertEqual(reason, "No swap is set up, so nothing can be moved out of memory.")

    def test_answering_no_starts_nothing(self):
        row = make_row(pid=os.getppid())
        with mock.patch.object(processes_page.QMessageBox, "question",
                               return_value=QMessageBox.No) as question, \
                mock.patch.object(processes_page, "PageOutWorker") as worker:
            self.page._move_to_swap([row])
        question.assert_called_once()
        worker.assert_not_called()
        self.assertIsNone(self.page._swap_worker)

    def test_shows_the_error_of_a_failed_move(self):
        result = PageOutResult("app", error=ERROR_NOT_SET_UP)
        with mock.patch.object(processes_page.QMessageBox, "warning") as warning, \
                mock.patch.object(processes_page.QMessageBox, "information") as information:
            self.page._on_swap_result(result)
        self.assertEqual(warning.call_args.args[2], ERROR_NOT_SET_UP)
        information.assert_not_called()


class DiskAndNetworkColumnsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_columns_follow_ram_and_swap(self):
        self.assertEqual(COLUMNS[DISK_COLUMN], "Disk")
        self.assertEqual(COLUMNS[NETWORK_COLUMN], "Network")

    def test_shows_the_rates_of_a_process(self):
        row = make_row()
        row.disk_mb_s, row.net_mbit_s = 3.5, 12.0
        model = make_model([row])
        index = row_of(model, "app")
        self.assertEqual(model.index(index, DISK_COLUMN).data(Qt.DisplayRole), "3.5 MB/s")
        self.assertEqual(model.index(index, NETWORK_COLUMN).data(Qt.DisplayRole), "12.0 Mbit/s")

    def test_unreadable_rates_show_a_dash(self):
        model = make_model([make_row()])
        index = row_of(model, "app")
        self.assertEqual(model.index(index, DISK_COLUMN).data(Qt.DisplayRole), "–")
        self.assertEqual(model.index(index, NETWORK_COLUMN).data(Qt.DisplayRole), "–")

    def test_header_shows_the_system_load(self):
        model = make_model([make_row()], disk_percent=17.0, net_mbit_s=250.0)
        self.assertEqual(model.headerData(DISK_COLUMN, Qt.Horizontal, TOTAL_ROLE), "17%")
        self.assertEqual(model.headerData(NETWORK_COLUMN, Qt.Horizontal, TOTAL_ROLE),
                         "250 Mbit/s")

    def test_the_cpu_load_of_a_server_uses_its_own_threads(self):
        row = make_row()
        row.cpu_percent = 200.0
        model = make_model([row])
        with mock.patch.object(processes_page.psutil, "cpu_count", return_value=32):
            model.set_remote_cpu_count(4)
            model.set_rows([row])
            self.assertEqual(model.headerData(CPU_COLUMN, Qt.Horizontal, TOTAL_ROLE), "50%")
            model.set_remote_cpu_count(None)
            model.set_rows([row])
            self.assertEqual(model.headerData(CPU_COLUMN, Qt.Horizontal, TOTAL_ROLE), "6%")

    def test_ram_header_names_the_ram_speed(self):
        model = make_model([make_row()])
        self.assertIsNone(model.headerData(RAM_COLUMN, Qt.Horizontal, NOTE_ROLE))
        model.set_ram_speed(3200)
        self.assertEqual(model.headerData(RAM_COLUMN, Qt.Horizontal, NOTE_ROLE), "3200 MT/s")

    def test_remote_rows_take_the_fields_sent_apart(self):
        row = {"pid": 5, "name": "app", "username": "u", "status": "running",
               "cpu_percent": 0.0, "memory_mb": 1.0, "num_threads": 1, "from_the_future": 1}
        process = _remote_row(row, {"swap_mb": 2.0, "disk_mb_s": 1.0, "net_mbit_s": 4.0})
        self.assertEqual((process.swap_mb, process.disk_mb_s, process.net_mbit_s),
                         (2.0, 1.0, 4.0))
        self.assertIsNone(_remote_row(row, None).disk_mb_s)


class SelectionTest(unittest.TestCase):
    """The list must not jump to the selected process on every refresh, and a click on the
    selected row has to deselect it."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.page = ProcessesPage(FakeSettings())
        cls.page.shutdown()
        cls.page.resize(800, 300)
        cls.page.show()

    def fill(self):
        rows = [make_row(pid=pid, name=f"app{pid:03}") for pid in range(1, 200)]
        self.page.model._current_user = "someone"
        self.page._on_rows_ready(rows)
        return rows

    def test_refresh_keeps_the_scroll_position(self):
        rows = self.fill()
        self.page.table.selectRow(row_of(self.page.model, "app001"))
        scroll = self.page.table.verticalScrollBar()
        scroll.setValue(scroll.maximum())
        self.page._on_rows_ready(rows)
        self.assertEqual(scroll.value(), scroll.maximum())
        self.assertEqual(self.page._selected_pid(), 1)

    def test_clicking_the_selected_row_deselects_it(self):
        self.fill()
        self.page.table.verticalScrollBar().setValue(0)
        row = row_of(self.page.model, "app001")
        self.page.table.selectRow(row)
        # Real events instead of QtTest, which distributions' PySide6 packages leave out.
        viewport = self.page.table.viewport()
        point = QPointF(self.page.table.visualRect(self.page.model.index(row, 2)).center())
        for kind in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease):
            QApplication.sendEvent(viewport, QMouseEvent(
                kind, point, viewport.mapToGlobal(point), Qt.LeftButton,
                Qt.LeftButton if kind == QEvent.MouseButtonPress else Qt.NoButton,
                Qt.NoModifier))
        self.assertIsNone(self.page._selected_pid())
        self.assertFalse(self.page.end_task_btn.isEnabled())

    def test_end_task_of_a_program_ends_all_its_processes(self):
        self.page.model._current_user = "someone"
        self.page._on_rows_ready([make_row(pid=pid, name="twin") for pid in (11, 12)])
        table = self.page.table
        point = table.visualRect(self.page.model.index(row_of(self.page.model, "twin"), 0)).center()

        class Menu(processes_page.QMenu):
            def exec(self, _position):
                next(a for a in self.actions() if a.text() == "End task").trigger()

        with mock.patch.object(processes_page, "QMenu", Menu), \
                mock.patch.object(processes_page, "_executable_folder", return_value=None), \
                mock.patch.object(processes_page.QMessageBox, "question",
                                  return_value=QMessageBox.Yes) as question, \
                mock.patch.object(processes_page, "kill_processes",
                                  return_value=(True, "")) as kill:
            self.page._show_context_menu(point)
        self.assertIn("all 2 processes", question.call_args.args[2])
        kill.assert_called_once_with([11, 12])

    def test_escape_deselects(self):
        self.fill()
        self.page.table.selectRow(row_of(self.page.model, "app001"))
        QApplication.sendEvent(self.page.table,
                               QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        self.assertIsNone(self.page._selected_pid())


class SwapResultTextTest(unittest.TestCase):
    def test_says_when_hardly_anything_moved(self):
        text = ProcessesPage._swap_result_text(PageOutResult("app", moved_bytes=MIB))
        self.assertTrue(text.startswith("app: hardly anything could be moved."))

    def test_says_how_much_moved(self):
        text = ProcessesPage._swap_result_text(PageOutResult("app", moved_bytes=512 * MIB))
        self.assertIn("moved to swap.", text)
        self.assertIn("512", text)

    def test_mentions_protected_processes(self):
        text = ProcessesPage._swap_result_text(
            PageOutResult("app", moved_bytes=512 * MIB, refused=2))
        self.assertIn("2 of its processes protect their memory", text)


class ProcessSwapTest(unittest.TestCase):
    def read_with(self, content):
        with mock.patch("builtins.open", mock.mock_open(read_data=content.encode())):
            return _process_swap_mb(1)

    def test_reads_the_swap_line_in_mb(self):
        self.assertEqual(self.read_with("Name:\tapp\nVmSwap:\t    2048 kB\n"), 2.0)

    def test_a_kernel_thread_has_no_swap(self):
        self.assertEqual(self.read_with("Name:\tkthreadd\nState:\tS\n"), 0.0)

    def test_a_broken_line_counts_as_unreadable(self):
        self.assertIsNone(self.read_with("VmSwap:\n"))

    def test_a_process_that_is_gone_counts_as_unreadable(self):
        with mock.patch("builtins.open", side_effect=FileNotFoundError):
            self.assertIsNone(_process_swap_mb(1))

    def test_the_own_process_has_a_swap_value(self):
        worker = ProcessWorker()
        worker._sync_process_table()
        rows = {row.pid: row for row in worker._collect_rows()}
        self.assertIsNotNone(rows[os.getpid()].swap_mb)


SS_OUTPUT = """\
ESTAB 0 0 192.168.1.2:53170 192.168.1.4:8920 users:(("firefox",pid=42,fd=7))
\t cubic bytes_sent:100 bytes_acked:90 bytes_received:900 segs_out:3
ESTAB 0 0 192.168.1.2:50970 1.2.3.4:443
\t cubic bytes_sent:5 bytes_received:5
"""


class ProcessNetworkTest(unittest.TestCase):
    def test_parses_the_sockets_of_processes(self):
        self.assertEqual(parse_ss_sockets(SS_OUTPUT),
                         {("192.168.1.2:53170", "192.168.1.4:8920"): (42, 1000)})

    def test_rate_counts_what_moved_since_the_last_call(self):
        sampler = ProcessNetworkSampler()
        sampler._netlink = None  # the ss fallback
        sampler._ss = "ss"
        later = SS_OUTPUT.replace("bytes_received:900", "bytes_received:125900")
        outputs = iter([SS_OUTPUT, later])
        clock = iter([10.0, 11.0])
        with mock.patch("app.system_info.subprocess.run",
                        side_effect=lambda *a, **k: mock.Mock(stdout=next(outputs))), \
                mock.patch("app.system_info.time.monotonic", side_effect=lambda: next(clock)):
            self.assertEqual(sampler.poll(), {})
            self.assertEqual(sampler.poll(), {42: 1.0})  # 125000 bytes in 1 s = 1 Mbit/s

    def test_a_cut_process_name_does_not_end_the_list(self):
        # Linux cuts names at 15 bytes: the last byte here is half a character.
        with tempfile.TemporaryDirectory() as folder:
            script = os.path.join(folder, "ss")
            with open(script, "w", encoding="utf-8") as file:
                file.write("#!/bin/sh\nprintf 'ESTAB 0 0 1.1.1.1:1 2.2.2.2:2 "
                           "users:((\"\\303\\244\\303\",pid=42,fd=7))\\n"
                           "\\t cubic bytes_sent:1 bytes_received:1\\n'\n")
            os.chmod(script, 0o755)
            sampler = ProcessNetworkSampler()
            sampler._netlink = None  # the ss fallback
            sampler._ss = script
            self.assertEqual(sampler.poll(), {})
            self.assertEqual(sampler._previous, {("1.1.1.1:1", "2.2.2.2:2"): (42, 2)})

    def test_the_own_process_has_a_disk_value(self):
        worker = ProcessWorker()
        worker._sync_process_table()
        worker._collect_rows()
        rows = {row.pid: row for row in worker._collect_rows()}
        self.assertIsNotNone(rows[os.getpid()].disk_mb_s)


if __name__ == "__main__":
    unittest.main()
