"""字幕识别相关的设置对话框。"""
from __future__ import annotations

import sys

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .core.config import AppConfig

# 常见语言选项；值为传给识别端点的语言码，auto 表示自动检测
_LANGUAGES = [
    ("自动检测", "auto"),
    ("中文", "zh"),
    ("英语", "en"),
    ("日语", "ja"),
    ("韩语", "ko"),
]


class SettingsDialog(QDialog):
    """编辑识别端点、模型与 ffmpeg 路径的对话框。"""

    def __init__(self, config: AppConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.setMinimumWidth(460)
        self._config = config
        frozen = getattr(sys, "frozen", False)

        self.engine_combo = QComboBox()
        if not frozen:
            self.engine_combo.addItem("FunASR 中文（准确率最高）", "funasr")
            self.engine_combo.addItem("本地 Whisper（faster-whisper）", "faster_whisper")
        self.engine_combo.addItem(
            "OpenAI 兼容 API 端点（需自行提供服务）" if frozen
            else "OpenAI 兼容 API 端点", "api"
        )
        engine_index = self.engine_combo.findData(config.engine)
        self.engine_combo.setCurrentIndex(engine_index if engine_index >= 0 else 0)

        self.language_combo = QComboBox()
        for label, value in _LANGUAGES:
            self.language_combo.addItem(label, value)
        self._select_language(config.language)

        # FunASR 相关
        self.funasr_model_combo = QComboBox()
        self.funasr_model_combo.addItem(
            "Paraformer-zh（推荐，逐句时间戳）", "paraformer-zh"
        )
        self.funasr_model_combo.addItem(
            "SenseVoice-Small（最准，整段无时间戳）", "iic/SenseVoiceSmall"
        )
        self.funasr_model_combo.addItem(
            "Fun-ASR-Nano（多语言，需 GPU）", "FunAudioLLM/Fun-ASR-Nano-2512"
        )
        funasr_index = self.funasr_model_combo.findData(config.funasr_model)
        self.funasr_model_combo.setCurrentIndex(funasr_index if funasr_index >= 0 else 0)

        # 本地 Whisper 相关
        self.whisper_model_edit = QLineEdit(config.whisper_model)
        self.whisper_model_edit.setPlaceholderText("如 small / medium / large-v3 或本地模型目录")
        self.whisper_device_combo = QComboBox()
        self.whisper_device_combo.addItems(["cpu", "cuda"])
        self.whisper_device_combo.setCurrentText(config.whisper_device)
        self.whisper_compute_combo = QComboBox()
        self.whisper_device_combo.currentTextChanged.connect(self._update_compute_options)
        self._update_compute_options()
        compute_index = self.whisper_compute_combo.findText(config.whisper_compute_type)
        if compute_index >= 0:
            self.whisper_compute_combo.setCurrentIndex(compute_index)

        # API 端点相关
        self.api_base_edit = QLineEdit(config.api_base)
        self.api_base_edit.setPlaceholderText("http://localhost:11434/v1")
        self.api_key_edit = QLineEdit(config.api_key)
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("本地服务通常可留空")
        self.model_edit = QLineEdit(config.model)
        self.model_edit.setPlaceholderText("whisper-1")

        self.ffmpeg_edit = QLineEdit(config.ffmpeg_dir)
        self.ffmpeg_edit.setPlaceholderText(
            "留空则使用内置 FFmpeg" if frozen else "留空则使用系统 PATH"
        )
        browse_btn = QPushButton("浏览…")
        browse_btn.clicked.connect(self._browse_ffmpeg)
        ffmpeg_row = QHBoxLayout()
        ffmpeg_row.addWidget(self.ffmpeg_edit, 1)
        ffmpeg_row.addWidget(browse_btn)
        ffmpeg_widget = QWidget()
        ffmpeg_widget.setLayout(ffmpeg_row)

        form = QFormLayout()
        form.addRow("识别引擎", self.engine_combo)
        form.addRow("识别语言", self.language_combo)
        if not frozen:
            form.addRow("FunASR 模型", self.funasr_model_combo)
            form.addRow("Whisper 模型", self.whisper_model_edit)
            form.addRow("Whisper 设备", self.whisper_device_combo)
            form.addRow("Whisper 计算类型", self.whisper_compute_combo)
        form.addRow("API 端点地址", self.api_base_edit)
        form.addRow("API 密钥", self.api_key_edit)
        form.addRow("API 模型名", self.model_edit)
        form.addRow("FFmpeg 目录", ffmpeg_widget)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def _select_language(self, value: str) -> None:
        index = self.language_combo.findData(value)
        self.language_combo.setCurrentIndex(index if index >= 0 else 0)

    def _update_compute_options(self, *_args) -> None:
        """根据所选设备更新可用的计算类型（CPU 不支持 float16 系列）。"""
        if self.whisper_device_combo.currentText() == "cuda":
            options = ["int8", "int8_float16", "float16", "bfloat16", "float32"]
        else:
            options = ["int8", "int8_float32", "float32"]
        previous = self.whisper_compute_combo.currentText()
        self.whisper_compute_combo.blockSignals(True)
        self.whisper_compute_combo.clear()
        self.whisper_compute_combo.addItems(options)
        index = self.whisper_compute_combo.findText(previous)
        self.whisper_compute_combo.setCurrentIndex(index if index >= 0 else 0)
        self.whisper_compute_combo.blockSignals(False)

    def _browse_ffmpeg(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, "选择 FFmpeg 所在目录", self.ffmpeg_edit.text()
        )
        if directory:
            self.ffmpeg_edit.setText(directory)

    def result_config(self) -> AppConfig:
        """根据当前输入返回更新后的配置对象。"""
        return AppConfig(
            engine=self.engine_combo.currentData(),
            whisper_model=self.whisper_model_edit.text().strip() or "small",
            whisper_device=self.whisper_device_combo.currentText(),
            whisper_compute_type=self.whisper_compute_combo.currentText(),
            funasr_model=self.funasr_model_combo.currentData(),
            api_base=self.api_base_edit.text().strip(),
            api_key=self.api_key_edit.text().strip(),
            model=self.model_edit.text().strip() or "whisper-1",
            language=self.language_combo.currentData(),
            ffmpeg_dir=self.ffmpeg_edit.text().strip(),
            model_cache_dir=self._config.model_cache_dir,
        )
