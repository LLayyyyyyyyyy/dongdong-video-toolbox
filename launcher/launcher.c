#define _CRT_SECURE_NO_WARNINGS
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <iphlpapi.h>
#include <psapi.h>
#include <shellapi.h>
#include <wchar.h>
#include <string.h>

#define APP_TITLE_W L"东东视频下载工具箱 v2.8.5"
#define APP_PORT 8765

static int dir_exists_w(const wchar_t *path) {
    DWORD a = GetFileAttributesW(path);
    return (a != INVALID_FILE_ATTRIBUTES && (a & FILE_ATTRIBUTE_DIRECTORY));
}

static int file_exists_w(const wchar_t *path) {
    DWORD a = GetFileAttributesW(path);
    return (a != INVALID_FILE_ATTRIBUTES && !(a & FILE_ATTRIBUTE_DIRECTORY));
}

static void read_log_snippet_w(const wchar_t *logPath, wchar_t *outBuf, size_t maxChars) {
    if (!outBuf || maxChars == 0) return;
    outBuf[0] = L'\0';

    HANDLE h = CreateFileW(
        logPath,
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        NULL,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        NULL
    );
    if (h == INVALID_HANDLE_VALUE) {
        _snwprintf(outBuf, maxChars - 1, L"（未生成日志文件，可能被杀毒软件或权限拦截）");
        outBuf[maxChars - 1] = L'\0';
        return;
    }

    LARGE_INTEGER size;
    if (!GetFileSizeEx(h, &size) || size.QuadPart <= 0) {
        CloseHandle(h);
        _snwprintf(outBuf, maxChars - 1, L"（日志文件为空）");
        outBuf[maxChars - 1] = L'\0';
        return;
    }

    DWORD readSize = (size.QuadPart > 900) ? 900 : (DWORD)size.QuadPart;
    if (size.QuadPart > 900) {
        LARGE_INTEGER offset;
        offset.QuadPart = size.QuadPart - 900;
        SetFilePointerEx(h, offset, NULL, FILE_BEGIN);
    }

    char raw[904];
    DWORD got = 0;
    BOOL ok = ReadFile(h, raw, readSize, &got, NULL);
    CloseHandle(h);
    if (!ok || got == 0) {
        _snwprintf(outBuf, maxChars - 1, L"（无法读取日志内容）");
        outBuf[maxChars - 1] = L'\0';
        return;
    }
    raw[got] = '\0';

    int wlen = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, raw, (int)got, outBuf, (int)(maxChars - 1));
    if (wlen <= 0) {
        wlen = MultiByteToWideChar(CP_ACP, 0, raw, (int)got, outBuf, (int)(maxChars - 1));
    }
    if (wlen > 0 && (size_t)wlen < maxChars) {
        outBuf[wlen] = L'\0';
    } else {
        outBuf[maxChars - 1] = L'\0';
    }
}

static int is_port_in_use(void) {
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) return 0;
    DWORD timeoutMs = 400;
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char *)&timeoutMs, sizeof(timeoutMs));
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char *)&timeoutMs, sizeof(timeoutMs));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(APP_PORT);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int connected = (connect(s, (struct sockaddr *)&addr, sizeof(addr)) == 0);
    closesocket(s);
    return connected;
}

static int response_is_dongdong_health(const char *buf) {
    if (!buf) return 0;
    int is200 = (strstr(buf, "200 OK") != NULL || strstr(buf, "200 ok") != NULL || strstr(buf, "HTTP/1.1 200") != NULL || strstr(buf, "HTTP/1.0 200") != NULL);
    if (!is200) return 0;
    return (
        strstr(buf, "\"ok\"") != NULL ||
        strstr(buf, "\"app_name\"") != NULL ||
        strstr(buf, "dongdong") != NULL ||
        strstr(buf, "DongDong") != NULL
    );
}

static int is_server_alive_once(DWORD timeoutMs) {
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) return 0;

    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, (const char *)&timeoutMs, sizeof(timeoutMs));
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, (const char *)&timeoutMs, sizeof(timeoutMs));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(APP_PORT);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

    if (connect(s, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        closesocket(s);
        return 0;
    }

    const char *req = "GET /api/health HTTP/1.0\r\nHost: 127.0.0.1:8765\r\nConnection: close\r\n\r\n";
    send(s, req, (int)strlen(req), 0);

    char buf[4096];
    int total = 0;
    while (total < (int)sizeof(buf) - 1) {
        int n = recv(s, buf + total, (int)sizeof(buf) - 1 - total, 0);
        if (n <= 0) break;
        total += n;
        buf[total] = '\0';
        if (response_is_dongdong_health(buf)) {
            closesocket(s);
            return 1;
        }
    }
    closesocket(s);
    if (total <= 0) return 0;
    buf[total] = '\0';
    return response_is_dongdong_health(buf);
}

