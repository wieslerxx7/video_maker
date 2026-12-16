"""Standalone video editor: media, project, timeline and source preview."""
from __future__ import annotations

from tempfile import TemporaryDirectory
from pathlib import Path

from PySide6.QtCore import QThread, Qt, QUrl, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .core.editor_project import (
    EditorProject,
    ExportPreset,
    MediaProbeError,
    MediaRelinkError,
    MissingMediaError,
    ProjectValidationError,
)
from .core.ffmpeg_utils import FFmpegPaths
from .core.editor_render import EditorRenderError, EditorRenderWorker
from .widgets.editor_properties import EditorProperties
from .widgets.editor_timeline import EditorTimeline
from .widgets.video_player import VideoPlayer

_VIDEO_FILTER = (
    "视频文件 (*.mp4 *.mkv *.mov *.avi *.webm *.flv *.wmv *.m4v);;"
    "所有文件 (*.*)"
)
_AUDIO_FILTER = (
    "音频文件 (*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.wma *.opus);;"
    "所有文件 (*.*)"
)
_PROJECT_FILTER = "剪辑项目 (*.vmproj);;所有文件 (*.*)"


def _time_spin() -> QDoubleSpinBox:
    field = QDoubleSpinBox()
    field.setDecimals(3)
    field.setRange(0, 86400)
    field.setSingleStep(0.1)
    field.setSuffix(" 秒")
    return field


