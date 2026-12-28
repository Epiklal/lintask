"""Performance tab - Windows 10 style: sidebar tiles + large detail chart."""
from __future__ import annotations

import html
import math
import re
import sqlite3
import time
from collections import deque

import psutil
from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from app.system_info import (
    CcdPowerMonitor,
    CpuPowerMonitor,
    DiskSmartWorker,
    GPU_ENGINE_METRICS,
    GpuSystemWorker,
    disk_io_counters_per_device,
    disk_usage_for_mounts,
    get_cpu_model_name,
    get_cpu_temperatures,
    get_primary_network_info,
    get_ram_speed_mhz,
    get_ram_temperature,
    list_physical_disks,
    system_snapshot,
)
from app.i18n import N_, format_decimal, tr
from app.live_history import LiveHistory
from app.memory_info import memory_summary_rows, overview_from_remote
from app.remote_client import RemoteSnapshotWorker
from app.smart_info import clean as clean_smart, history_key
from app.themes import WIN10_CHART_COLORS
from widgets.fit_widgets import CurrentPageStack, ElidedLabel, WrappingLabel
from widgets.live_chart import LiveChart
from widgets.resource_tile import ResourceTile
from widgets.smart_details import SmartDetails

_AXIS_LABELS = {"cpu": N_("% Utilization"), "memory": N_("Memory usage"),
                "disk": N_("Active time"), "network": N_("Throughput"),
                "gpu": N_("Utilization")}
# Short values shown large (Windows 10 style) below the chart; the rest goes to the
# key/value list on the right.
_MAX_BIG_STATS = 6
_MAX_BIG_VALUE_LEN = 14
# Always listed on the right, like Windows 10's "Cores: 16" / "Logical processors: 32".
_SIDE_KEYS = {N_("Cores"), N_("Logical processors"), N_("Adapter"), N_("IPv4 address"),
              N_("Link speed"), N_("Power cycles"), N_("Power-on hours"),
              N_("Driver"), N_("Driver version"), N_("Physical location"), "PCIe",
              N_("Maximum link"), N_("PCIe link"), N_("PCIe status"), N_("PCIe receive"),
              N_("PCIe send"), N_("Power draw"), N_("Sockets"),
              N_("Cores power draw")}
# The per-socket rows "CPU 1", "CPU 2", … go to the list on the right as well.
_CPU_ROW_KEY = N_("CPU {number}")
# The core chiplets of Ryzen, Threadripper and EPYC: "CCD 1", "CCD 2", …
_CCD_ROW_KEY = N_("CCD {number}")
# On boards with several CPUs the CCDs are counted per socket: "Socket 2 · CCD 3".
_SOCKET_CCD_ROW_KEY = N_("Socket {socket} · CCD {number}")
# Network graphs never scale below this (KBit/s), so idle noise doesn't fill the graph.
_NET_SCALE_FLOOR_KBIT = 100.0
_GPU_MAX_GRAPHS = 10
_GPU_GRAPH_COLUMNS = 2
_GPU_CHART_MIN_HEIGHT = 32
_GPU_DEFAULT_METRIC_ORDER = [
    "3D", "Copy", "Video Decode", "Video Encode", "Compute", "JPEG",
    "Memory Controller", N_("PCIe receive"), N_("PCIe send"), N_("Utilization"),
]

# Below the graph the large values and the key/value list sit side by side; in a narrow
# window the list moves under the values. The margin keeps it from flipping back and
# forth while the values change their width.
_STATS_SIDE_SPACING = 28
_STATS_STACKED_SPACING = 10
_STATS_FLIP_MARGIN = 16
# With the SMART details unfolded the page scrolls, and the graph above them keeps this
# height instead of shrinking to a stripe.
_GRAPH_HEIGHT_ABOVE_DETAILS = 200

# Older servers send these German engine names.
_LEGACY_GPU_ENGINES = {
    "Kopieren": "Copy",
    "Video-Encode": "Video Encode",
    "Video-Decode": "Video Decode",
    "Video-Verarbeitung": "Video Processing",
    "Speicher-Controller": "Memory Controller",
}
_PCI_LOCATION = re.compile(r"PCI bus (\d+), device (\d+), function (\d+)")


def _pci_location_text(location: str) -> str:
    match = _PCI_LOCATION.fullmatch(location)
    if match is None:
        return location
    return tr("PCI bus {bus}, device {device}, function {function}",
              bus=match[1], device=match[2], function=match[3])


def _format_uptime(seconds: float) -> str:
    seconds = int(seconds)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, _ = divmod(seconds, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    return f"{hours}h {minutes}m"


def _format_bits(kbit_s: float, unit_from: float | None = None) -> str:
    """Win10-style throughput: '304 KBit/s', '2,4 MBit/s'. The unit is chosen from
    `unit_from` (default: the value itself) so two values can share one unit."""
    reference = kbit_s if unit_from is None else unit_from
    if reference >= 1_000_000:
        return format_decimal(kbit_s / 1_000_000) + " GBit/s"
    if reference >= 1000:
        return format_decimal(kbit_s / 1000) + " MBit/s"
    return f"{kbit_s:.0f} KBit/s"


def _format_gb(mb: float | None) -> str | None:
    return None if mb is None else format_decimal(mb / 1024)


def _format_or_na(value: float | None, fmt: str, suffix: str = "") -> str:
    return f"{value:{fmt}}{suffix}" if value is not None else tr("Not available")


def _cpu_socket_lines(temps: list, watts: list) -> str:
    """"CPU 1: 61 °C · 85.3 W" per socket; nothing on a PC with a single CPU."""
    count = max(len(temps), len(watts))
    if count < 2:
        return ""
    lines = []
    for index in range(count):
        temp = temps[index] if index < len(temps) else None
        power = watts[index] if index < len(watts) else None
        parts = []
        if temp is not None:
            parts.append(f"{temp:.0f} °C")
        if power is not None:
            parts.append(f"{power:.1f} W")
        lines.append(f"{tr(_CPU_ROW_KEY, number=index + 1)}: "
                     f"{' · '.join(parts) or tr('Not available')}<br>")
    return "".join(lines)


def _cpus_average(values: list, cpus: list) -> float | None:
    """Mean of `values` over the logical CPUs `cpus`; None when none of them has a value."""
    picked = [values[cpu] for cpu in cpus if cpu < len(values) and values[cpu] is not None]
    return sum(picked) / len(picked) if picked else None


def _format_mountpoints(mountpoints: list, shown: int = 3) -> str:
    """"/, /boot/efi", or "/, /home, /srv +2 more" for many; "Not mounted" for none."""
    if not mountpoints:
        return tr("Not mounted")
    text = ", ".join(html.escape(str(mount)) for mount in mountpoints[:shown])
    if len(mountpoints) > shown:
        text += " " + tr("+{count} more", count=len(mountpoints) - shown)
    return text


def _ccd_loads(groups: list, per_core: list) -> list[float]:
    """Utilization of each CCD in %: the mean of its logical processors."""
    return [max(0.0, min(_cpus_average(per_core, cpus) or 0.0, 100.0)) for cpus in groups]


def _cpu_ranges(cpus: list) -> str:
    """[0, 1, 2, 3, 8, 9] -> "0–3, 8–9"."""
    ranges: list[list[int]] = []
    for cpu in sorted(cpus):
        if ranges and cpu == ranges[-1][1] + 1:
            ranges[-1][1] = cpu
        else:
            ranges.append([cpu, cpu])
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in ranges)


def _ccd_of_cpus(groups: list) -> dict[int, int]:
    """Logical CPU -> index of its CCD; empty on a CPU with a single CCD."""
    if len(groups) < 2:
        return {}
    return {cpu: index for index, cpus in enumerate(groups) for cpu in cpus}


def _core_blocks(count: int, groups: list) -> list[list[int]]:
    """Logical CPUs in grid order, one block per CCD: all threads of CCD 1, then CCD 2
    and so on; CPUs no CCD lists form a last block. Without CCDs: one block 0, 1, 2, ..."""
    ccd_of = _ccd_of_cpus(groups)
    blocks: dict[int, list[int]] = {}
    for cpu in range(count):
        blocks.setdefault(ccd_of.get(cpu, len(groups)), []).append(cpu)
    return [blocks[key] for key in sorted(blocks)]


def _ccd_socket(index: int, ccd_count: int, sockets: int) -> int | None:
    """Socket (from 0) of the CCD at index; None on a single CPU. Linux numbers socket 0's
    cores before socket 1's, so the CCDs sorted by first CPU are split evenly."""
    if sockets < 2 or ccd_count < sockets or ccd_count % sockets:
        return None
    return index // (ccd_count // sockets)