static int is_server_alive(void) {
    return is_server_alive_once(2000);
}

static int is_server_alive_retry(int attempts, DWORD gapMs) {
    for (int i = 0; i < attempts; i++) {
        if (is_server_alive_once(2000)) return 1;
        if (i + 1 < attempts) Sleep(gapMs);
    }
    return 0;
}

static DWORD find_pid_on_port(int port) {
    DWORD size = 0;
    if (GetExtendedTcpTable(NULL, &size, FALSE, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0) != ERROR_INSUFFICIENT_BUFFER) {
        return 0;
    }
    if (size == 0) return 0;
    PMIB_TCPTABLE_OWNER_PID table = (PMIB_TCPTABLE_OWNER_PID)HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, size);
    if (!table) return 0;
    DWORD pid = 0;
    if (GetExtendedTcpTable(table, &size, FALSE, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0) == NO_ERROR) {
        for (DWORD i = 0; i < table->dwNumEntries; i++) {
            if (ntohs((u_short)table->table[i].dwLocalPort) == (u_short)port) {
                pid = table->table[i].dwOwningPid;
                break;
            }
        }
    }
    HeapFree(GetProcessHeap(), 0, table);
    return pid;
}

static int get_process_image_path(DWORD pid, wchar_t *outPath, DWORD maxChars) {
    if (!pid || !outPath || maxChars == 0) return 0;
    outPath[0] = L'\0';
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!h) return 0;
    DWORD len = maxChars;
    BOOL ok = QueryFullProcessImageNameW(h, 0, outPath, &len);
    CloseHandle(h);
    return ok ? 1 : 0;
}

static const wchar_t *path_basename_w(const wchar_t *path) {
    if (!path || !path[0]) return L"未知进程";
    const wchar_t *slash = wcsrchr(path, L'\\');
    return slash ? (slash + 1) : path;
}

static int is_our_process_path(const wchar_t *procPath, const wchar_t *exeDir) {
    if (!procPath || !procPath[0] || !exeDir || !exeDir[0]) return 0;
    size_t dlen = wcslen(exeDir);
    if (_wcsnicmp(procPath, exeDir, dlen) == 0 && (procPath[dlen] == L'\\' || procPath[dlen] == L'\0')) {
        return 1;
    }
    return 0;
}

static int is_python_process_path(const wchar_t *procPath) {
    if (!procPath || !procPath[0]) return 0;
    const wchar_t *base = path_basename_w(procPath);
    return (_wcsicmp(base, L"python.exe") == 0 || _wcsicmp(base, L"pythonw.exe") == 0);
}

static int terminate_pid_and_wait_port(DWORD pid) {
    if (!pid || pid == GetCurrentProcessId()) return 0;
    HANDLE h = OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, FALSE, pid);
    if (!h) return 0;
    BOOL ok = TerminateProcess(h, 0);
    if (ok) {
        WaitForSingleObject(h, 3000);
    }
    CloseHandle(h);
    if (!ok) return 0;
    for (int i = 0; i < 20; i++) {
        if (!is_port_in_use()) return 1;
        Sleep(150);
    }
    return !is_port_in_use();
}