class VideoImportWorker(QThread):
    """Probe selected videos off the UI thread, reporting completed files."""

    current_file = Signal(int, int, str)
    progress = Signal(int)
    completed = Signal(object, str, object, bool)

    def __init__(
        self, project: EditorProject, paths: list[str], ffprobe: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.project = project
        self.paths = paths
        self.ffprobe = ffprobe

    def run(self) -> None:
        updated = self.project
        last_id = ""
        errors: list[tuple[str, str]] = []
        processed = 0
        for index, path in enumerate(self.paths, start=1):
            if self.isInterruptionRequested():
                break
            self.current_file.emit(index, len(self.paths), path)
            try:
                resolved = Path(path).resolve()
                source = next(
                    (item for item in updated.media if item.path == resolved), None
                )
                staged = updated
                if source is None:
                    staged, source = staged.import_media(path, self.ffprobe)
                staged, clip = staged.add_video(source.id)
            except (ValueError, OSError, RuntimeError) as exc:
                errors.append((path, str(exc)))
            else:
                updated, last_id = staged, clip.id
            self.progress.emit(index)
            processed = index
        self.completed.emit(
            updated, last_id, errors,
            self.isInterruptionRequested() and processed < len(self.paths),
        )


class EditorWindow(QMainWindow):
    """Edit a separate project without changing the existing main-window tasks."""

    def __init__(
        self, ffmpeg: FFmpegPaths, initial_video: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._ffmpeg = ffmpeg
        self._project_path: Path | None = None
        self._loaded_path = ""
        self._source_clip_id = ""
        self._render_worker: EditorRenderWorker | None = None
        self._render_kind: str | None = None
        self._pending_preview_dir: TemporaryDirectory | None = None
        self._preview_dir: TemporaryDirectory | None = None
        self._preview_path = ""
        self._preview_project: EditorProject | None = None
        self._showing_preview = False
        self._closing = False
        self._import_worker: VideoImportWorker | None = None
        self._import_result: (
            tuple[EditorProject, str, list[tuple[str, str]], bool] | None
        ) = None
        self._build_ui()
        self._connect()
        self._on_project_changed(self.timeline.project)
        self.timeline.mark_clean()
        self.resize(1240, 820)
        if initial_video:
            self._add_videos([initial_video])

    @property
    def project(self) -> EditorProject:
        return self.timeline.project

    def _build_ui(self) -> None:
        root_widget = QWidget(self)
        root = QVBoxLayout(root_widget)

        file_row = QHBoxLayout()
        self.new_btn = QPushButton("新建项目")
        self.open_btn = QPushButton("打开项目…")
        self.save_btn = QPushButton("保存项目")
        self.save_as_btn = QPushButton("另存为…")
        self.import_video_btn = QPushButton("导入视频…")
        self.import_audio_btn = QPushButton("导入音频…")
        for button in (
            self.new_btn, self.open_btn, self.save_btn, self.save_as_btn,
            self.import_video_btn, self.import_audio_btn,
        ):
            file_row.addWidget(button)
        file_row.addStretch(1)
        root.addLayout(file_row)

        import_row = QHBoxLayout()
        self.import_label = QLabel()
        self.import_progress = QProgressBar()
        self.import_progress.setFormat("已处理 %v / %m 个视频")
        self.import_progress.hide()
        self.cancel_import_btn = QPushButton("取消导入")
        import_row.addWidget(self.import_label)
        import_row.addWidget(self.import_progress, 1)
        import_row.addWidget(self.cancel_import_btn)
        root.addLayout(import_row)

        top = QSplitter(Qt.Orientation.Horizontal)
        assets = QWidget()
        asset_layout = QVBoxLayout(assets)
        asset_layout.addWidget(QLabel("素材库"))
        self.asset_list = QListWidget()
        asset_layout.addWidget(self.asset_list)
        self.add_video_btn = QPushButton("添加为视频片段")
        self.add_audio_btn = QPushButton("添加为音频片段")
        self.remove_media_btn = QPushButton("移除未使用素材")
        asset_layout.addWidget(self.add_video_btn)
        asset_layout.addWidget(self.add_audio_btn)
        asset_layout.addWidget(self.remove_media_btn)
        top.addWidget(assets)

        preview = QWidget()
        preview_layout = QVBoxLayout(preview)
        self.player = VideoPlayer()
        self.player.surface.setStyleSheet("background-color: #121b26;")
        preview_layout.addWidget(self.player, 1)
        self.preview_label = QLabel("选择素材或时间轴片段预览；效果需生成成片预览。")
        preview_layout.addWidget(self.preview_label)
        top.addWidget(preview)
        top.setStretchFactor(0, 1)
        top.setStretchFactor(1, 3)
        root.addWidget(top, 2)

        edit_row = QHBoxLayout()
        self.split_btn = QPushButton("在播放头处分割")
        self.delete_btn = QPushButton("删除选中项")
        self.text_btn = QPushButton("添加文字")
        self.undo_btn = QPushButton("撤销")
        self.redo_btn = QPushButton("重做")
        self.zoom_out_btn = QPushButton("缩小时间轴")
        self.zoom_in_btn = QPushButton("放大时间轴")
        for button in (
            self.split_btn, self.delete_btn, self.text_btn,
            self.undo_btn, self.redo_btn, self.zoom_out_btn, self.zoom_in_btn,
        ):
            edit_row.addWidget(button)
        edit_row.addStretch(1)
        root.addLayout(edit_row)

        middle = QSplitter(Qt.Orientation.Horizontal)
        self.timeline = EditorTimeline(EditorProject())
        self.properties = EditorProperties()
        middle.addWidget(self.timeline)
        middle.addWidget(self.properties)
        middle.setStretchFactor(0, 4)
        middle.setStretchFactor(1, 1)
        root.addWidget(middle, 2)

        settings = QGroupBox("成片设置")
        settings_row = QHBoxLayout(settings)
        self.resolution_combo = QComboBox()
        self.resolution_combo.addItems(["1080p", "720p", "480p"])
        self.fps_combo = QComboBox()
        for fps in (24, 30, 60):
            self.fps_combo.addItem(f"{fps} fps", fps)
        self.orientation_combo = QComboBox()
        self.orientation_combo.addItem("跟随首片横竖方向", "auto")
        self.orientation_combo.addItem("横屏", "landscape")
        self.orientation_combo.addItem("竖屏", "portrait")
        self.fade_in_spin = _time_spin()
        self.fade_out_spin = _time_spin()
        for label, control in (
            ("分辨率", self.resolution_combo),
            ("帧率", self.fps_combo),
            ("方向", self.orientation_combo),
            ("画面淡入", self.fade_in_spin),
            ("画面淡出", self.fade_out_spin),
        ):
            settings_row.addWidget(QLabel(label))
            settings_row.addWidget(control)
        settings_row.addStretch(1)
        root.addWidget(settings)

        render_row = QHBoxLayout()
        self.preview_btn = QPushButton("生成成片预览")
        self.export_btn = QPushButton("导出 MP4…")
        self.cancel_btn = QPushButton("取消渲染")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        render_row.addWidget(self.preview_btn)
        render_row.addWidget(self.export_btn)
        render_row.addWidget(self.cancel_btn)
        render_row.addWidget(self.progress_bar, 1)
        root.addLayout(render_row)

        self.status_label = QLabel("添加视频素材以开始剪辑。")
        root.addWidget(self.status_label)
        self.setCentralWidget(root_widget)

    def _connect(self) -> None:
        self.new_btn.clicked.connect(self._new_project)
        self.open_btn.clicked.connect(self._open_project)
        self.save_btn.clicked.connect(self._save_project)
        self.save_as_btn.clicked.connect(self._save_project_as)
        self.import_video_btn.clicked.connect(self._import_videos)
        self.cancel_import_btn.clicked.connect(self._cancel_video_import)
        self.import_audio_btn.clicked.connect(self._import_audios)
        self.asset_list.currentItemChanged.connect(self._on_asset_selected)
        self.add_video_btn.clicked.connect(self._add_selected_video)
        self.add_audio_btn.clicked.connect(self._add_selected_audio)
        self.remove_media_btn.clicked.connect(self._remove_selected_media)
        self.split_btn.clicked.connect(self.timeline.split_selected)
        self.delete_btn.clicked.connect(self.timeline.delete_selected)
        self.text_btn.clicked.connect(self._add_text)
        self.undo_btn.clicked.connect(self.timeline.undo_stack.undo)
        self.redo_btn.clicked.connect(self.timeline.undo_stack.redo)
        self.zoom_out_btn.clicked.connect(
            lambda: self.timeline.set_zoom(self.timeline.pixels_per_second / 1.25)
        )
        self.zoom_in_btn.clicked.connect(
            lambda: self.timeline.set_zoom(self.timeline.pixels_per_second * 1.25)
        )
        self.timeline.project_changed.connect(self._on_project_changed)
        self.timeline.selection_changed.connect(self._on_selection_changed)
        self.timeline.seek_requested.connect(self._on_seek_requested)
        self.timeline.error.connect(self._show_error)
        self.timeline.edit_warning.connect(self.status_label.setText)
        self.properties.project_changed.connect(self.timeline.apply_project)
        self.properties.error.connect(self._show_error)
        self.timeline.undo_stack.canUndoChanged.connect(self._update_controls)
        self.timeline.undo_stack.canRedoChanged.connect(self._update_controls)
        self.timeline.undo_stack.cleanChanged.connect(self._update_title)
        self.player.player.positionChanged.connect(self._on_player_position)
        for control in (self.resolution_combo, self.fps_combo, self.orientation_combo):
            control.currentIndexChanged.connect(self._change_export_preset)
        self.fade_in_spin.editingFinished.connect(self._change_fades)
        self.fade_out_spin.editingFinished.connect(self._change_fades)
        self.preview_btn.clicked.connect(self._start_preview)
        self.export_btn.clicked.connect(self._start_export)
        self.cancel_btn.clicked.connect(self._cancel_render)

    def _show_error(self, message: str) -> None:
        QMessageBox.warning(self, "剪辑操作失败", message)

    def _selected_media(self):
        current = self.asset_list.currentItem()
        return (
            self.project.get_media(current.data(Qt.ItemDataRole.UserRole))
            if current is not None else None
        )

    def _sync_assets(self) -> None:
        selected = self.asset_list.currentItem()
        previous_id = (
            selected.data(Qt.ItemDataRole.UserRole) if selected else None
        )
        self.asset_list.blockSignals(True)
        self.asset_list.clear()
        for source in self.project.media:
            kind = "视频" if source.has_video else "音频"
            item = QListWidgetItem(
                f"{kind}  {source.path.name}  ({source.duration:.2f} 秒)"
            )
            item.setData(Qt.ItemDataRole.UserRole, source.id)
            item.setToolTip(str(source.path))
            self.asset_list.addItem(item)
            if source.id == previous_id:
                self.asset_list.setCurrentItem(item)
        self.asset_list.blockSignals(False)

    def _sync_settings(self) -> None:
        preset = self.project.export_preset
        for control, value in (
            (self.resolution_combo, preset.resolution),
            (self.fps_combo, preset.fps),
            (self.orientation_combo, preset.orientation),
        ):
            control.blockSignals(True)
            index = (
                control.findText(value) if control is self.resolution_combo
                else control.findData(value)
            )
            control.setCurrentIndex(index)
            control.blockSignals(False)
        self.fade_in_spin.setValue(self.project.fade_in)
        self.fade_out_spin.setValue(self.project.fade_out)

    def _update_title(self, *_args) -> None:
        suffix = f" — {self._project_path.name}" if self._project_path else ""
        dirty = " *" if not self.timeline.undo_stack.isClean() else ""
        self.setWindowTitle(f"视频剪辑{suffix}{dirty}")

    def _update_controls(self, *_args) -> None:
        busy = self._render_worker is not None or self._import_worker is not None
        media = self._selected_media()
        self.add_video_btn.setEnabled(not busy and media is not None and media.has_video)
        self.add_audio_btn.setEnabled(
            not busy and media is not None and media.has_audio
            and bool(self.project.video_clips)
        )
        self.remove_media_btn.setEnabled(not busy and media is not None)
        self.split_btn.setEnabled(not busy and bool(self.project.video_clips))
        self.delete_btn.setEnabled(
            not busy and self.timeline.selected_item is not None
        )
        self.text_btn.setEnabled(not busy and bool(self.project.video_clips))
        self.undo_btn.setEnabled(not busy and self.timeline.undo_stack.canUndo())
        self.redo_btn.setEnabled(not busy and self.timeline.undo_stack.canRedo())
        for control in (
            self.new_btn, self.open_btn, self.save_btn, self.save_as_btn,
            self.import_video_btn, self.import_audio_btn, self.asset_list,
            self.resolution_combo, self.fps_combo, self.orientation_combo,
            self.fade_in_spin, self.fade_out_spin, self.timeline, self.properties,
        ):
            control.setEnabled(not busy)
        has_video = bool(self.project.video_clips)
        self.preview_btn.setEnabled(not busy and has_video)
        self.export_btn.setEnabled(not busy and has_video)
        self.cancel_btn.setEnabled(self._render_worker is not None)
        self.cancel_import_btn.setEnabled(
            self._import_worker is not None
            and not self._import_worker.isInterruptionRequested()
        )
        self.preview_btn.setText(
            "播放成片预览" if self._preview_project == self.project and self._preview_path
            else "生成成片预览"
        )

    def _on_project_changed(self, project: EditorProject) -> None:
        if self._preview_project is not None and self._preview_project != project:
            self._clear_preview()
        self._sync_assets()
        self._sync_settings()
        selected = self.timeline.selected_item or ("", "")
        self.properties.set_selection(project, *selected)
        if selected[0] == "video" and not self._showing_preview:
            self._on_selection_changed(*selected)
        self._update_controls()
        self._update_title()
        self.status_label.setText(f"成片时长：{project.duration:.3f} 秒")

    def _on_selection_changed(self, kind: str, item_id: str) -> None:
        self.properties.set_selection(self.project, kind, item_id)
        self._update_controls()
        if kind == "video":
            clip = self.project.get_video_clip(item_id)
            self._load_source(clip.media_id, clip.id, clip.source_in)
        elif kind == "audio":
            clip = next(
                (clip for clip in self.project.audio_clips if clip.id == item_id),
                None,
            )
            if clip:
                self._load_source(clip.media_id, "", clip.source_in)

    def _load_source(
        self, media_id: str, clip_id: str = "", source_time: float = 0,
    ) -> None:
        source = self.project.get_media(media_id)
        if not source.path.is_file():
            self._show_error(f"素材已丢失，请重新打开项目并定位：\n{source.path}")
            return
        path = str(source.path)
        self._showing_preview = False
        if path != self._loaded_path:
            self.player.load(path)
            self._loaded_path = path
        self._source_clip_id = clip_id
        self.player.player.setPosition(round(source_time * 1000))
        self.preview_label.setText(
            f"源片段预览：{source.path.name}（完整效果请生成成片预览）"
        )

    def _on_asset_selected(self, current: QListWidgetItem | None, _previous) -> None:
        self._update_controls()
        if current is not None:
            self._load_source(current.data(Qt.ItemDataRole.UserRole))

    def _on_seek_requested(self, seconds: float) -> None:
        if not self.project.video_clips:
            return
        for clip, placement in zip(
            self.project.video_clips, self.project.video_placements
        ):
            if placement.start <= seconds < placement.end:
                source_time = clip.source_in + (
                    seconds - placement.start
                ) * clip.speed
                self._load_source(clip.media_id, clip.id, source_time)
                return

    def _on_player_position(self, position: int) -> None:
        if self._showing_preview:
            self.timeline.set_playhead(position / 1000)
            return
        if not self._source_clip_id:
            return
        clip = next(
            (clip for clip in self.project.video_clips
             if clip.id == self._source_clip_id), None
        )
        if clip is None:
            self._source_clip_id = ""
            return
        if position >= round(clip.source_out * 1000):
            self.player.player.pause()
        placement = next(
            item for item in self.project.video_placements if item.clip_id == clip.id
        )
        seconds = placement.start + (
            position / 1000 - clip.source_in
        ) / clip.speed
        self.timeline.set_playhead(seconds)

    def _import_videos(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "导入视频素材", "", _VIDEO_FILTER
        )
        self._add_videos(paths)

    def _add_videos(self, paths: list[str]) -> None:
        if not paths:
            return
        if self._import_worker is not None or self._render_worker is not None:
            self.status_label.setText("请等待当前任务结束后再导入视频。")
            return
        worker = VideoImportWorker(self.project, paths, self._ffmpeg.ffprobe, self)
        worker.current_file.connect(self._on_video_import_file)
        worker.progress.connect(self._on_video_import_progress)
        worker.completed.connect(self._on_video_import_result)
        worker.finished.connect(self._on_video_import_finished)
        self._import_worker = worker
        self._import_result = None
        self.import_progress.setRange(0, len(paths) if len(paths) > 1 else 0)
        self.import_progress.setFormat("已处理 %v / %m 个视频")
        self.import_progress.setValue(0)
        self.import_progress.show()
        self.import_label.setText(f"准备导入 {len(paths)} 个视频…")
        self.status_label.setText("正在读取视频信息…")
        self._update_controls()
        worker.start()

    def _on_video_import_file(self, index: int, total: int, path: str) -> None:
        self.import_label.setText(
            f"正在导入 {index}/{total}：{Path(path).name}"
        )
        self.import_label.setToolTip(path)
        self.status_label.setText(f"正在分析视频 {index}/{total}：{Path(path).name}")

    def _on_video_import_progress(self, completed: int) -> None:
        if self.import_progress.maximum() == 0:
            self.import_progress.setRange(0, 1)
        self.import_progress.setValue(completed)

    def _on_video_import_result(
        self, updated: EditorProject, last_id: str,
        errors: list[tuple[str, str]], cancelled: bool,
    ) -> None:
        self._import_result = (updated, last_id, errors, cancelled)

    def _on_video_import_finished(self) -> None:
        worker = self._import_worker
        self._import_worker = None
        if worker is not None:
            worker.deleteLater()
        result = self._import_result
        self._import_result = None
        self._update_controls()
        if result is None:
            self._show_error("视频导入任务未返回结果，项目未被修改。")
            return
        updated, last_id, errors, cancelled = result
        imported = len(updated.video_clips) - len(self.project.video_clips)
        if updated != self.project and self.timeline.apply_project(
            updated, "导入视频素材"
        ):
            self.timeline.select_item("video", last_id)
        summary = f"已导入 {imported} 个视频"
        if errors:
            summary += f"，失败 {len(errors)} 个"
        if cancelled:
            summary += "，已取消剩余文件"
        self.import_label.setText(summary)
        self.import_label.setToolTip("")
        self.status_label.setText(summary)
        if errors:
            details = "\n\n".join(f"{path}：\n{message}" for path, message in errors)
            QMessageBox.warning(self, "部分视频导入失败", details)

    def _cancel_video_import(self) -> None:
        if self._import_worker is not None:
            self._import_worker.requestInterruption()
            self.cancel_import_btn.setEnabled(False)
            self.status_label.setText("正在取消导入，当前文件探测结束后停止…")

    def _import_audios(self) -> None:
        if not self.project.video_clips:
            self._show_error("请先在时间轴上添加视频。")
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self, "导入背景音乐或配音", "", _AUDIO_FILTER
        )
        updated = self.project
        last_id = ""
        for path in paths:
            try:
                source = next(
                    (item for item in updated.media if item.path == Path(path).resolve()),
                    None,
                )
                staged = updated
                if source is None:
                    staged, source = staged.import_media(path, self._ffmpeg.ffprobe)
                result = self._add_audio_from(staged, source.id)
                if result is None:
                    continue
                updated, last_id = result
            except (ProjectValidationError, MissingMediaError, MediaProbeError) as exc:
                self._show_error(f"无法导入音频 {path}：\n{exc}")
        if updated != self.project and self.timeline.apply_project(updated, "导入音频素材"):
            self.timeline.select_item("audio", last_id)

    def _add_audio_from(
        self, project: EditorProject, media_id: str,
    ) -> tuple[EditorProject, str] | None:
        source = project.get_media(media_id)
        if source.audio_duration is None:
            raise ProjectValidationError(f"{source.path.name} 没有音频流")
        start = self.timeline.playhead
        available = project.duration - start
        if available <= 0:
            raise ProjectValidationError("播放头已位于成片末尾，请先移动到更早位置。")
        source_out = source.audio_duration
        if source_out > available:
            answer = QMessageBox.question(
                self, "音频长于成片",
                f"{source.path.name} 长于成片剩余的 {available:.3f} 秒。\n"
                "是否只截取音频开头至成片结束？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return None
            source_out = available
        updated, clip = project.add_audio(
            source.id, start=start, source_out=source_out
        )
        return updated, clip.id

    def _add_selected_video(self) -> None:
        media = self._selected_media()
        if media is None or not media.has_video:
            self._show_error("请先从素材库选择视频。")
            return
        try:
            updated, clip = self.project.add_video(media.id)
        except ProjectValidationError as exc:
            self._show_error(str(exc))
            return
        if self.timeline.apply_project(updated, "添加视频片段"):
            self.timeline.select_item("video", clip.id)

    def _add_selected_audio(self) -> None:
        media = self._selected_media()
        if media is None or not media.has_audio:
            self._show_error("请先从素材库选择音频。")
            return
        try:
            result = self._add_audio_from(self.project, media.id)
        except ProjectValidationError as exc:
            self._show_error(str(exc))
            return
        if result is not None:
            updated, clip_id = result
            if self.timeline.apply_project(updated, "添加音频片段"):
                self.timeline.select_item("audio", clip_id)

    def _remove_selected_media(self) -> None:
        media = self._selected_media()
        if media is None:
            return
        try:
            updated = self.project.remove_media(media.id)
        except ProjectValidationError as exc:
            self._show_error(str(exc))
            return
        self.timeline.apply_project(updated, "移除素材")

    def _add_text(self) -> None:
        if not self.project.video_clips:
            self._show_error("请先在时间轴上添加视频。")
            return
        text, accepted = QInputDialog.getMultiLineText(
            self, "添加标题或字幕", "文字内容："
        )
        if not accepted:
            return
        start = self.timeline.playhead
        if start >= self.project.duration:
            self._show_error("播放头已位于成片末尾，请先移动到更早位置。")
            return
        try:
            updated, overlay = self.project.add_text(
                text, start=start, end=min(start + 2, self.project.duration)
            )
        except ProjectValidationError as exc:
            self._show_error(str(exc))
            return
        if self.timeline.apply_project(updated, "添加文字片段"):
            self.timeline.select_item("text", overlay.id)

    def _change_export_preset(self, _index: int) -> None:
        try:
            updated = self.project.set_export_preset(ExportPreset(
                resolution=self.resolution_combo.currentText(),
                fps=self.fps_combo.currentData(),
                orientation=self.orientation_combo.currentData(),
            ))
        except ProjectValidationError as exc:
            self._show_error(str(exc))
            self._sync_settings()
            return
        self.timeline.apply_project(updated, "调整导出格式")

    def _change_fades(self) -> None:
        try:
            updated = self.project.set_fades(
                fade_in=self.fade_in_spin.value(),
                fade_out=self.fade_out_spin.value(),
            )
        except ProjectValidationError as exc:
            self._show_error(str(exc))
            self._sync_settings()
            return
        self.timeline.apply_project(updated, "调整画面淡入淡出")

    def _clear_preview(self) -> None:
        self._preview_project = None
        self._preview_path = ""
        if self._showing_preview:
            self._showing_preview = False
            self.player.stop()
            self.player.player.setSource(QUrl())
            self._loaded_path = ""
            self._source_clip_id = ""
        if self._preview_dir is not None:
            try:
                self._preview_dir.cleanup()
            except OSError as exc:
                self._show_error(f"无法清理成片预览临时文件：{exc}")
            else:
                self._preview_dir = None
        self.preview_label.setText("预览已失效；请重新生成以查看当前编辑效果。")
        self._update_controls()

    def _cleanup_pending_preview(self) -> None:
        if self._pending_preview_dir is not None:
            try:
                self._pending_preview_dir.cleanup()
            except OSError as exc:
                self._show_error(f"无法清理渲染临时文件：{exc}")
            else:
                self._pending_preview_dir = None

    def _load_preview(self) -> None:
        if not self._preview_path or not Path(self._preview_path).is_file():
            self._show_error("成片预览文件已不可用，请重新生成。")
            self._clear_preview()
            return
        self.player.stop()
        self._showing_preview = True
        self._source_clip_id = ""
        self.player.load(self._preview_path)
        self._loaded_path = self._preview_path
        self.player.player.setPosition(0)
        self.timeline.set_playhead(0)
        self.preview_label.setText("成片预览：包含转场、混音与文字。")
        self._update_controls()

    def _start_preview(self) -> None:
        if self._preview_project == self.project and self._preview_path:
            self._load_preview()
            return
        self._start_render(preview=True)

    def _start_export(self) -> None:
        self._start_render(preview=False)

    def _start_render(self, *, preview: bool) -> None:
        if self._render_worker is not None or self._import_worker is not None:
            return
        if not self.project.video_clips:
            self._show_error("请先在时间轴上添加视频。")
            return
        try:
            self.project.validate()
        except (ProjectValidationError, MissingMediaError) as exc:
            self._show_error(f"项目尚不可导出：\n{exc}")
            return
        if preview:
            self._clear_preview()
            try:
                self._pending_preview_dir = TemporaryDirectory(
                    prefix="video_maker_preview_"
                )
            except OSError as exc:
                self._show_error(f"无法创建预览临时目录：{exc}")
                return
            path = str(Path(self._pending_preview_dir.name) / "preview.mp4")
        else:
            suggestion = (
                self._project_path.with_suffix(".mp4") if self._project_path
                else Path.home() / "剪辑成片.mp4"
            )
            path, _ = QFileDialog.getSaveFileName(
                self, "导出 MP4", str(suggestion), "MP4 视频 (*.mp4)"
            )
            if not path:
                return
            output = Path(path)
            if output.suffix.lower() != ".mp4":
                self._show_error("导出文件必须使用 .mp4 后缀。")
                return
            if output.exists():
                self._show_error("导出文件已存在，请另选文件名；原文件不会被覆盖。")
                return
        try:
            worker = EditorRenderWorker(
                self.project, self._ffmpeg.ffmpeg, path, preview=preview,
                parent=self,
            )
        except (EditorRenderError, OSError) as exc:
            self._cleanup_pending_preview()
            self._show_error(f"无法启动剪辑渲染：\n{exc}")
            return
        worker.progress.connect(self.progress_bar.setValue)
        worker.status.connect(self.status_label.setText)
        worker.finished_ok.connect(self._on_render_ok)
        worker.failed.connect(self._on_render_failed)
        worker.cancelled.connect(self._on_render_cancelled)
        worker.finished.connect(self._on_render_finished)
        self._render_worker = worker
        self._render_kind = "preview" if preview else "export"
        self.progress_bar.setValue(0)
        self.status_label.setText("正在生成成片预览…" if preview else "正在导出 MP4…")
        self._update_controls()
        worker.start()

    def _cancel_render(self) -> None:
        if self._render_worker is not None:
            self._render_worker.cancel()
            self.cancel_btn.setEnabled(False)
            self.status_label.setText("正在取消渲染…")

    def _on_render_ok(self, output_path: str) -> None:
        if self._render_kind == "preview":
            self._preview_dir = self._pending_preview_dir
            self._pending_preview_dir = None
            self._preview_project = self.project
            self._preview_path = output_path
            if not self._closing:
                self._load_preview()
        elif not self._closing:
            self.status_label.setText(f"导出完成：{output_path}")
            QMessageBox.information(self, "导出完成", f"视频已保存：\n{output_path}")

    def _on_render_failed(self, message: str) -> None:
        self._cleanup_pending_preview()
        if not self._closing:
            self.status_label.setText("渲染失败")
            QMessageBox.critical(self, "剪辑渲染失败", message)

    def _on_render_cancelled(self) -> None:
        self._cleanup_pending_preview()
        self.status_label.setText("已取消渲染")

    def _on_render_finished(self) -> None:
        self._render_worker = None
        self._render_kind = None
        self._update_controls()

    def _confirm_save_changes(self) -> bool:
        if self.timeline.undo_stack.isClean():
            return True
        answer = QMessageBox.question(
            self, "保存剪辑项目？", "当前项目有未保存的编辑。是否先保存？",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Save:
            return self._save_project()
        return answer == QMessageBox.StandardButton.Discard

    def _new_project(self) -> None:
        if not self._confirm_save_changes():
            return
        self.player.stop()
        self._loaded_path = ""
        self._source_clip_id = ""
        self._project_path = None
        self.timeline.set_project(EditorProject())
        self.preview_label.setText("选择素材或时间轴片段预览；效果需生成成片预览。")
        self._update_title()

    def _open_project(self) -> None:
        if not self._confirm_save_changes():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "打开剪辑项目", "", _PROJECT_FILTER
        )
        if not path:
            return
        try:
            project = EditorProject.load(
                path, self._ffmpeg.ffprobe, allow_missing_media=True
            )
            for media_id, missing_path in project.missing_media.items():
                replacement, _ = QFileDialog.getOpenFileName(
                    self, f"重新定位素材：{missing_path.name}",
                    str(missing_path.parent), "媒体文件 (*.*)",
                )
                if not replacement:
                    self.status_label.setText("项目打开已取消；原项目未更改。")
                    return
                project = project.relink_media(
                    media_id, replacement, self._ffmpeg.ffprobe
                )
            project.validate()
        except (
            OSError, ProjectValidationError, MissingMediaError, MediaRelinkError
        ) as exc:
            self._show_error(f"无法打开项目：\n{exc}")
            return
        self.player.stop()
        self._loaded_path = ""
        self._source_clip_id = ""
        self._project_path = Path(path)
        self.timeline.set_project(project)
        self.preview_label.setText("选择素材或时间轴片段预览；效果需生成成片预览。")
        self._update_title()

    def _save_project(self) -> bool:
        if self._project_path is None:
            return self._save_project_as()
        try:
            self.project.save(self._project_path)
        except (OSError, ProjectValidationError, MissingMediaError) as exc:
            self._show_error(f"保存项目失败：\n{exc}")
            return False
        self.timeline.mark_clean()
        self.status_label.setText(f"项目已保存：{self._project_path}")
        return True

    def _save_project_as(self) -> bool:
        suggestion = str(
            self._project_path or Path.home() / "未命名.vmproj"
        )
        path, _ = QFileDialog.getSaveFileName(
            self, "保存剪辑项目", suggestion, _PROJECT_FILTER
        )
        if not path:
            return False
        destination = Path(path)
        if destination.suffix.lower() != ".vmproj":
            destination = destination.with_name(destination.name + ".vmproj")
        if any(source.path == destination.resolve() for source in self.project.media):
            self._show_error("不能用项目文件覆盖视频或音频素材。")
            return False
        previous = self._project_path
        self._project_path = destination
        if not self._save_project():
            self._project_path = previous
            return False
        return True

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._import_worker is not None:
            QMessageBox.information(
                self, "正在导入视频",
                "请先等待导入结束，或点击「取消导入」。"
                "取消会在当前文件探测结束后生效。",
            )
            event.ignore()
            return
        if self._render_worker is not None and self._render_worker.isRunning():
            answer = QMessageBox.question(
                self, "取消渲染？", "正在渲染，关闭剪辑窗口将取消当前任务。确定关闭吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._render_worker.cancel()
            if not self._render_worker.wait(8000):
                QMessageBox.warning(
                    self, "无法关闭", "渲染进程尚未退出，请稍后再试。"
                )
                event.ignore()
                return
        if not self._confirm_save_changes():
            event.ignore()
            return
        self._closing = True
        self._cleanup_pending_preview()
        self._clear_preview()
        self.player.stop()
        super().closeEvent(event)
