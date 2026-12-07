"""Widgets that give way when the window gets small, instead of making the page scroll."""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QLabel, QStackedWidget


class ElidedLabel(QLabel):
    """One line that ends in "…" when it doesn't fit; the whole text is in the tooltip.
    Up to `keep_chars` characters stay visible, so a title next to a longer subtitle
    keeps its place while the subtitle gives way."""

    def __init__(self, text: str = "", parent=None, keep_chars: int = 1):
        super().__init__(text, parent)
        self._keep_chars = keep_chars

    def minimumSizeHint(self) -> QSize:  # noqa: N802 (Qt override)
        hint = super().minimumSizeHint()
        margins = self.contentsMargins()
        metrics = self.fontMetrics()
        kept = max(metrics.horizontalAdvance("M…"), metrics.averageCharWidth() * self._keep_chars)
        return QSize(min(hint.width(), kept + margins.left() + margins.right()), hint.height())

    def setText(self, text: str) -> None:  # noqa: N802 (Qt override)
        super().setText(text)
        self._update_tooltip()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().resizeEvent(event)
        self._update_tooltip()

    def is_elided(self) -> bool:
        return self.fontMetrics().horizontalAdvance(self.text()) > self.contentsRect().width()

    def _update_tooltip(self) -> None:
        self.setToolTip(self.text() if self.is_elided() else "")

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt override)
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, rect.width())
        painter = QPainter(self)
        self.style().drawItemText(painter, rect, int(self.alignment()), self.palette(),
                                  self.isEnabled(), text, self.foregroundRole())


class WrappingLabel(QLabel):
    """Keeps its text on one line while there is room and wraps it when there isn't.
    A plain word-wrapped QLabel already wraps a 30-character value into two lines."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setWordWrap(True)

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt override)
        margins = self.contentsMargins()
        width = (self.fontMetrics().horizontalAdvance(self.text()) + margins.left()
                 + margins.right() + 2 * self.margin() + 1)
        width = max(width, super().minimumSizeHint().width())
        return QSize(width, self.heightForWidth(width))


class CurrentPageStack(QStackedWidget):
    """Only the page on show decides how small the stack can get. QStackedWidget takes the
    largest page, so a hidden view (the GPU graphs, the memory view) would keep the
    performance page from fitting a small window."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.currentChanged.connect(lambda _index: self.updateGeometry())

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt override)
        page = self.currentWidget()
        return page.sizeHint() if page is not None else super().sizeHint()

    def minimumSizeHint(self) -> QSize:  # noqa: N802 (Qt override)
        page = self.currentWidget()
        if page is None:
            return super().minimumSizeHint()
        # A page's own minimum size (setMinimumHeight) counts as well as its hint.
        hint, own = page.minimumSizeHint(), page.minimumSize()
        return QSize(max(hint.width(), own.width()), max(hint.height(), own.height()))

    # QStackedLayout asks every page here too, so these follow the page on show as well.
    def hasHeightForWidth(self) -> bool:  # noqa: N802 (Qt override)
        page = self.currentWidget()
        return page is not None and page.hasHeightForWidth()

    def heightForWidth(self, width: int) -> int:  # noqa: N802 (Qt override)
        page = self.currentWidget()
        return page.heightForWidth(width) if page is not None else -1