static void open_app_window(const wchar_t *url) {
    const wchar_t *envVars[3] = { L"PROGRAMFILES(X86)", L"PROGRAMFILES", L"LOCALAPPDATA" };
    const wchar_t *subPaths[2] = {
        L"\\Microsoft\\Edge\\Application\\msedge.exe",
        L"\\Google\\Chrome\\Application\\chrome.exe"
    };

    for (int j = 0; j < 2; j++) {
        for (int i = 0; i < 3; i++) {
            wchar_t base[MAX_PATH] = {0};
            if (!GetEnvironmentVariableW(envVars[i], base, MAX_PATH)) continue;
            wchar_t exePath[MAX_PATH] = {0};
            _snwprintf(exePath, MAX_PATH - 1, L"%ls%ls", base, subPaths[j]);
            if (file_exists_w(exePath)) {
                wchar_t cmdLine[1024] = {0};
                _snwprintf(cmdLine, 1023, L"\"%ls\" --app=%ls --window-size=1360,880", exePath, url);
                STARTUPINFOW si;
                PROCESS_INFORMATION pi;
                ZeroMemory(&si, sizeof(si));
                ZeroMemory(&pi, sizeof(pi));
                si.cb = sizeof(si);
                if (CreateProcessW(exePath, cmdLine, NULL, NULL, FALSE, 0, NULL, NULL, &si, &pi)) {
                    CloseHandle(pi.hThread);
                    CloseHandle(pi.hProcess);
                    return;
                }
            }
        }
    }
    ShellExecuteW(NULL, L"open", url, NULL, NULL, SW_SHOWNORMAL);
}

static int verify_python_deps(const wchar_t *pyExe, const wchar_t *workDir, const wchar_t *logPath) {
    if (!file_exists_w(pyExe)) return 0;
    wchar_t cmdLine[1200] = {0};
    _snwprintf(
        cmdLine,
        1199,
        L"\"%ls\" -c \"import fastapi, uvicorn, yt_dlp, openpyxl, python_multipart, deno, imageio_ffmpeg, certifi\"",
        pyExe
    );

    SECURITY_ATTRIBUTES sa;
    sa.nLength = sizeof(sa);
    sa.lpSecurityDescriptor = NULL;
    sa.bInheritHandle = TRUE;
    HANDLE hLog = CreateFileW(
        logPath,
        GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        &sa,
        CREATE_ALWAYS,
        FILE_ATTRIBUTE_NORMAL,
        NULL
    );
    HANDLE hNul = CreateFileW(
        L"NUL",
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        &sa,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        NULL
    );

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;
    if (hLog != INVALID_HANDLE_VALUE) {
        si.dwFlags |= STARTF_USESTDHANDLES;
        si.hStdInput = (hNul != INVALID_HANDLE_VALUE) ? hNul : GetStdHandle(STD_INPUT_HANDLE);
        si.hStdOutput = hLog;
        si.hStdError = hLog;
    }

    if (!CreateProcessW(pyExe, cmdLine, NULL, NULL, hLog != INVALID_HANDLE_VALUE, CREATE_NO_WINDOW, NULL, workDir, &si, &pi)) {
        if (hNul != INVALID_HANDLE_VALUE) CloseHandle(hNul);
        if (hLog != INVALID_HANDLE_VALUE) CloseHandle(hLog);
        return 0;
    }
    DWORD waitRes = WaitForSingleObject(pi.hProcess, 60000);
    DWORD exitCode = 1;
    if (waitRes == WAIT_OBJECT_0) {
        GetExitCodeProcess(pi.hProcess, &exitCode);
    } else {
        TerminateProcess(pi.hProcess, 1);
    }
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    if (hNul != INVALID_HANDLE_VALUE) CloseHandle(hNul);
    if (hLog != INVALID_HANDLE_VALUE) CloseHandle(hLog);
    return exitCode == 0;
}

