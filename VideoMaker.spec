# -*- mode: python ; coding: utf-8 -*-
import os
from pathlib import Path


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
    datas=[],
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
)
