"""Live list of all sensor endpoints readable through Linux sysfs."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app.i18n import format_decimal, tr
from app.system_info import list_hardware_sensors
from widgets.row_hover import enable_row_hover
from widgets.table_menu import install_table_menu


class SensorsPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)

        self.summary = QLabel("")
        self.summary.setObjectName("detailInfo")
        self.refresh_button = QPushButton(tr("Refresh"))
        self.refresh_button.clicked.connect(self.refresh)
        top = QHBoxLayout()
        top.addWidget(self.summary)
        top.addStretch(1)
        top.addWidget(self.refresh_button)

        self.table = QTableWidget(0, 5)
        enable_row_hover(self.table)
        self.table.setHorizontalHeaderLabels(
            [tr("Category"), tr("Sensor"), tr("Value"), tr("Unit"), tr("Source")]
        )
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSortingEnabled(True)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        self.table.setColumnWidth(0, 135)
        self.table.setColumnWidth(1, 240)
        self.table.setColumnWidth(2, 100)
        self.table.setColumnWidth(3, 70)
        install_table_menu(self.table, (self.refresh_button,))

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.table)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        # Started by showEvent: a page that is never opened reads no sensors.
        self._remote_sensors = None
        self.refresh()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)
        if not self.timer.isActive():
            self.refresh()
            self.timer.start(1000)

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().hideEvent(event)
        # Reading every hwmon sensor each second is only worth it while the table is seen.
        self.timer.stop()

    def refresh(self) -> None:
        sensors = self._remote_sensors if self._remote_sensors is not None else list_hardware_sensors()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(sensors))
        for row, sensor in enumerate(sensors):
            values = (
                tr(str(sensor["category"])),
                str(sensor["name"]),
                format_decimal(sensor['value'], 2),
                str(sensor["unit"]),
                str(sensor["source"]),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 2:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(row, column, item)
        self.table.setSortingEnabled(True)
        self.summary.setText(tr("{count} readable sensors", count=len(sensors)))

    def set_remote_sensors(self, sensors: list[dict] | None) -> None:
        self._remote_sensors = sensors
        self.refresh()

    def shutdown(self) -> None:
        self.timer.stop()