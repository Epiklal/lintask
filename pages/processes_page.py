"""Processes tab - Windows 10 style process list with live, non-blocking updates."""
from __future__ import annotations

import getpass
import os
import re
import shlex
import time
from dataclasses import dataclass, field

import psutil
from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QPointF,
    QProcess,
    QRect,
    QSize,
    Qt,
    QUrl,
    Signal,
)
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QStyle,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from app.i18n import N_, format_decimal, tr
from app.memory_info import MIB, PageOutResult, PageOutWorker, format_bytes, is_essential
from app.system_info import ProcessRow, ProcessWorker, kill_processes
from widgets.resizable_table import ResizableRowsTableView
from widgets.row_hover import RowHoverDelegate
from widgets.table_menu import add_copy_actions, selected_rows

# Column order follows the Windows 10 "Processes" tab; PID/User/Threads come last.
COLUMNS = [N_("Name"), N_("Status"), N_("CPU"), N_("RAM"), N_("Swap"), N_("Disk"), N_("Network"),
           N_("GPU"), N_("GPU memory"), N_("PID"), N_("User"), N_("Threads")]
(_NAME, _STATUS, _CPU, _RAM, _SWAP, _DISK, _NETWORK, _GPU, _VRAM, _PID, _USER,
 _THREADS) = range(len(COLUMNS))
_COLUMN_WIDTHS_KEY = "processes_win10"
_DEFAULT_COLUMN_WIDTHS = [280, 90, 75, 115, 90, 100, 110, 75, 110, 70, 110, 70]
# Saved widths from before the Disk and Network columns: those get their defaults.
_OLD_COLUMN_COUNT = 10
_NUMERIC_COLUMNS = {_CPU, _RAM, _SWAP, _DISK, _NETWORK, _GPU, _VRAM, _PID, _THREADS}
# Windows 10 highlights cells of resource-hungry processes with a yellow heat map.
_HEATMAP_COLUMNS = {_CPU: 100.0, _RAM: 4096.0, _SWAP: 4096.0, _DISK: 100.0, _NETWORK: 100.0,
                    _GPU: 100.0, _VRAM: 4096.0}
# Heat map colours (idle -> very busy) come from the colour scheme, see app.themes.
_HEAT_RATIOS = (0.0, 0.3, 0.6, 1.0)
_DEFAULT_HEAT = ["#fff4c4", "#ffe8a6", "#ffd27a", "#ffa04a"]  # Windows 10 yellow
_STATUS_LABELS = {"stopped": N_("Stopped"), "zombie": N_("Zombie"), "dead": N_("Ended")}

_NETWORK_HINT = N_("Per process only TCP connections can be measured (not e.g. QUIC/UDP), and only "
                   "for your own processes. The value on top is the exact total of all network "
                   "adapters.")
_DISK_HINT = N_("Read and written per second. Only readable for your own processes. The value on "
                "top is how busy the busiest disk is.")

_REMOTE_ACTION_HINT = N_("In remote mode this list shows the server's data. Actions would run on this PC and are therefore locked.")

# Less than this moved out of memory is not worth a success message.
_NOTICEABLE_BYTES = 16 * MIB

TOTAL_ROLE = Qt.UserRole + 1
INDENT_ROLE = Qt.UserRole + 2
EXPANDED_ROLE = Qt.UserRole + 3
NOTE_ROLE = Qt.UserRole + 4  # small extra text in the header's top line (RAM speed)

_INDENT_STEP = 16
_ARROW_SLOT = 16


def _format_percent(value: float) -> str:
    return "0 %" if value < 0.05 else f"{format_decimal(value)} %"


def _format_mb(value: float) -> str:
    return f"{format_decimal(value)} MB"


def _format_rate(value: float, unit: str) -> str:
    if value < 0.05:
        return f"0 {unit}"
    return f"{value:.0f} {unit}" if value >= 100 else f"{format_decimal(value)} {unit}"


def _optional(value: float | None, unit: str) -> str:
    return "–" if value is None else _format_rate(value, unit)


# Whole disks in /sys/block; partitions, loop devices etc. would count the same I/O twice.
_VIRTUAL_DISK_RE = re.compile(r"^(loop|ram|zram|sr\d*|dm-|md)")


class SystemIoSampler:
    """System-wide disk and network load for the column headers, like Windows 10's
    "3% Disk" and "0% Network": how busy the busiest disk was and what all network
    adapters moved since the last call."""

    def __init__(self):
        self._previous: tuple[float, dict[str, int], int] | None = None

    def poll(self) -> tuple[float | None, float | None]:
        """(busiest disk in %, network in Mbit/s); None on the first call."""
        now = time.monotonic()
        busy = self._disk_busy_ms()
        net = self._network_bytes()
        previous, self._previous = self._previous, (now, busy, net)
        if previous is None or now <= previous[0]:
            return None, None
        elapsed = now - previous[0]
        disk = max((max(0, value - previous[1].get(name, value)) for name, value in busy.items()),
                   default=None)
        disk_percent = None if disk is None else min(100.0, disk / (elapsed * 1000) * 100)
        net_mbit = max(0, net - previous[2]) * 8 / elapsed / 1_000_000
        return disk_percent, net_mbit

    @staticmethod
    def _disk_busy_ms() -> dict[str, int]:
        try:
            disks = set(os.listdir("/sys/block"))
            counters = psutil.disk_io_counters(perdisk=True) or {}
        except (OSError, RuntimeError):
            return {}
        return {name: getattr(value, "busy_time", 0) for name, value in counters.items()
                if name in disks and not _VIRTUAL_DISK_RE.match(name)}

    @staticmethod
    def _network_bytes() -> int:
        try:
            counters = psutil.net_io_counters(pernic=True) or {}
        except (OSError, RuntimeError):
            return 0
        # Virtual adapters (bridges, Docker, VPN tunnels) carry traffic a real one also does.
        return sum(value.bytes_sent + value.bytes_recv for name, value in counters.items()
                   if not os.path.exists(f"/sys/devices/virtual/net/{name}"))


