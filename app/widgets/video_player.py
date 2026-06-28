"""可播放的视频预览组件，含软字幕叠加层。"""
from __future__ import annotations

import bisect

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)


def _format_time(ms: int) -> str:
    """毫秒格式化为 ``mm:ss``。"""
    seconds = max(ms, 0) // 1000
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


class _SubtitleOverlay(QWidget):
    """透明覆盖层，在底部居中显示一行字幕。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 24)
        layout.addStretch(1)

        self.label = QLabel("", self)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setWordWrap(True)
        self.label.setStyleSheet(
            "QLabel { color: white; background-color: rgba(0, 0, 0, 160);"
            " padding: 6px 12px; border-radius: 6px; font-size: 18px; }"
        )
        self.label.setVisible(False)
        layout.addWidget(self.label, 0, Qt.AlignmentFlag.AlignHCenter)

    def show_text(self, text: str) -> None:
        if text:
            self.label.setText(text)
            self.label.setVisible(True)
        else:
            self.label.clear()
            self.label.setVisible(False)


class _VideoSurface(QVideoWidget):
    """承载视频画面的控件，并让字幕覆盖层始终铺满自身。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.overlay = _SubtitleOverlay(self)
        self.overlay.setGeometry(self.rect())

    def resizeEvent(self, event):  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self.overlay.setGeometry(self.rect())


class VideoPlayer(QWidget):
    """带播放控制与软字幕叠加的视频预览组件。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._subs: list[tuple[float, float, str]] = []
        self._sub_starts: list[float] = []
        self._subs_enabled = False
        self._seeking = False

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)

        self.surface = _VideoSurface(self)
        self.surface.setMinimumHeight(300)
        self.player.setVideoOutput(self.surface)

        self.play_btn = QPushButton("播放")
        self.play_btn.setEnabled(False)
        self.play_btn.clicked.connect(self.toggle_play)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderPressed.connect(self._on_slider_pressed)
        self.slider.sliderReleased.connect(self._on_slider_released)

        self.time_label = QLabel("00:00 / 00:00")

        controls = QHBoxLayout()
        controls.addWidget(self.play_btn)
        controls.addWidget(self.slider, 1)
        controls.addWidget(self.time_label)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.surface, 1)
        layout.addLayout(controls)

        self.player.positionChanged.connect(self._on_position_changed)
        self.player.durationChanged.connect(self._on_duration_changed)
        self.player.playbackStateChanged.connect(self._on_state_changed)

    # ---- 对外接口 ----------------------------------------------------
    def load(self, path: str) -> None:
        """加载并准备播放指定视频文件。"""
        self.clear_subtitles()
        self.player.setSource(QUrl.fromLocalFile(path))
        self.play_btn.setEnabled(True)

    def set_subtitles(self, entries: list[tuple[float, float, str]]) -> None:
        """设置字幕条目（已按时间排序）。"""
        self._subs = sorted(entries, key=lambda item: item[0])
        self._sub_starts = [item[0] for item in self._subs]
        self._refresh_subtitle()

    def clear_subtitles(self) -> None:
        self._subs = []
        self._sub_starts = []
        self.surface.overlay.show_text("")

    def set_subtitles_enabled(self, enabled: bool) -> None:
        self._subs_enabled = enabled
        self._refresh_subtitle()

    def has_subtitles(self) -> bool:
        return bool(self._subs)

    # ---- 播放控制 ----------------------------------------------------
    def toggle_play(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def stop(self) -> None:
        self.player.stop()

    # ---- 内部槽 ------------------------------------------------------
    def _on_state_changed(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.play_btn.setText("暂停" if playing else "播放")

    def _on_slider_pressed(self) -> None:
        self._seeking = True

    def _on_slider_released(self) -> None:
        self.player.setPosition(self.slider.value())
        self._seeking = False

    def _on_duration_changed(self, duration: int) -> None:
        self.slider.setRange(0, duration)
        self._update_time_label(self.player.position(), duration)

    def _on_position_changed(self, position: int) -> None:
        if not self._seeking:
            self.slider.setValue(position)
        self._update_time_label(position, self.player.duration())
        self._refresh_subtitle()

    def _update_time_label(self, position: int, duration: int) -> None:
        self.time_label.setText(
            f"{_format_time(position)} / {_format_time(duration)}"
        )

    def _refresh_subtitle(self) -> None:
        if not self._subs_enabled or not self._subs:
            self.surface.overlay.show_text("")
            return
        seconds = self.player.position() / 1000.0
        index = bisect.bisect_right(self._sub_starts, seconds) - 1
        if 0 <= index < len(self._subs):
            start, end, text = self._subs[index]
            if start <= seconds <= end:
                self.surface.overlay.show_text(text)
                return
        self.surface.overlay.show_text("")
