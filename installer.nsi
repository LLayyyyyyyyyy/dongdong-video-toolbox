Unicode true

SetCompressor /SOLID lzma
SetCompressorDictSize 32

!include "MUI2.nsh"

!define APP_NAME "东东视频下载工具箱"
!define APP_VERSION "2.1.0"
!define APP_EXE "东东视频下载工具箱.exe"
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\DongDongToolbox"

Name "${APP_NAME} v2.1"
!ifndef OUTFILE
  !define OUTFILE "/home/antigravity/东东视频下载工具箱-v2.1-全离线安装程序.exe"
!endif
!ifndef RUNTIME_DIR
  !define RUNTIME_DIR "/tmp/win_stage/runtime"
!endif
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\DongDongToolbox"
InstallDirRegKey HKCU "${UNINSTALL_KEY}" "InstallLocation"
RequestExecutionLevel user

!define MUI_ICON "app/static/assets/app.ico"
!define MUI_UNICON "app/static/assets/app.ico"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TEXT "欢迎安装 ${APP_NAME} v2.1 全离线版！$\r$\n$\r$\n1. 全离线内置独立环境（Python 3.12 + FFmpeg + Deno + 全套高清解析组件），任意网络甚至断网环境都能秒装秒开。$\r$\n2. 安装前会自动关闭后台旧进程并清理旧版启动器/旧快捷方式，同时完整保留您原有的 data 与 downloads 视频数据。$\r$\n$\r$\n点击「下一步」选择安装路径即可开始。"
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP_EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "立即启动 ${APP_NAME} v2.1"
!define MUI_FINISHPAGE_SHOWREADME "$INSTDIR\README.md"
!define MUI_FINISHPAGE_SHOWREADME_TEXT "查看插件 3 步安装说明 (README.md)"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"

Section "${APP_NAME} v2.1（全离线内置完整运行环境）" SecMain
    SectionIn RO
    SetOverwrite on

    DetailPrint "正在检查并清理旧版进程、旧快捷方式与残余程序文件..."
    nsExec::ExecToStack 'taskkill /F /IM "${APP_EXE}" /T'
    Pop $0
    Pop $1
    nsExec::ExecToStack 'taskkill /F /IM "东东视频下载小助手.exe" /T'
    Pop $0
    Pop $1

    System::Call 'Kernel32::SetEnvironmentVariable(t "DD_INSTALL_DIR", t "$INSTDIR")'
    nsExec::ExecToStack 'powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $$_.ExecutablePath -and ($$_.ExecutablePath.StartsWith($$env:DD_INSTALL_DIR, [System.StringComparison]::OrdinalIgnoreCase) -or $$_.ExecutablePath -like \"*DongDongToolbox*\") } | ForEach-Object { Stop-Process -Id $$_.ProcessId -Force -ErrorAction SilentlyContinue }"'
    Pop $0
    Pop $1
    Sleep 400

    ; Clean legacy shortcuts & stale desktop EXE while keeping user data/downloads safe
    Delete "$DESKTOP\${APP_NAME}.lnk"
    Delete "$DESKTOP\东东视频下载小助手.lnk"
    Delete "$DESKTOP\${APP_EXE}"
    Delete "$DESKTOP\东东视频下载小助手.exe"
    RMDir /r "$SMPROGRAMS\${APP_NAME}"
    RMDir /r "$SMPROGRAMS\东东视频下载小助手"

    ; Clean old code/runtime directories cleanly before extracting v2.1 (preserving data/ and downloads/)
    Delete "$INSTDIR\${APP_EXE}"
    Delete "$INSTDIR\东东视频下载小助手.exe"
    Delete "$INSTDIR\start.bat"
    Delete "$INSTDIR\requirements.txt"
    Delete "$INSTDIR\README.md"
    RMDir /r "$INSTDIR\app"
    RMDir /r "$INSTDIR\browser-extension"
    RMDir /r "$INSTDIR\launcher"
    RMDir /r "$INSTDIR\runtime"

    SetOutPath "$INSTDIR"

    File "东东视频下载工具箱.exe"
    File "start.bat"
    File "requirements.txt"
    File "README.md"

    SetOutPath "$INSTDIR\app"
    File /r /x __pycache__ /x *.pyc /x *.pyo "app\*"

    SetOutPath "$INSTDIR\browser-extension"
    File /r "browser-extension\*"

    SetOutPath "$INSTDIR\launcher"
    File "launcher\bootstrap.ps1"
    File "launcher\launcher.c"
    File "launcher\resource.rc"

    SetOutPath "$INSTDIR\runtime"
    File /r /x __pycache__ /x *.pyc "${RUNTIME_DIR}\*"

    CreateDirectory "$INSTDIR\data"
    CreateDirectory "$INSTDIR\data\cookies"
    CreateDirectory "$INSTDIR\downloads"

    WriteUninstaller "$INSTDIR\Uninstall.exe"

    WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "${APP_NAME} v2.1"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${APP_VERSION}"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "DongDong Open Source"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\${APP_EXE}"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'

    SetOutPath "$INSTDIR"
    CreateShortCut "$DESKTOP\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
    CreateDirectory "$SMPROGRAMS\${APP_NAME}"
    CreateShortCut "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
    CreateShortCut "$SMPROGRAMS\${APP_NAME}\打开浏览器插件文件夹.lnk" "explorer.exe" '"$INSTDIR\browser-extension"' "$INSTDIR\${APP_EXE}" 0
    CreateShortCut "$SMPROGRAMS\${APP_NAME}\卸载 ${APP_NAME}.lnk" "$INSTDIR\Uninstall.exe"

    DetailPrint "正在校验离线运行环境完整性..."
    IfFileExists "$INSTDIR\${APP_EXE}" +2 0
      Abort "安装失败：未能写入主程序 ${APP_EXE}（请检查是否被杀毒软件拦截）。"
    IfFileExists "$INSTDIR\runtime\python.exe" +2 0
      Abort "安装失败：未能写入内置 Python 运行环境（请检查磁盘空间或安全软件拦截）。"
    nsExec::ExecToStack '"$INSTDIR\runtime\python.exe" -c "import fastapi, uvicorn, yt_dlp, openpyxl, python_multipart, deno, imageio_ffmpeg, certifi"'
    Pop $0
    Pop $1
    StrCmp $0 "0" +2 0
      Abort "安装后运行组件自检未通过（退出码 $0）：$1"
    DetailPrint "离线运行环境校验通过，安装完成！"
SectionEnd

Section "Uninstall"
    Delete "$DESKTOP\${APP_NAME}.lnk"
    RMDir /r "$SMPROGRAMS\${APP_NAME}"

    Delete "$INSTDIR\${APP_EXE}"
    Delete "$INSTDIR\start.bat"
    Delete "$INSTDIR\requirements.txt"
    Delete "$INSTDIR\README.md"
    Delete "$INSTDIR\Uninstall.exe"

    RMDir /r "$INSTDIR\app"
    RMDir /r "$INSTDIR\browser-extension"
    RMDir /r "$INSTDIR\launcher"
    RMDir /r "$INSTDIR\runtime"
    ; Keep user data & downloads folders unless empty
    RMDir "$INSTDIR\data"
    RMDir "$INSTDIR\downloads"
    RMDir "$INSTDIR"

    DeleteRegKey HKCU "${UNINSTALL_KEY}"
SectionEnd
