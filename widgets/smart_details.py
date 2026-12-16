"""The fold below a disk's values: its SMART health in full, every attribute the disk
reports, and how the values developed over time. Folded up it is one line."""
from __future__ import annotations

import http.client
import sqlite3

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.history import SMART_KEEP
from app.i18n import N_, format_decimal, tr
from app.remote_client import fetch_smart_history
from app.smart_info import (
    attribute_status,
    clean,
    format_count,
    has_data,
    headline,
    health_level,
    history_key,
    summary_rows,
)
from app.themes import WIN10_CHART_COLORS
from widgets.fit_widgets import ElidedLabel, WrappingLabel
from widgets.history_chart import ChartSeries, HistoryChart

REFRESH_MS = 5 * 60 * 1000
_DAY = 24 * 3600
RANGES = (
    (N_("7 days"), 7 * _DAY),
    (N_("30 days"), 30 * _DAY),
    (N_("1 year"), 365 * _DAY),
    (N_("All"), SMART_KEEP),
)
DEFAULT_RANGE = 30 * _DAY
_LEVEL_COLORS = {"warning": "#c97a00", "bad": "#d13438"}
# Pairs of label and value beside each other in the summary.
_SUMMARY_COLUMNS = 2


def _count(value: float) -> str:
    return format_count(value)


def _celsius(value: float) -> str:
    return f"{value:.0f} °C"


def _percent(value: float) -> str:
    return f"{value:.0f} %"


def _hours(value: float) -> str:
    return format_count(value) + " h"


def _terabytes(value: float) -> str:
    return format_decimal(value, 2) + " TB"


_BYTES_PER_TB = 1024 ** 4
# (title, formatter, fixed y maximum, smallest span of a y axis that starts above zero or
# None for one that starts at zero, what one unit of the chart is in the stored unit,
# ((series name, chart colour, stored value), ...))
HISTORY_CHARTS = (
    (N_("Defective sectors"), _count, None, None, 1,
     ((N_("Reallocated"), "disk", "reallocated_sectors"),
      (N_("Pending"), "network", "pending_sectors"),
      (N_("Uncorrectable"), "gpu", "uncorrectable_sectors"),
      (N_("Media errors"), "disk", "media_errors"))),
    (N_("Temperature"), _celsius, None, None, 1, ((N_("Temperature"), "disk", "temp_c"),)),
    (N_("Data written and read"), _terabytes, None, 0.04, _BYTES_PER_TB,
     ((N_("Total written"), "disk", "write_bytes_total"),
      (N_("Total read"), "network", "read_bytes_total"))),
    (N_("Wear"), _percent, 100.0, None, 1,
     ((N_("Life used"), "disk", "life_used_percent"),
      (N_("Available spare"), "network", "available_spare_percent"))),
    (N_("Power-on hours"), _hours, None, 4.0, 1,
     ((N_("Power-on hours"), "disk", "power_on_hours"),)),
    (N_("Power cycles"), _count, None, 4.0, 1,
     ((N_("Power cycles"), "disk", "power_cycles"),)),
    (N_("Errors"), _count, None, None, 1,
     ((N_("CRC errors"), "disk", "crc_errors"),
      (N_("Error log entries"), "network", "error_log_entries"))),
)
_TABLE_HEADERS = (N_("ID"), N_("Attribute"), N_("Current"), N_("Worst"), N_("Threshold"),
                  N_("Raw value"), N_("Status"))
_NAME_COLUMN, _RAW_COLUMN = 1, 5


def history_series(payload: dict, specs: tuple, unit: float = 1) -> tuple[list, list]:
    """Times and the series of one chart that hold any value at all, in the chart's unit.
    Columns are looked up by name, so a server of another version may store more or fewer
    of them."""
    positions = {name: index for index, name in enumerate(payload["columns"])}
    rows = payload["rows"]
    series = []
    for label, color_key, metric in specs:
        at = positions.get(metric)
        if at is None:
            continue
        values = [None if row[at] is None else row[at] / unit for row in rows]
        if any(value is not None for value in values):
            series.append(ChartSeries(tr(label), color_key, values, values))
    return [row[0] for row in rows], series


class SmartHistoryLoader(QThread):
    """Reads the history of one disk outside the GUI thread: a server may take seconds."""

    loaded = Signal(int, object, str)  # request id, payload or None, error text

    def __init__(self, request_id: int, source: tuple, seconds: int, parent=None):
        super().__init__(parent)
        self.request_id, self.source, self.seconds = request_id, source, seconds

    def run(self) -> None:
        kind, where, disk = self.source
        try:
            if kind == "remote":
                host, port, token = where
                payload = fetch_smart_history(host, port, token, disk, self.seconds, timeout=5.0)
            else:
                payload = where.query_smart(disk, self.seconds)
        except (OSError, ValueError, http.client.HTTPException, sqlite3.Error) as error:
            self.loaded.emit(self.request_id, None, str(error))
            return
        self.loaded.emit(self.request_id, payload, "")


