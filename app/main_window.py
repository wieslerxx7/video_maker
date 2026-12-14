"""应用主窗口：整合文件选择、预览、转码与字幕识别。"""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .core.config import AppConfig
from .core.ffmpeg_utils import FFmpegPaths, detect_ffmpeg, get_video_duration
from .core.recorder import (
    RECORD_FORMATS,
    RecordWorker,
    get_window_rect,
    list_dshow_devices,
    list_wasapi_loopback_devices,
    list_windows,
)
from .core.subtitle import SubtitleWorker, parse_srt
from .core.transcode import (
    FORMAT_PRESETS,
    QUALITY_PRESETS,
    RESOLUTION_PRESETS,
    TranscodeWorker,
)
from .settings_dialog import SettingsDialog
from .widgets.countdown_overlay import CountdownOverlay
from .widgets.recording_border import RecordingBorder
from .widgets.recording_controls import RecordingControlBar
from .widgets.region_selector import RegionSelector
from .widgets.video_player import VideoPlayer

_VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv", ".m4v")
_AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma", ".opus")
_MEDIA_FILTER = (
    "媒体文件 (*.mp4 *.mkv *.mov *.avi *.webm *.flv *.wmv *.m4v "
    "*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.wma *.opus);;"
    "视频文件 (*.mp4 *.mkv *.mov *.avi *.webm *.flv *.wmv *.m4v);;"
    "音频文件 (*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.wma *.opus);;"
    "所有文件 (*.*)"
)


