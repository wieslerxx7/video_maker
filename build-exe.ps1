param(
    [string] $FFmpegBinDir = "",
    [string] $PythonExe = ""
)

$ErrorActionPreference = "Stop"
if (-not [Environment]::Is64BitOperatingSystem -or $env:OS -ne "Windows_NT") {
    throw "Build the EXE on 64-bit Windows."
}

if (-not $PythonExe) {
    $PythonExe = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
}
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Python environment not found: $PythonExe. Install requirements-exe.txt first."
}
$PythonExe = (Resolve-Path -LiteralPath $PythonExe).Path
$pythonBits = & $PythonExe -c "import sys; print(64 if sys.maxsize > 2**32 else 32)"
if ($LASTEXITCODE -ne 0 -or $pythonBits -ne "64") {
    throw "A working 64-bit Python interpreter is required: $PythonExe"
}

if ($FFmpegBinDir) {
    $binDir = (Resolve-Path -LiteralPath $FFmpegBinDir).Path
    $ffmpeg = Join-Path $binDir "ffmpeg.exe"
    $ffprobe = Join-Path $binDir "ffprobe.exe"
} else {
    $wheelDir = & $PythonExe -c "from importlib.resources import files; print(files('streamer_binaries'))"
    if ($LASTEXITCODE -ne 0) {
        throw "The FFmpeg build dependency is missing. Install requirements-exe.txt first."
    }
    $ffmpeg = Join-Path $wheelDir "ffmpeg-win-x64.exe"
    $ffprobe = Join-Path $wheelDir "ffprobe-win-x64.exe"
}
foreach ($path in @($ffmpeg, $ffprobe)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Missing required binary: $path"
    }
}

$ffmpegVersionOutput = @(& $ffmpeg -version 2>&1)
if ($LASTEXITCODE -ne 0) {
    throw "ffmpeg.exe could not start: $ffmpeg"
}
$ffprobeVersionOutput = @(& $ffprobe -version 2>&1)
if ($LASTEXITCODE -ne 0) {
    throw "ffprobe.exe could not start: $ffprobe"
}
$ffmpegVersion = [regex]::Match($ffmpegVersionOutput[0], '^ffmpeg version (\S+)').Groups[1].Value
$ffprobeVersion = [regex]::Match($ffprobeVersionOutput[0], '^ffprobe version (\S+)').Groups[1].Value
if (-not $ffmpegVersion -or $ffmpegVersion -ne $ffprobeVersion) {
    throw "ffmpeg.exe and ffprobe.exe must be from the same version."
}
$encoders = (& $ffmpeg -hide_banner -encoders 2>&1) -join "`n"
if ($LASTEXITCODE -ne 0) {
    throw "Could not query FFmpeg encoders: $ffmpeg"
}
foreach ($encoder in @("libx264", "libvpx-vp9", "libopus")) {
    if ($encoders -notmatch ("(?m)^\s*[VAS][A-Z.]{5}\s+" + [regex]::Escape($encoder) + "(?:\s|$)")) {
        throw "FFmpeg is missing the required encoder: $encoder"
    }
}
$devices = (& $ffmpeg -hide_banner -devices 2>&1) -join "`n"
if ($LASTEXITCODE -ne 0) {
    throw "Could not query FFmpeg capture devices: $ffmpeg"
}
foreach ($device in @("gdigrab", "dshow")) {
    if ($devices -notmatch ("(?m)^\s*D\s+" + [regex]::Escape($device) + "(?:\s|$)")) {
        throw "FFmpeg is missing the required capture device: $device"
    }
}
$filters = (& $ffmpeg -hide_banner -filters 2>&1) -join "`n"
if ($LASTEXITCODE -ne 0) {
    throw "Could not query FFmpeg filters: $ffmpeg"
}
foreach ($filter in @(
    "trim", "atrim", "setpts", "asetpts", "settb", "setsar",
    "concat", "xfade", "acrossfade", "fade", "tpad", "overlay",
    "atempo", "volume", "amix", "anull", "anullsrc",
    "aresample", "aformat", "apad", "adelay",
    "scale", "pad", "fps", "format"
)) {
    if ($filters -notmatch ("(?m)^[ \t]*[TSC.]{2,3}[ \t]+" + [regex]::Escape($filter) + "(?:[ \t]|$)")) {
        throw "FFmpeg is missing the required export filter: $filter"
    }
}

if (-not $FFmpegBinDir) {
    $binDir = Join-Path $PSScriptRoot "vendor\ffmpeg\bin"
    New-Item -ItemType Directory -Force -Path $binDir | Out-Null
    Copy-Item -LiteralPath $ffmpeg -Destination (Join-Path $binDir "ffmpeg.exe") -Force
    Copy-Item -LiteralPath $ffprobe -Destination (Join-Path $binDir "ffprobe.exe") -Force
}
$env:VIDEO_MAKER_FFMPEG_BIN_DIR = $binDir
Write-Output "Bundling FFmpeg/FFprobe version $ffmpegVersion"
Push-Location $PSScriptRoot
try {
    & $PythonExe -m PyInstaller --noconfirm "VideoMaker.spec"
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

$output = Join-Path $PSScriptRoot "dist\VideoMaker.exe"
if (-not (Test-Path -LiteralPath $output -PathType Leaf)) {
    throw "PyInstaller did not produce: $output"
}
Write-Output "Built: $output"
Write-Output "Size: $((Get-Item -LiteralPath $output).Length) bytes"
Write-Output "SHA-256: $((Get-FileHash -LiteralPath $output -Algorithm SHA256).Hash)"
