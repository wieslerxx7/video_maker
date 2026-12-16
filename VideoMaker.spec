# -*- mode: python ; coding: utf-8 -*-
import os
import struct
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage


icon_source = Path(SPECPATH) / "screenshot_348.png"
icon_image = QImage(str(icon_source))
if icon_image.isNull() or icon_image.width() != icon_image.height():
    raise ValueError(f"Application icon must be a readable square image: {icon_source}")

icon_sizes = (16, 20, 24, 32, 40, 48, 64, 128, 256)
icon_entries = []
icon_frames = []
offset = 6 + 16 * len(icon_sizes)
for size in icon_sizes:
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise RuntimeError("Cannot allocate an icon image buffer")
    frame = icon_image.scaled(
        size, size, Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    if not frame.save(buffer, "PNG"):
        raise RuntimeError(f"Cannot encode the {size}px application icon")
    data = bytes(buffer.data())
    buffer.close()
    # A zero dimension in an ICO directory entry represents 256 pixels.
    dimension = 0 if size == 256 else size
    icon_entries.append(struct.pack(
        "<BBBBHHII", dimension, dimension, 0, 0, 1, 32, len(data), offset,
    ))
    icon_frames.append(data)
    offset += len(data)

icon_file = Path(SPECPATH) / "build" / "VideoMaker.ico"
icon_file.parent.mkdir(parents=True, exist_ok=True)
icon_file.write_bytes(
    struct.pack("<HHH", 0, 1, len(icon_sizes))
    + b"".join(icon_entries) + b"".join(icon_frames)
)

ffmpeg_bin_dir = os.environ.get("VIDEO_MAKER_FFMPEG_BIN_DIR")
if not ffmpeg_bin_dir:
    raise RuntimeError("Set VIDEO_MAKER_FFMPEG_BIN_DIR using build-exe.ps1")

ffmpeg_files = [
    Path(ffmpeg_bin_dir) / name for name in ("ffmpeg.exe", "ffprobe.exe")
]
for path in ffmpeg_files:
    if not path.is_file():
        raise FileNotFoundError(f"Missing FFmpeg executable: {path}")

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[(str(path), ".") for path in ffmpeg_files],
    datas=[(str(icon_source), ".")],
    hiddenimports=["pyaudiowpatch"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["faster_whisper", "funasr", "torch", "torchaudio"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="VideoMaker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(icon_file),
)