class MainWindow(QMainWindow):
    """视频处理工具主窗口。"""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("视频处理工具")

        self._config = AppConfig.load()
        self._ffmpeg: FFmpegPaths | None = detect_ffmpeg(self._config.ffmpeg_dir)
        self._input_path: str = ""
        self._duration: float = 0.0
        self._has_video = False
        self._is_audio = False
        self._mode: str | None = None  # None/transcode/subtitle/recording
        self._transcode_worker: TranscodeWorker | None = None
        self._subtitle_worker: SubtitleWorker | None = None
        self._record_worker: RecordWorker | None = None
        self._region: tuple[int, int, int, int] | None = None
        self._region_selector: RegionSelector | None = None
        self._has_sys_audio = False
        self._has_mic = False
        self._record_bar: RecordingControlBar | None = None
        self._record_border: RecordingBorder | None = None
        self._countdown: CountdownOverlay | None = None
        self._pending_record: dict | None = None
        self._record_minimized = False
        self._editor_window = None

        self._build_ui()
        self._update_controls()
        self._refresh_ready_status()
        self._on_record_mode_changed()
        QTimer.singleShot(0, self._warn_if_no_ffmpeg)
        QTimer.singleShot(0, self._populate_audio_devices)

    # ---- UI 构建 -----------------------------------------------------
    def _build_ui(self) -> None:
        central = QWidget(self)
        root = QVBoxLayout(central)

        # 文件选择行
        file_row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setReadOnly(True)
        self.path_edit.setPlaceholderText("尚未选择视频或音频文件")
        self.browse_btn = QPushButton("浏览…")
        self.browse_btn.clicked.connect(self._on_browse)
        file_row.addWidget(QLabel("媒体文件："))
        file_row.addWidget(self.path_edit, 1)
        file_row.addWidget(self.browse_btn)
        root.addLayout(file_row)

        # 视频预览
        self.player = VideoPlayer()
        root.addWidget(self.player, 1)

        # 转码设置
        transcode_group = QGroupBox("转码设置")
        transcode_row = QHBoxLayout(transcode_group)
        self.format_combo = QComboBox()
        self.format_combo.addItems(list(FORMAT_PRESETS.keys()))
        self.res_combo = QComboBox()
        self.res_combo.addItems(list(RESOLUTION_PRESETS.keys()))
        self.quality_combo = QComboBox()
        self.quality_combo.addItems(list(QUALITY_PRESETS.keys()))
        self.quality_combo.setCurrentText("中")
        transcode_row.addWidget(QLabel("输出格式"))
        transcode_row.addWidget(self.format_combo)
        transcode_row.addWidget(QLabel("分辨率"))
        transcode_row.addWidget(self.res_combo)
        transcode_row.addWidget(QLabel("质量"))
        transcode_row.addWidget(self.quality_combo)
        transcode_row.addStretch(1)
        self.transcode_btn = QPushButton("开始转码")
        self.transcode_btn.clicked.connect(self._on_transcode_clicked)
        transcode_row.addWidget(self.transcode_btn)
        root.addWidget(transcode_group)

        # 字幕
        subtitle_group = QGroupBox("字幕")
        subtitle_row = QHBoxLayout(subtitle_group)
        self.gen_sub_btn = QPushButton("生成字幕（语音识别）")
        self.gen_sub_btn.clicked.connect(self._on_subtitle_clicked)
        self.show_sub_check = QCheckBox("在预览中显示字幕")
        self.show_sub_check.toggled.connect(self.player.set_subtitles_enabled)
        subtitle_row.addWidget(self.gen_sub_btn)
        subtitle_row.addWidget(self.show_sub_check)
        subtitle_row.addStretch(1)
        root.addWidget(subtitle_group)

        # 屏幕录制
        record_group = QGroupBox("屏幕录制")
        record_outer = QVBoxLayout(record_group)

        mode_row = QHBoxLayout()
        self.record_mode_combo = QComboBox()
        self.record_mode_combo.addItem("全屏", "fullscreen")
        self.record_mode_combo.addItem("选定区域", "region")
        self.record_mode_combo.addItem("特定应用窗口", "window")
        self.record_mode_combo.currentIndexChanged.connect(self._on_record_mode_changed)
        self.select_region_btn = QPushButton("选择区域…")
        self.select_region_btn.clicked.connect(self._on_select_region)
        self.region_label = QLabel("未选择")
        self.window_combo = QComboBox()
        self.window_combo.setMinimumWidth(160)
        self.refresh_windows_btn = QPushButton("刷新")
        self.refresh_windows_btn.clicked.connect(self._refresh_windows)
        mode_row.addWidget(QLabel("模式"))
        mode_row.addWidget(self.record_mode_combo)
        mode_row.addWidget(self.select_region_btn)
        mode_row.addWidget(self.region_label)
        mode_row.addWidget(self.window_combo, 1)
        mode_row.addWidget(self.refresh_windows_btn)
        mode_row.addStretch(1)
        record_outer.addLayout(mode_row)

        audio_row = QHBoxLayout()
        self.sys_audio_check = QCheckBox("系统声音")
        self.sys_audio_check.toggled.connect(self._update_controls)
        self.mic_check = QCheckBox("麦克风")
        self.mic_combo = QComboBox()
        self.mic_combo.setMinimumWidth(160)
        self.mic_check.toggled.connect(self._update_controls)
        audio_row.addWidget(self.sys_audio_check)
        audio_row.addWidget(self.mic_check)
        audio_row.addWidget(self.mic_combo, 1)
        record_outer.addLayout(audio_row)

        param_row = QHBoxLayout()
        self.fps_spin = QSpinBox()
        self.fps_spin.setRange(1, 60)
        self.fps_spin.setValue(30)
        self.record_format_combo = QComboBox()
        self.record_format_combo.addItems(list(RECORD_FORMATS.keys()))
        self.cursor_check = QCheckBox("录制鼠标")
        self.cursor_check.setChecked(True)
        self.record_time_label = QLabel("00:00")
        self.record_btn = QPushButton("开始录制")
        self.record_btn.clicked.connect(self._on_record_clicked)
        param_row.addWidget(QLabel("帧率"))
        param_row.addWidget(self.fps_spin)
        param_row.addWidget(QLabel("格式"))
        param_row.addWidget(self.record_format_combo)
        param_row.addWidget(self.cursor_check)
        param_row.addStretch(1)
        param_row.addWidget(self.record_time_label)
        param_row.addWidget(self.record_btn)
        record_outer.addLayout(param_row)

        root.addWidget(record_group)

        # 操作行
        action_row = QHBoxLayout()
        self.settings_btn = QPushButton("设置…")
        self.settings_btn.clicked.connect(self._on_settings)
        self.about_btn = QPushButton("关于与许可")
        self.about_btn.clicked.connect(self._on_about)
        self.editor_btn = QPushButton("视频剪辑…")
        self.editor_btn.clicked.connect(self._open_editor)
        action_row.addWidget(self.editor_btn)
        action_row.addWidget(self.settings_btn)
        action_row.addWidget(self.about_btn)
        action_row.addStretch(1)
        root.addLayout(action_row)

        # 进度与状态
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        root.addWidget(self.progress_bar)

        self.status_label = QLabel("")
        root.addWidget(self.status_label)

        self.setCentralWidget(central)

    # ---- 状态管理 ----------------------------------------------------
    def _update_controls(self) -> None:
        busy = self._mode is not None
        ffmpeg_ok = self._ffmpeg is not None

        self.browse_btn.setEnabled(not busy)
        self.format_combo.setEnabled(not busy)
        self.res_combo.setEnabled(not busy)
        self.quality_combo.setEnabled(not busy)
        self.settings_btn.setEnabled(not busy)
        self.editor_btn.setEnabled(ffmpeg_ok and not busy)

        if self._mode == "transcode":
            self.transcode_btn.setText("取消转码")
            self.transcode_btn.setEnabled(True)
        else:
            self.transcode_btn.setText("开始转码")
            self.transcode_btn.setEnabled(self._has_video and ffmpeg_ok and not busy)

        if self._mode == "subtitle":
            self.gen_sub_btn.setText("取消识别")
            self.gen_sub_btn.setEnabled(True)
        else:
            self.gen_sub_btn.setText("生成字幕（语音识别）")
            # 视频或音频均可生成字幕
            has_input = bool(self._input_path)
            self.gen_sub_btn.setEnabled(has_input and ffmpeg_ok and not busy)

        self.show_sub_check.setEnabled(self.player.has_subtitles())

        # 录制控件
        can_edit = not busy
        self.record_mode_combo.setEnabled(can_edit)
        self.select_region_btn.setEnabled(can_edit)
        self.window_combo.setEnabled(can_edit)
        self.refresh_windows_btn.setEnabled(can_edit)
        self.sys_audio_check.setEnabled(can_edit and self._has_sys_audio)
        self.mic_check.setEnabled(can_edit and self._has_mic)
        self.mic_combo.setEnabled(
            can_edit and self._has_mic and self.mic_check.isChecked()
        )
        self.fps_spin.setEnabled(can_edit)
        self.record_format_combo.setEnabled(can_edit)
        self.cursor_check.setEnabled(can_edit)
        if self._mode == "recording":
            self.record_btn.setText("停止录制")
            self.record_btn.setEnabled(True)
        else:
            self.record_btn.setText("开始录制")
            self.record_btn.setEnabled(ffmpeg_ok and not busy)

    def _refresh_ready_status(self) -> None:
        if self._ffmpeg is None:
            self.status_label.setText("未检测到 FFmpeg，请安装或在设置中指定目录。")
        elif getattr(sys, "frozen", False) and self._config.engine != "api":
            self.status_label.setText("就绪；字幕识别需在「设置」中配置 API 端点。")
        else:
            self.status_label.setText("就绪")

    def _warn_if_no_ffmpeg(self) -> None:
        if self._ffmpeg is not None:
            return
        QMessageBox.warning(
            self,
            "未检测到 FFmpeg",
            "本工具依赖 FFmpeg 进行转码与音频抽取，但未在系统中找到。\n\n"
            "请任选一种方式安装：\n"
            "  • winget install Gyan.FFmpeg\n"
            "  • choco install ffmpeg\n"
            "  • 从 ffmpeg.org 下载并将其 bin 目录加入 PATH\n\n"
            "或在「设置」中手动指定 FFmpeg 所在目录。",
        )

    # ---- 文件选择 ----------------------------------------------------
    def _on_browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择视频或音频文件", "", _MEDIA_FILTER
        )
        if not path:
            return
        self._input_path = path
        self._is_audio = Path(path).suffix.lower() in _AUDIO_EXTS
        self._has_video = not self._is_audio
        self.path_edit.setText(path)
        self.player.load(path)
        self.show_sub_check.setChecked(False)
        self.player.clear_subtitles()
        self._duration = (
            get_video_duration(self._ffmpeg.ffprobe, path) if self._ffmpeg else 0.0
        )
        self._refresh_ready_status()
        self._update_controls()

    # ---- 转码 --------------------------------------------------------
    def _on_transcode_clicked(self) -> None:
        if self._mode == "transcode":
            if self._transcode_worker:
                self._transcode_worker.cancel()
            return
        self._start_transcode()

    def _start_transcode(self) -> None:
        if not self._ffmpeg or not self._input_path:
            return
        fmt_key = self.format_combo.currentText()
        suffix = FORMAT_PRESETS[fmt_key][0]
        src = Path(self._input_path)
        default_out = str(src.with_name(f"{src.stem}_transcoded{suffix}"))
        out_path, _ = QFileDialog.getSaveFileName(
            self, "保存转码结果", default_out, f"视频文件 (*{suffix});;所有文件 (*.*)"
        )
        if not out_path:
            return

        worker = TranscodeWorker(
            self._ffmpeg.ffmpeg,
            self._input_path,
            out_path,
            fmt_key,
            self.res_combo.currentText(),
            self.quality_combo.currentText(),
            self._duration,
        )
        worker.progress.connect(self.progress_bar.setValue)
        worker.status.connect(self.status_label.setText)
        worker.finished_ok.connect(self._on_transcode_done)
        worker.failed.connect(self._on_task_failed)
        worker.finished.connect(self._on_worker_finished)

        self._transcode_worker = worker
        self._mode = "transcode"
        self.progress_bar.setValue(0)
        self._update_controls()
        worker.start()

    def _on_transcode_done(self, output_path: str) -> None:
        QMessageBox.information(self, "完成", f"转码完成：\n{output_path}")

    # ---- 字幕 --------------------------------------------------------
    def _on_subtitle_clicked(self) -> None:
        if self._mode == "subtitle":
            if self._subtitle_worker:
                self._subtitle_worker.cancel()
            return
        self._start_subtitle()

    def _start_subtitle(self) -> None:
        if not self._ffmpeg or not self._input_path:
            return
        if getattr(sys, "frozen", False) and self._config.engine != "api":
            QMessageBox.warning(
                self, "需要配置",
                "此单文件版不包含本地识别引擎。\n"
                "请在「设置」中配置 API 识别端点后使用字幕功能。",
            )
            return
        if self._config.engine == "api" and not self._config.api_base:
            QMessageBox.warning(
                self, "需要配置", "请先在「设置」中填写识别端点地址。"
            )
            return

        worker = SubtitleWorker(
            self._ffmpeg.ffmpeg,
            self._input_path,
            self._config,
            self._duration,
        )
        worker.progress.connect(self.progress_bar.setValue)
        worker.status.connect(self.status_label.setText)
        worker.busy.connect(self._on_subtitle_busy)
        worker.finished_ok.connect(self._on_subtitle_done)
        worker.failed.connect(self._on_task_failed)
        worker.finished.connect(self._on_worker_finished)

        self._subtitle_worker = worker
        self._mode = "subtitle"
        self.progress_bar.setValue(0)
        self._update_controls()
        worker.start()

    def _on_subtitle_busy(self, busy: bool) -> None:
        if busy:
            self.progress_bar.setRange(0, 0)  # 不确定进度的循环动画
        else:
            self.progress_bar.setRange(0, 100)

    def _on_subtitle_done(self, srt_path: str) -> None:
        try:
            text = Path(srt_path).read_text(encoding="utf-8")
        except OSError:
            text = ""
        self.player.set_subtitles(parse_srt(text))
        self.show_sub_check.setEnabled(True)
        self.show_sub_check.setChecked(True)
        self.player.set_subtitles_enabled(True)
        QMessageBox.information(self, "完成", f"字幕已生成：\n{srt_path}")

    # ---- 通用任务收尾 ------------------------------------------------
    def _on_task_failed(self, message: str) -> None:
        self._teardown_record_ui()
        QMessageBox.critical(self, "出错", message)

    def _on_worker_finished(self) -> None:
        self._teardown_record_ui()
        self._mode = None
        self._transcode_worker = None
        self._subtitle_worker = None
        self._record_worker = None
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self._update_controls()
        self._refresh_ready_status()

    # ---- 屏幕录制 ----------------------------------------------------
    def _populate_audio_devices(self) -> None:
        if not self._ffmpeg:
            return
        # 麦克风用 dshow 设备；系统声音用默认扬声器的 WASAPI loopback
        dshow_devices, _ = list_dshow_devices(self._ffmpeg.ffmpeg)
        self.mic_combo.clear()
        self.mic_combo.addItems(dshow_devices)
        self._has_mic = bool(dshow_devices)
        self._has_sys_audio = bool(list_wasapi_loopback_devices())
        if self._has_sys_audio:
            self.sys_audio_check.setToolTip(
                "通过 WASAPI 捕获系统声音（无需启用立体声混音或安装虚拟声卡）。"
            )
        else:
            self.sys_audio_check.setChecked(False)
            self.sys_audio_check.setToolTip("未检测到可用的系统声音（WASAPI）设备。")
        if not self._has_mic:
            self.mic_check.setChecked(False)
        self._update_controls()

    def _refresh_windows(self) -> None:
        current = self.window_combo.currentText()
        self.window_combo.clear()
        self.window_combo.addItems(list_windows())
        if current:
            index = self.window_combo.findText(current)
            if index >= 0:
                self.window_combo.setCurrentIndex(index)

    def _on_record_mode_changed(self) -> None:
        mode = self.record_mode_combo.currentData()
        is_region = mode == "region"
        is_window = mode == "window"
        self.select_region_btn.setVisible(is_region)
        self.region_label.setVisible(is_region)
        self.window_combo.setVisible(is_window)
        self.refresh_windows_btn.setVisible(is_window)
        if is_window:
            self._refresh_windows()
        self._update_controls()

    def _on_select_region(self) -> None:
        selector = RegionSelector(self)
        selector.selected.connect(self._on_region_selected)
        self._region_selector = selector  # 保持引用，避免被回收
        selector.show()
        selector.raise_()
        selector.activateWindow()

    def _on_region_selected(self, x: int, y: int, width: int, height: int) -> None:
        self._region = (x, y, width, height)
        self.region_label.setText(f"{width}×{height} @ ({x},{y})")

    def _on_record_clicked(self) -> None:
        if self._mode == "recording":
            if self._record_worker:
                self._record_worker.stop()
            return
        self._start_recording()

    def _start_recording(self) -> None:
        if not self._ffmpeg or self._countdown is not None:
            return
        mode = self.record_mode_combo.currentData()
        if mode == "region" and self._region is None:
            QMessageBox.warning(
                self, "需要选择区域", "请先点「选择区域…」框选录制范围。"
            )
            return
        window_title = ""
        if mode == "window":
            window_title = self.window_combo.currentText()
            if not window_title:
                QMessageBox.warning(
                    self, "需要选择窗口", "请选择要录制的应用窗口。"
                )
                return

        fmt_key = self.record_format_combo.currentText()
        suffix, vcodec, acodec = RECORD_FORMATS[fmt_key]
        default_out = str(Path.home() / f"录屏{suffix}")
        out_path, _ = QFileDialog.getSaveFileName(
            self, "保存录制文件", default_out,
            f"媒体文件 (*{suffix});;所有文件 (*.*)",
        )
        if not out_path:
            return

        mic_dev = ""
        if self.mic_check.isChecked() and self.mic_combo.currentText():
            mic_dev = self.mic_combo.currentText()
        record_system_audio = self.sys_audio_check.isChecked()
        system_audio_name = ""  # 空名称表示使用默认扬声器的 loopback

        video_args = dict(
            mode=mode,
            region=self._region,
            window_title=window_title,
            framerate=self.fps_spin.value(),
            draw_mouse=self.cursor_check.isChecked(),
            vcodec=vcodec,
            acodec=acodec,
            mic_device=mic_dev,
        )
        self._pending_record = dict(
            out_path=out_path,
            video_args=video_args,
            record_system_audio=record_system_audio,
            system_audio_name=system_audio_name,
            mode=mode,
            region=self._region,
            window_title=window_title,
        )
        self._start_countdown()

    def _start_countdown(self) -> None:
        """录制前显示 3-2-1 倒计时，结束后正式开始录制。"""
        overlay = CountdownOverlay(3, screen=self._recording_screen())
        overlay.finished.connect(self._launch_recording)
        self._countdown = overlay
        self.record_btn.setEnabled(False)  # 倒计时期间禁止重复触发
        overlay.start()

    def _recording_screen(self):
        """返回录制目标所在的屏幕（区域取其左上角所在屏，否则主屏）。"""
        if self._region is not None:
            x, y, _, _ = self._region
            screen = QGuiApplication.screenAt(QPoint(x, y))
            if screen is not None:
                return screen
        return QGuiApplication.primaryScreen()

    def _launch_recording(self) -> None:
        self._countdown = None
        params = self._pending_record
        if params is None:
            self._update_controls()
            return

        worker = RecordWorker(
            self._ffmpeg.ffmpeg,
            params["out_path"],
            video_args=params["video_args"],
            record_system_audio=params["record_system_audio"],
            system_audio_name=params["system_audio_name"],
        )
        worker.status.connect(self.status_label.setText)
        worker.elapsed.connect(self._on_record_elapsed)
        worker.finished_ok.connect(self._on_record_done)
        worker.failed.connect(self._on_task_failed)
        worker.finished.connect(self._on_worker_finished)

        self._record_worker = worker
        self._mode = "recording"
        self.progress_bar.setRange(0, 0)  # 录制中用忙碌动画
        self.record_time_label.setText("00:00")
        self._update_controls()

        self._show_record_border(params)

        bar = RecordingControlBar()
        bar.pause_toggled.connect(self._on_record_pause_toggled)
        bar.stop_clicked.connect(self._on_record_stop_clicked)
        self._record_bar = bar
        bar.show_at_bottom_center()

        # 让主窗口让位，仅保留悬浮控制条
        self._record_minimized = True
        self.showMinimized()

        worker.start()

    def _show_record_border(self, params: dict) -> None:
        """在录制区域外沿显示闪烁红框（全屏模式不显示）。"""
        mode = params["mode"]
        rect = None
        if mode == "region":
            rect = params["region"]
        elif mode == "window" and params["window_title"]:
            rect = get_window_rect(params["window_title"])
        if not rect:
            return
        x, y, width, height = rect
        border = RecordingBorder(x, y, width, height)
        self._record_border = border
        border.show()

    def _on_record_pause_toggled(self, paused: bool) -> None:
        if self._record_worker:
            if paused:
                self._record_worker.pause()
            else:
                self._record_worker.resume()
        if self._record_border:
            self._record_border.set_paused(paused)
        self.status_label.setText("已暂停" if paused else "正在录制…")

    def _on_record_stop_clicked(self) -> None:
        if self._record_bar:
            self._record_bar.set_stopping()
        if self._record_worker:
            self._record_worker.stop()

    def _teardown_record_ui(self) -> None:
        """关闭录制悬浮条与红框，并在需要时恢复主窗口（可重复调用）。"""
        if self._record_bar is not None:
            self._record_bar.close()
            self._record_bar = None
        if self._record_border is not None:
            self._record_border.close_border()
            self._record_border = None
        if self._record_minimized:
            self._record_minimized = False
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _on_record_elapsed(self, secs: int) -> None:
        minutes, seconds = divmod(secs, 60)
        self.record_time_label.setText(f"{minutes:02d}:{seconds:02d}")
        if self._record_bar:
            self._record_bar.set_elapsed(secs)

    def _on_record_done(self, output_path: str) -> None:
        self._teardown_record_ui()
        answer = QMessageBox.question(
            self,
            "录制完成",
            f"录制已保存：\n{output_path}\n\n是否加载到预览？",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._input_path = output_path
            self._is_audio = False
            self._has_video = True
            self.path_edit.setText(output_path)
            self.player.load(output_path)
            self.show_sub_check.setChecked(False)
            self.player.clear_subtitles()
            self._duration = (
                get_video_duration(self._ffmpeg.ffprobe, output_path)
                if self._ffmpeg else 0.0
            )
            self._update_controls()

    # ---- 设置 --------------------------------------------------------
    def _on_settings(self) -> None:
        dialog = SettingsDialog(self._config, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._config = dialog.result_config()
            self._config.save()
            self._ffmpeg = detect_ffmpeg(self._config.ffmpeg_dir)
            self._refresh_ready_status()
            self._update_controls()

    def _open_editor(self) -> None:
        if self._ffmpeg is None:
            QMessageBox.warning(self, "无法打开剪辑器", "请先配置 FFmpeg。")
            return
        if self._editor_window is None:
            from .editor_window import EditorWindow

            initial_video = self._input_path if self._has_video else ""
            self._editor_window = EditorWindow(
                self._ffmpeg, initial_video=initial_video, parent=self
            )
        self._editor_window.show()
        self._editor_window.raise_()
        self._editor_window.activateWindow()

    def _on_about(self) -> None:
        QMessageBox.information(
            self, "关于与许可",
            "本程序使用 PySide6/Qt 和 FFmpeg。默认单文件版内置的 FFmpeg "
            "包含 libx264，采用 GPL 许可。\n\n"
            "FFmpeg 许可：https://ffmpeg.org/legal.html\n"
            "默认 FFmpeg 构建及源码：https://github.com/shaka-project/static-ffmpeg-binaries\n"
            "Qt/PySide6 许可：https://doc.qt.io/qtforpython-6/licenses.html\n\n"
            "如使用其他 FFmpeg 构建，请向分发者索取对应版本的许可证及源码信息。",
        )

    # ---- 关闭 --------------------------------------------------------
    def closeEvent(self, event):  # noqa: N802 - Qt 命名
        if self._editor_window is not None and self._editor_window.isVisible():
            self._editor_window.close()
            if self._editor_window.isVisible():
                event.ignore()
                return
        if self._countdown is not None:
            self._countdown.close()
            self._countdown = None
        self._teardown_record_ui()
        if self._record_worker and self._record_worker.isRunning():
            self._record_worker.stop()
            self._record_worker.wait(8000)
        for worker in (self._transcode_worker, self._subtitle_worker):
            if worker and worker.isRunning():
                worker.cancel()
                worker.wait(3000)
        super().closeEvent(event)