def _process_count(count: int) -> str:
    return tr("1 process") if count == 1 else tr("{count} processes", count=count)


def _scaled_font(font: QFont, factor: float) -> QFont:
    """Copy of `font` scaled by `factor`; works for pixel- (QSS "px") and point-sized fonts."""
    scaled = QFont(font)
    if font.pixelSize() > 0:
        scaled.setPixelSize(round(font.pixelSize() * factor))
    else:
        scaled.setPointSizeF(font.pointSizeF() * factor)
    return scaled


def _heat_color(ratio: float, colors: list[str]) -> QColor:
    stops = list(zip(_HEAT_RATIOS, (QColor(c) for c in colors)))
    for (start, low), (end, high) in zip(stops, stops[1:]):
        if ratio <= end:
            t = (ratio - start) / (end - start)
            return QColor(
                round(low.red() + (high.red() - low.red()) * t),
                round(low.green() + (high.green() - low.green()) * t),
                round(low.blue() + (high.blue() - low.blue()) * t),
            )
    return QColor(stops[-1][1])


_icon_cache: dict[str, QIcon] = {}


def _process_icon(name: str) -> QIcon:
    """Icon from the desktop icon theme matching the process name (like Win10's app icons)."""
    icon = _icon_cache.get(name)
    if icon is None:
        icon = QIcon()
        for candidate in (name, name.lower(), name.lower().split("-")[0]):
            if candidate and QIcon.hasThemeIcon(candidate):
                icon = QIcon.fromTheme(candidate)
                break
        if icon.isNull():
            icon = QIcon.fromTheme("application-x-executable")
        _icon_cache[name] = icon
    return icon


def _executable_folder(pid: int) -> str | None:
    try:
        exe = psutil.Process(pid).exe()
    except (psutil.Error, OSError):
        return None
    return os.path.dirname(exe) if exe else None


@dataclass
class ProcessListEntry:
    process: ProcessRow | None = None
    group_key: str | None = None
    label: str = ""
    count: int = 0
    indent: int = 0
    totals: ProcessRow | None = None  # summed values shown on a collapsed process group
    members: list[ProcessRow] = field(default_factory=list)  # the processes of such a group

    @property
    def is_group(self) -> bool:
        return self.process is None


class ProcessTableModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._process_rows: list[ProcessRow] = []
        self._rows: list[ProcessListEntry] = []
        self._collapsed_groups: set[str] = set()
        self._filter = ""
        self._sort_column = 0
        self._sort_order = Qt.AscendingOrder
        self._current_user = getpass.getuser()
        self._remote_cpu_count: int | None = None  # None: the processes of this PC
        self._totals: dict[int, str] = {}
        self._ram_speed_mhz: int | None = None
        self._win11 = False
        self._heat = _DEFAULT_HEAT
        self._group_color = QColor("#1c3b8c")
        self._text_color = QColor("#000000")

    def set_colors(self, colors: dict, win11: bool = False) -> None:
        """Scheme colours from app.themes.widget_colors (heat map, group titles)."""
        self._win11 = win11
        self._heat = colors["heat"]
        self._group_color = QColor(colors["group"])
        self._text_color = QColor(colors["text"])
        if self._rows:
            self.dataChanged.emit(self.index(0, 0),
                                  self.index(len(self._rows) - 1, len(COLUMNS) - 1))

    def set_ram_speed(self, mhz: int | None) -> None:
        if mhz != self._ram_speed_mhz:
            self._ram_speed_mhz = mhz
            self.headerDataChanged.emit(Qt.Horizontal, _RAM, _RAM)

    def set_remote_cpu_count(self, count: int | None) -> None:
        self._remote_cpu_count = count

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation != Qt.Horizontal:
            return None
        if role == Qt.DisplayRole:
            return tr(COLUMNS[section])
        if role == TOTAL_ROLE:
            return self._totals.get(section)
        if role == NOTE_ROLE and section == _RAM and self._ram_speed_mhz:
            return f"{self._ram_speed_mhz} MT/s"
        if role == Qt.ToolTipRole:
            if section == _RAM and self._ram_speed_mhz:
                return tr("RAM speed: {speed} MT/s", speed=self._ram_speed_mhz)
            if section == _DISK:
                return tr(_DISK_HINT)
            if section == _NETWORK:
                return tr(_NETWORK_HINT)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        entry = self._rows[index.row()]
        col = index.column()

        if role == INDENT_ROLE:
            return entry.indent if col == 0 else 0
        if role == EXPANDED_ROLE:
            if col != 0 or not entry.is_group:
                return None
            return entry.group_key not in self._collapsed_groups

        if entry.is_group and entry.totals is None:
            # Category header ("Apps (12)"): larger, Win10-blue text, no values.
            if role == Qt.DisplayRole and col == 0:
                return f"{entry.label} ({entry.count})"
            if role == Qt.FontRole:
                font = _scaled_font(QApplication.font(), 1.15)
                font.setWeight(QFont.DemiBold if self._win11 else QFont.Normal)
                return font
            if role == Qt.ForegroundRole:
                return self._group_color
            return None

        row = entry.process or entry.totals
        if role == Qt.DecorationRole and col == 0:
            return _process_icon(row.name)

        if role == Qt.BackgroundRole and col in _HEATMAP_COLUMNS:
            value = {
                _CPU: row.cpu_percent, _RAM: row.memory_mb, _SWAP: row.swap_mb,
                _DISK: row.disk_mb_s, _NETWORK: row.net_mbit_s,
                _GPU: row.gpu_percent, _VRAM: row.gpu_vram_mb,
            }[col]
            ratio = 0.0 if value is None else min(value / _HEATMAP_COLUMNS[col], 1.0)
            return _heat_color(ratio, self._heat)

        if role == Qt.ForegroundRole and col in _HEATMAP_COLUMNS:
            return self._text_color
        if role == Qt.TextAlignmentRole:
            horizontal = Qt.AlignRight if col in _NUMERIC_COLUMNS else Qt.AlignLeft
            return horizontal | Qt.AlignVCenter
        if role != Qt.DisplayRole:
            return None
        if col == _NAME:
            return f"{row.name} ({entry.count})" if entry.is_group else row.name
        if col == _STATUS:
            return "" if entry.is_group else tr(_STATUS_LABELS.get(row.status, ""))
        if col == _CPU:
            return _format_percent(row.cpu_percent)
        if col == _RAM:
            return _format_mb(row.memory_mb)
        if col == _SWAP:
            return _format_mb(row.swap_mb) if row.swap_mb is not None else "–"
        if col == _DISK:
            return _optional(row.disk_mb_s, "MB/s")
        if col == _NETWORK:
            return _optional(row.net_mbit_s, "Mbit/s")
        if col == _GPU:
            return _format_percent(row.gpu_percent) if row.gpu_percent is not None else "–"
        if col == _VRAM:
            return _format_mb(row.gpu_vram_mb) if row.gpu_vram_mb is not None else "–"
        if col == _PID:
            return "" if entry.is_group else row.pid
        if col == _USER:
            return row.username
        if col == _THREADS:
            return row.num_threads
        return None

    def flags(self, index: QModelIndex):
        if index.isValid() and self._rows[index.row()].is_group:
            return Qt.ItemIsEnabled
        return super().flags(index)

    def pid_at(self, row: int) -> int | None:
        if 0 <= row < len(self._rows) and self._rows[row].process is not None:
            return self._rows[row].process.pid
        return None

    def rows_at(self, row: int) -> list[ProcessRow]:
        """The processes a table row stands for; none for a category header."""
        if not 0 <= row < len(self._rows):
            return []
        entry = self._rows[row]
        return [entry.process] if entry.process is not None else entry.members

    def toggle_group(self, row: int) -> bool:
        if not 0 <= row < len(self._rows) or not self._rows[row].is_group:
            return False
        key = self._rows[row].group_key
        if key in self._collapsed_groups:
            self._collapsed_groups.remove(key)
        else:
            self._collapsed_groups.add(key)
        self._rebuild_rows()
        return True

    def set_rows(self, rows: list[ProcessRow], memory_percent: float | None = None,
                 swap_percent: float | None = None, disk_percent: float | None = None,
                 net_mbit_s: float | None = None) -> None:
        self._process_rows = rows
        self._update_totals(rows, memory_percent, swap_percent, disk_percent, net_mbit_s)
        self._rebuild_rows()

    def _update_totals(self, rows: list[ProcessRow], memory_percent: float | None,
                       swap_percent: float | None, disk_percent: float | None = None,
                       net_mbit_s: float | None = None) -> None:
        """Overall usage printed above the column names, like Windows 10's "7% / CPU"."""
        # Asked every time: CPUs can be switched off and on while Lintask runs.
        cpu_count = self._remote_cpu_count or psutil.cpu_count(logical=True) or 1
        cpu = min(100.0, sum(row.cpu_percent for row in rows) / cpu_count)
        memory_mb = sum(row.memory_mb for row in rows)
        swap_values = [row.swap_mb for row in rows if row.swap_mb is not None]
        gpu_values = [row.gpu_percent for row in rows if row.gpu_percent is not None]
        vram_values = [row.gpu_vram_mb for row in rows if row.gpu_vram_mb is not None]
        disk_values = [row.disk_mb_s for row in rows if row.disk_mb_s is not None]
        net_values = [row.net_mbit_s for row in rows if row.net_mbit_s is not None]
        self._totals = {
            _CPU: f"{cpu:.0f}%",
            _RAM: (f"{memory_percent:.0f}%" if memory_percent is not None
                   else f"{format_decimal(memory_mb / 1024)} GB"),
        }
        if swap_percent is not None:
            self._totals[_SWAP] = f"{swap_percent:.0f}%"
        elif swap_values:
            self._totals[_SWAP] = f"{format_decimal(sum(swap_values) / 1024)} GB"
        # Without the system-wide values (remote mode) the processes' sum stands in.
        if disk_percent is not None:
            self._totals[_DISK] = f"{disk_percent:.0f}%"
        elif disk_values:
            self._totals[_DISK] = _format_rate(sum(disk_values), "MB/s")
        if net_mbit_s is not None:
            self._totals[_NETWORK] = _format_rate(net_mbit_s, "Mbit/s")
        elif net_values:
            self._totals[_NETWORK] = _format_rate(sum(net_values), "Mbit/s")
        if gpu_values:
            self._totals[_GPU] = f"{min(100.0, sum(gpu_values)):.0f}%"
        if vram_values:
            self._totals[_VRAM] = f"{format_decimal(sum(vram_values) / 1024)} GB"
        self.headerDataChanged.emit(Qt.Horizontal, _CPU, _VRAM)

    def set_filter(self, value: str) -> None:
        self._filter = value.casefold()
        self._rebuild_rows()

    def set_sort(self, column: int, order: Qt.SortOrder) -> None:
        self._sort_column = column
        self._sort_order = order
        self._rebuild_rows()

    def _rebuild_rows(self) -> None:
        rows = [row for row in self._process_rows if self._filter in row.name.casefold()]
        key_functions = {
            _NAME: lambda row: row.name.casefold(), _STATUS: lambda row: row.status.casefold(),
            _CPU: lambda row: row.cpu_percent, _RAM: lambda row: row.memory_mb,
            _SWAP: lambda row: row.swap_mb if row.swap_mb is not None else -1,
            _DISK: lambda row: row.disk_mb_s if row.disk_mb_s is not None else -1,
            _NETWORK: lambda row: row.net_mbit_s if row.net_mbit_s is not None else -1,
            _GPU: lambda row: row.gpu_percent if row.gpu_percent is not None else -1,
            _VRAM: lambda row: row.gpu_vram_mb if row.gpu_vram_mb is not None else -1,
            _PID: lambda row: row.pid, _USER: lambda row: row.username.casefold(),
            _THREADS: lambda row: row.num_threads,
        }
        rows.sort(key=key_functions[self._sort_column], reverse=self._sort_order == Qt.DescendingOrder)
        if self._sort_column == _NAME:
            apps = [row for row in rows if row.username == self._current_user]
            background = [row for row in rows if row.username != self._current_user]
            display_rows = []
            self._append_category(display_rows, "apps", tr("Apps"), apps)
            self._append_category(display_rows, "background", tr("Background processes"), background)
        else:
            display_rows = [ProcessListEntry(process=row) for row in rows]
        self.beginResetModel()
        self._rows = display_rows
        self.endResetModel()

    def _append_category(self, target: list[ProcessListEntry], key: str, label: str,
                         rows: list[ProcessRow]) -> None:
        if not rows:
            return
        category_key = f"category:{key}"
        target.append(ProcessListEntry(group_key=category_key, label=label, count=len(rows)))
        if category_key in self._collapsed_groups:
            return
        rows_by_name: dict[str, list[ProcessRow]] = {}
        for row in rows:
            rows_by_name.setdefault(row.name.casefold(), []).append(row)
        for matching_rows in rows_by_name.values():
            if len(matching_rows) == 1:
                target.append(ProcessListEntry(process=matching_rows[0], indent=1))
                continue
            group_key = f"process:{key}:{matching_rows[0].name.casefold()}"
            target.append(ProcessListEntry(
                group_key=group_key, label=matching_rows[0].name, count=len(matching_rows), indent=1,
                totals=self._sum_rows(matching_rows), members=matching_rows,
            ))
            if group_key not in self._collapsed_groups:
                target.extend(ProcessListEntry(process=row, indent=2) for row in matching_rows)

    @staticmethod
    def _sum_rows(rows: list[ProcessRow]) -> ProcessRow:
        swap = [row.swap_mb for row in rows if row.swap_mb is not None]
        gpu = [row.gpu_percent for row in rows if row.gpu_percent is not None]
        vram = [row.gpu_vram_mb for row in rows if row.gpu_vram_mb is not None]
        disk = [row.disk_mb_s for row in rows if row.disk_mb_s is not None]
        net = [row.net_mbit_s for row in rows if row.net_mbit_s is not None]
        return ProcessRow(
            pid=rows[0].pid, name=rows[0].name, username=rows[0].username, status="",
            cpu_percent=sum(row.cpu_percent for row in rows),
            memory_mb=sum(row.memory_mb for row in rows),
            num_threads=sum(row.num_threads for row in rows),
            gpu_percent=sum(gpu) if gpu else None,
            gpu_vram_mb=sum(vram) if vram else None,
            swap_mb=sum(swap) if swap else None,
            disk_mb_s=sum(disk) if disk else None,
            net_mbit_s=sum(net) if net else None,
        )


