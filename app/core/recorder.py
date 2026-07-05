"""屏幕录制：设备/窗口枚举、ffmpeg 命令构建与录制线程。

仅面向 Windows：屏幕用 gdigrab 抓取；麦克风用 dshow 采集；
系统声音用 WASAPI loopback（PyAudioWPatch）捕获，无需虚拟声卡。
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import tempfile
import threading
import time
import wave
from ctypes import wintypes

from PySide6.QtCore import QThread, Signal

from .ffmpeg_utils import no_window_kwargs

# 系统声音 loopback 设备的名称关键词（用于从 dshow 音频设备中识别）
_LOOPBACK_KEYWORDS = (
    "stereo mix", "立体声混音", "立体聲混音",
    "virtual-audio-capturer", "cable output", "what u hear",
    "wave out mix", "waveout mix", "loopback", "混音",
)

# 录制输出格式 -> (后缀, 视频编码器, 音频编码器)
RECORD_FORMATS: dict[str, tuple[str, str, str]] = {
    "MP4 (H.264)": (".mp4", "libx264", "aac"),
    "MKV (H.264)": (".mkv", "libx264", "aac"),
}

_AUDIO_DEVICE_RE = re.compile(r'"([^"]+)"\s*\(audio', re.IGNORECASE)


def list_dshow_devices(ffmpeg: str) -> tuple[list[str], list[str]]:
    """枚举 dshow 音频设备，返回 ``(全部音频设备, 疑似系统声音设备)``。

    第二个列表按名称关键词猜测哪些可能是系统声音 loopback（如 Stereo Mix /
    虚拟声卡），仅用于在 UI 中默认选中；调用方应把全部设备都列给用户选择，
    不因猜测结果而禁用功能。枚举失败时返回两个空列表。
    """
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-list_devices", "true",
             "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            **no_window_kwargs(),
        )
        output = (proc.stderr or "") + "\n" + (proc.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return [], []

    devices: list[str] = []
    for match in _AUDIO_DEVICE_RE.finditer(output):
        name = match.group(1)
        if name and not name.startswith("@device") and name not in devices:
            devices.append(name)

    loopback = [
        name for name in devices
        if any(keyword in name.lower() for keyword in _LOOPBACK_KEYWORDS)
    ]
    return devices, loopback


def list_windows() -> list[str]:
    """枚举当前可见的顶层窗口标题（仅 Windows）。"""
    if not hasattr(ctypes, "windll"):
        return []

    user32 = ctypes.windll.user32
    titles: list[str] = []
    enum_proc_type = ctypes.WINFUNCTYPE(
        ctypes.c_bool, wintypes.HWND, wintypes.LPARAM
    )

    def _on_window(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value.strip()
        if title and title not in titles:
            titles.append(title)
        return True

    try:
        user32.EnumWindows(enum_proc_type(_on_window), 0)
    except OSError:
        return []
    return titles


def build_record_cmd(
    ffmpeg: str,
    output_path: str,
    *,
    mode: str,
    region: tuple[int, int, int, int] | None = None,
    window_title: str = "",
    framerate: int = 30,
    draw_mouse: bool = True,
    vcodec: str = "libx264",
    acodec: str = "aac",
    mic_device: str = "",
) -> list[str]:
    """构建屏幕录制的 ffmpeg 命令（视频 + 可选麦克风）。

    系统声音不在此处理，由 WASAPI 单独捕获后再合并。

    Args:
        mode: ``"fullscreen"`` / ``"region"`` / ``"window"``。
        region: ``"region"`` 模式下的 ``(x, y, w, h)``（虚拟桌面坐标）。
        window_title: ``"window"`` 模式下要捕获的窗口标题。
        mic_device: dshow 麦克风设备名，留空表示不录麦克风。
    """
    cmd = [ffmpeg, "-y"]

    # 视频输入（gdigrab 输入选项须位于 -i 之前）
    cmd += [
        "-f", "gdigrab",
        "-framerate", str(framerate),
        "-draw_mouse", "1" if draw_mouse else "0",
    ]
    if mode == "region" and region is not None:
        x, y, width, height = region
        cmd += [
            "-offset_x", str(x),
            "-offset_y", str(y),
            "-video_size", f"{width}x{height}",
            "-i", "desktop",
        ]
    elif mode == "window" and window_title:
        cmd += ["-i", f"title={window_title}"]
    else:
        cmd += ["-i", "desktop"]

    # 麦克风输入（dshow）
    if mic_device:
        cmd += ["-f", "dshow", "-i", f"audio={mic_device}"]

    # 视频编码与映射
    cmd += ["-c:v", vcodec, "-preset", "veryfast", "-pix_fmt", "yuv420p"]
    if mic_device:
        cmd += ["-map", "0:v", "-map", "1:a", "-c:a", acodec]
    else:
        cmd += ["-map", "0:v"]

    cmd += [output_path]
    return cmd


def list_wasapi_loopback_devices() -> list[str]:
    """列出可用于系统声音捕获的 WASAPI loopback 设备名。"""
    try:
        import pyaudiowpatch as pyaudio
    except ImportError:
        return []
    names: list[str] = []
    try:
        with pyaudio.PyAudio() as pa:
            for info in pa.get_loopback_device_info_generator():
                name = info.get("name", "")
                if name and name not in names:
                    names.append(name)
    except Exception:  # 音频后端异常类型多样，统一兜底
        return []
    return names


def _resolve_loopback_device(pa, name: str = ""):
    """按名称查找 loopback 设备；找不到则回退到默认扬声器的 loopback。"""
    if name:
        try:
            for info in pa.get_loopback_device_info_generator():
                if info.get("name") == name:
                    return info
        except Exception:  # noqa: BLE001 - 回退到默认设备
            pass
    try:
        import pyaudiowpatch as pyaudio
        wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        speakers = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
        if speakers.get("isLoopbackDevice", False):
            return speakers
        for info in pa.get_loopback_device_info_generator():
            if speakers["name"] in info["name"]:
                return info
    except Exception:  # noqa: BLE001 - 无可用设备
        return None
    return None


class _SystemAudioRecorder(threading.Thread):
    """用 WASAPI loopback 在后台把系统声音录制到 WAV 文件。"""

    def __init__(self, out_wav: str, device_name: str = "") -> None:
        super().__init__(daemon=True)
        self._out_wav = out_wav
        self._device_name = device_name
        self._running = True
        self.error: str | None = None

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        try:
            import pyaudiowpatch as pyaudio
        except ImportError:
            self.error = "未安装 PyAudioWPatch"
            return
        try:
            with pyaudio.PyAudio() as pa:
                device = _resolve_loopback_device(pa, self._device_name)
                if device is None:
                    self.error = "未找到系统声音 loopback 设备"
                    return
                rate = int(device["defaultSampleRate"])
                channels = int(device["maxInputChannels"]) or 2
                wav = wave.open(self._out_wav, "wb")
                wav.setnchannels(channels)
                wav.setsampwidth(pa.get_sample_size(pyaudio.paInt16))
                wav.setframerate(rate)
                stream = pa.open(
                    format=pyaudio.paInt16,
                    channels=channels,
                    rate=rate,
                    frames_per_buffer=1024,
                    input=True,
                    input_device_index=device["index"],
                )
                try:
                    while self._running:
                        wav.writeframes(
                            stream.read(1024, exception_on_overflow=False)
                        )
                finally:
                    stream.stop_stream()
                    stream.close()
                    wav.close()
        except Exception as exc:  # 音频后端异常类型多样，统一兜底
            self.error = str(exc)


def build_merge_cmd(
    ffmpeg: str,
    video_path: str,
    system_wav: str,
    has_mic: bool,
    output_path: str,
    acodec: str = "aac",
) -> list[str]:
    """把纯视频（或含麦克风音轨）与系统声音 WAV 合并为最终文件。"""
    cmd = [ffmpeg, "-y", "-i", video_path, "-i", system_wav]
    if has_mic:
        # 视频自带麦克风音轨(0:a) 与系统声音(1:a) 混音
        cmd += [
            "-filter_complex",
            "[0:a][1:a]amix=inputs=2:duration=longest[aout]",
            "-map", "0:v", "-map", "[aout]",
        ]
    else:
        cmd += ["-map", "0:v", "-map", "1:a"]
    cmd += ["-c:v", "copy", "-c:a", acodec, output_path]
    return cmd


class RecordWorker(QThread):
    """在后台线程执行屏幕录制；系统声音经 WASAPI 捕获后与画面合并。"""

    status = Signal(str)
    elapsed = Signal(int)         # 已录制秒数
    finished_ok = Signal(str)     # 成功，参数为输出文件路径
    failed = Signal(str)          # 失败，参数为错误信息

    def __init__(
        self,
        ffmpeg: str,
        output_path: str,
        *,
        video_args: dict,
        record_system_audio: bool = False,
        system_audio_name: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._ffmpeg = ffmpeg
        self._output_path = output_path
        self._video_args = video_args
        self._record_system_audio = record_system_audio
        self._system_audio_name = system_audio_name
        self._has_mic = bool(video_args.get("mic_device"))
        self._proc: subprocess.Popen | None = None
        self._stop = False

    def stop(self) -> None:
        """请求停止录制（向 ffmpeg 发送 'q' 以写入文件尾）。"""
        self._stop = True

    def _terminate_process(self) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.write(b"q")
                proc.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _start_video(self, output: str, err_file) -> bool:
        cmd = build_record_cmd(self._ffmpeg, output, **self._video_args)
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=err_file,
                **no_window_kwargs(),
            )
            return True
        except OSError as exc:
            self.failed.emit(f"无法启动 ffmpeg：{exc}")
            return False

    def _record_loop(self) -> None:
        self.status.emit("正在录制…")
        start = time.monotonic()
        last_secs = -1
        while self._proc.poll() is None:
            if self._stop:
                break
            secs = int(time.monotonic() - start)
            if secs != last_secs:
                self.elapsed.emit(secs)
                last_secs = secs
            time.sleep(0.1)
        self._terminate_process()

    @staticmethod
    def _read_err(err_file) -> str:
        try:
            err_file.seek(0)
            return err_file.read()
        except OSError:
            return ""

    @staticmethod
    def _cleanup(*paths: str) -> None:
        for path in paths:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass

    def run(self) -> None:  # noqa: D401 - QThread 入口
        if self._record_system_audio:
            self._run_with_system_audio()
        else:
            self._run_video_only()

    def _run_video_only(self) -> None:
        err_file = tempfile.TemporaryFile(
            mode="w+", encoding="utf-8", errors="replace"
        )
        err_text = ""
        try:
            if not self._start_video(self._output_path, err_file):
                return
            self._record_loop()
            err_text = self._read_err(err_file)
        finally:
            err_file.close()

        if os.path.exists(self._output_path) and os.path.getsize(self._output_path) > 0:
            self.finished_ok.emit(self._output_path)
        else:
            self.failed.emit(
                "录制未生成有效文件，请检查录制设置。\n" + err_text[-800:]
            )

    def _run_with_system_audio(self) -> None:
        temp_video = self._output_path + ".rec_video.mp4"
        sys_wav = self._output_path + ".rec_sys.wav"
        audio = _SystemAudioRecorder(sys_wav, self._system_audio_name)
        err_file = tempfile.TemporaryFile(
            mode="w+", encoding="utf-8", errors="replace"
        )
        err_text = ""
        try:
            audio.start()  # 先启动音频，尽量与画面对齐
            if not self._start_video(temp_video, err_file):
                audio.stop()
                audio.join(timeout=5)
                return
            self._record_loop()
            audio.stop()
            audio.join(timeout=5)
            err_text = self._read_err(err_file)
        finally:
            err_file.close()

        video_ok = os.path.exists(temp_video) and os.path.getsize(temp_video) > 0
        if not video_ok:
            self._cleanup(temp_video, sys_wav)
            self.failed.emit("录制未生成有效视频。\n" + err_text[-800:])
            return

        audio_ok = (
            not audio.error
            and os.path.exists(sys_wav)
            and os.path.getsize(sys_wav) > 0
        )
        if not audio_ok:
            # 系统声音失败：保留无声画面作为兜底，并提示原因
            try:
                os.replace(temp_video, self._output_path)
            except OSError:
                pass
            self._cleanup(sys_wav)
            self.failed.emit(
                f"系统声音录制失败（已保存无声视频）：{audio.error or '无音频数据'}"
            )
            return

        self.status.emit("正在合并音视频…")
        merge_cmd = build_merge_cmd(
            self._ffmpeg, temp_video, sys_wav, self._has_mic,
            self._output_path, self._video_args.get("acodec", "aac"),
        )
        try:
            result = subprocess.run(
                merge_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                **no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._cleanup(temp_video, sys_wav)
            self.failed.emit(f"合并音视频失败：{exc}")
            return

        if result.returncode != 0 or not os.path.exists(self._output_path):
            self._cleanup(temp_video, sys_wav)
            self.failed.emit("合并音视频失败：\n" + (result.stderr or "")[-800:])
            return

        self._cleanup(temp_video, sys_wav)
        self.finished_ok.emit(self._output_path)
