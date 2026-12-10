"""Tables where Ctrl+mouse-wheel grows/shrinks every row at once. Dragging individual
row borders via a visible (numbered) vertical header felt fiddly for tables full of
constantly refreshing data, so all rows are resized together instead."""
from __future__ import annotations

from contextlib import contextmanager

from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtWidgets import QAbstractItemView, QTableView, QTableWidget

from widgets.row_hover import enable_row_hover

_MIN_ROW_HEIGHT = 18
_MAX_ROW_HEIGHT = 60
_STEP = 2


class ResizableRowsMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._row_height_callback = None
        enable_row_hover(self)

    def set_row_height_callback(self, callback) -> None:
        """Registered callback(new_height: int) fires whenever Ctrl+wheel resizes rows,
        so callers can persist the chosen height (e.g. to app settings)."""
        self._row_height_callback = callback

    def set_default_row_height(self, height: int) -> None:
        """Apply a row height (e.g. one restored from settings) to all current rows."""
        height = max(_MIN_ROW_HEIGHT, min(_MAX_ROW_HEIGHT, height))
        header = self.verticalHeader()
        header.setDefaultSectionSize(height)
        model = self.model()
        row_count = model.rowCount() if model is not None else self.rowCount()
        for row in range(row_count):
            self.setRowHeight(row, height)

    @contextmanager
    def keep_scroll_position(self):
        """Refresh the rows and restore the selection without the view jumping along to
        the selected row: Qt scrolls to the current row whenever it is set again."""
        vertical, horizontal = self.verticalScrollBar(), self.horizontalScrollBar()
        positions = vertical.value(), horizontal.value()
        auto_scroll = self.hasAutoScroll()
        self.setAutoScroll(False)
        try:
            yield
        finally:
            self.setAutoScroll(auto_scroll)
            vertical.setValue(positions[0])
            horizontal.setValue(positions[1])

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt override)
        # A click on the selected row or on the empty area below the rows deselects.
        selection = self.selectionModel()
        if (event.button() == Qt.LeftButton and not event.modifiers()
                and selection is not None
                and self.selectionMode() != QAbstractItemView.NoSelection):
            index = self.indexAt(event.position().toPoint())
            if not index.isValid() or selection.isRowSelected(index.row(), index.parent()):
                self.clearSelection()
                self.setCurrentIndex(QModelIndex())
                if index.isValid():
                    # Still a click (e.g. to fold a process group), just no selection.
                    self.clicked.emit(index)
                event.accept()
                return
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802 (Qt override)
        if event.key() == Qt.Key_Escape and self.selectionModel() is not None \
                and self.selectionModel().hasSelection():
            self.clearSelection()
            event.accept()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.ControlModifier:
            delta = _STEP if event.angleDelta().y() > 0 else -_STEP
            self._resize_all_rows(delta)
            event.accept()
            return
        super().wheelEvent(event)

    def _resize_all_rows(self, delta: int) -> None:
        header = self.verticalHeader()
        new_height = max(_MIN_ROW_HEIGHT, min(_MAX_ROW_HEIGHT, header.defaultSectionSize() + delta))
        header.setDefaultSectionSize(new_height)
        model = self.model()
        row_count = model.rowCount() if model is not None else self.rowCount()
        for row in range(row_count):
            self.setRowHeight(row, new_height)
        if self._row_height_callback is not None:
            self._row_height_callback(new_height)


class ResizableRowsTableView(ResizableRowsMixin, QTableView):
    pass


class ResizableRowsTableWidget(ResizableRowsMixin, QTableWidget):
    pass