class NameColumnDelegate(RowHoverDelegate):
    """Draws the Name column Windows-10-style: indentation, a chevron for expandable
    groups, then icon + text. The selection/hover background still spans the full cell."""

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        widget = option.widget
        style = widget.style() if widget else QApplication.style()
        indent = index.data(INDENT_ROLE) or 0
        expanded = index.data(EXPANDED_ROLE)

        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        background.text = ""
        background.icon = QIcon()
        style.drawControl(QStyle.CE_ItemViewItem, background, painter, widget)

        x = option.rect.left() + indent * _INDENT_STEP
        if expanded is not None:
            painter.save()
            painter.setRenderHint(QPainter.Antialiasing)
            color = QColor(option.palette.text().color())
            color.setAlpha(170)
            painter.setPen(QPen(color, 1.3))
            cx = x + _ARROW_SLOT / 2
            cy = option.rect.center().y() + 0.5
            if expanded:
                points = [QPointF(cx - 4, cy - 2), QPointF(cx, cy + 2), QPointF(cx + 4, cy - 2)]
            else:
                points = [QPointF(cx - 2, cy - 4), QPointF(cx + 2, cy), QPointF(cx - 2, cy + 4)]
            painter.drawPolyline(points)
            painter.restore()

        content = QStyleOptionViewItem(option)
        self.initStyleOption(content, index)
        content.rect = QRect(option.rect).adjusted(x - option.rect.left() + _ARROW_SLOT, 0, 0, 0)
        content.backgroundBrush = Qt.NoBrush
        content.state &= ~QStyle.State_Selected
        content.state &= ~QStyle.State_MouseOver
        if option.state & QStyle.State_Selected:
            content.palette.setColor(content.palette.ColorRole.Text,
                                     option.palette.highlightedText().color())
        style.drawControl(QStyle.CE_ItemViewItem, content, painter, widget)