static int run_bootstrap(const wchar_t *exeDir, const wchar_t *exePath) {
    wchar_t scriptPath[MAX_PATH] = {0};
    _snwprintf(scriptPath, MAX_PATH - 1, L"%ls\\launcher\\bootstrap.ps1", exeDir);
    if (!file_exists_w(scriptPath)) {
        wchar_t msg[1200] = {0};
        _snwprintf(
            msg,
            1199,
            L"当前路径未包含内置离线环境 runtime\\，且缺失安装脚本 launcher\\bootstrap.ps1。\n\n当前程序路径：\n%ls\n\n请重新运行【东东视频下载工具箱-v2.8.5-全离线安装程序.exe】进行修复安装。",
            exePath
        );
        MessageBoxW(NULL, msg, APP_TITLE_W, MB_OK | MB_ICONERROR);
        return 0;
    }

    wchar_t cmdLine[1200] = {0};
    _snwprintf(
        cmdLine,
        1199,
        L"powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"%ls\"",
        scriptPath
    );

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_SHOWNORMAL;

    if (!CreateProcessW(NULL, cmdLine, NULL, NULL, FALSE, 0, NULL, exeDir, &si, &pi)) {
        wchar_t msg[1024] = {0};
        _snwprintf(
            msg,
            1023,
            L"无法启动 PowerShell 补齐环境。\n\n当前程序路径：\n%ls\n\n建议直接下载【东东视频下载工具箱-v2.8.5-全离线安装程序.exe】免网安装。",
            exePath
        );
        MessageBoxW(NULL, msg, APP_TITLE_W, MB_OK | MB_ICONERROR);
        return 0;
    }
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exitCode = 1;
    GetExitCodeProcess(pi.hProcess, &exitCode);
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return exitCode == 0;
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, PWSTR pCmdLine, int nCmdShow) {
    (void)hInst;
    (void)hPrev;
    (void)pCmdLine;
    (void)nCmdShow;

    WSADATA wsa;
    WSAStartup(MAKEWORD(2, 2), &wsa);

    wchar_t exePath[MAX_PATH] = {0};
    wchar_t exeDir[MAX_PATH] = {0};
    GetModuleFileNameW(NULL, exePath, MAX_PATH - 1);
    wcscpy(exeDir, exePath);
    wchar_t *slash = wcsrchr(exeDir, L'\\');
    if (slash) *slash = L'\0';
    SetCurrentDirectoryW(exeDir);

    HANDLE hMutex = CreateMutexW(NULL, FALSE, L"Local\\DongDongVideoToolboxLauncher");

    // 1. If server already up, open desktop APP window immediately
    if (is_server_alive()) {
        open_app_window(L"http://127.0.0.1:8765");
        if (hMutex) CloseHandle(hMutex);
        WSACleanup();
        return 0;
    }

    if (is_port_in_use()) {
        // Give a briefly busy toolbox server extra chances before treating port 8765 as stuck
        if (is_server_alive_retry(3, 500)) {
            open_app_window(L"http://127.0.0.1:8765");
            if (hMutex) CloseHandle(hMutex);
            WSACleanup();
            return 0;
        }

        // Silently terminate any hung server from our directory or python/pythonw (up to 3 rounds for inherited sockets)
        for (int round = 0; round < 3 && is_port_in_use(); round++) {
            DWORD ownerPid = find_pid_on_port(APP_PORT);
            wchar_t ownerPath[MAX_PATH] = {0};
            if (ownerPid != 0) {
                get_process_image_path(ownerPid, ownerPath, MAX_PATH);
            }

            if (ownerPid != 0 && (is_our_process_path(ownerPath, exeDir) || is_python_process_path(ownerPath))) {
                if (!terminate_pid_and_wait_port(ownerPid)) {
                    if (round == 2) {
                        wchar_t msg[1024] = {0};
                        _snwprintf(
                            msg,
                            1023,
                            L"检测到本软件残留后台进程（PID: %lu）无响应，但未能自动结束。\n\n请在任务管理器中结束 pythonw.exe / python.exe 后重新双击打开。",
                            (unsigned long)ownerPid
                        );
                        MessageBoxW(NULL, msg, APP_TITLE_W, MB_OK | MB_ICONWARNING);
                        if (hMutex) CloseHandle(hMutex);
                        WSACleanup();
                        return 1;
                    }
                }
                continue;
            }

            const wchar_t *baseName = ownerPath[0] ? path_basename_w(ownerPath) : L"未知进程";
            wchar_t msg[1400] = {0};
            if (ownerPid != 0) {
                _snwprintf(
                    msg,
                    1399,
                    L"本地端口 8765 仍被以下后台进程占用：\n\n进程：%ls（PID: %lu）\n路径：%ls\n\n是否自动结束该进程并立即启动东东视频下载工具箱？",
                    baseName,
                    (unsigned long)ownerPid,
                    ownerPath[0] ? ownerPath : L"（无权限读取路径）"
                );
                int ans = MessageBoxW(NULL, msg, APP_TITLE_W, MB_YESNO | MB_ICONQUESTION);
                if (ans != IDYES) {
                    if (hMutex) CloseHandle(hMutex);
                    WSACleanup();
                    return 1;
                }
                if (!terminate_pid_and_wait_port(ownerPid)) {
                    MessageBoxW(
                        NULL,
                        L"未能自动结束占用 8765 端口的进程（可能权限不足）。\n请右键以管理员身份运行本工具箱，或在任务管理器中手动结束该进程后重试。",
                        APP_TITLE_W,
                        MB_OK | MB_ICONWARNING
                    );
                    if (hMutex) CloseHandle(hMutex);
                    WSACleanup();
                    return 1;
                }
            } else {
                MessageBoxW(
                    NULL,
                    L"本地端口 8765 已被占用，但当前无法识别占用进程。\n请关闭旧版网页工具箱或右键以管理员身份重新双击打开。",
                    APP_TITLE_W,
                    MB_OK | MB_ICONWARNING
                );
                if (hMutex) CloseHandle(hMutex);
                WSACleanup();
                return 1;
            }
        }
    }

    wchar_t dataDir[MAX_PATH] = {0};
    _snwprintf(dataDir, MAX_PATH - 1, L"%ls\\data", exeDir);
    if (!dir_exists_w(dataDir)) {
        CreateDirectoryW(dataDir, NULL);
    }
    wchar_t depLogPath[MAX_PATH] = {0};
    _snwprintf(depLogPath, MAX_PATH - 1, L"%ls\\dep_check.log", dataDir);
    wchar_t bootstrapLogPath[MAX_PATH] = {0};
    _snwprintf(bootstrapLogPath, MAX_PATH - 1, L"%ls\\bootstrap.log", dataDir);
    wchar_t logPath[MAX_PATH] = {0};
    _snwprintf(logPath, MAX_PATH - 1, L"%ls\\launcher_error.log", dataDir);

    SetEnvironmentVariableW(L"AUTO_OPEN_BROWSER", L"0");
    SetEnvironmentVariableW(L"APP_MODE", L"0");
    SetEnvironmentVariableW(L"PYTHONUTF8", L"1");
    SetEnvironmentVariableW(L"PYTHONIOENCODING", L"utf-8");
    SetEnvironmentVariableW(L"PYTHONPATH", exeDir);

    wchar_t runtimePy[MAX_PATH] = {0};
    wchar_t runtimePyW[MAX_PATH] = {0};
    wchar_t venvPy[MAX_PATH] = {0};
    wchar_t venvPyW[MAX_PATH] = {0};
    _snwprintf(runtimePy, MAX_PATH - 1, L"%ls\\runtime\\python.exe", exeDir);
    _snwprintf(runtimePyW, MAX_PATH - 1, L"%ls\\runtime\\pythonw.exe", exeDir);
    _snwprintf(venvPy, MAX_PATH - 1, L"%ls\\.venv\\Scripts\\python.exe", exeDir);
    _snwprintf(venvPyW, MAX_PATH - 1, L"%ls\\.venv\\Scripts\\pythonw.exe", exeDir);

    wchar_t launchPy[MAX_PATH] = {0};
    int hasBundledRuntime = file_exists_w(runtimePy);

    if (hasBundledRuntime) {
        if (verify_python_deps(runtimePy, exeDir, depLogPath)) {
            wcscpy(launchPy, file_exists_w(runtimePyW) ? runtimePyW : runtimePy);
        } else {
            wchar_t snip[950] = {0};
            read_log_snippet_w(depLogPath, snip, 950);
            wchar_t msg[2048] = {0};
            _snwprintf(
                msg,
                2047,
                L"内置离线环境校验未通过（实际为本地组件异常或被安全软件拦截）。\n\n当前程序路径：\n%ls\n\n详细诊断 (data\\dep_check.log)：\n%ls\n\n请重新运行【东东视频下载工具箱-v2.8.5-全离线安装程序.exe】修复。",
                exePath,
                snip
            );
            MessageBoxW(NULL, msg, APP_TITLE_W, MB_OK | MB_ICONERROR);
            if (hMutex) CloseHandle(hMutex);
            WSACleanup();
            return 1;
        }
    } else if (file_exists_w(venvPy) && verify_python_deps(venvPy, exeDir, depLogPath)) {
        wcscpy(launchPy, file_exists_w(venvPyW) ? venvPyW : venvPy);
    } else {
        // Bare source-only directory without bundled runtime\: fall back to online repair
        if (!run_bootstrap(exeDir, exePath)) {
            wchar_t snip[950] = {0};
            read_log_snippet_w(bootstrapLogPath, snip, 950);
            wchar_t msg[2048] = {0};
            _snwprintf(
                msg,
                2047,
                L"当前目录缺少离线 runtime 环境，在线补齐也未能完成。\n\n当前程序路径：\n%ls\n\n建议直接运行【东东视频下载工具箱-v2.8.5-全离线安装程序.exe】或解压【v2.8.5 全离线便携版.zip】免网使用。\n\n日志摘要：\n%ls",
                exePath,
                snip
            );
            MessageBoxW(NULL, msg, APP_TITLE_W, MB_OK | MB_ICONWARNING);
            if (hMutex) CloseHandle(hMutex);
            WSACleanup();
            return 1;
        }
        if (file_exists_w(runtimePy) && verify_python_deps(runtimePy, exeDir, depLogPath)) {
            wcscpy(launchPy, file_exists_w(runtimePyW) ? runtimePyW : runtimePy);
        } else {
            wchar_t snip[950] = {0};
            read_log_snippet_w(depLogPath, snip, 950);
            wchar_t msg[2048] = {0};
            _snwprintf(
                msg,
                2047,
                L"组件补齐后校验仍未通过。\n\n当前程序路径：\n%ls\n\n诊断日志 (data\\dep_check.log)：\n%ls",
                exePath,
                snip
            );
            MessageBoxW(NULL, msg, APP_TITLE_W, MB_OK | MB_ICONERROR);
            if (hMutex) CloseHandle(hMutex);
            WSACleanup();
            return 1;
        }
    }

    // 3. Launch Uvicorn silently with stderr/stdout logged to data\launcher_error.log
    SECURITY_ATTRIBUTES sa;
    sa.nLength = sizeof(sa);
    sa.lpSecurityDescriptor = NULL;
    sa.bInheritHandle = TRUE;
    HANDLE hLog = CreateFileW(
        logPath,
        GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        &sa,
        CREATE_ALWAYS,
        FILE_ATTRIBUTE_NORMAL,
        NULL
    );
    HANDLE hNul = CreateFileW(
        L"NUL",
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        &sa,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        NULL
    );

    wchar_t cmdLine[1200] = {0};
    _snwprintf(cmdLine, 1199, L"\"%ls\" -m uvicorn app.main:app --host 127.0.0.1 --port 8765", launchPy);

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;
    if (hLog != INVALID_HANDLE_VALUE) {
        si.dwFlags |= STARTF_USESTDHANDLES;
        si.hStdInput = (hNul != INVALID_HANDLE_VALUE) ? hNul : GetStdHandle(STD_INPUT_HANDLE);
        si.hStdOutput = hLog;
        si.hStdError = hLog;
    }

    if (!CreateProcessW(launchPy, cmdLine, NULL, NULL, hLog != INVALID_HANDLE_VALUE, CREATE_NO_WINDOW, NULL, exeDir, &si, &pi)) {
        if (hNul != INVALID_HANDLE_VALUE) CloseHandle(hNul);
        if (hLog != INVALID_HANDLE_VALUE) CloseHandle(hLog);
        wchar_t msg[1024] = {0};
        _snwprintf(msg, 1023, L"后台服务启动失败，请检查杀毒软件是否拦截。\n\n当前程序路径：\n%ls", exePath);
        MessageBoxW(NULL, msg, APP_TITLE_W, MB_OK | MB_ICONERROR);
        if (hMutex) CloseHandle(hMutex);
        WSACleanup();
        return 1;
    }

    int ready = 0;
    for (int i = 0; i < 80; i++) {
        if (is_server_alive()) {
            ready = 1;
            break;
        }
        if (WaitForSingleObject(pi.hProcess, 0) == WAIT_OBJECT_0) {
            break;
        }
        Sleep(250);
    }

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    if (hNul != INVALID_HANDLE_VALUE) CloseHandle(hNul);
    if (hLog != INVALID_HANDLE_VALUE) CloseHandle(hLog);

    if (!ready) {
        wchar_t snip[950] = {0};
        read_log_snippet_w(logPath, snip, 950);
        wchar_t msg[2048] = {0};
        _snwprintf(
            msg,
            2047,
            L"本地后台服务启动超时或异常退出。\n\n当前程序路径：\n%ls\n\n详细日志 (data\\launcher_error.log)：\n%ls",
            exePath,
            snip
        );
        MessageBoxW(NULL, msg, APP_TITLE_W, MB_OK | MB_ICONERROR);
        if (hMutex) CloseHandle(hMutex);
        WSACleanup();
        return 1;
    }

    open_app_window(L"http://127.0.0.1:8765");
    if (hMutex) CloseHandle(hMutex);
    WSACleanup();
    return 0;
}
