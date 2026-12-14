"""Properties for the selected item in the video editor."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QColorDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.editor_project import EditorProject, ProjectValidationError


def _time_field() -> QDoubleSpinBox:
    field = QDoubleSpinBox()
    field.setDecimals(3)
    field.setRange(0, 86400)
    field.setSingleStep(0.1)
    field.setSuffix(" 秒")
    return field


def _volume_field() -> QDoubleSpinBox:
    field = QDoubleSpinBox()
    field.setDecimals(0)
    field.setRange(0, 200)
    field.setSingleStep(10)
    field.setSuffix("%")
    return field


def _edited_value(field: QDoubleSpinBox, original: float, scale: float = 1) -> float:
    value = field.value() / scale
    rounding = 0.5 * 10 ** -field.decimals() / scale
    return original if abs(value - original) <= rounding + 1e-9 else value


class EditorProperties(QWidget):
    """Prepare immutable project edits for the editor's shared undo stack."""

    project_changed = Signal(object, str)
    error = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project = EditorProject()
        self._kind = ""
        self._item_id = ""

        self.title = QLabel("片段属性")
        self.pages = QStackedWidget()
        self.pages.addWidget(QLabel("选择时间轴上的片段或文字以编辑属性。"))

        video = QWidget()
        video_form = QFormLayout(video)
        self.video_in = _time_field()
        self.video_out = _time_field()
        self.video_speed = QDoubleSpinBox()
        self.video_speed.setRange(0.5, 2)
        self.video_speed.setDecimals(2)
        self.video_speed.setSingleStep(0.05)
        self.video_speed.setSuffix("×")
        self.video_volume = _volume_field()
        self.video_dissolve = _time_field()
        video_form.addRow("素材起点", self.video_in)
        video_form.addRow("素材终点", self.video_out)
        video_form.addRow("播放速度", self.video_speed)
        video_form.addRow("原声音量", self.video_volume)
        video_form.addRow("出场溶解", self.video_dissolve)
        self.pages.addWidget(video)
        for field in (
            self.video_in, self.video_out, self.video_speed,
            self.video_volume, self.video_dissolve,
        ):
            field.editingFinished.connect(self._apply_video)

        audio = QWidget()
        audio_form = QFormLayout(audio)
        self.audio_start = _time_field()
        self.audio_in = _time_field()
        self.audio_out = _time_field()
        self.audio_volume = _volume_field()
        audio_form.addRow("成片起点", self.audio_start)
        audio_form.addRow("素材起点", self.audio_in)
        audio_form.addRow("素材终点", self.audio_out)
        audio_form.addRow("混音音量", self.audio_volume)
        self.pages.addWidget(audio)
        for field in (self.audio_start, self.audio_in, self.audio_out, self.audio_volume):
            field.editingFinished.connect(self._apply_audio)

        text = QWidget()
        text_form = QFormLayout(text)
        self.text_value = QPlainTextEdit()
        self.text_value.setMaximumHeight(90)
        self.text_start = _time_field()
        self.text_end = _time_field()
        self.text_x = QDoubleSpinBox()
        self.text_y = QDoubleSpinBox()
        for field in (self.text_x, self.text_y):
            field.setRange(0, 100)
            field.setDecimals(1)
            field.setSuffix("%")
        self.text_size = QSpinBox()
        self.text_size.setRange(1, 512)
        self.text_color = QLineEdit()
        color_button = QPushButton("选择…")
        color_button.clicked.connect(self._choose_color)
        color_row = QWidget()
        color_layout = QHBoxLayout(color_row)
        color_layout.setContentsMargins(0, 0, 0, 0)
        color_layout.addWidget(self.text_color)
        color_layout.addWidget(color_button)
        apply_button = QPushButton("应用文字属性")
        apply_button.clicked.connect(self._apply_text)
        text_form.addRow("文字内容", self.text_value)
        text_form.addRow("显示起点", self.text_start)
        text_form.addRow("显示终点", self.text_end)
        text_form.addRow("水平位置", self.text_x)
        text_form.addRow("垂直位置", self.text_y)
        text_form.addRow("字号", self.text_size)
        text_form.addRow("颜色", color_row)
        text_form.addRow(apply_button)
        self.pages.addWidget(text)

        layout = QVBoxLayout(self)
        layout.addWidget(self.title)
        layout.addWidget(self.pages)
        layout.addStretch(1)

    def set_selection(self, project: EditorProject, kind: str, item_id: str) -> None:
        self._project = project
        if kind == "transition":
            owner = next(
                (clip for clip in project.video_clips
                 if clip.transition_out and clip.transition_out.id == item_id),
                None,
            )
            kind, item_id = ("video", owner.id) if owner else ("", "")
        self._kind, self._item_id = kind, item_id
        if kind == "video":
            try:
                clip = project.get_video_clip(item_id)
            except ProjectValidationError as exc:
                self.error.emit(str(exc))
                self.pages.setCurrentIndex(0)
                return
            source = project.get_media(clip.media_id)
            if source.video_duration is None:
                self.error.emit("所选素材没有视频流。")
                self.pages.setCurrentIndex(0)
                return
            self.title.setText(f"视频片段：{source.path.name}")
            self.video_in.setMaximum(source.video_duration)
            self.video_out.setMaximum(source.video_duration)
            self.video_in.setValue(clip.source_in)
            self.video_out.setValue(clip.source_out)
            self.video_speed.setValue(clip.speed)
            self.video_volume.setValue(clip.volume * 100)
            self.video_dissolve.setValue(
                clip.transition_out.duration if clip.transition_out else 0
            )
            is_last = project.video_clips[-1].id == item_id
            self.video_dissolve.setEnabled(not is_last)
            self.pages.setCurrentIndex(1)
        elif kind == "audio":
            clip = next((item for item in project.audio_clips if item.id == item_id), None)
            if clip is None:
                self.error.emit(f"未找到音频片段：{item_id}")
                self.pages.setCurrentIndex(0)
                return
            source = project.get_media(clip.media_id)
            if source.audio_duration is None:
                self.error.emit("所选素材没有音频流。")
                self.pages.setCurrentIndex(0)
                return
            self.title.setText(f"音频片段：{source.path.name}")
            self.audio_start.setMaximum(project.duration)
            self.audio_in.setMaximum(source.audio_duration)
            self.audio_out.setMaximum(source.audio_duration)
            self.audio_start.setValue(clip.start)
            self.audio_in.setValue(clip.source_in)
            self.audio_out.setValue(clip.source_out)
            self.audio_volume.setValue(clip.volume * 100)
            self.pages.setCurrentIndex(2)
        elif kind == "text":
            overlay = next(
                (item for item in project.text_overlays if item.id == item_id), None
            )
            if overlay is None:
                self.error.emit(f"未找到文字片段：{item_id}")
                self.pages.setCurrentIndex(0)
                return
            self.title.setText("文字片段")
            self.text_value.setPlainText(overlay.text)
            self.text_start.setMaximum(project.duration)
            self.text_end.setMaximum(project.duration)
            self.text_start.setValue(overlay.start)
            self.text_end.setValue(overlay.end)
            self.text_x.setValue(overlay.x * 100)
            self.text_y.setValue(overlay.y * 100)
            self.text_size.setValue(overlay.font_size)
            self.text_color.setText(overlay.color)
            self.pages.setCurrentIndex(3)
        else:
            self.title.setText("片段属性")
            self.pages.setCurrentIndex(0)

    def _emit(self, project: EditorProject, description: str) -> None:
        if project != self._project:
            self.project_changed.emit(project, description)

    def _apply_video(self) -> None:
        if self._kind != "video":
            return
        clip = self._project.get_video_clip(self._item_id)
        try:
            updated = self._project.replace_video_clip(replace(
                clip,
                source_in=_edited_value(self.video_in, clip.source_in),
                source_out=_edited_value(self.video_out, clip.source_out),
                speed=_edited_value(self.video_speed, clip.speed),
                volume=_edited_value(self.video_volume, clip.volume, 100),
            ))
            if updated.video_clips[-1].id != clip.id:
                duration = self.video_dissolve.value()
                updated = updated.set_dissolve(clip.id, duration if duration > 0 else None)
        except ProjectValidationError as exc:
            self.error.emit(str(exc))
            self.set_selection(self._project, self._kind, self._item_id)
            return
        self._emit(updated, "调整视频片段")

    def _apply_audio(self) -> None:
        if self._kind != "audio":
            return
        clip = next(
            (item for item in self._project.audio_clips if item.id == self._item_id), None
        )
        if clip is None:
            self.error.emit(f"未找到音频片段：{self._item_id}")
            return
        try:
            updated = self._project.replace_audio_clip(replace(
                clip,
                start=_edited_value(self.audio_start, clip.start),
                source_in=_edited_value(self.audio_in, clip.source_in),
                source_out=_edited_value(self.audio_out, clip.source_out),
                volume=_edited_value(self.audio_volume, clip.volume, 100),
            ))
        except ProjectValidationError as exc:
            self.error.emit(str(exc))
            self.set_selection(self._project, self._kind, self._item_id)
            return
        self._emit(updated, "调整音频片段")

    def _apply_text(self) -> None:
        if self._kind != "text":
            return
        overlay = next(
            (item for item in self._project.text_overlays if item.id == self._item_id),
            None,
        )
        if overlay is None:
            self.error.emit(f"未找到文字片段：{self._item_id}")
            return
        try:
            updated = self._project.replace_text_overlay(replace(
                overlay,
                text=self.text_value.toPlainText(),
                start=_edited_value(self.text_start, overlay.start),
                end=_edited_value(self.text_end, overlay.end),
                x=_edited_value(self.text_x, overlay.x, 100),
                y=_edited_value(self.text_y, overlay.y, 100),
                font_size=self.text_size.value(),
                color=self.text_color.text().strip(),
            ))
        except ProjectValidationError as exc:
            self.error.emit(str(exc))
            self.set_selection(self._project, self._kind, self._item_id)
            return
        self._emit(updated, "调整文字片段")

    def _choose_color(self) -> None:
        color = QColor(self.text_color.text())
        if not color.isValid():
            self.error.emit("文字颜色必须是有效的 #RRGGBB 值。")
            return
        selected = QColorDialog.getColor(color, self, "文字颜色")
        if selected.isValid():
            self.text_color.setText(selected.name().upper())
            self._apply_text()