class Win10HeaderView(QHeaderView):
    """Two-line column headers as in the Windows 10 Task Manager: the overall usage
    ("7%") above the column name, a small sort chevron centred on top."""

    def __init__(self, parent=None):
        super().__init__(Qt.Horizontal, parent)
        self.setSectionsClickable(True)
        self.setHighlightSections(False)
        self.set_colors({"header_bg": "#ffffff", "header_hover": "#d9ebf9",
                         "header_text": "#4d4d4d", "header_total": "#1a1a1a",
                         "header_border": "#e5e5e5", "chevron": "#7a7a7a"})

    def set_colors(self, colors: dict, separators: bool = True) -> None:
        """Scheme colours; Windows 11 draws no vertical column separators."""
        self._bg, self._hover = QColor(colors["header_bg"]), QColor(colors["header_hover"])
        self._text, self._total = QColor(colors["header_text"]), QColor(colors["header_total"])
        self._border, self._chevron = QColor(colors["header_border"]), QColor(colors["chevron"])
        self._separators = separators
        self.viewport().update()

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt override)
        hint = super().sizeHint()
        return QSize(hint.width(), 46)

    def paintSection(self, painter: QPainter, rect: QRect, logical_index: int) -> None:  # noqa: N802
        painter.save()
        hovered = rect.contains(self.mapFromGlobal(self.cursor().pos())) and self.underMouse()
        painter.fillRect(rect, self._hover if hovered else self._bg)
        painter.setPen(self._border)
        if self._separators:
            painter.drawLine(rect.topRight(), rect.bottomRight())
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())

        model = self.model()
        label = model.headerData(logical_index, Qt.Horizontal, Qt.DisplayRole) or ""
        total = model.headerData(logical_index, Qt.Horizontal, TOTAL_ROLE)
        align = Qt.AlignRight if logical_index in _NUMERIC_COLUMNS else Qt.AlignLeft
        text_rect = rect.adjusted(7, 3, -7, -4)

        base_font = QFont(self.font())
        painter.setFont(base_font)
        painter.setPen(self._text)
        painter.drawText(text_rect, align | Qt.AlignBottom, label)
        if total:
            total_font = _scaled_font(base_font, 1.35)
            painter.setFont(total_font)
            painter.setPen(self._total)
            painter.drawText(text_rect.adjusted(0, 4, 0, 0), align | Qt.AlignTop, total)
        note = model.headerData(logical_index, Qt.Horizontal, NOTE_ROLE)
        if note:
            # On the other side of the top line than the total (e.g. the RAM speed).
            note_align = Qt.AlignLeft if align == Qt.AlignRight else Qt.AlignRight
            painter.setFont(_scaled_font(base_font, 0.9))
            painter.setPen(self._text)
            painter.drawText(text_rect.adjusted(0, 7, 0, 0), note_align | Qt.AlignTop, note)

        if self.isSortIndicatorShown() and self.sortIndicatorSection() == logical_index:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(QPen(self._chevron, 1.2))
            cx, cy = rect.center().x() + 0.5, rect.top() + 5.5
            if self.sortIndicatorOrder() == Qt.AscendingOrder:
                points = [QPointF(cx - 4, cy + 2), QPointF(cx, cy - 2), QPointF(cx + 4, cy + 2)]
            else:
                points = [QPointF(cx - 4, cy - 2), QPointF(cx, cy + 2), QPointF(cx + 4, cy - 2)]
            painter.drawPolyline(points)
        painter.restore()

    def enterEvent(self, event) -> None:  # noqa: N802 (Qt override)
        self.setMouseTracking(True)
        super().enterEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt override)
        self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt override)
        self.viewport().update()
        super().leaveEvent(event)


