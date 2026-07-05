"""应用配置的读写。

配置以 JSON 形式持久化到用户主目录下的 ``~/.video_maker/config.json``，
不依赖 Qt，方便独立测试与复用。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

CONFIG_DIR = Path.home() / ".video_maker"
CONFIG_PATH = CONFIG_DIR / "config.json"


@dataclass
class AppConfig:
    """应用可持久化配置。

    Attributes:
        engine: 识别引擎，``funasr``（达摩院中文，准确率最高）/
            ``faster_whisper`` 本地库 / ``api`` 端点。
        whisper_model: faster-whisper 模型名（如 small/large-v3）或本地模型目录。
        whisper_device: 推理设备，``cpu`` 或 ``cuda``（FunASR 亦复用此项）。
        whisper_compute_type: 计算精度，如 ``int8``/``float16``。
        funasr_model: FunASR 模型名，如 ``iic/SenseVoiceSmall``/``paraformer-zh``。
        api_base: OpenAI 兼容端点的基础地址（不含 ``/audio/transcriptions``）。
        api_key: 访问端点的密钥，本地服务通常可留空。
        model: API 模式下语音识别使用的模型名。
        language: 识别语言，``auto`` 表示自动检测。
        ffmpeg_dir: 自定义 ffmpeg/ffprobe 所在目录，留空则使用系统 PATH。
        model_cache_dir: FunASR/ModelScope 模型缓存目录，留空则用默认位置。
    """

    engine: str = "faster_whisper"
    whisper_model: str = "small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    funasr_model: str = "paraformer-zh"
    api_base: str = "http://localhost:11434/v1"
    api_key: str = ""
    model: str = "whisper-1"
    language: str = "auto"
    ffmpeg_dir: str = ""
    model_cache_dir: str = ""

    @classmethod
    def load(cls) -> "AppConfig":
        """从磁盘加载配置；文件缺失或损坏时返回默认配置。"""
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                known = {
                    key: data[key]
                    for key in cls.__dataclass_fields__
                    if key in data
                }
                return cls(**known)
            except (json.JSONDecodeError, OSError, TypeError):
                return cls()
        return cls()

    def save(self) -> None:
        """将当前配置写入磁盘。"""
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
