"""The performance page shrinks with the window instead of growing scroll bars."""
import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from app import system_info  # noqa: E402
from tests.test_gpu_multi import FakeMonitor  # noqa: E402
from widgets.fit_widgets import CurrentPageStack, ElidedLabel, WrappingLabel  # noqa: E402

CPU_TEXT = (
    "AMD Ryzen 9 5950X 16-Core Processor<br>Utilization: 98%<br>Speed: 4.38 GHz<br>"
    "Cores: 16<br>Logical processors: 32<br>Temperature: 72°C<br>Power draw: 215.4 W<br>"
    "Sockets: 1<br>CCD 1: 75 °C · 98% · 4.36 GHz · 60.8 W<br>"
    "CCD 2: 73 °C · 98% · 4.36 GHz · 57.9 W<br>Processes: 849<br>Uptime: 4d 2h 16m"
)


class TestFitWidgets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_the_stack_is_as_small_as_the_page_on_show(self):
        stack = CurrentPageStack()
        small, tall = QWidget(), QWidget()
        tall.setMinimumHeight(400)
        stack.addWidget(small)
        stack.addWidget(tall)
        self.assertLess(stack.minimumSizeHint().height(), 400)
        stack.setCurrentWidget(tall)
        self.assertEqual(stack.minimumSizeHint().height(), 400)

    def test_a_long_title_ends_in_an_ellipsis_with_the_whole_text_as_tooltip(self):
        label = ElidedLabel("Disk 0 (nvme0n1) Samsung SSD 990 PRO 4TB")
        full = label.fontMetrics().horizontalAdvance(label.text())
        self.assertLess(label.minimumSizeHint().width(), full)
        # Qt sends resize events to shown widgets only.
        label.show()
        self.addCleanup(label.close)
        label.resize(60, 20)
        self.assertEqual(label.toolTip(), label.text())
        label.resize(full + 20, 20)
        self.assertEqual(label.toolTip(), "")

    def test_a_short_title_keeps_its_place(self):
        label = ElidedLabel("CPU", keep_chars=14)
        self.assertEqual(label.minimumSizeHint().width(), label.sizeHint().width())

    def test_a_value_stays_on_one_line_while_there_is_room(self):
        label = WrappingLabel("No PCIe link limit detected")
        one_line = label.fontMetrics().horizontalAdvance(label.text())
        self.assertGreaterEqual(label.sizeHint().width(), one_line)
        self.assertGreater(label.heightForWidth(one_line // 3), label.sizeHint().height())
        self.assertLess(label.minimumSizeHint().width(), one_line)


class TestPerformancePageFits(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_the_list_moves_under_the_values_in_a_narrow_window(self):
        from pages.performance_page import StatsPanel

        panel = StatsPanel()
        panel.set_text(CPU_TEXT)
        panel.show()
        self.addCleanup(panel.close)
        side_by_side = (panel._big_grid.sizeHint().width() + 28
                        + panel._kv_grid.sizeHint().width())
        self.assertLess(panel.minimumSizeHint().width(), side_by_side)
        panel.resize(side_by_side + 40, 200)
        self.assertFalse(panel._stacked)
        panel.resize(panel.minimumSizeHint().width(), 300)
        self.assertTrue(panel._stacked)
        panel.resize(side_by_side + 40, 200)
        self.assertFalse(panel._stacked)

    def test_the_page_fits_a_window_of_about_900_pixels(self):
        from pages import performance_page

        with mock.patch.object(system_info, "list_gpus", return_value=[]), \
                mock.patch.object(system_info, "GpuSystemMonitor", FakeMonitor):
            page = performance_page.PerformancePage()
        page.shutdown()
        self.addCleanup(page.deleteLater)
        page.detail_info.set_text(CPU_TEXT)
        details = page._detail_scroll.widget()
        for key in ("cpu", "memory", "gpu:0", *(k for k in page._tile_order if k[:5] == "disk:")):
            with self.subTest(key=key):
                page._select(key)
                hint = details.minimumSizeHint()
                self.assertLess(215 + hint.width(), 700)
                self.assertLess(hint.height(), 520)

    def test_the_sidebar_never_scrolls_with_the_page(self):
        """The page fits the smallest window, so the page frame never scrolls it sideways
        and cuts the left edge off the frames of the small graphs."""
        from app.main_window import _MIN_HEIGHT, _MIN_WIDTH
        from pages import performance_page

        with mock.patch.object(system_info, "list_gpus", return_value=[]), \
                mock.patch.object(system_info, "GpuSystemMonitor", FakeMonitor):
            page = performance_page.PerformancePage()
        page.shutdown()
        self.addCleanup(page.deleteLater)
        page.detail_info.set_text(CPU_TEXT)
        hint = page.minimumSizeHint()
        self.assertLessEqual(hint.width(), _MIN_WIDTH)
        self.assertLessEqual(hint.height(), _MIN_HEIGHT)


if __name__ == "__main__":
    unittest.main()
