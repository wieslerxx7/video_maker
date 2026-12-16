# 视频处理工具

Windows 桌面工具：预览媒体、转码、录屏、视频剪辑，以及生成 SRT 字幕。

## 视频剪辑

在主窗口打开独立的「视频剪辑」窗口，导入多个视频，添加到同一条顺序视频轨。时间轴支持选中片段、拖动边界裁切、按播放头位置切段、删除和拖动重排，也可输入精确的起止时间。可按片段设置 0.5～2 倍速和原声音量；相邻片段可设置交叉溶解转场（时长不能超过片段可用范围），整段成片可设置画面片头/片尾淡入淡出。

在时间轴上拖动视频片段的主体到另一段：由后往前拖会插入目标之前，由前往后拖会插入目标之后；长时间轴可把鼠标停在左右边缘，让视图自动滚动。素材库的列表顺序不代表剪辑顺序，也不能在素材库内拖动排序。重排只改变视频轨；独立音频和文字仍停留在原来的成片时间，未改变相邻关系的转场会保留，失效的转场会移除并提示。如与已有淡入淡出等设置冲突，重排会被拒绝并提示，不会修改项目。

导入视频时，剪辑页面显示当前正在分析的文件和已处理数量；单个文件探测期间显示忙碌进度条。导入在后台运行，可以点击「取消导入」，当前文件探测结束后会停止后续文件，已成功导入的片段仍会保留；导入失败的文件会单独提示。

可导入多段背景音乐或配音音频，拖动、裁切并调整音量，与视频原声混合；「配音」在此指导入已有音频文件，剪辑器不提供麦克风内录音。可在文字轨手工添加标题或字幕文字并设置时段、位置、字号和颜色，导出时烧录到画面；不在剪辑器内自动识别语音或批量导入 SRT。编辑支持撤销/重做。

编辑时播放器显示当前源片段；点击「生成成片预览」后，等待临时成片渲染完成，才能检查转场、混音和文字的最终效果。项目变动后须重新生成成片预览。可保存/重开 `.vmproj` 项目：它只记录素材路径和编辑设置，不包含原视频/音频；移动素材后需在打开项目时重新定位。导出为 MP4（H.264/AAC），支持分辨率和帧率预设；默认按第一段视频的横竖方向输出 1080p/30fps，其他尺寸素材等比适配并留黑边。单文件版不内置额外字体：若目标电脑没有所输入文字的可用字形，字幕渲染会报错而非输出方框。

## 分享单文件版

`dist\VideoMaker.exe` 面向 Windows 10/11 64 位。分享这个 EXE 即可；对方不需要安装 Python、FFmpeg 或其他编程环境。预览、转码、剪辑和录屏可以离线使用；麦克风和系统声音录制仍取决于目标电脑的设备和系统权限。

**单文件版不内置语音模型或本地 Whisper/FunASR 库。** 要生成字幕，请在「设置」中选择并配置 OpenAI 兼容的语音识别 API 端点；这需要用户自行提供可用的本地识别服务或联网端点。没有该服务时，其余功能仍可离线使用。源码方式运行仍保留原来的本地识别引擎。

首次打开 EXE 时，PyInstaller 会在系统临时目录解包运行时，因此启动可能稍慢，且临时目录必须可写。没有代码签名的 EXE 可能触发 Windows SmartScreen/杀毒软件警告；此项目未提供签名证书。

## 构建 Windows x64 单文件版

在 Windows 10/11 x64 构建机上准备 Python 3.13 x64（或兼容项目依赖的 Python 3.x 版本）和 [uv](https://docs.astral.sh/uv/)。轻量构建依赖中包括 PyInstaller，以及 [Shaka 项目可追溯构建的 FFmpeg/FFprobe](https://github.com/shaka-project/static-ffmpeg-binaries) Windows 二进制：

```powershell
uv venv --python 3.13 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements-exe.txt
```

应用图标使用仓库根目录的 [screenshot_348.png](screenshot_348.png)，同时用于程序窗口和 EXE 文件图标。打包时会保留透明背景，自动生成 16～256 像素的多尺寸 ICO，并将图标嵌入单文件 EXE，无需额外安装图像处理依赖。替换这张正方形 PNG 后重新打包即可更新图标；原图需要随源码保留。

默认直接构建；脚本会从已安装的 Shaka 构建依赖中取出 FFmpeg/FFprobe，无需另外下载。也可以从 [FFmpeg 官方 Windows 构建入口](https://ffmpeg.org/download.html#build-windows) 所列的提供者取得 Windows x64 的 FFmpeg 包，解压并指定同一版本的 `bin\ffmpeg.exe` 与 `bin\ffprobe.exe`：

```powershell
.\build-exe.ps1
# 若使用自行准备的 FFmpeg：
.\build-exe.ps1 -FFmpegBinDir "C:\path\to\ffmpeg\bin"
```

所选构建须包含 `gdigrab`、`dshow` 输入，`libx264`、`libvpx-vp9`、`libopus` 编码器，以及剪辑用的裁切、拼接、转场、音频混合和画面叠加滤镜；脚本会检查这些能力。仓库不会提交下载的 FFmpeg 二进制。成功后产物位于 `dist\VideoMaker.exe`，脚本会输出大小及 SHA-256。直接从源码启动则需安装 `requirements.txt` 并配置系统 FFmpeg，然后运行 `python main.py`。

## 再分发前核对许可证

打包会分发 [FFmpeg](https://ffmpeg.org/legal.html)、[PySide6/Qt](https://doc.qt.io/qtforpython-6/licenses.html) 等第三方组件。默认的 [Shaka FFmpeg 构建](https://github.com/shaka-project/static-ffmpeg-binaries) 启用了 GPL 和 `libx264`。分享时请核对**实际选择的构建**、提供相应许可证/声明和对应版本的源码获取方式，并履行适用的再分发义务；私人分享也不应跳过检查。这个说明不是法律意见。

## 验证

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
```

除了单元测试，还应在目标 Windows 电脑上验证：双击启动、预览音视频、转码、剪辑窗口的多素材导入/切段/预览/导出、全屏/区域/窗口录屏及可用设备上的声音录制。构建机测试不能替代另一台电脑的驱动、权限和安全软件检查。