def _ccd_name(index: int, ccd_count: int, sockets: int = 1) -> str:
    """"CCD 3", or "Socket 2 · CCD 3" with the CCDs counted per socket."""
    socket = _ccd_socket(index, ccd_count, sockets)
    if socket is None:
        return tr(_CCD_ROW_KEY, number=index + 1)
    return tr(_SOCKET_CCD_ROW_KEY, socket=socket + 1,
              number=index - socket * (ccd_count // sockets) + 1)


def _ccd_grid_columns(count: int) -> int:
    """Two CCDs get two wide graphs on top of each other; more go side by side."""
    return 1 if count <= 2 else 2 if count <= 8 else 4


def _ccd_lines(temps: list, groups: list, per_core: list, freqs_mhz: list,
               watts: list | None = None, sockets: int = 1) -> str:
    """"CCD 1: 48 °C · 12% · 4.70 GHz · 21.3 W" per CCD; nothing on a CPU with a single CCD.

    The watts are only there once the hardware data setup gave the app root access."""
    if len(temps) < 2:
        return ""

    lines = []
    for index, temp in enumerate(temps):
        cpus = groups[index] if len(groups) == len(temps) else []
        parts = [f"{temp:.0f} °C"] if temp is not None else []
        load = _cpus_average(per_core, cpus)
        if load is not None:
            parts.append(f"{load:.0f}%")
        freq = _cpus_average(freqs_mhz, cpus)
        if freq:
            parts.append(f"{freq / 1000:.2f} GHz")
        if watts and len(watts) == len(temps) and watts[index] is not None:
            parts.append(f"{watts[index]:.1f} W")
        lines.append(f"{_ccd_name(index, len(temps), sockets)}: "
                     f"{' · '.join(parts) or tr('Not available')}<br>")
    return "".join(lines)


def _row_key_pattern(key: str) -> str:
    return re.sub(r"\\\{\w+\\\}", r"\\d+", re.escape(tr(key)))


def _core_grid_columns(count: int, blocks: list[int] | None = None) -> int:
    """Columns for the per-core grid, laid out like Windows: a full rectangle
    (12 -> 4x3, 8 -> 4x2, 32 -> 8x4) whose cells are a little wider than tall
    in the 16:9 chart area. Empty slots are only accepted when they buy a much
    better shape, e.g. for prime counts or hundreds of threads.

    blocks are the thread counts of the CCDs; each CCD starts on a new row, so a
    column count that fills every CCD's rows completely wins (4 x 12 -> 6 columns).
    """
    blocks = blocks or [count]
    if count <= 1:
        return 1

    def score(columns: int) -> float:
        rows = sum(math.ceil(size / columns) for size in blocks)
        cell_aspect = (16 / 9) * rows / columns
        empty = rows * columns - count
        return abs(math.log(cell_aspect / 1.4)) + 5 * empty / (rows * columns)

    return min(range(1, max(blocks) + 1), key=score)


class GpuGraphSlot(QWidget):
    """One configurable GPU mini-graph row (like Windows' per-engine graphs).
    Right-click offers 'Show graph as' (metric) and 'Number of graphs' (count).
    """

    def __init__(self, metric: str, color: str, fixed: bool = False, parent=None):
        super().__init__(parent)
        self.metric_name = metric
        self.fixed = fixed
        self.on_context_menu = None  # callback(slot, global_pos), set by owner

        # "Dedicated GPU memory usage" ends in "…" in a narrow window.
        self.title_label = ElidedLabel()
        self.title_label.setObjectName("tileTitle")
        if not fixed:
            # Like Windows 10: click the engine name to choose what the graph shows.
            self.title_label.setCursor(Qt.PointingHandCursor)
            self.title_label.setToolTip(tr("Click to choose the engine shown"))
        self.value_label = QLabel("")
        self.value_label.setObjectName("tileValue")
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.addWidget(self.title_label)
        title_row.addStretch(1)
        title_row.addWidget(self.value_label)

        self.chart = LiveChart(max_points=60, line_color=color)
        # Small enough that the page fits a small window; the graphs grow with it.
        self.chart.setMinimumHeight(_GPU_CHART_MIN_HEIGHT)
        self.set_metric(metric)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(2)
        layout.addLayout(title_row)
        layout.addWidget(self.chart, 1)

    def set_metric(self, metric: str) -> None:
        self.metric_name = metric
        self.title_label.setText(tr(metric) if self.fixed else f"{tr(metric)}  ▾")

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt override)
        if (not self.fixed and self.on_context_menu and event.button() == Qt.LeftButton
                and self.title_label.geometry().contains(event.position().toPoint())):
            self.on_context_menu(self, event.globalPosition().toPoint())
            return
        super().mousePressEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802 (Qt override)
        if self.on_context_menu:
            self.on_context_menu(self, event.globalPos())


class StatsPanel(QWidget):
    """Win10-style statistics below the detail chart: short values as large numbers
    with a small grey caption, longer ones as a key/value list to the right. Fed with
    the same "Label: value<br>..." text the page already produces."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._signature: tuple | None = None
        self._big_values: list[QLabel] = []
        self._kv_values: list[QLabel] = []
        self._notes: list[QLabel] = []
        self._stacked = False
        self._layout = QBoxLayout(QBoxLayout.LeftToRight, self)
        self._layout.setContentsMargins(0, 6, 0, 0)
        self._layout.setSpacing(_STATS_SIDE_SPACING)
        self._big_grid = QGridLayout()
        self._big_grid.setHorizontalSpacing(24)
        self._big_grid.setVerticalSpacing(6)
        self._kv_grid = QGridLayout()
        self._kv_grid.setHorizontalSpacing(14)
        self._kv_grid.setVerticalSpacing(4)
        self._layout.addLayout(self._big_grid)
        self._layout.addLayout(self._kv_grid)
        self._layout.addStretch(1)

    @staticmethod
    def _parse(text: str) -> tuple[list[tuple[str, str]], list[str]]:
        pairs, notes = [], []
        for line in re.split(r"<br\s*/?>", text):
            line = re.sub(r"<[^>]+>", "", line).strip()
            if not line:
                continue
            key, sep, value = line.partition(": ")
            if sep:
                pairs.append((key.strip(), value.strip()))
            else:
                notes.append(line)
        # A leading line without "Label: value" is the device name, already shown
        # as the subtitle next to the title.
        lines = [l for l in re.split(r"<br\s*/?>", text) if l.strip()]
        if notes and len(lines) > 1 and ": " not in lines[0]:
            notes.pop(0)
        return pairs, notes

    def set_text(self, text: str) -> None:
        pairs, notes = self._parse(text)
        side_keys = {tr(key) for key in _SIDE_KEYS}
        cpu_row = re.compile("|".join(_row_key_pattern(key) for key in (_CPU_ROW_KEY, _CCD_ROW_KEY, _SOCKET_CCD_ROW_KEY)))
        big_count = 0
        is_big = []
        for key, value in pairs:
            big = (big_count < _MAX_BIG_STATS and len(value) <= _MAX_BIG_VALUE_LEN
                   and key not in side_keys and not cpu_row.fullmatch(key))
            big_count += big
            is_big.append(big)
        signature = (tuple(k for k, _ in pairs), tuple(is_big), len(notes))
        if signature != self._signature:
            self._rebuild(pairs, is_big, len(notes))
            self._signature = signature
        big_iter, kv_iter = iter(self._big_values), iter(self._kv_values)
        for (_key, value), big in zip(pairs, is_big):
            next(big_iter if big else kv_iter).setText(value)
        for label, note in zip(self._notes, notes):
            label.setText(note)
        self._fit(self.width())

    def minimumSizeHint(self):  # noqa: N802 (Qt override)
        """As narrow as the list under the values, so a small window doesn't scroll."""
        hint = super().minimumSizeHint()
        narrow = max(self._big_grid.minimumSize().width(), self._kv_grid.minimumSize().width())
        return QSize(narrow, hint.height())

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().resizeEvent(event)
        self._fit(event.size().width())

    def _fit(self, width: int) -> None:
        big, kv = self._big_grid.sizeHint().width(), self._kv_grid.sizeHint().width()
        side_by_side = big + _STATS_SIDE_SPACING + kv
        if self._stacked:
            stacked = width < side_by_side + _STATS_FLIP_MARGIN
        else:
            stacked = width < side_by_side
        stacked = stacked and bool(self._big_values) and bool(self._kv_values or self._notes)
        if stacked == self._stacked:
            return
        self._stacked = stacked
        self._layout.setDirection(QBoxLayout.TopToBottom if stacked else QBoxLayout.LeftToRight)
        self._layout.setSpacing(_STATS_STACKED_SPACING if stacked else _STATS_SIDE_SPACING)
        self.updateGeometry()

    def _rebuild(self, pairs: list[tuple[str, str]], is_big: list[bool], note_count: int) -> None:
        for grid in (self._big_grid, self._kv_grid):
            while grid.count():
                widget = grid.takeAt(0).widget()
                if widget is not None:
                    # Hidden right away: deleteLater() leaves it painted until the event loop runs.
                    widget.hide()
                    widget.deleteLater()
        self._big_values, self._kv_values, self._notes = [], [], []
        big_index = kv_row = 0
        for (key, _value), big in zip(pairs, is_big):
            if big:
                caption = QLabel(key)
                caption.setObjectName("statLabel")
                value_label = QLabel()
                value_label.setObjectName("statValue")
                row, col = divmod(big_index, 3)
                self._big_grid.addWidget(caption, row * 2, col)
                self._big_grid.addWidget(value_label, row * 2 + 1, col)
                self._big_values.append(value_label)
                big_index += 1
            else:
                key_label = QLabel(f"{key}:")
                key_label.setObjectName("statKey")
                # On one line while there is room ("No PCIe link limit detected"),
                # wrapped in a narrow window.
                value_label = WrappingLabel()
                value_label.setObjectName("statKeyValue")
                self._kv_grid.addWidget(key_label, kv_row, 0, Qt.AlignTop)
                self._kv_grid.addWidget(value_label, kv_row, 1, Qt.AlignTop)
                self._kv_values.append(value_label)
                kv_row += 1
        for _ in range(note_count):
            note = WrappingLabel()
            note.setObjectName("statKeyValue")
            self._kv_grid.addWidget(note, kv_row, 0, 1, 2)
            self._notes.append(note)
            kv_row += 1
        for grid in (self._big_grid, self._kv_grid):
            for row in range(grid.rowCount()):
                grid.setRowStretch(row, 0)
        # Pack rows to the top instead of spreading them over the panel height.
        self._kv_grid.setRowStretch(kv_row, 1)
        self._big_grid.setRowStretch(self._big_grid.rowCount(), 1)
        # Packed to the left as well, when the list under the values gets the full width.
        self._big_grid.setColumnStretch(3, 1)
        self._kv_grid.setColumnStretch(1, 1)


class PerformancePage(QWidget):
    remoteSnapshotReady = Signal(object)
    def __init__(self, smart_sudo_enabled: bool = False, memory_view: QWidget | None = None,
                 settings=None, live_history: LiveHistory | None = None, history=None,
                 parent=None):
        """`history` is the HistoryService that also keeps the SMART readings."""
        super().__init__(parent)

        # The graphs' buffers outlive this page: freed in the panel, rebuilt on a language
        # change, it carries on where the last one stopped.
        self._live = live_history or LiveHistory()
        self._memory_view = memory_view
        self._settings = settings
        self._history_service = history
        self._remote_connection: tuple | None = None
        self._dark = False
        self._chart_bg: str | None = None
        self._chart_colors: dict[str, str] = dict(WIN10_CHART_COLORS)
        # One snapshot per GPU (None while one cannot be read), in list_gpus() order.
        self._latest_gpus: list[dict | None] = []
        self._remote_snapshot: dict | None = None
        self._remote_worker: RemoteSnapshotWorker | None = None
        self._remote_enabled = False
        self._remote_error = ""  # shown instead of the values while the server can't be read
        self._remote_arrived = 0.0  # when _remote_snapshot came in
        self._remote_ticked = 0.0  # the _remote_arrived of the last tick
        self._remote_rates: dict[str, tuple | None] = {}
        self._gpu_worker = GpuSystemWorker(parent=self)
        self._gpu_worker.snapshotReady.connect(self._on_gpu_snapshot_ready)
        self._gpu_worker.start()
        self._cpu_power_monitor = CpuPowerMonitor()
        self._ccd_power_monitor = CcdPowerMonitor()
        self._cpu_model = get_cpu_model_name()
        self._ram_speed_mhz = get_ram_speed_mhz()
        self._ram_temp_c, self._ram_temp_sensor_count = get_ram_temperature()
        self._disks = list_physical_disks() or [{
            "device": "root", "model": tr("Disk"), "kind": "", "interface": "",
            "used_bytes": 0, "total_bytes": 0, "temp_c": None, "mountpoints": ["/"],
        }]
        self._live.disk_devices = [disk["device"] for disk in self._disks]
        self._smart_disk_stats: dict[str, dict] = {}
        self._smart_sudo_enabled = True
        self._smart_worker = DiskSmartWorker(
            [disk["device"] for disk in self._disks], use_sudo=True, parent=self
        )
        self._smart_worker.snapshotReady.connect(self._on_smart_disk_snapshot_ready)
        self._smart_worker.start()
        disk_keys = [f"disk:{d['device']}" for d in self._disks]
        # Tile keys in order. A remote server shows its own disks in these tiles and
        # gets more of them when it has more disks than this PC.
        self._disk_keys = list(disk_keys)

        self.tiles: dict[str, ResourceTile] = {
            "cpu": ResourceTile("CPU", "#00b7c3"),
            "memory": ResourceTile(tr("Memory"), "#68217a"),
        }
        for i, d in enumerate(self._disks):
            self.tiles[f"disk:{d['device']}"] = ResourceTile(
                tr("Disk {index}", index=i), self._chart_colors["disk"], detail=d["device"]
            )
        self.tiles["network"] = ResourceTile(tr("Network"), "#e3a21a")
        # GPU 0 always gets a tile, like Windows; further GPUs (e.g. NVIDIA + AMD) add theirs.
        gpu_keys = [f"gpu:{i}" for i in range(max(1, self._gpu_worker.gpu_count))]
        for key in gpu_keys:
            self.tiles[key] = ResourceTile(f"GPU {key[4:]}", "#c239b3")

        self._tile_order = ["cpu", "memory", *disk_keys, "network", *gpu_keys]

        nav_side = QVBoxLayout()
        self._nav_side = nav_side
        nav_side.setContentsMargins(0, 0, 0, 0)
        nav_side.setSpacing(1)
        for key in self._tile_order:
            nav_side.addWidget(self.tiles[key])
        nav_side.addStretch(1)
        nav_list = QWidget()
        nav_list.setLayout(nav_side)
        # Scrolls once the tiles no longer fit, e.g. with many disks or GPUs.
        self._nav_scroll = QScrollArea()
        self._nav_scroll.setWidgetResizable(True)
        self._nav_scroll.setFrameShape(QFrame.NoFrame)
        self._nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._nav_scroll.setWidget(nav_list)
        # Let the sidebar's own background show through (setWidget turns it on).
        nav_list.setAutoFillBackground(False)
        self._nav_scroll.viewport().setAutoFillBackground(False)
        nav_container = QWidget()
        nav_container.setObjectName("perfSidebar")
        nav_container.setAttribute(Qt.WA_StyledBackground, True)
        nav_layout = QVBoxLayout(nav_container)
        nav_layout.setContentsMargins(0, 0, 0, 0)
        nav_layout.addWidget(self._nav_scroll)
        nav_container.setFixedWidth(215)

        # Long names end in "…" in a narrow window instead of widening the page.
        self.detail_title = ElidedLabel("CPU", keep_chars=14)
        self.detail_title.setObjectName("detailTitle")
        self.detail_subtitle = ElidedLabel("")
        self.detail_subtitle.setObjectName("detailSubtitle")
        self.core_toggle_btn = QPushButton(tr("Per core"))
        self.core_toggle_btn.setCheckable(True)
        self.core_toggle_btn.toggled.connect(self._on_core_toggle)
        title_row = QHBoxLayout()
        title_row.addWidget(self.detail_title, 0, Qt.AlignBottom)
        title_row.addStretch(1)
        title_row.addWidget(self.detail_subtitle, 0, Qt.AlignBottom)
        title_row.addWidget(self.core_toggle_btn, 0, Qt.AlignBottom)

        self.axis_top_left = QLabel(tr(_AXIS_LABELS["cpu"]))
        self.axis_top_right = QLabel("100%")
        self.axis_bottom_left = QLabel(tr("60 seconds"))
        self.axis_bottom_right = QLabel("0")
        for label in (self.axis_top_left, self.axis_top_right,
                      self.axis_bottom_left, self.axis_bottom_right):
            label.setObjectName("chartAxis")
        axis_top = QHBoxLayout()
        axis_top.addWidget(self.axis_top_left)
        axis_top.addStretch(1)
        axis_top.addWidget(self.axis_top_right)
        axis_bottom = QHBoxLayout()
        axis_bottom.addWidget(self.axis_bottom_left)
        axis_bottom.addStretch(1)
        axis_bottom.addWidget(self.axis_bottom_right)

        self.detail_chart = LiveChart(max_points=60, line_color="#00b7c3")
        self._core_count = psutil.cpu_count(logical=True) or 1
        self._core_histories = [self._live.series(f"core:{i}") for i in range(self._core_count)]
        self._core_charts: list[LiveChart] = []
        self._ccd_separators: list[QFrame] = []
        self.cores_widget = QWidget()
        self._cores_grid = QGridLayout(self.cores_widget)
        # Tightly packed like Windows 10's "logical processors" view.
        self._cores_grid.setContentsMargins(0, 0, 0, 0)
        self._cores_grid.setSpacing(4)
        # One graph per CCD (core chiplet), built once the CCDs are known.
        self._ccd_groups: list[list[int]] = []
        self._cpu_sockets = 1
        self._rebuild_core_charts(self._core_count)
        self._ccd_histories: list[deque] = []
        self._ccd_charts: list[LiveChart] = []
        self.ccds_widget = QWidget()
        self._ccds_grid = QGridLayout(self.ccds_widget)
        self._ccds_grid.setContentsMargins(0, 0, 0, 0)
        self._ccds_grid.setSpacing(4)

        self.chart_stack = CurrentPageStack()
        self.chart_stack.addWidget(self.detail_chart)
        self.chart_stack.addWidget(self.cores_widget)
        for widget in (self.detail_chart, self.cores_widget, self.ccds_widget):
            widget.setContextMenuPolicy(Qt.CustomContextMenu)
            widget.customContextMenuRequested.connect(
                lambda pos, w=widget: self._show_cpu_context_menu(w.mapToGlobal(pos))
            )

        self._gpu_metric_order: list[str] = [
            N_("Utilization"), *GPU_ENGINE_METRICS, N_("PCIe receive"), N_("PCIe send"),
        ]
        # Per GPU: metric -> history, plus dedicated/shared memory histories.
        self._gpu_histories: list[dict[str, deque[float]]] = []
        self._gpu_vram_histories: list[deque[float]] = []
        self._gpu_shared_histories: list[deque[float]] = []
        for _key in gpu_keys:
            self._add_gpu_histories()
        self._shown_gpu = 0
        self._gpu_graph_count = 4
        self._gpu_slots: list[GpuGraphSlot] = []

        self.gpu_graphs_widget = QWidget()
        self.gpu_graphs_layout = QGridLayout(self.gpu_graphs_widget)
        self.gpu_graphs_layout.setContentsMargins(0, 0, 0, 0)
        self.gpu_graphs_layout.setSpacing(4)

        self.gpu_vram_slot = GpuGraphSlot(
            N_("Dedicated GPU memory usage"), WIN10_CHART_COLORS["gpu"], fixed=True)
        self.gpu_vram_slot.chart.set_data(self._gpu_vram_histories[0])
        self.gpu_vram_slot.on_context_menu = self._show_gpu_context_menu
        self.gpu_shared_slot = GpuGraphSlot(
            N_("Shared GPU memory usage"), WIN10_CHART_COLORS["gpu"], fixed=True)
        self.gpu_shared_slot.chart.set_data(self._gpu_shared_histories[0])
        self.gpu_shared_slot.on_context_menu = self._show_gpu_context_menu
        self._rebuild_gpu_slots()

        self.chart_stack.addWidget(self.gpu_graphs_widget)
        self.chart_stack.addWidget(self.ccds_widget)

        self.detail_info = StatsPanel()
        # Below a disk's values: everything else SMART knows, folded up until asked for.
        self.smart_details = SmartDetails(settings, history)
        self.smart_details.hide()
        self.smart_details.expandedChanged.connect(self._fit_graph_to_smart_details)

        detail_layout = QVBoxLayout()
        detail_layout.setContentsMargins(14, 8, 14, 10)
        detail_layout.setSpacing(2)
        detail_layout.addLayout(title_row)
        detail_layout.addSpacing(8)
        chart_page = QWidget()
        chart_page_layout = QVBoxLayout(chart_page)
        chart_page_layout.setContentsMargins(0, 0, 0, 0)
        chart_page_layout.setSpacing(2)
        chart_page_layout.addLayout(axis_top)
        chart_page_layout.addWidget(self.chart_stack, stretch=1)
        chart_page_layout.addLayout(axis_bottom)
        self.detail_stack = CurrentPageStack()
        self.detail_stack.addWidget(chart_page)
        if memory_view is not None:
            self.detail_stack.addWidget(memory_view)
        detail_layout.addWidget(self.detail_stack, stretch=1)
        detail_layout.addWidget(self.detail_info)
        detail_layout.addWidget(self.smart_details)
        detail_container = QFrame()
        detail_container.setLayout(detail_layout)
        # Only the details scroll, and only in a very small window. When the whole page
        # scrolled, a sideways swipe moved the sidebar too and cut the left edge off the
        # frames of its graphs.
        self._detail_scroll = QScrollArea()
        self._detail_scroll.setWidgetResizable(True)
        self._detail_scroll.setFrameShape(QFrame.NoFrame)
        self._detail_scroll.setWidget(detail_container)
        detail_container.setAutoFillBackground(False)
        self._detail_scroll.viewport().setAutoFillBackground(False)

        for key, tile in self.tiles.items():
            self._connect_tile(key, tile)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(nav_container)
        root.addWidget(self._detail_scroll, stretch=1)

        self._selected = "cpu"
        self._colors = {
            "cpu": "#00b7c3", "memory": "#68217a", "network": "#e3a21a", "gpu": "#c239b3",
        }
        self._labels = {
            "cpu": "CPU", "memory": tr("Memory"), "network": tr("Network"),
            **{key: f"GPU {key[4:]}" for key in gpu_keys},
        }
        for i, d in enumerate(self._disks):
            key = f"disk:{d['device']}"
            self._colors[key] = self._chart_colors["disk"]
            self._labels[key] = self._disk_label(i, d)

        self._history: dict[str, deque[float]] = {
            key: self._live.series(key) for key in self._tile_order
        }
        # The small graph on the left draws the same buffer as the large one.
        for key in self._tile_order:
            self.tiles[key].chart.set_data(self._history[key])
        # Network: receive (solid) in _history["network"], send (dashed) here; KBit/s.
        self._net_send_history: deque[float] = self._live.series("network:send")
        net_tile_chart = self.tiles["network"].chart
        net_tile_chart.set_auto_scale(True, _NET_SCALE_FLOOR_KBIT)
        net_tile_chart.set_secondary_data(self._net_send_history)
        self._last_text: dict[str, str] = {key: "" for key in self._tile_order}
        self._subtitles: dict[str, str] = {key: "" for key in self._tile_order}
        self.detail_chart.set_data(self._history["cpu"])
        self.tiles["cpu"].setProperty("selected", True)

        self._cpu_graph = "overall"  # "overall", "cores" or "ccds"
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(500)
        self._tick()
        self.core_toggle_btn.setVisible(True)
        if settings is not None:
            self._set_cpu_graph(settings.cpu_graph, save=False)

    @property
    def ram_speed_mhz(self) -> int | None:
        """This PC's configured RAM speed in MT/s, read once at start."""
        return self._ram_speed_mhz

    def _on_core_toggle(self, checked: bool) -> None:
        self._set_cpu_graph("cores" if checked else "overall")

    def _set_cpu_graph(self, mode: str, save: bool = True) -> None:
        self._cpu_graph = mode
        if save and self._settings is not None:
            self._settings.cpu_graph = mode
        self.core_toggle_btn.blockSignals(True)
        self.core_toggle_btn.setChecked(mode != "overall")
        self.core_toggle_btn.blockSignals(False)
        self._update_chart_stack()

    def _show_cpu_context_menu(self, global_pos) -> None:
        """Right-click on the CPU graph, as in Windows: switch between one overall
        graph, one graph per logical processor and (with several CCDs) one per CCD."""
        if self._selected != "cpu":
            return
        menu = QMenu(self)
        self._add_cpu_graph_menu(menu)
        menu.exec(global_pos)

    def _add_cpu_graph_menu(self, menu: QMenu) -> None:
        # A parent keeps the submenu alive: some PySide6 builds delete an addMenu(title) menu
        # as soon as the Python reference is gone.
        change_menu = QMenu(tr("Change graph to"), menu)
        menu.addMenu(change_menu)
        options = [(N_("Overall utilization"), "overall"), (N_("Logical processors"), "cores")]
        if self._ccd_charts:
            options.append((N_("CCDs"), "ccds"))
        for label, mode in options:
            action = change_menu.addAction(tr(label))
            action.setCheckable(True)
            action.setChecked(self._shown_cpu_graph() == mode)
            action.triggered.connect(lambda _checked=False, m=mode: self._set_cpu_graph(m))

    def _shown_cpu_graph(self) -> str:
        """The saved mode, except "ccds" on a CPU with a single CCD shows the cores."""
        if self._cpu_graph == "ccds" and not self._ccd_charts:
            return "cores"
        return self._cpu_graph

    def _rebuild_ccd_charts(self, groups: list) -> None:
        while self._ccds_grid.count():
            item = self._ccds_grid.takeAt(0)
            if item.widget():
                # Hidden right away: deleteLater() leaves it painted until the event loop runs.
                item.widget().hide()
                item.widget().deleteLater()
        self._ccd_groups = groups
        if groups != self._live.ccd_groups:
            # Other CCDs (another server): their old graphs would show the wrong threads.
            self._live.reset("ccd:")
            self._live.ccd_groups = [list(cpus) for cpus in groups]
        self._ccd_histories = []
        self._ccd_charts = []
        if len(groups) < 2:
            # Also when the CCDs go away (an Intel server after this AMD PC): the per-thread
            # graphs must lose their CCD rows and names.
            self._rebuild_core_charts(self._core_count)
            self._update_chart_stack()
            return
        columns = _ccd_grid_columns(len(groups))
        for i in range(len(groups)):
            history = self._live.series(f"ccd:{i}")
            chart = LiveChart(max_points=60, line_color=self._color_for("cpu"))
            chart.set_theme(self._dark, self._chart_bg)
            chart.set_data(history)
            chart.set_overlay_text(
                f"{_ccd_name(i, len(groups), self._cpu_sockets)} · CPU {_cpu_ranges(groups[i])}"
            )
            chart.setMinimumHeight(30)
            self._ccds_grid.addWidget(chart, i // columns, i % columns)
            self._ccd_histories.append(history)
            self._ccd_charts.append(chart)
        # Re-sort the per-thread graphs so each CCD's threads sit together.
        self._rebuild_core_charts(self._core_count)
        self._update_chart_stack()

    def _rebuild_core_charts(self, count: int) -> None:
        while self._cores_grid.count():
            item = self._cores_grid.takeAt(0)
            if item.widget():
                # Hidden right away: deleteLater() leaves it painted until the event loop runs.
                item.widget().hide()
                item.widget().deleteLater()
        self._core_count = count
        self._core_histories = [self._live.series(f"core:{i}") for i in range(count)]
        # _core_charts stays indexed by CPU number; only the grid position follows the CCDs.
        self._core_charts = []
        ccd_of = _ccd_of_cpus(self._ccd_groups)
        for i in range(count):
            chart = LiveChart(max_points=60, line_color=self._color_for("cpu"))
            chart.set_theme(self._dark, self._chart_bg)
            chart.set_data(self._core_histories[i])
            ccd = ccd_of.get(i)
            chart.set_overlay_text(
                f"CPU {i}" if ccd is None
                else f"CPU {i} · {_ccd_name(ccd, len(self._ccd_groups), self._cpu_sockets)}"
            )
            chart.setMinimumHeight(30)
            self._core_charts.append(chart)
        # Each CCD starts on its own row, divided from the one before by a slightly
        # thicker line in the CPU colour; between two sockets the line is thicker still.
        self._ccd_separators = []
        blocks = _core_blocks(count, self._ccd_groups)
        columns = _core_grid_columns(count, [len(block) for block in blocks])
        ccd_count = len(self._ccd_groups)
        row = 0
        for index, block in enumerate(blocks):
            if row:
                new_socket = (index < ccd_count and _ccd_socket(index, ccd_count, self._cpu_sockets)
                              != _ccd_socket(index - 1, ccd_count, self._cpu_sockets))
                separator = QFrame()
                separator.setFixedHeight(4 if new_socket else 2)
                self._ccd_separators.append(separator)
                self._cores_grid.addWidget(separator, row, 0, 1, columns)
                row += 1
            for position, cpu in enumerate(block):
                self._cores_grid.addWidget(
                    self._core_charts[cpu], row + position // columns, position % columns
                )
            row += math.ceil(len(block) / columns)
        self._style_ccd_separators()

    def _style_ccd_separators(self) -> None:
        for separator in self._ccd_separators:
            separator.setStyleSheet(f"background: {self._color_for('cpu')}; border: none;")

    def _connect_tile(self, key: str, tile: ResourceTile) -> None:
        tile.mousePressEvent = lambda _e, k=key: self._select(k)
        tile.setContextMenuPolicy(Qt.CustomContextMenu)
        tile.customContextMenuRequested.connect(
            lambda pos, k=key, t=tile: self._show_tile_menu(k, t.mapToGlobal(pos))
        )

    def tile_text(self, key: str) -> str:
        """Plain text of a tile and its details, for the clipboard."""
        tile = self.tiles[key]
        lines = [self._labels[key]]
        lines += [label.text() for label in (tile.detail_label, tile.value_label)
                  if label.text()]
        stats = re.sub(r"<br\s*/?>", "\n", self._last_text.get(key, ""))
        stats = html.unescape(re.sub(r"<[^>]+>", "", stats)).strip()
        if stats:
            lines += ["", stats]
        return "\n".join(lines)

    def _show_tile_menu(self, key: str, global_pos) -> None:
        """Right-click on a tile on the left: select it and offer what fits it."""
        self._select(key)
        menu = QMenu(self)
        if key == "cpu":
            self._add_cpu_graph_menu(menu)
            menu.addSeparator()
        copy = menu.addAction(tr("Copy"))
        copy.triggered.connect(lambda: QApplication.clipboard().setText(self.tile_text(key)))
        menu.exec(global_pos)

    def _add_gpu_histories(self) -> None:
        index = len(self._gpu_histories)
        self._gpu_histories.append({
            metric: self._live.series(f"gpu:{index}:{metric}")
            for metric in self._gpu_metric_order
        })
        self._gpu_vram_histories.append(self._live.series(f"gpu:{index}:vram"))
        self._gpu_shared_histories.append(self._live.series(f"gpu:{index}:shared"))

    @property
    def _gpu_history(self) -> dict[str, deque[float]]:
        """Metric histories of the GPU whose graphs are shown."""
        return self._gpu_histories[self._shown_gpu]

    def _gpu_keys(self) -> list[str]:
        return [key for key in self._tile_order if key.startswith("gpu:")]

    @staticmethod
    def _disk_label(index: int, disk: dict) -> str:
        return tr("Disk {index} ({device})", index=index, device=disk.get("device") or "?")

    def _remote_disks(self) -> list[dict] | None:
        """The server's disks, None while the data comes from this PC (or from a server
        too old to send them)."""
        disks = (self._remote_snapshot or {}).get("disks")
        return disks if isinstance(disks, list) and disks else None

    def _shown_disks(self) -> list[dict]:
        return self._remote_disks() or self._disks

    def _ensure_disk_tiles(self, count: int) -> None:
        """One tile per shown disk; a remote server may have more disks than this PC."""
        for index in range(len(self._disk_keys), count):
            key = f"disk:#{index}"
            # The scheme's disk colour, like the other disks; a palette colour (orange, red)
            # would look like a warning.
            color = self._color_for(key)
            tile = ResourceTile(tr("Disk {index}", index=index), color)
            tile.set_theme(self._dark, self._chart_bg)
            tile.chart.set_line_color(color)
            self._connect_tile(key, tile)
            self.tiles[key] = tile
            # Below the last disk, above the network tile.
            self._nav_side.insertWidget(self._nav_side.indexOf(self.tiles["network"]), tile)
            self._tile_order.insert(self._tile_order.index("network"), key)
            self._disk_keys.append(key)
            self._colors[key] = color
            self._labels[key] = tr("Disk {index}", index=index)
            self._history[key] = self._live.series(key)
            tile.chart.set_data(self._history[key])
            self._last_text[key] = ""
            self._subtitles[key] = ""
        for index, key in enumerate(self._disk_keys):
            self.tiles[key].setVisible(index < count)
        if self._kind(self._selected) == "disk" and self.tiles[self._selected].isHidden():
            self._select("cpu")

    def _show_disk_names(self) -> None:
        """Labels and tile captions of the disks now shown, the server's or this PC's."""
        remote = self._remote_disks() is not None
        for index, (key, disk) in enumerate(zip(self._disk_keys, self._shown_disks())):
            self._labels[key] = self._disk_label(index, disk)
            detail = (disk.get("model") or disk.get("device") or tr("Disk")) if remote \
                else disk.get("device", "")
            self.tiles[key].set_detail(detail)
        if self._kind(self._selected) == "disk":
            self.detail_title.setText(self._labels[self._selected])

    def _ensure_gpu_tiles(self, count: int) -> None:
        """Show one tile per GPU; a remote server may have more GPUs than this PC."""
        keys = self._gpu_keys()
        for index in range(len(keys), count):
            key = f"gpu:{index}"
            tile = ResourceTile(f"GPU {index}", "#c239b3")
            tile.set_theme(self._dark, self._chart_bg)
            tile.chart.set_line_color(self._color_for(key))
            self._connect_tile(key, tile)
            self.tiles[key] = tile
            # Below the last tile, above the stretch.
            self._nav_side.insertWidget(self._nav_side.count() - 1, tile)
            self._tile_order.append(key)
            self._labels[key] = f"GPU {index}"
            self._history[key] = self._live.series(key)
            tile.chart.set_data(self._history[key])
            self._last_text[key] = ""
            self._subtitles[key] = ""
            self._add_gpu_histories()
        for index, key in enumerate(self._gpu_keys()):
            self.tiles[key].setVisible(index == 0 or index < count)
        if self._kind(self._selected) == "gpu" and self.tiles[self._selected].isHidden():
            self._select("cpu")

    def _show_gpu_graphs(self, index: int) -> None:
        self._shown_gpu = index
        for slot in self._gpu_slots:
            slot.chart.set_data(self._gpu_history[slot.metric_name])
        self.gpu_vram_slot.chart.set_data(self._gpu_vram_histories[index])
        self.gpu_shared_slot.chart.set_data(self._gpu_shared_histories[index])

    def _update_chart_stack(self) -> None:
        if self._kind(self._selected) == "gpu":
            self.chart_stack.setCurrentIndex(2)
        elif self._selected == "cpu" and self._shown_cpu_graph() == "ccds":
            self.chart_stack.setCurrentWidget(self.ccds_widget)
        elif self._selected == "cpu" and self._shown_cpu_graph() == "cores":
            self.chart_stack.setCurrentIndex(1)
        else:
            self.chart_stack.setCurrentIndex(0)

    def _rebuild_gpu_slots(self) -> None:
        while self.gpu_graphs_layout.count():
            item = self.gpu_graphs_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.setParent(None)

        old_metrics = [slot.metric_name for slot in self._gpu_slots]
        self._gpu_slots = []
        for i in range(self._gpu_graph_count):
            metric = old_metrics[i] if i < len(old_metrics) else (
                _GPU_DEFAULT_METRIC_ORDER[i % len(_GPU_DEFAULT_METRIC_ORDER)]
            )
            self._ensure_gpu_metric_history(metric)
            slot = GpuGraphSlot(metric, self._color_for("gpu"))
            slot.chart.set_theme(self._dark, self._chart_bg)
            slot.on_context_menu = self._show_gpu_context_menu
            slot.chart.set_data(self._gpu_history[metric])
            self.gpu_graphs_layout.addWidget(slot, i // _GPU_GRAPH_COLUMNS, i % _GPU_GRAPH_COLUMNS)
            self._gpu_slots.append(slot)
        vram_row = (self._gpu_graph_count + _GPU_GRAPH_COLUMNS - 1) // _GPU_GRAPH_COLUMNS
        # Engine graphs get 3 parts of the height, each memory graph 2 parts.
        for row in range(vram_row):
            self.gpu_graphs_layout.setRowStretch(row, 3)
        self.gpu_graphs_layout.setRowStretch(vram_row, 2)
        self.gpu_graphs_layout.setRowStretch(vram_row + 1, 2)
        self.gpu_graphs_layout.addWidget(self.gpu_vram_slot, vram_row, 0, 1, _GPU_GRAPH_COLUMNS)
        self.gpu_graphs_layout.addWidget(self.gpu_shared_slot, vram_row + 1, 0, 1,
                                         _GPU_GRAPH_COLUMNS)

    def _ensure_gpu_metric_history(self, metric: str) -> None:
        for index, history in enumerate(self._gpu_histories):
            if metric not in history:
                history[metric] = self._live.series(f"gpu:{index}:{metric}")
        if metric not in self._gpu_metric_order:
            self._gpu_metric_order.append(metric)

    def _set_gpu_slot_metric(self, slot: GpuGraphSlot, metric: str) -> None:
        slot.set_metric(metric)
        self._ensure_gpu_metric_history(metric)
        slot.chart.set_data(self._gpu_history[metric])

    def _set_gpu_graph_count(self, count: int) -> None:
        self._gpu_graph_count = count
        self._rebuild_gpu_slots()

    def _show_gpu_context_menu(self, slot: GpuGraphSlot, global_pos) -> None:
        menu = QMenu(self)
        if not slot.fixed:
            change_menu = menu.addMenu(tr("Show graph as"))
            for metric in self._gpu_metric_order:
                action = change_menu.addAction(tr(metric))
                action.setCheckable(True)
                action.setChecked(metric == slot.metric_name)
                action.triggered.connect(
                    lambda _checked=False, m=metric, s=slot: self._set_gpu_slot_metric(s, m)
                )
        count_menu = menu.addMenu(tr("Number of graphs"))
        for n in range(1, _GPU_MAX_GRAPHS + 1):
            action = count_menu.addAction(str(n))
            action.setCheckable(True)
            action.setChecked(n == self._gpu_graph_count)
            action.triggered.connect(
                lambda _checked=False, n=n: self._set_gpu_graph_count(n)
            )
        menu.exec(global_pos)

    def _select(self, key: str) -> None:
        self.tiles[self._selected].setProperty("selected", False)
        self.tiles[key].setProperty("selected", True)
        self.tiles[self._selected].style().unpolish(self.tiles[self._selected])
        self.tiles[self._selected].style().polish(self.tiles[self._selected])
        self.tiles[key].style().unpolish(self.tiles[key])
        self.tiles[key].style().polish(self.tiles[key])
        self._selected = key
        self.detail_title.setText(self._labels[key])
        self.detail_subtitle.setText(self._subtitles.get(key, ""))
        self.axis_top_left.setText(tr(_AXIS_LABELS[self._kind(key)]))
        self.detail_chart.set_max_value(100.0)
        self.detail_chart.set_line_color(self._color_for(key))
        self.detail_chart.set_data(self._history[key])
        if self._kind(key) == "gpu":
            self._show_gpu_graphs(int(key[4:]))
        is_network = key == "network"
        self.detail_chart.set_auto_scale(is_network, _NET_SCALE_FLOOR_KBIT)
        self.detail_chart.set_secondary_data(self._net_send_history if is_network else None)
        # The GPU view has its own captions per graph, like Windows 10.
        for label in (self.axis_top_left, self.axis_top_right,
                      self.axis_bottom_left, self.axis_bottom_right):
            label.setVisible(self._kind(key) != "gpu")
        self._update_axis_max()
        self.detail_info.set_text(self._remote_error or self._last_text[key])
        self.core_toggle_btn.setVisible(key == "cpu")
        self.detail_stack.setCurrentIndex(1 if key == "memory" and self._memory_view else 0)
        self._update_chart_stack()
        self._update_smart_details()

    def _update_smart_details(self) -> None:
        """Hands the selected disk and its newest SMART reading to the fold below."""
        disks = self._shown_disks()
        index = self._disk_keys.index(self._selected) if self._selected in self._disk_keys else -1
        if not 0 <= index < len(disks):
            self.smart_details.hide()
            self._fit_graph_to_smart_details()
            return
        device = disks[index].get("device", "")
        if self._remote_disks() is not None:
            # Read and recorded by the server, like everything else about its disks.
            smart = disks[index].get("smart")
            setup_missing = (self._remote_snapshot or {}).get("hardware_ready") is False
            self.smart_details.set_disk(
                device, smart if isinstance(smart, dict) else {}, self._remote_connection,
                tr("SMART needs the hardware setup on the server: the button in its settings "
                   "or \"lintask --setup-hardware\"") if setup_missing else "")
        else:
            self.smart_details.set_disk(device, self._smart_disk_stats.get(device, {}))
        self.smart_details.show()
        self._fit_graph_to_smart_details()

    def _fit_graph_to_smart_details(self, _expanded: bool = False) -> None:
        unfolded = not self.smart_details.isHidden() and self.smart_details.expanded
        self.detail_stack.setMinimumHeight(_GRAPH_HEIGHT_ABOVE_DETAILS if unfolded else 0)

    def _update_axis_max(self) -> None:
        if self._selected == "network":
            self.axis_top_right.setText(_format_bits(self.detail_chart.scale_max()))
        else:
            self.axis_top_right.setText("100%")

    @staticmethod
    def _kind(key: str) -> str:
        return key.split(":", 1)[0]

    def _color_for(self, key: str) -> str:
        return self._chart_colors[self._kind(key)]

    def _on_gpu_snapshot_ready(self, gpus: list[dict | None]) -> None:
        if not self._remote_enabled:
            self._latest_gpus = list(gpus)

    def _from_ended_connection(self) -> bool:
        """Whether the current signal was still queued when its connection was ended."""
        sender = self.sender()
        return isinstance(sender, RemoteSnapshotWorker) and sender is not self._remote_worker

    def _on_remote_snapshot_ready(self, payload: dict) -> None:
        if self._from_ended_connection():
            return
        self._remote_error = ""
        self._remote_arrived = time.monotonic()
        self._remote_snapshot = payload
        # Servers before multi-GPU support only send "gpu".
        gpus = payload.get("gpus")
        if not isinstance(gpus, list):
            gpus = [payload.get("gpu")] if payload.get("gpu") else []
        for gpu in gpus:
            if gpu and gpu.get("engines"):
                gpu["engines"] = {
                    _LEGACY_GPU_ENGINES.get(name, name): value
                    for name, value in gpu["engines"].items()
                }
        self._latest_gpus = gpus
        self._ensure_gpu_tiles(len(gpus))
        remote_disks = self._remote_disks()
        if remote_disks:
            self._ensure_disk_tiles(len(remote_disks))
            self._show_disk_names()
        for key, gpu in zip(self._gpu_keys(), gpus):
            if gpu and gpu.get("name"):
                self.tiles[key].set_detail(gpu["name"])
        remote_system = payload.get("system") or {}
        if remote_system.get("cpu_per_core"):
            self._sync_cpu_layout(remote_system)
        self.remoteSnapshotReady.emit(payload)

    def _sync_cpu_layout(self, snap: dict) -> None:
        """Rebuild the thread and CCD graphs when the shown CPU changes: its thread count,
        CCDs or sockets. All three are taken from the same snapshot, so the server's
        threads are never grouped by this PC's CCDs."""
        core_count = len(snap.get("cpu_per_core") or []) or self._core_count
        groups = snap.get("ccd_cpus") or []
        sockets = snap.get("cpu_sockets") or 1
        if (core_count, groups, sockets) == (self._core_count, self._ccd_groups, self._cpu_sockets):
            return
        self._core_count = core_count
        self._cpu_sockets = sockets
        self._rebuild_ccd_charts(groups)

    def _on_remote_error(self, message: str) -> None:
        if self._from_ended_connection():
            return
        self._remote_error = tr("Remote server unreachable: {message}", message=message)
        self.detail_info.set_text(self._remote_error)

    def set_remote_connection(self, enabled: bool, host: str, port: int, token: str) -> None:
        self._remote_enabled = enabled
        self._remote_connection = (host, port, token) if enabled else None
        if self._remote_worker is not None:
            self._remote_worker.stop()
            self._remote_worker.deleteLater()
            self._remote_worker = None
        self._remote_snapshot = None
        self._remote_error = ""
        self._remote_ticked = 0.0
        self._remote_rates.clear()
        self._live.restart_rates()
        if not enabled:
            self._latest_gpus = []
            self._ensure_gpu_tiles(self._gpu_worker.gpu_count)
            self._ensure_disk_tiles(len(self._disks))
            self._show_disk_names()
            self.remoteSnapshotReady.emit({"remote_disabled": True})
            return
        self._remote_worker = RemoteSnapshotWorker(host, port, token,
                                                   interval=self.timer.interval() / 1000,
                                                   parent=self)
        self._remote_worker.snapshotReady.connect(self._on_remote_snapshot_ready)
        self._remote_worker.connectionError.connect(self._on_remote_error)
        self._remote_worker.start()

    def _on_smart_disk_snapshot_ready(self, stats: dict[str, dict]) -> None:
        self._smart_disk_stats = stats
        service = self._history_service
        if service is None or service.store is None or not service.recording:
            return
        for device, reading in stats.items():
            try:
                service.store.record_smart(history_key(device, reading), reading)
            except sqlite3.Error:
                return  # e.g. a full disk; the next reading may fit again

    def set_smart_sudo_enabled(self, enabled: bool) -> None:
        if enabled == self._smart_sudo_enabled:
            return
        self._smart_sudo_enabled = enabled
        self._smart_worker.stop()
        self._smart_worker = DiskSmartWorker(
            [disk["device"] for disk in self._disks], use_sudo=enabled, parent=self
        )
        self._smart_worker.snapshotReady.connect(self._on_smart_disk_snapshot_ready)
        self._smart_worker.start()

    def _remote_elapsed(self) -> float:
        """Seconds between the server's last two answers that were drawn; 0 while it has not
        answered again. It answers at its own pace, not with every tick."""
        last, self._remote_ticked = self._remote_ticked, self._remote_arrived
        return self._remote_arrived - last if last else self.timer.interval() / 1000

    def _remote_rate(self, key: str, read, elapsed: float):
        """read(), or its last result while there is no new answer from the server."""
        if elapsed > 0 or key not in self._remote_rates:
            self._remote_rates[key] = read()
        return self._remote_rates[key]

    def _tick(self) -> None:
        if self._remote_enabled and (self._remote_error or self._remote_snapshot is None):
            # This PC's values or the server's old ones would pass for its current ones.
            if self._remote_error:
                self.detail_info.set_text(self._remote_error)
            return
        remote_system = (self._remote_snapshot or {}).get("system")
        snap = remote_system if remote_system is not None else system_snapshot()

        self._sync_cpu_layout(snap)
        ccd_groups = self._ccd_groups
        for i, pct in enumerate(snap["cpu_per_core"][: self._core_count]):
            self._core_histories[i].append(max(0.0, min(pct, 100.0)))
        for history, load in zip(self._ccd_histories, _ccd_loads(ccd_groups, snap["cpu_per_core"])):
            history.append(load)
        shown = self._shown_cpu_graph() if self._selected == "cpu" else ""
        for chart in (self._core_charts if shown == "cores"
                      else self._ccd_charts if shown == "ccds" else []):
            chart.advance_grid()
            chart.update()

        elapsed = self.timer.interval() / 1000
        sent_rate = recv_rate = None
        if remote_system is not None:
            elapsed = self._remote_elapsed()
            rates = self._remote_rate("network", lambda: self._live.network_rates(
                snap["net_sent"], snap["net_recv"], elapsed), elapsed)
        else:
            rates = self._live.network_rates(snap["net_sent"], snap["net_recv"], elapsed)
        if rates is not None:
            sent_rate, recv_rate = rates
            self._history["network"].append(recv_rate)
            self._net_send_history.append(sent_rate)
            net_tile = self.tiles["network"]
            shared = max(sent_rate, recv_rate)
            unit = _format_bits(shared).split(" ")[-1]
            net_tile.value_label.setText(
                f"{tr('S:')} {_format_bits(sent_rate, shared).split(' ')[0]} "
                f"{tr('R:')} {_format_bits(recv_rate, shared).split(' ')[0]} {unit}"
            )
            net_tile.chart.advance_grid()
            net_tile.chart.update()

        if self._remote_snapshot is not None:
            # The server's adapter and address; older servers don't send them.
            net_info = self._remote_snapshot.get("network") or {
                "name": "", "speed_mbps": None, "ipv4": None}
        else:
            net_info = get_primary_network_info()

        gpu_values = {}
        for index, key in enumerate(self._gpu_keys()):
            gpu = self._latest_gpus[index] if index < len(self._latest_gpus) else None
            gpu_percent = (gpu or {}).get("percent") or 0.0
            self._record_gpu(index, gpu, gpu_percent)
            gpu_values[key] = (gpu_percent, self._format_gpu_text(gpu, gpu_percent))
            self._subtitles[key] = (gpu or {}).get("name", "")
            self.tiles[key].set_detail(self._subtitles[key])
        self._update_gpu_slots()

        cpu_freq_ghz = (snap["cpu_freq_mhz"] or 0) / 1000
        cpu_temps = get_cpu_temperatures()
        cpu_temp = max(cpu_temps, default=None)
        cpu_power = self._cpu_power_monitor.poll_watts()
        cpu_watts = self._cpu_power_monitor.cpu_watts
        cpu_power_reason = self._cpu_power_monitor.unavailable_reason()
        cores_power = self._cpu_power_monitor.cores_watts
        ccd_cpus = snap.get("ccd_cpus") or []
        ccd_watts = self._ccd_power_monitor.ccd_watts(ccd_cpus)
        if self._remote_snapshot is not None:
            # Temperature and power belong to the monitored server, not this PC.
            cpu_temp = self._remote_snapshot.get("cpu_temp_c")
            cpu_power = self._remote_snapshot.get("cpu_power_w")
            cpu_power_reason = self._remote_snapshot.get("cpu_power_reason") or N_("Not available")
            # Older servers don't send the per-socket lists.
            cpu_temps = self._remote_snapshot.get("cpu_temps_c") or []
            cpu_watts = self._remote_snapshot.get("cpu_powers_w") or []
            cores_power = self._remote_snapshot.get("cpu_cores_power_w")
            ccd_watts = self._remote_snapshot.get("ccd_powers_w") or []
        # With several CPUs the big value is the hottest one; each is listed on the right.
        temp_label = tr("Highest temperature") if len(cpu_temps) > 1 else tr("Temperature")
        ram_speed = self._ram_speed_mhz
        ram_temp, ram_temp_count = self._ram_temp_c, self._ram_temp_sensor_count
        if self._remote_snapshot is not None:
            ram_speed = self._remote_snapshot.get("ram_speed_mhz")
            ram_temp = self._remote_snapshot.get("ram_temp_c")
            ram_temp_count = self._remote_snapshot.get("ram_temp_sensor_count") or 0
        cpu_model = tr(
            (self._remote_snapshot or {}).get("cpu_model") or self._cpu_model
        )
        # Without root, RAPL gives the cores together, not each CCD on its own.
        cores_power_line = (f"{tr('Cores power draw')}: {cores_power:.1f} W<br>"
                            if cores_power is not None else "")
        ccd_lines = _ccd_lines(snap.get("ccd_temps_c") or [], ccd_cpus,
                               snap["cpu_per_core"], snap.get("cpu_freq_per_core_mhz") or [],
                               ccd_watts, snap.get("cpu_sockets") or 1)
        values = {
            "cpu": (
                snap["cpu_percent"],
                f"{cpu_model}<br>"
                f"{tr('Utilization')}: {snap['cpu_percent']:.0f}%<br>"
                f"{tr('Speed')}: {cpu_freq_ghz:.2f} GHz<br>"
                f"{tr('Cores')}: {snap['cpu_cores_physical']}<br>"
                f"{tr('Logical processors')}: {snap['cpu_cores_logical']}<br>"
                f"{temp_label}: {_format_or_na(cpu_temp, '.0f', '°C')}<br>"
                f"{tr('Power draw')}: "
                f"{_format_or_na(cpu_power, '.1f', ' W') if cpu_power is not None else tr(cpu_power_reason)}<br>"
                f"{cores_power_line}"
                f"{tr('Sockets')}: {snap.get('cpu_sockets', 1)}<br>"
                f"{_cpu_socket_lines(cpu_temps, cpu_watts)}"
                f"{ccd_lines}"
                f"{tr('Processes')}: {snap['process_count']}<br>"
                f"{tr('Uptime')}: {_format_uptime(snap['uptime_seconds'])}",
            ),
            "memory": (
                snap["mem_percent"],
                f"{tr('Utilization')}: {snap['mem_percent']:.0f}%<br>"
                + "".join(f"{label}: {value}<br>" for label, value in memory_summary_rows(
                    self._memory_view.overview if self._memory_view
                    else overview_from_remote(snap)))
                + f"{tr('Speed')}: "
                f"{_format_or_na(ram_speed, '.0f', ' MT/s')}<br>"
                f"{tr('RAM temperature')}: {_format_or_na(ram_temp, '.0f', '°C')}"
                f"{tr(' ({count} modules)', count=ram_temp_count) if ram_temp_count else ''}",
            ),
            "network": (
                None,  # history is appended above (unscaled KBit/s)
                (
                    f"{tr('Adapter')}: {net_info['name']}<br>"
                    f"{tr('Send')}: {_format_bits(sent_rate)}<br>"
                    f"{tr('Receive')}: {_format_bits(recv_rate)}<br>"
                    f"{tr('Link speed')}: "
                    f"{_format_or_na(net_info['speed_mbps'], '.0f', ' Mbit/s')}<br>"
                    f"{tr('IPv4 address')}: {net_info['ipv4'] or tr('Unknown')}<br>"
                    f"{tr('Total sent')}: {snap['net_sent'] / (1024 ** 2):.0f} MB<br>"
                    f"{tr('Total received')}: {snap['net_recv'] / (1024 ** 2):.0f} MB"
                ) if sent_rate is not None and net_info else "",
            ),
            **gpu_values,
        }
        remote = self._remote_disks() is not None
        shown_disks = list(zip(self._disk_keys, self._shown_disks()))
        for key, disk in shown_disks:
            values[key] = self._disk_stat(key, disk, elapsed, remote=remote)

        self._subtitles["cpu"] = cpu_model
        self._subtitles["memory"] = f"{format_decimal(snap['mem_total_gb'])} GB"
        self._subtitles["network"] = net_info["name"] if net_info else ""
        self.tiles["network"].set_detail(self._subtitles["network"])
        for key, d in shown_disks:
            kind = ", ".join(p for p in (d.get("interface", ""), d.get("kind", "")) if p)
            self._subtitles[key] = d.get("model", "") + (f" ({kind})" if kind else "")
        self.detail_subtitle.setText(self._subtitles.get(self._selected, ""))

        for key, (value, text) in values.items():
            if value is not None:
                self._history[key].append(max(0.0, min(value, 100.0)))
                self.tiles[key].refresh(f"{value:.0f}%")
            if text:
                self._last_text[key] = text

        _value, text = values.get(self._selected, (None, ""))
        if text:
            self.detail_info.set_text(text)
        self._update_smart_details()
        self._update_axis_max()
        self.detail_chart.advance_grid()
        self.detail_chart.update()

    def _disk_stat(self, key: str, disk: dict, elapsed: float,
                   remote: bool = False) -> tuple[float, str]:
        device = disk.get("device", "")
        if remote:
            # Everything about a server's disk comes from the server: this PC may have a
            # disk of the same name, whose counters, usage and SMART values don't belong here.
            io_now = ((self._remote_snapshot or {}).get("disk_io") or {}).get(device)
            active_percent, read_rate, write_rate = self._remote_rate(
                f"disk:{device}", lambda: self._live.disk_rates(f"remote:{device}", io_now, elapsed), elapsed)
            used_bytes, total_bytes = disk.get("used_bytes") or 0, disk.get("total_bytes") or 0
            # Checked, because a server may send anything in place of the numbers.
            smart = clean_smart(disk.get("smart"))
        else:
            io_now = disk_io_counters_per_device().get(device)
            active_percent, read_rate, write_rate = self._live.disk_rates(device, io_now, elapsed)
            used_bytes, total_bytes = disk_usage_for_mounts(disk.get("mountpoints") or [])
            smart = self._smart_disk_stats.get(device, {})
        used_gb = used_bytes / (1024**3)
        total_gb = (total_bytes or disk.get("total_bytes") or 0) / (1024**3)

        info = disk.get("interface", "")
        kind = disk.get("kind", "")
        subtitle = ", ".join(p for p in (info, kind) if p)
        temperature = smart.get("temp_c")
        if temperature is None:  # SMART without a temperature: the kernel's sensor
            temperature = disk.get("temp_c")
        read_total = smart.get("read_bytes_total")
        write_total = smart.get("write_bytes_total")
        read_total_text = f"{read_total / (1024 ** 4):.2f} TB" if read_total is not None else tr("Not available")
        write_total_text = f"{write_total / (1024 ** 4):.2f} TB" if write_total is not None else tr("Not available")
        text = (
            f"{disk.get('model') or device}" + (f" ({subtitle})" if subtitle else "") + "<br>"
            f"{tr('Activity')}: {active_percent:.0f}%<br>"
            f"{tr('Read')}: {read_rate:.1f} MB/s<br>"
            f"{tr('Write')}: {write_rate:.1f} MB/s<br>"
            f"{tr('Total read')}: {read_total_text}<br>"
            f"{tr('Total written')}: {write_total_text}<br>"
            f"{tr('Power cycles')}: {_format_or_na(smart.get('power_cycles'), '.0f')}<br>"
            f"{tr('Power-on hours')}: {_format_or_na(smart.get('power_on_hours'), '.0f', ' h')}<br>"
            f"{tr('Used')}: {used_gb:.0f}/{total_gb:.0f} GB<br>"
            + (f"{tr('Mounted at')}: {_format_mountpoints(disk['mountpoints'])}<br>"
               # Older servers may not send them.
               if isinstance(disk.get("mountpoints"), list) else "")
            + f"{tr('Temperature')}: {_format_or_na(temperature, '.0f', '°C')}"
        )
        if remote and (self._remote_snapshot or {}).get("hardware_ready") is False:
            text += "<br>" + tr("SMART needs the hardware setup on the server: the button "
                                "in its settings or \"lintask --setup-hardware\"")
        return active_percent, text

    def _format_gpu_text(self, gpu: dict | None, gpu_percent: float) -> str:
        if not gpu:
            return tr("Not available")
        vram_used = gpu.get("vram_used_mb")
        vram_total = gpu.get("vram_total_mb")
        gtt_used = gpu.get("gtt_used_mb")
        gtt_total = gpu.get("gtt_total_mb")
        if vram_used is not None and vram_total is not None:
            dedicated = f"{_format_gb(vram_used)}/{_format_gb(vram_total)} GB"
        elif vram_used is not None:
            # Intel Arc on i915: usage is known from fdinfo, the size is not.
            dedicated = f"{_format_gb(vram_used)} GB"
        else:
            dedicated = tr("Not available")
        shared = (f"{_format_gb(gtt_used)}/{_format_gb(gtt_total)} GB"
                  if gtt_used is not None and gtt_total is not None else tr("Not available"))
        known = [(u, t) for u, t in ((vram_used, vram_total), (gtt_used, gtt_total))
                 if u is not None and t is not None]
        total_memory = (
            f"{_format_gb(sum(u for u, _ in known))}/{_format_gb(sum(t for _, t in known))} GB"
            if known else tr("Not available")
        )
        pcie = gpu.get("pcie") or {}
        pcie_generation = pcie.get("generation") or tr("Not available")
        pcie_width = f"x{pcie['current_width']}" if pcie.get("current_width") else tr("Not available")
        pcie_max = pcie.get("max_generation")
        if pcie_max and pcie.get("max_width"):
            pcie_max = f"{pcie_max} x{pcie['max_width']}"
        else:
            pcie_max = tr("Not available")
        pcie_capacity = (
            f"{pcie['bandwidth_gb_s']:.2f} GB/s"
            if pcie.get("bandwidth_gb_s") is not None else tr("Not available")
        )
        current_speed = pcie.get("current_speed_gt_s")
        max_speed = pcie.get("max_speed_gt_s")
        current_width = pcie.get("current_width")
        max_width = pcie.get("max_width")
        link_reduced = (
            current_speed is not None and max_speed is not None
            and current_width is not None and max_width is not None
            and (current_speed < max_speed or current_width < max_width)
        )
        if link_reduced and gpu_percent >= 90:
            pcie_status = tr("Possible PCIe limitation: GPU highly utilized, link reduced")
        elif current_speed is not None and current_width is not None:
            pcie_status = tr("No PCIe link limit detected")
        else:
            pcie_status = tr("PCIe limitation cannot be determined")
        return (
            f"{gpu.get('name', 'GPU')}<br>"
            f"{tr('Utilization')}: {gpu_percent:.0f}%<br>"
            f"{tr('Dedicated GPU memory')}: {dedicated}<br>"
            f"{tr('GPU memory')}: {total_memory}<br>"
            f"{tr('Shared GPU memory')}: {shared}<br>"
            f"{tr('GPU temperature')}: {_format_or_na(gpu.get('temp_c'), '.0f', ' °C')}<br>"
            f"{tr('Driver')}: {gpu.get('driver') or tr('Not available')}<br>"
            f"{tr('Driver version')}: {gpu.get('driver_version') or tr('Not available')}<br>"
            f"{tr('Physical location')}: {_pci_location_text(gpu.get('pci_location') or tr('Not available'))}<br>"
            f"PCIe: {pcie_generation}, {pcie_width}<br>"
            f"{tr('Maximum link')}: {pcie_max}<br>"
            f"{tr('PCIe link: {capacity} theoretical', capacity=pcie_capacity)}<br>"
            f"{tr('PCIe status')}: {pcie_status}<br>"
            + (f"{tr('PCIe receive')}: {pcie['rx_mb_s']:.1f} MB/s<br>"
               if pcie.get("rx_mb_s") is not None else "")
            + (f"{tr('PCIe send')}: {pcie['tx_mb_s']:.1f} MB/s<br>"
               if pcie.get("tx_mb_s") is not None else "")
            + f"{tr('Power draw')}: "
            + (f"{gpu['power_w']:.1f} W" if gpu.get("power_w") is not None
               else tr(gpu.get("power_reason") or N_("Not available")))
        )

    @staticmethod
    def _gpu_metric_values(gpu: dict | None, gpu_percent: float) -> dict[str, float | None]:
        pcie = (gpu or {}).get("pcie") or {}
        return {
            N_("Utilization"): gpu_percent,
            **((gpu or {}).get("engines") or {}),
            N_("PCIe receive"): pcie.get("rx_mb_s"),
            N_("PCIe send"): pcie.get("tx_mb_s"),
        }

    def _record_gpu(self, index: int, gpu: dict | None, gpu_percent: float) -> None:
        """Append one sample of GPU `index` to its graph histories."""
        current_values = self._gpu_metric_values(gpu, gpu_percent)
        for label in (gpu or {}).get("engines") or {}:
            self._ensure_gpu_metric_history(label)
        for metric, value in current_values.items():
            history = self._gpu_histories[index].get(metric)
            if history is not None and value is not None:
                history.append(max(0.0, min(value, 100.0)))
        vram_used = gpu.get("vram_used_mb") if gpu else None
        vram_total = gpu.get("vram_total_mb") if gpu else None
        vram_percent = (vram_used / vram_total * 100) if vram_used is not None and vram_total else 0.0
        self._gpu_vram_histories[index].append(max(0.0, min(vram_percent, 100.0)))
        gtt_used = gpu.get("gtt_used_mb") if gpu else None
        gtt_total = gpu.get("gtt_total_mb") if gpu else None
        gtt_percent = (gtt_used / gtt_total * 100) if gtt_used is not None and gtt_total else 0.0
        self._gpu_shared_histories[index].append(max(0.0, min(gtt_percent, 100.0)))

    def _update_gpu_slots(self) -> None:
        """Refresh the graph captions of the GPU whose graphs are shown."""
        index = self._shown_gpu
        gpu = self._latest_gpus[index] if index < len(self._latest_gpus) else None
        current_values = self._gpu_metric_values(gpu, (gpu or {}).get("percent") or 0.0)
        show_gpu = self._kind(self._selected) == "gpu"
        for slot in self._gpu_slots:
            value = current_values.get(slot.metric_name)
            slot.value_label.setText(f"{value:.0f}%" if value is not None else "–")
            # Scroll the grid with the data, like every other Task Manager graph.
            slot.chart.advance_grid()
            if show_gpu:
                slot.chart.update()

        vram_total = gpu.get("vram_total_mb") if gpu else None
        self.gpu_vram_slot.value_label.setText(
            f"{_format_gb(vram_total)} GB" if vram_total else tr("Not available"))
        gtt_total = gpu.get("gtt_total_mb") if gpu else None
        self.gpu_shared_slot.value_label.setText(
            f"{_format_gb(gtt_total)} GB" if gtt_total else tr("Not available"))
        for slot in (self.gpu_vram_slot, self.gpu_shared_slot):
            slot.chart.advance_grid()
            if show_gpu:
                slot.chart.update()

    def shutdown(self) -> None:
        self.timer.stop()
        self._ccd_power_monitor.stop()
        if self._gpu_worker is not None:
            self._gpu_worker.stop()
            self._gpu_worker.deleteLater()
        if self._smart_worker is not None:
            self._smart_worker.stop()
            self._smart_worker.deleteLater()
        self.smart_details.shutdown()
        if self._remote_worker is not None:
            self._remote_worker.stop()
            self._remote_worker.deleteLater()

    def set_theme(self, dark: bool, chart_background: str | None = None,
                  chart_colors: dict[str, str] | None = None) -> None:
        self._dark = dark
        self._chart_bg = chart_background
        self._chart_colors = dict(chart_colors or WIN10_CHART_COLORS)
        for key, tile in self.tiles.items():
            tile.set_theme(dark, chart_background)
            tile.chart.set_line_color(self._color_for(key))
        self.detail_chart.set_line_color(self._color_for(self._selected))
        for chart in [*self._core_charts, *self._ccd_charts]:
            chart.set_line_color(self._color_for("cpu"))
        self._style_ccd_separators()
        self.detail_chart.set_theme(dark, chart_background)
        for chart in [*self._core_charts, *self._ccd_charts]:
            chart.set_theme(dark, chart_background)
        for slot in [*self._gpu_slots, self.gpu_vram_slot, self.gpu_shared_slot]:
            slot.chart.set_line_color(self._color_for("gpu"))
            slot.chart.set_theme(dark, chart_background)
        self.smart_details.set_theme(dark, chart_background, self._chart_colors)

    def set_refresh_interval(self, milliseconds: int) -> None:
        self.timer.setInterval(milliseconds)
        # The server is asked as often as this PC would be measured.
        if self._remote_worker is not None:
            self._remote_worker.interval = milliseconds / 1000

