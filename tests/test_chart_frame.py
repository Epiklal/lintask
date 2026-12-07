"""The frame of every graph stays whole at scales like 75 %, which Lintask picks by itself
on a 1366x768 or 1600x900 screen. A 1 px pen on the logical edge fell between the screen's
pixels there, so the small graphs in the sidebar lost their frames, depending on where
each one sat."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Runs in its own process: the scale factor has to be set before Qt starts.
SCRIPT = r"""
import math, sys
from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QWidget
app = QApplication(sys.argv)
from widgets.live_chart import LiveChart
window = QWidget()
window.resize(900, 700)
charts = []
for i in range(40):
    chart = LiveChart(max_points=40, line_color="#7fba00", show_grid=False, parent=window)
    chart.set_theme(True)
    chart.setFixedSize(66 + i % 3, 48 + i % 2)
    chart.move(8 + (i % 8) * 107 + i % 3, 9 + (i // 8) * 113 + i % 5)
    chart.add_value(30.0)
    chart.add_value(30.0)
    charts.append(chart)
window.show()

def check():
    image = window.screen().grabWindow(window.winId()).toImage()
    scale = image.width() / window.width()
    edge = lambda value: math.floor(value + 0.5)
    missing = 0
    for chart in charts:
        left, top = edge(chart.x() * scale), edge(chart.y() * scale)
        right = edge((chart.x() + chart.width()) * scale) - 1
        bottom = edge((chart.y() + chart.height()) * scale) - 1
        lines = (
            [(left, y) for y in range(top + 2, bottom - 1)],
            [(right, y) for y in range(top + 2, bottom - 1)],
            [(x, top) for x in range(left + 2, right - 1)],
            [(x, bottom) for x in range(left + 2, right - 1)],
        )
        for line in lines:
            if any(QColor(image.pixel(x, y)).name() != "#7fba00" for x, y in line):
                missing += 1
    print(f"scale={scale:g} missing={missing}")
    app.quit()

QTimer.singleShot(300, check)
app.exec()
"""


class TestChartFrame(unittest.TestCase):
    def test_every_frame_edge_is_drawn_at_75_percent(self):
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR="0.75",
                   PYTHONPATH=str(ROOT))
        env.pop("QT_SCREEN_SCALE_FACTORS", None)
        result = subprocess.run([sys.executable, "-c", SCRIPT], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=60)
        line = next((l for l in result.stdout.splitlines() if l.startswith("scale=")), "")
        self.assertEqual(line, "scale=0.75 missing=0", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