class SmartDetails(QWidget):
    """`history` is the HistoryService of this computer; a server's disks are asked for
    through the connection handed to set_disk()."""

    expandedChanged = Signal(bool)

    def __init__(self, settings=None, history=None, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._history = history
        self._expanded = bool(settings.smart_details_expanded) if settings else False
        self._shown: tuple | None = None
        self._smart: dict = {}
        self._hint = ""
        self._local = True
        self._source: tuple | None = None
        self._payload: dict | None = None
        self._loader: SmartHistoryLoader | None = None
        self._request_id = 0
        self._reload_pending = False
        self._closing = False
        self._theme: tuple = (False, None, dict(WIN10_CHART_COLORS))
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self.reload_history)
        self._apply_expanded()

    @property
    def expanded(self) -> bool:
        return self._expanded

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(6)

        self.toggle_btn = QPushButton()
        self.toggle_btn.setToolTip(tr("Show or hide every SMART value of this disk and its history"))
        # A bound method, not a lambda: a lambda that holds self keeps the widget alive in
        # a reference cycle, and PySide aborts at exit when the collector reaches it.
        self.toggle_btn.clicked.connect(self._toggle)
        self.headline_label = ElidedLabel("")
        self.headline_label.setObjectName("statKeyValue")
        self.headline_label.setTextFormat(Qt.PlainText)
        header = QHBoxLayout()
        header.setSpacing(10)
        header.addWidget(self.toggle_btn)
        header.addWidget(self.headline_label, 1)
        layout.addLayout(header)

        self.body = QWidget()
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)

        self.note_label = QLabel()
        self.note_label.setObjectName("statKeyValue")
        self.note_label.setWordWrap(True)
        self.note_label.setTextFormat(Qt.PlainText)
        body.addWidget(self.note_label)

        self._summary_grid = QGridLayout()
        self._summary_grid.setHorizontalSpacing(14)
        self._summary_grid.setVerticalSpacing(4)
        self._summary_labels: list[tuple[QLabel, QLabel]] = []
        body.addLayout(self._summary_grid)

        self.table = QTableWidget(0, len(_TABLE_HEADERS))
        self.table.setHorizontalHeaderLabels([tr(text) for text in _TABLE_HEADERS])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        # The page scrolls, not the table: every attribute is visible at once.
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        header_view = self.table.horizontalHeader()
        header_view.setSectionResizeMode(QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(_NAME_COLUMN, QHeaderView.Stretch)
        header_view.setMinimumSectionSize(40)
        header_view.setHighlightSections(False)
        # Tighter than a list to click in: up to thirty rows are all on the page at once.
        rows = self.table.verticalHeader()
        rows.setSectionResizeMode(QHeaderView.Fixed)
        rows.setDefaultSectionSize(self.table.fontMetrics().height() + 8)
        body.addWidget(self.table)

        controls = QHBoxLayout()
        history_title = QLabel(tr("History"))
        history_title.setObjectName("statLabel")
        controls.addWidget(history_title)
        self.metric_combo = QComboBox()
        for title, *_rest in HISTORY_CHARTS:
            self.metric_combo.addItem(tr(title))
        self.metric_combo.currentIndexChanged.connect(self._on_metric_changed)
        controls.addWidget(self.metric_combo)
        self.range_combo = QComboBox()
        for label, seconds in RANGES:
            self.range_combo.addItem(tr(label), seconds)
        self.range_combo.setCurrentIndex(self.range_combo.findData(DEFAULT_RANGE))
        self.range_combo.currentIndexChanged.connect(self._on_range_changed)
        controls.addWidget(self.range_combo)
        controls.addStretch(1)
        body.addLayout(controls)

        self.charts: list[HistoryChart] = []
        for title, formatter, fixed_max, zoom_span, _unit, _specs in HISTORY_CHARTS:
            chart = HistoryChart(tr(title), formatter, fixed_max, states=True,
                                 zoom_span=zoom_span)
            # Narrower than a chart of the history tab, which has the whole window.
            chart.setMinimumWidth(260)
            chart.hide()
            body.addWidget(chart)
            self.charts.append(chart)
        self.history_label = QLabel()
        self.history_label.setObjectName("statKeyValue")
        self.history_label.setWordWrap(True)
        self.history_label.setTextFormat(Qt.PlainText)
        body.addWidget(self.history_label)
        layout.addWidget(self.body)

    # --- folding -------------------------------------------------------------------

    def _toggle(self) -> None:
        self.set_expanded(not self._expanded)

    def set_expanded(self, expanded: bool) -> None:
        if expanded == self._expanded:
            return
        self._expanded = expanded
        if self._settings is not None:
            self._settings.smart_details_expanded = expanded
        self._apply_expanded()
        self.expandedChanged.emit(expanded)

    def _apply_expanded(self) -> None:
        self.toggle_btn.setText(("▾ " if self._expanded else "▸ ") + tr("SMART details"))
        self.body.setVisible(self._expanded)
        if self._expanded:
            self._show_values()
            self._show_history()
            self.reload_history()
        self._sync_timer()

    def _sync_timer(self) -> None:
        if self._expanded and self.isVisible() and not self._closing:
            self._timer.start()
        else:
            self._timer.stop()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)
        self._sync_timer()
        if self._expanded and self._payload is None:
            self.reload_history()

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().hideEvent(event)
        self._sync_timer()

    # --- the values ------------------------------------------------------------------

    def set_disk(self, device: str, smart: dict, remote: tuple | None = None,
                 hint: str = "") -> None:
        """Shows the disk `device` with the reading `smart`: this computer's, or with
        `remote` = (host, port, token) a server's. Cheap while nothing changed, so the
        page may call it with every tick."""
        shown = (device, remote, hint, smart)
        if shown == self._shown:
            return
        self._shown = shown
        had_data = has_data(self._smart)
        if remote is not None:
            source = ("remote", remote, device)
        else:
            store = self._history.store if self._history is not None else None
            source = ("local", store, history_key(device, smart)) if store is not None else None
        self._smart = clean(smart)
        self._hint = hint
        self._local = remote is None
        level = health_level(self._smart)
        self.headline_label.setText(headline(self._smart))
        color = _LEVEL_COLORS.get(level)
        self.headline_label.setStyleSheet(f"color: {color}; font-weight: bold;" if color else "")
        source_changed = source != self._source
        self._source = source
        if source_changed:
            self._payload = None
        if self._expanded:
            self._show_values()
            # Another disk, or the first reading of this one, which was just recorded.
            if source_changed or has_data(self._smart) != had_data:
                self._show_history()
                self.reload_history()

    def _show_values(self) -> None:
        rows = summary_rows(self._smart)
        if rows:
            note = self._hint
        else:
            note = self._hint or (
                tr("No SMART values could be read from this disk. If you haven't yet, click "
                   "\"Set up hardware data with sudo\" in the settings; some USB adapters "
                   "don't pass SMART on.") if self._local
                else tr("The server sent no SMART values for this disk."))
        self.note_label.setText(note)
        self.note_label.setVisible(bool(note))
        self._fill_summary(rows)
        self._fill_table(self._smart.get("attributes") or [])

    def _fill_summary(self, rows: list[tuple[str, str]]) -> None:
        while len(self._summary_labels) < len(rows):
            key_label = QLabel()
            key_label.setObjectName("statKey")
            value_label = WrappingLabel()
            value_label.setObjectName("statKeyValue")
            value_label.setTextFormat(Qt.PlainText)
            index = len(self._summary_labels)
            row, column = divmod(index, _SUMMARY_COLUMNS)
            self._summary_grid.addWidget(key_label, row, column * 3, Qt.AlignTop)
            self._summary_grid.addWidget(value_label, row, column * 3 + 1, Qt.AlignTop)
            self._summary_labels.append((key_label, value_label))
        for column in range(_SUMMARY_COLUMNS):
            self._summary_grid.setColumnStretch(column * 3 + 1, 1)
            if column:
                self._summary_grid.setColumnMinimumWidth(column * 3 - 1, 18)
        for index, (key_label, value_label) in enumerate(self._summary_labels):
            visible = index < len(rows)
            key_label.setVisible(visible)
            value_label.setVisible(visible)
            if visible:
                key_label.setText(rows[index][0] + ":")
                value_label.setText(rows[index][1])

    def _fill_table(self, attributes: list[dict]) -> None:
        self.table.setVisible(bool(attributes))
        self.table.setRowCount(len(attributes))
        # NVMe disks report plain counters: no number, no normalised values, no threshold.
        plain = all(row["id"] is None for row in attributes)
        for column in range(len(_TABLE_HEADERS)):
            self.table.setColumnHidden(column, plain and column not in (_NAME_COLUMN, _RAW_COLUMN))
        raw_header = self.table.horizontalHeaderItem(_RAW_COLUMN)
        raw_header.setText(tr("Value") if plain else tr(_TABLE_HEADERS[_RAW_COLUMN]))
        failed_brush = QBrush(QColor(_LEVEL_COLORS["bad"]))
        for index, row in enumerate(attributes):
            cells = (
                "" if row["id"] is None else str(row["id"]),
                # The health log of an NVMe disk has labels of ours, ATA names are smartctl's.
                tr(row["name"]) if row["id"] is None else row["name"].replace("_", " "),
                *("" if row[key] is None else f"{row[key]:.0f}"
                  for key in ("value", "worst", "thresh")),
                row["raw"],
                attribute_status(row["failed"]),
            )
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column != _NAME_COLUMN:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if row["failed"] in ("now", "past"):
                    item.setForeground(failed_brush)
                self.table.setItem(index, column, item)
        self._fit_table()

    def _fit_table(self) -> None:
        height = self.table.horizontalHeader().sizeHint().height() + 2 * self.table.frameWidth()
        height += sum(self.table.rowHeight(row) for row in range(self.table.rowCount()))
        self.table.setFixedHeight(height)

    # --- the history -----------------------------------------------------------------

    def _on_metric_changed(self, _index: int) -> None:
        self._show_history()

    def _on_range_changed(self, _index: int) -> None:
        self._payload = None
        self.reload_history()

    def reload_history(self) -> None:
        if self._closing or not self._expanded or not self.isVisible():
            return
        if self._source is None:
            self._show_history_message(
                tr("The history file can't be used, so nothing is recorded.")
                if self._shown is not None else "")
            return
        if self._loader is not None:
            self._reload_pending = True
            return
        self._request_id += 1
        self._loader = SmartHistoryLoader(
            self._request_id, self._source, self.range_combo.currentData(), self)
        self._loader.loaded.connect(self._on_loaded)
        self._loader.finished.connect(self._on_loader_finished)
        self._loader.start()

    def _on_loader_finished(self) -> None:
        loader, self._loader = self._loader, None
        if loader is not None:
            loader.deleteLater()
        if self._reload_pending:
            self._reload_pending = False
            self.reload_history()

    def _on_loaded(self, request_id: int, payload, error: str) -> None:
        if self._closing or request_id != self._request_id or self._reload_pending:
            return
        if self._loader is not None and self._loader.source != self._source:
            return  # the answer belongs to the disk shown before
        if payload is None:
            self._payload = None
            self._show_history_message(tr("Could not load the history: {error}", error=error))
            return
        self._payload = payload
        self._show_history()

    def _show_history_message(self, text: str) -> None:
        for chart in self.charts:
            chart.hide()
        self.history_label.setText(text)
        self.history_label.setVisible(bool(text))

    def _show_history(self) -> None:
        if self._payload is None:
            self._show_history_message("")
            return
        selected = self.metric_combo.currentIndex()
        *_chart, unit, specs = HISTORY_CHARTS[selected]
        times, series = history_series(self._payload, specs, unit)
        for index, chart in enumerate(self.charts):
            chart.setVisible(index == selected and bool(series))
        if not series:
            if any(value is not None for row in self._payload["rows"] for value in row[1:]):
                text = tr("This disk does not report these values.")
            else:
                text = tr("Nothing recorded for this disk yet. Lintask saves the SMART values "
                          "once an hour while it is running.")
            self.history_label.setText(text)
            self.history_label.show()
            return
        end = self._payload["now"]
        # With less history than the period the chart begins at its first reading.
        start = max(end - self._payload["seconds"], min(times[0], end - 3600))
        # One step over the whole period: readings are states, so a night the computer
        # was off is no gap, the line simply goes on to the next one.
        self.charts[selected].set_data(start, end, end - start, times, series)
        recording_off = self._local and self._history is not None and not self._history.recording
        self.history_label.setText(
            tr("Recording is switched off: no new values are added.") if recording_off else "")
        self.history_label.setVisible(recording_off)

    def set_theme(self, dark: bool, chart_background=None, chart_colors=None) -> None:
        self._theme = (dark, chart_background, dict(chart_colors or WIN10_CHART_COLORS))
        for chart in self.charts:
            chart.set_theme(*self._theme)

    def shutdown(self) -> None:
        """Waits for the loader: it reads from a store that gets closed after this."""
        self._closing = True
        self._timer.stop()
        if self._loader is not None:
            self._loader.wait()
