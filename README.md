# 视频处理工具

Windows 桌面工具：预览媒体、转码、录屏，以及生成 SRT 字幕。

## 分享单文件版

`dist\VideoMaker.exe` 面向 Windows 10/11 64 位。分享这个 EXE 即可；对方不需要安装 Python、FFmpeg 或其他编程环境。预览、转码和录屏可以离线使用；麦克风和系统声音录制仍取决于目标电脑的设备和系统权限。

**单文件版不内置语音模型或本地 Whisper/FunASR 库。** 要生成字幕，请在「设置」中选择并配置 OpenAI 兼容的语音识别 API 端点；这需要用户自行提供可用的本地识别服务或联网端点。没有该服务时，其余功能仍可离线使用。源码方式运行仍保留原来的本地识别引擎。

首次打开 EXE 时，PyInstaller 会在系统临时目录解包运行时，因此启动可能稍慢，且临时目录必须可写。没有代码签名的 EXE 可能触发 Windows SmartScreen/杀毒软件警告；此项目未提供签名证书。

## 构建 Windows x64 单文件版

在 Windows 10/11 x64 构建机上准备 Python 3.13 x64（或兼容项目依赖的 Python 3.x 版本）和 [uv](https://docs.astral.sh/uv/)。轻量构建依赖中包括 PyInstaller，以及 [Shaka 项目可追溯构建的 FFmpeg/FFprobe](https://github.com/shaka-project/static-ffmpeg-binaries) Windows 二进制：

```powershell
uv venv --python 3.13 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements-exe.txt
```

默认直接构建；脚本会从已安装的 Shaka 构建依赖中取出 FFmpeg/FFprobe，无需另外下载。也可以从 [FFmpeg 官方 Windows 构建入口](https://ffmpeg.org/download.html#build-windows) 所列的提供者取得 Windows x64 的 FFmpeg 包，解压并指定同一版本的 `bin\ffmpeg.exe` 与 `bin\ffprobe.exe`：

```powershell
.\build-exe.ps1
# 若使用自行准备的 FFmpeg：
.\build-exe.ps1 -FFmpegBinDir "C:\path\to\ffmpeg\bin"
```

所选构建须包含 `gdigrab`、`dshow` 输入和 `libx264`、`libvpx-vp9`、`libopus` 编码器；脚本会检查这些能力。仓库不会提交下载的 FFmpeg 二进制。成功后产物位于 `dist\VideoMaker.exe`，脚本会输出大小及 SHA-256。直接从源码启动则需安装 `requirements.txt` 并配置系统 FFmpeg，然后运行 `python main.py`。

## 再分发前核对许可证

打包会分发 [FFmpeg](https://ffmpeg.org/legal.html)、[PySide6/Qt](https://doc.qt.io/qtforpython-6/licenses.html) 等第三方组件。默认的 [Shaka FFmpeg 构建](https://github.com/shaka-project/static-ffmpeg-binaries) 启用了 GPL 和 `libx264`。分享时请核对**实际选择的构建**、提供相应许可证/声明和对应版本的源码获取方式，并履行适用的再分发义务；私人分享也不应跳过检查。这个说明不是法律意见。

## 验证

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
```

除了单元测试，还应在目标 Windows 电脑上验证：双击启动、预览音视频、转码、全屏/区域/窗口录屏及可用设备上的声音录制。构建机测试不能替代另一台电脑的驱动、权限和安全软件检查。
