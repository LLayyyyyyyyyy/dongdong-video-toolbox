$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13
[System.Net.WebRequest]::DefaultWebProxy.Credentials = [System.Net.CredentialCache]::DefaultNetworkCredentials

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir
Set-Location $RootDir

$DataDir = Join-Path $RootDir "data"
New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
try { Start-Transcript -Path (Join-Path $DataDir "bootstrap.log") -Force | Out-Null } catch {}

$RuntimeDir = Join-Path $RootDir "runtime"
$PyExe = Join-Path $RuntimeDir "python.exe"
$ReqFile = Join-Path $RootDir "requirements.txt"

Write-Host "=====================================================" -ForegroundColor Cyan
Write-Host "   东东视频下载工具箱 · 备用运行环境修复与安装" -ForegroundColor Cyan
Write-Host "=====================================================" -ForegroundColor Cyan

function Download-WithFallback {
    param([string[]]$Urls, [string]$OutFile)
    foreach ($u in $Urls) {
        try {
            Write-Host "正在尝试下载: $u" -ForegroundColor Gray
            Invoke-WebRequest -Uri $u -OutFile $OutFile -TimeoutSec 90 -UseBasicParsing
            if ((Test-Path $OutFile) -and ((Get-Item $OutFile).Length -gt 10240)) {
                return $true
            }
        } catch {
            Write-Host "当前线路超时或不可达，自动切换下一镜像源..." -ForegroundColor Yellow
        }
    }
    return $false
}

if (-not (Test-Path $PyExe)) {
    Write-Host "[1/3] 正在安装独立便携版 Python 3.12..." -ForegroundColor Green
    New-Item -ItemType Directory -Path $RuntimeDir -Force | Out-Null
    $PyZip = Join-Path $env:TEMP "dd_py312_embed.zip"
    $PyUrls = @(
        "https://registry.npmmirror.com/-/binary/python/3.12.8/python-3.12.8-embed-amd64.zip",
        "https://repo.huaweicloud.com/python/3.12.8/python-3.12.8-embed-amd64.zip",
        "https://mirrors.tuna.tsinghua.edu.cn/python/3.12.8/python-3.12.8-embed-amd64.zip",
        "https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip"
    )
    if (-not (Download-WithFallback -Urls $PyUrls -OutFile $PyZip)) {
        Write-Host "[失败] 无法下载便携版 Python。推荐使用【东东视频下载工具箱-v2.1-全离线安装程序.exe】离线安装。" -ForegroundColor Red
        try { Stop-Transcript | Out-Null } catch {}
        exit 1
    }
    Expand-Archive -Path $PyZip -DestinationPath $RuntimeDir -Force
    Remove-Item $PyZip -Force -ErrorAction SilentlyContinue
}

$PthFile = Get-ChildItem -Path $RuntimeDir -Filter "python*._pth" | Select-Object -First 1
if ($PthFile) {
    Set-Content -Path $PthFile.FullName -Value @("python312.zip", ".", "Lib\site-packages", "..", "import site") -Encoding ASCII
}

$env:PYTHONPATH = $RootDir
& $PyExe -c "import fastapi, uvicorn, yt_dlp, openpyxl, python_multipart, deno, imageio_ffmpeg, certifi" 2>$null
if ($LASTEXITCODE -eq 0) {
    Write-Host "✓ 内置运行环境已完好就绪！" -ForegroundColor Green
    try { Stop-Transcript | Out-Null } catch {}
    exit 0
}

$PipCheck = & $PyExe -c "import pip" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[2/3] 正在激活组件安装器 (pip)..." -ForegroundColor Green
    $GetPip = Join-Path $env:TEMP "dd_get_pip.py"
    $PipUrls = @(
        "https://mirrors.aliyun.com/pypi/get-pip.py",
        "https://bootstrap.pypa.io/get-pip.py"
    )
    if (-not (Download-WithFallback -Urls $PipUrls -OutFile $GetPip)) {
        Write-Host "[失败] 无法获取 pip。" -ForegroundColor Red
        try { Stop-Transcript | Out-Null } catch {}
        exit 1
    }
    & $PyExe $GetPip --no-warn-script-location -i https://pypi.tuna.tsinghua.edu.cn/simple --trusted-host pypi.tuna.tsinghua.edu.cn
    if ($LASTEXITCODE -ne 0) {
        & $PyExe $GetPip --no-warn-script-location
    }
    Remove-Item $GetPip -Force -ErrorAction SilentlyContinue
}

Write-Host "[3/3] 正在补齐核心运行组件..." -ForegroundColor Green
$Mirrors = @(
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple/",
    "https://pypi.org/simple"
)
$pipOk = $false
foreach ($m in $Mirrors) {
    & $PyExe -m pip install -r $ReqFile --no-warn-script-location --disable-pip-version-check -i $m --trusted-host ([Uri]$m).Host
    if ($LASTEXITCODE -eq 0) {
        $pipOk = $true
        break
    }
}
if (-not $pipOk) {
    Write-Host "[失败] 补齐组件失败，请查看 data\bootstrap.log" -ForegroundColor Red
    try { Stop-Transcript | Out-Null } catch {}
    exit 1
}

& $PyExe -c "import fastapi, uvicorn, yt_dlp, openpyxl, python_multipart, deno, imageio_ffmpeg, certifi; print('ALL_READY')"
$code = $LASTEXITCODE
try { Stop-Transcript | Out-Null } catch {}
exit $code