class ProcessTableView(ResizableRowsTableView):
    """Process table that accepts executable files dropped from the file manager."""

    filesDropped = Signal(list)

    def dragEnterEvent(self, event) -> None:  # noqa: N802 (Qt override)
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802 (Qt override)
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 (Qt override)
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        if paths:
            self.filesDropped.emit(paths)
            event.acceptProposedAction()


_PROCESS_FIELDS = set(ProcessRow.__dataclass_fields__)


def _remote_row(row: dict, extra: dict | None) -> ProcessRow:
    """A server's process row plus the fields it sends apart for older clients; fields
    this version doesn't know (from a newer server) are left out."""
    values = {**row, **(extra or {})}
    return ProcessRow(**{key: value for key, value in values.items() if key in _PROCESS_FIELDS})


class ProcessesPage(QWidget):
    statsChanged = Signal(int, int)

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings

        self.model = ProcessTableModel(self)
        self._remote_enabled = False

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText(tr("Search processes..."))
        self.search_box.textChanged.connect(self.model.set_filter)

        self.search_box.setFixedWidth(260)
        self.search_box.setClearButtonEnabled(True)

        # Shown in the main window's footer (bottom right), like in Windows 10 ...
        self.end_task_btn = QPushButton(tr("End task"))
        self.end_task_btn.setEnabled(False)
        self.end_task_btn.clicked.connect(self._end_selected_task)
        # ... and in the page header in the Windows 11 style.
        self.header_end_task_btn = QPushButton(tr("End task"))
        self.header_end_task_btn.setEnabled(False)
        self.header_end_task_btn.clicked.connect(self._end_selected_task)

        self.top_bar = QWidget()
        self._top_bar_layout = top_bar = QHBoxLayout(self.top_bar)
        top_bar.setContentsMargins(8, 6, 8, 6)
        top_bar.addStretch(1)
        top_bar.addWidget(self.search_box)

        self.table = ProcessTableView()
        self.header = Win10HeaderView(self.table)
        self.table.setHorizontalHeader(self.header)
        self.table.setModel(self.model)
        self.table.setItemDelegateForColumn(0, NameColumnDelegate(self.table))
        self.table.setShowGrid(False)
        self.table.setIconSize(QSize(16, 16))
        self.table.setMouseTracking(True)
        self.table.setAcceptDrops(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setSortingEnabled(False)
        self.table.setAlternatingRowColors(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        # Interactive on every column (not Stretch) so the user can actually drag
        # each column - including Name - wider or narrower; Stretch locked Name's
        # width to "fill remaining space" and ignored manual resize attempts.
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.verticalHeader().setVisible(False)
        saved_widths = self.settings.column_widths(_COLUMN_WIDTHS_KEY)
        if saved_widths and len(saved_widths) == _OLD_COLUMN_COUNT:
            saved_widths = (list(saved_widths[:_DISK]) + _DEFAULT_COLUMN_WIDTHS[_DISK:_GPU]
                            + list(saved_widths[_DISK:]))
        widths = saved_widths if saved_widths and len(saved_widths) == len(COLUMNS) else _DEFAULT_COLUMN_WIDTHS
        for col, width in enumerate(widths):
            self.table.setColumnWidth(col, width)
        self.table.horizontalHeader().sectionResized.connect(self._save_column_widths)
        self.table.set_default_row_height(
            self.settings.row_height("processes", self.table.verticalHeader().defaultSectionSize())
        )
        self.table.set_row_height_callback(lambda h: self.settings.set_row_height("processes", h))
        header = self.table.horizontalHeader()
        header.setSortIndicatorShown(True)
        header.setSortIndicator(0, Qt.AscendingOrder)
        header.sectionClicked.connect(self._sort_by_column)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.table.clicked.connect(self._on_table_clicked)
        self.table.filesDropped.connect(self._start_files)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self._swap_worker: PageOutWorker | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.top_bar)
        layout.addWidget(self.table)

        self._io_sampler = SystemIoSampler()
        self._local_ram_speed: int | None = None
        self._interval = 1.0
        self.worker: ProcessWorker | None = None
        self._start_worker()
        self._remote_enabled = False

    def _start_worker(self) -> None:
        self.worker = ProcessWorker(interval=self._interval, parent=self)
        self.worker.rowsReady.connect(self._on_rows_ready)
        self.worker.countsReady.connect(self.statsChanged)
        self.worker.set_paused(not self.isVisible())
        self.worker.start()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)
        if self.worker is not None:
            self.worker.set_paused(False)

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().hideEvent(event)
        # Another tab is in front: the rows are collected again when this one comes back.
        if self.worker is not None:
            self.worker.set_paused(True)

    def _stop_worker(self) -> None:
        if self.worker is None:
            return
        self.worker.rowsReady.disconnect(self._on_rows_ready)
        self.worker.stop()
        self.worker.deleteLater()
        self.worker = None

    def _on_rows_ready(self, rows: list[ProcessRow]) -> None:
        try:
            # Keep the current selection (by PID) across the periodic refresh.
            selected_pid = self._selected_pid()
            memory_percent = swap_percent = disk_percent = net_mbit_s = None
            if not self._remote_enabled:
                memory_percent = psutil.virtual_memory().percent
                swap = psutil.swap_memory()
                swap_percent = swap.percent if swap.total else None
                disk_percent, net_mbit_s = self._io_sampler.poll()
            # Refresh in place: the list must not scroll along to the selected process.
            with self.table.keep_scroll_position():
                self.model.set_rows(rows, memory_percent, swap_percent, disk_percent, net_mbit_s)
                if selected_pid is not None:
                    self._reselect_pid(selected_pid)
            thread_count = sum(r.num_threads for r in rows)
            self.statsChanged.emit(len(rows), thread_count)
        finally:
            # Also after an exception, or the worker would never send rows again.
            if self.worker is not None:
                self.worker.mark_consumed()

    def set_local_ram_speed(self, mhz: int | None) -> None:
        self._local_ram_speed = mhz
        if not self._remote_enabled:
            self.model.set_ram_speed(mhz)

    def set_remote_rows(self, rows: list[dict] | None, extras: dict | None = None,
                        ram_speed_mhz: int | None = None, cpu_count: int | None = None) -> None:
        if rows is None:
            if self._remote_enabled:
                self._remote_enabled = False
                self.model.set_remote_cpu_count(None)
                self._on_selection_changed()
                self.model.set_ram_speed(self._local_ram_speed)
                self._start_worker()
            return
        if not self._remote_enabled:
            self._remote_enabled = True
            self._on_selection_changed()
            self._stop_worker()
        self.model.set_ram_speed(ram_speed_mhz)
        self.model.set_remote_cpu_count(cpu_count)
        extras = extras or {}
        self._on_rows_ready([_remote_row(row, extras.get(str(row.get("pid")))) for row in rows])

    def _selected_pid(self) -> int | None:
        indexes = self.table.selectionModel().selectedRows()
        if not indexes:
            return None
        return self.model.pid_at(indexes[0].row())

    def _reselect_pid(self, pid: int) -> None:
        for row in range(self.model.rowCount()):
            if self.model.pid_at(row) == pid:
                self.table.selectRow(row)
                break

    def _sort_by_column(self, column: int) -> None:
        header = self.table.horizontalHeader()
        order = Qt.AscendingOrder
        if header.sortIndicatorSection() == column:
            order = (Qt.AscendingOrder if header.sortIndicatorOrder() == Qt.DescendingOrder
                     else Qt.DescendingOrder)
        header.setSortIndicator(column, order)
        self.model.set_sort(column, order)

    def _on_table_clicked(self, index: QModelIndex) -> None:
        if index.column() == _NAME and self.model.toggle_group(index.row()):
            self.table.clearSelection()

    def _on_selection_changed(self) -> None:
        # PIDs shown in remote mode belong to the server - never kill a local process
        # that merely happens to have the same PID.
        can_end = bool(self.table.selectionModel().selectedRows()) and not self._remote_enabled
        for button in (self.end_task_btn, self.header_end_task_btn):
            button.setEnabled(can_end)
            button.setToolTip(tr(_REMOTE_ACTION_HINT) if self._remote_enabled else "")

    def _save_column_widths(self, *_args) -> None:
        widths = [self.table.columnWidth(col) for col in range(len(COLUMNS))]
        self.settings.set_column_widths(_COLUMN_WIDTHS_KEY, widths)

    def _end_selected_task(self) -> None:
        indexes = self.table.selectionModel().selectedRows()
        self._end_task(self.model.rows_at(indexes[0].row()) if indexes else [])

    def _end_task(self, rows: list[ProcessRow]) -> None:
        if not rows or self._remote_enabled:
            return
        if len(rows) == 1:
            question = tr("Do you really want to end the process with PID {pid}?", pid=rows[0].pid)
        else:
            question = tr("Do you really want to end {name} with all {count} processes?",
                          name=rows[0].name, count=len(rows))
        confirm = QMessageBox.question(self, tr("End task"), question)
        if confirm != QMessageBox.Yes:
            return
        ok, error = kill_processes([row.pid for row in rows])
        if not ok:
            QMessageBox.warning(self, tr("Error"), tr("The process could not be ended:\n{error}", error=tr(error)))

    def _show_context_menu(self, position) -> None:
        index = self.table.indexAt(position)
        rows = self.model.rows_at(index.row()) if index.isValid() else []
        if not rows:
            return
        menu = QMenu(self.table)
        menu.setToolTipsVisible(True)
        end_action = menu.addAction(tr("End task"))
        if self._remote_enabled:
            end_action.setEnabled(False)
            end_action.setToolTip(tr(_REMOTE_ACTION_HINT))
        # Not the selection: the row of a program with several processes can't be selected.
        end_action.triggered.connect(lambda: self._end_task(rows))
        location_action = menu.addAction(tr("Open file location"))
        location = None if self._remote_enabled else _executable_folder(rows[0].pid)
        location_action.setEnabled(location is not None)
        location_action.triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(location))
        )
        menu.addSeparator()
        action = menu.addAction(tr("Move to swap"))
        reason = self._swap_block_reason(rows)
        if reason:
            action.setEnabled(False)
            action.setToolTip(reason)
        action.triggered.connect(lambda: self._move_to_swap(rows))
        menu.addSeparator()
        add_copy_actions(menu, self.table, selected_rows(self.table) or [index.row()])
        menu.exec(self.table.viewport().mapToGlobal(position))

    def _swap_block_reason(self, rows: list[ProcessRow]) -> str:
        """Why these processes can't be moved to swap, empty if they can."""
        # PIDs shown in remote mode belong to the server, like for "End task".
        if self._remote_enabled:
            return tr(_REMOTE_ACTION_HINT)
        if any(row.pid == os.getpid() for row in rows):
            return tr("Lintask cannot move itself to swap.")
        if any(is_essential(row.name) for row in rows):
            return tr("The desktop needs this program, so it cannot be moved to swap.")
        if any(row.username != self.model._current_user for row in rows):
            return tr("This program belongs to another user.")
        if not psutil.swap_memory().total:
            return tr("No swap is set up, so nothing can be moved out of memory.")
        if self._swap_worker is not None:
            return tr("Another program is being moved to swap right now.")
        return ""

    def _move_to_swap(self, rows: list[ProcessRow]) -> None:
        if self._swap_block_reason(rows):
            return
        # With the start time, a PID the system has reused meanwhile is left alone.
        processes = []
        for row in rows:
            try:
                processes.append((row.pid, psutil.Process(row.pid).create_time()))
            except psutil.Error:
                continue
        if not processes:
            return
        name = rows[0].name
        answer = QMessageBox.question(
            self, tr("Move to swap"),
            tr("Move {name} ({processes}) to swap?\n\nThe program keeps running. It will react "
               "slowly the next time it is used, while it fetches its memory back.",
               name=name, processes=_process_count(len(processes))),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        self._swap_worker = PageOutWorker(name, processes, parent=self)
        self._swap_worker.resultReady.connect(self._on_swap_result)
        self._swap_worker.start()

    def _stop_swap_worker(self) -> None:
        if self._swap_worker is None:
            return
        self._swap_worker.resultReady.disconnect(self._on_swap_result)
        self._swap_worker.stop()
        self._swap_worker.deleteLater()
        self._swap_worker = None

    def _on_swap_result(self, result: PageOutResult) -> None:
        self._stop_swap_worker()
        if result.error:
            QMessageBox.warning(self, tr("Move to swap"), tr(result.error))
            return
        QMessageBox.information(self, tr("Move to swap"), self._swap_result_text(result))

    @staticmethod
    def _swap_result_text(result: PageOutResult) -> str:
        if result.moved_bytes < _NOTICEABLE_BYTES:
            text = tr("{name}: hardly anything could be moved. It is in use, shared with other "
                      "programs or already in swap.", name=result.name)
        else:
            text = tr("{name}: {memory} moved to swap.", name=result.name,
                      memory=format_bytes(result.moved_bytes))
        if result.refused:
            text += " " + tr("{count} of its processes protect their memory and were left alone.",
                             count=result.refused)
        return text

    def place_search_box(self, header_layout: QHBoxLayout | None) -> None:
        """Move the search box into the Windows 11 page header (or back above the list)."""
        if header_layout is None:
            self._top_bar_layout.addWidget(self.search_box)
        else:
            # Right after the title/stretch, before the command buttons.
            header_layout.insertWidget(2, self.search_box)
        self.top_bar.setVisible(header_layout is None)

    def set_theme(self, colors: dict, win11: bool = False) -> None:
        self.model.set_colors(colors, win11)
        self.header.set_colors(colors, separators=not win11)

    def run_new_task(self) -> None:
        command, ok = QInputDialog.getText(self, tr("Run command"), tr("Command:"))
        if not ok or not command.strip():
            return
        try:
            parts = shlex.split(command)
        except ValueError as error:
            QMessageBox.warning(self, tr("Invalid command"), str(error))
            return
        if not parts or not self._start_detached(parts[0], parts[1:]):
            QMessageBox.warning(self, tr("Start failed"), tr("The command could not be started."))

    def choose_and_start_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, tr("Start file"))
        if path:
            self._start_files([path])

    def _start_files(self, paths: list[str]) -> None:
        invalid_paths = []
        for path in paths:
            if not os.path.isfile(path) or not os.access(path, os.X_OK):
                invalid_paths.append(path)
                continue
            if not self._start_detached(path, []):
                invalid_paths.append(path)
        if invalid_paths:
            QMessageBox.warning(
                self, tr("Start failed"),
                tr("Only executable files can be started:\n{paths}", paths="\n".join(invalid_paths)),
            )

    @staticmethod
    def _start_detached(program: str, arguments: list[str]) -> bool:
        result = QProcess.startDetached(program, arguments)
        return result[0] if isinstance(result, tuple) else result

    def shutdown(self) -> None:
        self._stop_worker()
        self._stop_swap_worker()

    def set_refresh_interval(self, seconds: float) -> None:
        # Change the running worker instead of replacing it: no thread restart per
        # spin-box step, and no orphaned worker left behind.
        self._interval = seconds
        if self.worker is not None:
            self.worker.set_interval(seconds)
