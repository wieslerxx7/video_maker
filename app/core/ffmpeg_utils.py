"""FFmpeg / FFprobe 的检测与媒体信息探测。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass
class FFmpegPaths:
    """已解析出的可执行文件路径。"""

    ffmpeg: str
    ffprobe: str


def no_window_kwargs() -> dict:
    """返回在 Windows 下隐藏子进程控制台窗口的 ``Popen`` 参数。"""
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _candidate(name: str, custom_dir: str = "") -> str | None:
    """依次在自定义目录、打包目录和系统 PATH 中查找可执行文件。"""
    directories = [Path(custom_dir)] if custom_dir else []
    if getattr(sys, "frozen", False):
        bundle_dir = getattr(sys, "_MEIPASS", None)
        if bundle_dir:
            directories.append(Path(bundle_dir))
    for directory in directories:
        base = directory / name
        for candidate in (base, base.with_suffix(".exe")):
            if candidate.is_file():
                return str(candidate)
    return shutil.which(name)


def detect_ffmpeg(custom_dir: str = "") -> FFmpegPaths | None:
    """检测 ffmpeg 与 ffprobe。

    Args:
        custom_dir: 优先搜索的目录，留空时只查 PATH。

    Returns:
        两者都找到时返回 :class:`FFmpegPaths`，否则返回 ``None``。
    """
    ffmpeg = _candidate("ffmpeg", custom_dir)
    ffprobe = _candidate("ffprobe", custom_dir)
    if ffmpeg and ffprobe:
        return FFmpegPaths(ffmpeg=ffmpeg, ffprobe=ffprobe)
    return None


def get_video_duration(ffprobe: str, video_path: str) -> float:
    """用 ffprobe 探测视频时长（秒）。

    失败时返回 ``0.0``，调用方需对此做兜底处理。
    """
    cmd = [
        ffprobe,
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "json",
        video_path,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            **no_window_kwargs(),
        )
        data = json.loads(result.stdout or "{}")
        return float(data.get("format", {}).get("duration", 0.0) or 0.0)
    except (subprocess.SubprocessError, ValueError, OSError):
        return 0.0
