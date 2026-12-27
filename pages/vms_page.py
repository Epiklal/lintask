"""VMs tab - the virtual machines and LXC containers of a Proxmox VE host with live CPU,
memory and GPU use. The tab only appears where there is something to show: on a Proxmox
host, or while the remote server is one. Like on the Docker tab, guests can be marked as
favorites, renamed and given an icon; that metadata stays in the local settings, keyed by
the guest's name.
"""
from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSize, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.i18n import N_, tr
from app.settings import Settings
from app.vm_info import VmRow, VmWorker, proxmox_available, vm_row_from_dict
from widgets.resizable_table import ResizableRowsTableView
from widgets.table_menu import install_table_menu

COLUMNS = ["★", N_("Name"), N_("ID"), N_("Type"), N_("Status"), N_("CPU %"), N_("Cores"),
           N_("Memory (MB)"), N_("Assigned (MB)"), N_("Memory %"), N_("GPU"), N_("GPU %"),
           N_("VRAM (MB)"), N_("Uptime")]
_DEFAULT_COLUMN_WIDTHS = [28, 160, 50, 85, 90, 65, 55, 105, 120, 85, 250, 65, 90, 90]
_COL_GPU = 10
_COL_UPTIME = 13
_HEATMAP_COLUMNS = {5: 100.0, 9: 100.0, 11: 100.0, 12: 4096.0}
# Not "vms": widths saved under that key belong to an older column order.
_WIDTHS_KEY = "vm_columns"
_KINDS = {"qemu": N_("VM"), "lxc": N_("Container")}
_STATUSES = {"running": N_("Running"), "stopped": N_("Stopped"), "paused": N_("Paused"),
             "suspended": N_("Suspended"), "unknown": N_("Unknown")}
_IMAGE_FILTER = N_("Images (*.png *.jpg *.jpeg *.bmp *.svg *.ico);;All files (*)")
_SORT_ROLE = Qt.UserRole + 1


def format_uptime(seconds: int) -> str:
    """'3 d 04:12' / '04:12' (hours:minutes), as compact as the column allows."""
    minutes = seconds // 60
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    clock = f"{hours:02d}:{minutes:02d}"
    return tr("{days} d {clock}", days=days, clock=clock) if days else clock


class VmTableModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[VmRow] = []
        self._meta: dict[str, dict] = {}

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return tr(COLUMNS[section])
        return None

    @staticmethod
    def _values(row: VmRow) -> dict[int, float | None]:
        """Numbers of the live columns; None where the guest has none."""
        live = row.running
        return {
            5: row.cpu_percent if live else None,
            7: row.memory_mb if live else None,
            9: row.memory_percent if live else None,
            11: row.gpu_percent if live else None,
            12: row.gpu_vram_mb if live else None,
        }

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        col = index.column()
        meta = self._meta.get(row.name, {})

        if role == Qt.DecorationRole and col == 1:
            icon_path = meta.get("icon_path")
            return QIcon(icon_path) if icon_path else None

        if role == Qt.BackgroundRole and col in _HEATMAP_COLUMNS:
            value = self._values(row)[col]
            if value is None:
                return None
            ratio = min(value / _HEATMAP_COLUMNS[col], 1.0)
            return QColor(253, 165, 84, int(30 + ratio * 150)) if ratio > 0.05 else None

        if role == Qt.ToolTipRole and col in (_COL_GPU, 11, 12):
            if row.passthrough_gpu:
                return "\n".join(filter(None, (
                    self._gpu_text(row) if col == _COL_GPU else "",
                    tr("Passed through to the VM: the guest drives this card, so its load "
                       "can only be read inside the VM."))))
            return row.gpu or None if col == _COL_GPU else None

        if role == _SORT_ROLE:
            sort_keys = {
                0: 1 if meta.get("favorite") else 0,
                1: (meta.get("custom_name") or row.name).lower(),
                2: row.vmid, 3: row.kind, 4: row.status, 6: row.cores,
                8: row.memory_max_mb, _COL_UPTIME: row.uptime_seconds,
                _COL_GPU: self._gpu_text(row).lower(),
            }
            if col in sort_keys:
                return sort_keys[col]
            value = self._values(row).get(col)
            return -1.0 if value is None else value

        if role == Qt.TextAlignmentRole:
            return Qt.AlignLeft | Qt.AlignVCenter
        if role not in (Qt.DisplayRole, Qt.EditRole):
            return None
        if col == 0:
            return "★" if meta.get("favorite") else ""
        if col == 1:
            return meta.get("custom_name") or row.name
        if col == 2:
            return row.vmid
        if col == 3:
            return tr(_KINDS[row.kind]) if row.kind in _KINDS else row.kind
        if col == 4:
            return tr(_STATUSES[row.status]) if row.status in _STATUSES else row.status
        if col == 6:
            return row.cores
        if col == 8:
            return round(row.memory_max_mb)
        if col == _COL_GPU:
            return self._gpu_text(row)
        if col == _COL_UPTIME:
            return format_uptime(row.uptime_seconds) if row.running else "–"
        value = self._values(row).get(col)
        return "–" if value is None else round(value, 1)

    @staticmethod
    def _gpu_text(row: VmRow) -> str:
        if row.passthrough_gpu:
            return tr("{name} (passed through)", name=row.passthrough_gpu)
        return row.gpu

    def guest_at(self, row: int) -> VmRow | None:
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def set_rows(self, rows: list[VmRow]) -> None:
        self.beginResetModel()
        self._rows = rows
        self.endResetModel()

    def set_meta(self, meta: dict[str, dict]) -> None:
        self._meta = meta
        if self._rows:
            self.dataChanged.emit(self.index(0, 0),
                                  self.index(self.rowCount() - 1, self.columnCount() - 1))


