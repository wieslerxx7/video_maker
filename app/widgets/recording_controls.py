"""录制悬浮控制条（仿 Screenpresso）：置顶小工具条，含计时/暂停/停止。"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QWidget,
)


class RecordingControlBar(QWidget):
    """录制时显示的置顶悬浮条：红点 + 计时 + 暂停/继续 + 停止，可拖动。"""

    pause_toggled = Signal(bool)   # True 表示切换到“暂停”
    stop_clicked = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self._paused = False
        self._dot_on = True
        self._drag_offset = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 8, 12, 8)
        layout.setSpacing(10)

        self._dot = QLabel("●")
        self._dot.setStyleSheet("color: #ff3030; font-size: 16px;")
        self._time_label = QLabel("00:00")
        self._time_label.setStyleSheet(
            "color: #ffffff; font-size: 15px; font-weight: bold;"
            " font-family: Consolas, monospace;"
        )
        self._time_label.setMinimumWidth(56)

        self._pause_btn = QPushButton("暂停")
        self._pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pause_btn.clicked.connect(self._toggle_pause)
        self._stop_btn = QPushButton("停止")
        self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stop_btn.clicked.connect(self._emit_stop)
        for btn in (self._pause_btn, self._stop_btn):
            btn.setStyleSheet(
                "QPushButton { color: #ffffff; background: #4a4a4a;"
                " border: none; border-radius: 6px; padding: 5px 14px;"
                " font-size: 13px; }"
                "QPushButton:hover { background: #5c5c5c; }"
                "QPushButton:disabled { color: #9a9a9a; background: #3a3a3a; }"
            )
        self._stop_btn.setStyleSheet(
            self._stop_btn.styleSheet().replace("#4a4a4a", "#b23030")
            .replace("#5c5c5c", "#c94040")
        )

        layout.addWidget(self._dot)
        layout.addWidget(self._time_label)
        layout.addWidget(self._pause_btn)
        layout.addWidget(self._stop_btn)

        self._blink_timer = QTimer(self)
        self._blink_timer.setInterval(600)
        self._blink_timer.timeout.connect(self._blink)
        self._blink_timer.start()

    # ---- 对外接口 ----------------------------------------------------
    def set_elapsed(self, secs: int) -> None:
        minutes, seconds = divmod(max(0, secs), 60)
        self._time_label.setText(f"{minutes:02d}:{seconds:02d}")

    def set_stopping(self) -> None:
        """停止流程开始：禁用按钮并提示正在保存。"""
        self._blink_timer.stop()
        self._dot.setStyleSheet("color: #808080; font-size: 16px;")
        self._pause_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._stop_btn.setText("保存中…")

    def show_at_bottom_center(self) -> None:
        self.adjustSize()
        screen = QGuiApplication.primaryScreen().availableGeometry()
        size = self.sizeHint()
        x = screen.left() + (screen.width() - size.width()) // 2
        y = screen.bottom() - size.height() - 40
        self.move(x, y)
        self.show()
        self.raise_()

    # ---- 内部逻辑 ----------------------------------------------------
    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self._pause_btn.setText("继续" if self._paused else "暂停")
        if self._paused:
            self._blink_timer.stop()
            self._dot.setStyleSheet("color: #ffb020; font-size: 16px;")
        else:
            self._blink_timer.start()
        self.pause_toggled.emit(self._paused)

    def _emit_stop(self) -> None:
        self.stop_clicked.emit()

    def _blink(self) -> None:
        self._dot_on = not self._dot_on
        color = "#ff3030" if self._dot_on else "#5a1010"
        self._dot.setStyleSheet(f"color: {color}; font-size: 16px;")

    # ---- 拖动与外观 --------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor(32, 32, 32, 235))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(self.rect(), 12, 12)
        painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = (
                event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            )

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._drag_offset is not None:
            self.move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._drag_offset = None
