"""字幕语音识别后台线程。

流程：用 ffmpeg 抽取音频 -> 用所选引擎识别（FunASR / faster-whisper /
OpenAI 兼容端点）-> 保存为同名 ``.srt`` 文件。
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

import requests
from PySide6.QtCore import QThread, Signal

from .config import AppConfig
from .ffmpeg_utils import no_window_kwargs

_TIME_RE = re.compile(r"out_time=(\d+):(\d+):(\d+\.\d+)")
_SRT_TIME_RE = re.compile(
    r"(\d+):(\d+):(\d+)[,\.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,\.](\d+)"
)


def parse_srt(text: str) -> list[tuple[float, float, str]]:
    """将 SRT 文本解析为 ``(开始秒, 结束秒, 文本)`` 列表。"""
    entries: list[tuple[float, float, str]] = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [line for line in block.splitlines() if line.strip()]
        if len(lines) < 2:
            continue
        time_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if time_idx is None:
            continue
        match = _SRT_TIME_RE.search(lines[time_idx])
        if not match:
            continue
        nums = list(map(int, match.groups()))
        start = nums[0] * 3600 + nums[1] * 60 + nums[2] + nums[3] / 1000.0
        end = nums[4] * 3600 + nums[5] * 60 + nums[6] + nums[7] / 1000.0
        content = " ".join(lines[time_idx + 1:]).strip()
        entries.append((start, end, content))
    return entries


def _format_timestamp(seconds: float) -> str:
    """秒转 SRT 时间戳 HH:MM:SS,mmm。"""
    total_ms = max(int(round(seconds * 1000)), 0)
    hours, total_ms = divmod(total_ms, 3600000)
    minutes, total_ms = divmod(total_ms, 60000)
    secs, millis = divmod(total_ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


class SubtitleWorker(QThread):
    """在后台线程中抽取音频并请求语音识别生成字幕。"""

    progress = Signal(int)        # 0-100（识别阶段进度不确定，配合 busy 使用）
    status = Signal(str)
    busy = Signal(bool)           # True 表示进入不确定进度（识别中）
    finished_ok = Signal(str)     # 成功，参数为生成的 .srt 路径
    failed = Signal(str)          # 失败，参数为错误信息

    def __init__(
        self,
        ffmpeg: str,
        input_path: str,
        config: AppConfig,
        total_duration: float,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.input_path = input_path
        self.cfg = config
        self.total_duration = max(total_duration, 0.001)
        self._cancelled = False
        self._proc: subprocess.Popen | None = None

    def cancel(self) -> None:
        """请求取消并终止可能正在运行的 ffmpeg 进程。"""
        self._cancelled = True
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except OSError:
                pass

    def _extract_audio(self, audio_path: str) -> int:
        """抽取 16kHz 单声道 wav，返回 ffmpeg 退出码。"""
        cmd = [
            self.ffmpeg, "-y", "-i", self.input_path,
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
            "-progress", "pipe:1", "-nostats", audio_path,
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            **no_window_kwargs(),
        )
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            if self._cancelled:
                break
            match = _TIME_RE.search(line)
            if match:
                hours, minutes, seconds = match.groups()
                current = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
                # 抽音频阶段占 0-20%
                self.progress.emit(int(min(current / self.total_duration, 1.0) * 20))
        self._proc.wait()
        return self._proc.returncode

    def _transcribe_api(self, audio_path: str) -> str | None:
        """调用 OpenAI 兼容识别端点，成功返回 SRT 文本。"""
        url = self.cfg.api_base.rstrip("/") + "/audio/transcriptions"
        headers = {}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        data = {"model": self.cfg.model, "response_format": "srt"}
        if self.cfg.language and self.cfg.language != "auto":
            data["language"] = self.cfg.language

        self.busy.emit(True)
        try:
            with open(audio_path, "rb") as audio_file:
                files = {"file": ("audio.wav", audio_file, "audio/wav")}
                response = requests.post(
                    url, headers=headers, data=data, files=files, timeout=600
                )
        except requests.RequestException as exc:
            self.failed.emit(f"无法连接识别服务（{url}）：\n{exc}")
            return None
        finally:
            self.busy.emit(False)

        if response.status_code != 200:
            self.failed.emit(
                f"识别服务返回错误 {response.status_code}：\n{response.text[:800]}"
            )
            return None

        srt_text = response.text
        # 兼容以 JSON 返回的端点
        if srt_text.lstrip().startswith("{"):
            try:
                srt_text = response.json().get("text", srt_text)
            except ValueError:
                pass
        return srt_text

    def _transcribe_whisper(self, audio_path: str) -> str | None:
        """用本地 faster-whisper 库识别，成功返回 SRT 文本。"""
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            self.failed.emit(
                "未安装 faster-whisper。请运行：\n  pip install faster-whisper"
            )
            return None

        self.status.emit("正在加载识别模型（首次会下载，请稍候）…")
        self.busy.emit(True)
        device = self.cfg.whisper_device
        compute_type = self.cfg.whisper_compute_type
        # CPU 不支持 float16/bfloat16 系列计算类型，
        # 否则 ctranslate2 会尝试加载 CUDA 库（如 cublas64_12.dll）而失败
        if device != "cuda" and compute_type in (
            "int8_float16", "int8_bfloat16", "float16", "bfloat16"
        ):
            compute_type = "int8"
        try:
            model = WhisperModel(
                self.cfg.whisper_model,
                device=device,
                compute_type=compute_type,
            )
        except Exception as exc:  # 第三方库异常类型多样，统一兜底
            self.failed.emit(f"加载 Whisper 模型失败：{exc}")
            return None
        finally:
            self.busy.emit(False)

        language = None if self.cfg.language == "auto" else self.cfg.language
        self.status.emit("正在识别…")
        try:
            segments, _info = model.transcribe(
                audio_path, language=language, vad_filter=True
            )
            parts: list[str] = []
            for index, segment in enumerate(segments, start=1):
                if self._cancelled:
                    return None
                parts.append(
                    f"{index}\n"
                    f"{_format_timestamp(segment.start)} --> "
                    f"{_format_timestamp(segment.end)}\n"
                    f"{segment.text.strip()}\n"
                )
                pct = 20 + int(min(segment.end / self.total_duration, 1.0) * 80)
                self.progress.emit(pct)
        except Exception as exc:  # 解码/识别异常兜底
            self.failed.emit(f"识别过程出错：{exc}")
            return None

        return "\n".join(parts)

    def _transcribe_funasr(self, audio_path: str) -> str | None:
        """用达摩院 FunASR（默认 SenseVoice）识别，成功返回 SRT 文本。"""
        if self.cfg.model_cache_dir:
            os.environ.setdefault("MODELSCOPE_CACHE", self.cfg.model_cache_dir)
        try:
            from funasr import AutoModel
        except ImportError:
            self.failed.emit(
                "未安装 FunASR。请先安装：\n"
                "  pip install torch torchaudio\n"
                "  pip install funasr"
            )
            return None

        model_name = self.cfg.funasr_model
        device = "cuda:0" if self.cfg.whisper_device == "cuda" else "cpu"
        model_kwargs = {
            "model": model_name,
            "vad_model": "fsmn-vad",
            "device": device,
            "disable_update": True,
        }
        # Paraformer 需外挂标点模型；SenseVoice 已自带标点
        if "paraformer" in model_name.lower():
            model_kwargs["punc_model"] = "ct-punc"

        self.status.emit("正在加载识别模型（首次会下载，请稍候）…")
        self.busy.emit(True)
        try:
            model = AutoModel(**model_kwargs)
        except Exception as exc:  # 第三方库异常类型多样，统一兜底
            self.failed.emit(f"加载 FunASR 模型失败：{exc}")
            return None
        finally:
            self.busy.emit(False)

        gen_kwargs: dict = {"input": audio_path, "batch_size_s": 300}
        if "sensevoice" in model_name.lower():
            gen_kwargs["use_itn"] = True
            gen_kwargs["language"] = self.cfg.language or "auto"
        else:
            # Paraformer 等自回归模型：输出逐句时间戳，便于生成分段字幕
            gen_kwargs["sentence_timestamp"] = True

        self.status.emit("正在识别…")
        self.busy.emit(True)
        try:
            results = model.generate(**gen_kwargs)
        except Exception as exc:  # 解码/识别异常兜底
            self.failed.emit(f"识别过程出错：{exc}")
            return None
        finally:
            self.busy.emit(False)

        if self._cancelled:
            return None
        return self._funasr_to_srt(results)

    def _funasr_to_srt(self, results) -> str:
        """将 FunASR ``generate()`` 的返回结果转为 SRT 文本。"""
        try:
            from funasr.utils.postprocess_utils import (
                rich_transcription_postprocess as _clean,
            )
        except ImportError:
            def _clean(text: str) -> str:
                return text

        if not results:
            return ""
        item = results[0] if isinstance(results, list) else results
        segments = item.get("sentence_info") or []
        parts: list[str] = []

        if segments:
            index = 0
            for seg in segments:
                raw = seg.get("text") or seg.get("sentence") or ""
                text = _clean(raw).strip()
                if not text:
                    continue
                index += 1
                start = float(seg.get("start", 0)) / 1000.0
                end = float(seg.get("end", 0)) / 1000.0
                if end <= start:
                    end = start + 2.0
                parts.append(
                    f"{index}\n"
                    f"{_format_timestamp(start)} --> {_format_timestamp(end)}\n"
                    f"{text}\n"
                )
                pct = 20 + int(min(end / self.total_duration, 1.0) * 80)
                self.progress.emit(pct)
        else:
            text = _clean(item.get("text", "")).strip()
            if text:
                parts.append(
                    "1\n"
                    f"{_format_timestamp(0.0)} --> "
                    f"{_format_timestamp(self.total_duration)}\n"
                    f"{text}\n"
                )
        return "\n".join(parts)

    def run(self) -> None:  # noqa: D401 - QThread 入口
        tmp_dir = tempfile.mkdtemp(prefix="vmaker_")
        audio_path = str(Path(tmp_dir) / "audio.wav")
        try:
            self.status.emit("正在抽取音频…")
            try:
                code = self._extract_audio(audio_path)
            except OSError as exc:
                self.failed.emit(f"无法启动 ffmpeg：{exc}")
                return

            if self._cancelled:
                self.status.emit("已取消")
                return
            if code != 0 or not Path(audio_path).exists():
                self.failed.emit("音频抽取失败，请检查 ffmpeg 与输入文件。")
                return

            self.progress.emit(20)
            if self.cfg.engine == "api":
                self.status.emit("正在调用识别服务…")
                srt_text = self._transcribe_api(audio_path)
            elif self.cfg.engine == "funasr":
                srt_text = self._transcribe_funasr(audio_path)
            else:
                srt_text = self._transcribe_whisper(audio_path)
            if srt_text is None:
                return
            if self._cancelled:
                self.status.emit("已取消")
                return

            srt_path = str(Path(self.input_path).with_suffix(".srt"))
            try:
                Path(srt_path).write_text(srt_text, encoding="utf-8")
            except OSError as exc:
                self.failed.emit(f"无法写入字幕文件：{exc}")
                return

            self.progress.emit(100)
            self.status.emit("字幕已生成")
            self.finished_ok.emit(srt_path)
        finally:
            try:
                Path(audio_path).unlink(missing_ok=True)
                Path(tmp_dir).rmdir()
            except OSError:
                pass