class VmsPage(QWidget):
    # True while there are guests to show: on a Proxmox host, or while the server is one.
    availabilityChanged = Signal(bool)

    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._meta: dict[str, dict] = settings.vm_meta

        self.model = VmTableModel(self)
        self.model.set_meta(self._meta)
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setSortRole(_SORT_ROLE)
        self.proxy.setFilterKeyColumn(1)
        self.proxy.setFilterCaseSensitivity(Qt.CaseInsensitive)

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText(tr("Search VMs and containers..."))
        self.search_box.setMinimumWidth(self.search_box.fontMetrics().horizontalAdvance(
            self.search_box.placeholderText()) + 40)
        self.search_box.textChanged.connect(self.proxy.setFilterFixedString)

        self.favorite_btn = QPushButton(tr("★ Favorite"))
        self.favorite_btn.setCheckable(True)
        self.icon_btn = QPushButton(tr("Choose image..."))
        self.rename_btn = QPushButton(tr("Rename..."))
        for btn in (self.favorite_btn, self.icon_btn, self.rename_btn):
            btn.setEnabled(False)
        self.favorite_btn.clicked.connect(self._toggle_favorite)
        self.icon_btn.clicked.connect(self._choose_icon)
        self.rename_btn.clicked.connect(self._rename_guest)

        top_bar = QHBoxLayout()
        top_bar.addWidget(self.search_box)
        top_bar.addStretch(1)
        top_bar.addWidget(self.favorite_btn)
        top_bar.addWidget(self.icon_btn)
        top_bar.addWidget(self.rename_btn)

        self.table = ResizableRowsTableView()
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setSortingEnabled(True)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setIconSize(QSize(20, 20))
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.verticalHeader().setVisible(False)
        saved_widths = self.settings.column_widths(_WIDTHS_KEY)
        widths = saved_widths if saved_widths and len(saved_widths) == len(COLUMNS) else _DEFAULT_COLUMN_WIDTHS
        for col, width in enumerate(widths):
            self.table.setColumnWidth(col, width)
        self.table.horizontalHeader().sectionResized.connect(self._save_column_widths)
        self.table.set_default_row_height(
            self.settings.row_height("vms", self.table.verticalHeader().defaultSectionSize())
        )
        self.table.set_row_height_callback(lambda h: self.settings.set_row_height("vms", h))
        self.table.sortByColumn(2, Qt.AscendingOrder)  # by VMID, as Proxmox lists them
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)

        self.info_label = QLabel()
        self.info_label.setWordWrap(True)
        self.info_label.setVisible(False)

        layout = QVBoxLayout(self)
        layout.addLayout(top_bar)
        layout.addWidget(self.info_label)
        layout.addWidget(self.table)
        install_table_menu(self.table, (self.favorite_btn, self.icon_btn, self.rename_btn))

        self._interval = 2.0
        self.worker: VmWorker | None = None
        self._remote = False
        self._local_available = proxmox_available()
        self.available = self._local_available
        if self._local_available:
            self._start_worker()

    def _start_worker(self) -> None:
        self.worker = VmWorker(interval=self._interval, parent=self)
        self.worker.rowsReady.connect(self._on_rows_ready)
        self.worker.unavailable.connect(self._on_unavailable)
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
        if self.worker is not None:
            self.worker.stop()
            self.worker.deleteLater()
            self.worker = None

    def _set_available(self, available: bool) -> None:
        if available != self.available:
            self.available = available
            self.availabilityChanged.emit(available)

    def set_remote_vms(self, rows: list[dict] | None, error: str = "", remote: bool = True) -> None:
        """remote=False: back to this computer. Otherwise the server's guests; rows None
        means the server is no Proxmox host (or too old to say)."""
        if not remote:
            if self._remote:
                self._remote = False
                self.model.set_rows([])
                if self._local_available:
                    self._start_worker()
                self._set_available(self._local_available)
            return
        if not self._remote:
            self._remote = True
            self._stop_worker()
        self._set_available(rows is not None)
        if rows is None:
            self.model.set_rows([])
            return
        try:
            guests = [vm_row_from_dict(row) for row in rows]
        except (TypeError, ValueError):
            guests = []
        self._on_rows_ready(guests)
        if error:
            self._on_unavailable(error)

    def _on_rows_ready(self, rows: list[VmRow]) -> None:
        self.info_label.setVisible(False)
        selected = self._selected_guest()
        selected_id = selected.vmid if selected else None
        with self.table.keep_scroll_position():
            self.model.set_rows(rows)
            if selected_id is not None:
                self._reselect(selected_id)
        self._on_selection_changed()

    def _on_unavailable(self, message: str) -> None:
        self.model.set_rows([])
        self.info_label.setText(tr("Proxmox VE not available: {message}", message=tr(message)))
        self.info_label.setVisible(True)

    def _reselect(self, vmid: int) -> None:
        for row in range(self.model.rowCount()):
            guest = self.model.guest_at(row)
            if guest and guest.vmid == vmid:
                self.table.selectRow(self.proxy.mapFromSource(self.model.index(row, 0)).row())
                break

    def _selected_guest(self) -> VmRow | None:
        indexes = self.table.selectionModel().selectedRows()
        if not indexes:
            return None
        return self.model.guest_at(self.proxy.mapToSource(indexes[0]).row())

    def _on_selection_changed(self, *_args) -> None:
        guest = self._selected_guest()
        for btn in (self.icon_btn, self.rename_btn, self.favorite_btn):
            btn.setEnabled(guest is not None)
        self.favorite_btn.blockSignals(True)
        self.favorite_btn.setChecked(
            bool(self._meta.get(guest.name, {}).get("favorite")) if guest else False)
        self.favorite_btn.blockSignals(False)

    def _save_column_widths(self, *_args) -> None:
        self.settings.set_column_widths(_WIDTHS_KEY, [self.table.columnWidth(col) for col in range(len(COLUMNS))])

    def _meta_for(self, name: str) -> dict:
        return self._meta.setdefault(name, {})

    def _save_meta(self) -> None:
        self.settings.set_vm_meta(self._meta)
        self.model.set_meta(self._meta)

    def _toggle_favorite(self, checked: bool) -> None:
        guest = self._selected_guest()
        if guest is not None:
            self._meta_for(guest.name)["favorite"] = checked
            self._save_meta()

    def _choose_icon(self) -> None:
        guest = self._selected_guest()
        if guest is None:
            return
        path, _ = QFileDialog.getOpenFileName(self, tr("Choose image for the VM"), "", tr(_IMAGE_FILTER))
        if path:
            self._meta_for(guest.name)["icon_path"] = path
            self._save_meta()

    def _rename_guest(self) -> None:
        guest = self._selected_guest()
        if guest is None:
            return
        current = self._meta.get(guest.name, {}).get("custom_name", "")
        new_name, ok = QInputDialog.getText(
            self, tr("Rename VM"), tr("Display name (only visible in this app):"),
            text=current or guest.name,
        )
        if not ok:
            return
        new_name = new_name.strip()
        if new_name and new_name != guest.name:
            self._meta_for(guest.name)["custom_name"] = new_name
        else:
            self._meta_for(guest.name).pop("custom_name", None)
        self._save_meta()

    def shutdown(self) -> None:
        self._stop_worker()

    def set_refresh_interval(self, seconds: float) -> None:
        if seconds == self._interval:
            return
        self._interval = seconds
        if self.worker is not None:
            self._stop_worker()
            self._start_worker()
