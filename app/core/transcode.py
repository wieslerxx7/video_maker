"""视频转码后台线程：调用 ffmpeg 并解析实时进度。"""
from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from .ffmpeg_utils import no_window_kwargs

# 分辨率预设 -> 目标高度（宽用 -2 自动保持宽高比并取偶数）；None 表示保持原始
RESOLUTION_PRESETS: dict[str, int | None] = {
    "原始分辨率": None,
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
}

# 质量预设 -> CRF 值（数值越小画质越好、体积越大）
QUALITY_PRESETS: dict[str, int] = {
    "高": 18,
    "中": 23,
    "低": 28,
}

# 输出格式 -> (容器后缀, 视频编码器, 音频编码器)
FORMAT_PRESETS: dict[str, tuple[str, str, str]] = {
    "MP4 (H.264)": (".mp4", "libx264", "aac"),
    "MKV (H.264)": (".mkv", "libx264", "aac"),
    "WebM (VP9)": (".webm", "libvpx-vp9", "libopus"),
    "AVI (H.264)": (".avi", "libx264", "aac"),
}

_TIME_RE = re.compile(r"out_time=(\d+):(\d+):(\d+\.\d+)")


class TranscodeWorker(QThread):
    """在后台线程中执行一次转码任务。"""

    progress = Signal(int)        # 进度百分比 0-100
    status = Signal(str)          # 状态文案
    finished_ok = Signal(str)     # 成功，参数为输出文件路径
    failed = Signal(str)          # 失败，参数为错误信息

    def __init__(
        self,
        ffmpeg: str,
        input_path: str,
        output_path: str,
        fmt_key: str,
        resolution_key: str,
        quality_key: str,
        total_duration: float,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.input_path = input_path
        self.output_path = output_path
        self.fmt_key = fmt_key
        self.resolution_key = resolution_key
        self.quality_key = quality_key
        self.total_duration = max(total_duration, 0.001)
        self._cancelled = False
        self._proc: subprocess.Popen | None = None

    def cancel(self) -> None:
        """请求取消转码并终止 ffmpeg 进程。"""
        self._cancelled = True
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except OSError:
                pass

    def _build_cmd(self) -> list[str]:
        _, vcodec, acodec = FORMAT_PRESETS[self.fmt_key]
        crf = QUALITY_PRESETS[self.quality_key]
        cmd = [self.ffmpeg, "-y", "-i", self.input_path]

        height = RESOLUTION_PRESETS[self.resolution_key]
        if height is not None:
            cmd += ["-vf", f"scale=-2:{height}"]

        cmd += ["-c:v", vcodec]
        if vcodec == "libvpx-vp9":
            # VP9 的恒定质量模式需将目标码率设为 0
            cmd += ["-crf", str(crf), "-b:v", "0"]
        else:
            cmd += ["-crf", str(crf), "-preset", "medium"]

        cmd += ["-c:a", acodec]
        cmd += ["-progress", "pipe:1", "-nostats", self.output_path]
        return cmd

    def run(self) -> None:  # noqa: D401 - QThread 入口
        cmd = self._build_cmd()
        self.status.emit("正在转码…")

        err_file = tempfile.TemporaryFile(
            mode="w+", encoding="utf-8", errors="replace"
        )
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=err_file,
                text=True,
                encoding="utf-8",
                errors="replace",
                **no_window_kwargs(),
            )
        except OSError as exc:
            err_file.close()
            self.failed.emit(f"无法启动 ffmpeg：{exc}")
            return

        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            if self._cancelled:
                break
            match = _TIME_RE.search(line)
            if match:
                hours, minutes, seconds = match.groups()
                current = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
                pct = int(min(current / self.total_duration, 1.0) * 100)
                self.progress.emit(pct)

        self._proc.wait()
        code = self._proc.returncode

        if self._cancelled:
            try:
                Path(self.output_path).unlink(missing_ok=True)
            except OSError:
                pass
            err_file.close()
            self.status.emit("已取消")
            return

        if code == 0:
            self.progress.emit(100)
            err_file.close()
            self.finished_ok.emit(self.output_path)
        else:
            err_file.seek(0)
            tail = err_file.read()[-1500:]
            err_file.close()
            self.failed.emit(f"转码失败（退出码 {code}）。\n{tail}")
