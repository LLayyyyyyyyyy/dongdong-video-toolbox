import csv
import hashlib
import html as html_mod
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import io

try:
    import certifi as _certifi
    os.environ.setdefault("SSL_CERT_FILE", _certifi.where())
    os.environ.setdefault("REQUESTS_CA_BUNDLE", _certifi.where())
except Exception:
    pass

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook
from pydantic import BaseModel

from app.douyin import (
    download_douyin_video,
    fetch_douyin_detail,
    format_author_folder,
    get_douyin_dest_dir,
    is_douyin_single_url,
    normalize_list_folder_name,
    resolve_douyin_video_id,
    sanitize_filename,
)
from app.triage import build_triage_router

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DOWNLOAD_DIR = BASE_DIR / "downloads"
COOKIE_DIR = DATA_DIR / "cookies"
ARCHIVE_FILE = DATA_DIR / "download_archive.txt"
UNFAV_HISTORY_FILE = DATA_DIR / "unfavorited_history.csv"
DB_FILE = DATA_DIR / "tasks.db"
SETTINGS_FILE = DATA_DIR / "settings.json"

for d in (DATA_DIR, DOWNLOAD_DIR, COOKIE_DIR):
    d.mkdir(parents=True, exist_ok=True)

DOMESTIC_DOMAINS = (
    "douyin.com",
    "iesdouyin.com",
    "snssdk.com",
    "douyinvod.com",
    "amemv.com",
    "bilibili.com",
    "b23.tv",
    "bilivideo.com",
    "kuaishou.com",
    "xiaohongshu.com",
    "weibo.com",
    "youku.com",
    "iqiyi.com",
    "v.qq.com",
)

from app.cover_cache import cache_covers_batch, count_cached_cover_files
from app.douyin_cdp import DouyinCDPManager

db_lock = threading.Lock()
archive_lock = threading.Lock()
index_lock = threading.Lock()
backup_lock = threading.Lock()
cleanup_paused_state: Dict[str, Any] = {"paused": False, "reason": ""}
extension_heartbeat: Dict[str, Any] = {"last_seen": 0.0, "douyin_last_seen": 0.0, "page_url": ""}
pending_detail_requests: Dict[str, Dict[str, Any]] = {}
douyin_cdp = DouyinCDPManager(DATA_DIR / "douyin_profile")
douyin_sync_state: Dict[str, Any] = {
    "running": False,
    "stop_flag": False,
    "mode": "",
    "collects_id": "",
    "folder_name": "",
    "current_folder": "",
    "fetched": 0,
    "added": 0,
    "updated": 0,
    "covers_cached": 0,
    "cursor": "0",
    "done": False,
    "error": "",
}
_cdp_cleanup_thread: Optional[threading.Thread] = None
_existing_cover_cache_running = False


def touch_extension(page_url: str = "") -> None:
    now = time.time()
    extension_heartbeat["last_seen"] = now
    if page_url:
        extension_heartbeat["page_url"] = page_url
        if "douyin.com" in page_url.lower():
            extension_heartbeat["douyin_last_seen"] = now


def request_live_douyin_detail(video_id: str, timeout: float = 15.0) -> Optional[Dict[str, Any]]:
    """Fetch fresh Douyin detail via local extension-free CDP first, falling back to browser extension bridge."""
    if not video_id:
        return None
    if not douyin_cdp.is_ready() and douyin_cdp.has_saved_profile() and douyin_cdp.is_available():
        try:
            douyin_cdp.ensure_background_ready()
        except Exception:
            pass
    if douyin_cdp.is_ready():
        try:
            cdp_res = douyin_cdp.fetch_detail_live(str(video_id), timeout=min(timeout, 12.0))
            if isinstance(cdp_res, dict) and (
                cdp_res.get("video_candidates")
                or cdp_res.get("image_urls")
                or cdp_res.get("cover_url")
                or cdp_res.get("deleted")
                or cdp_res.get("risk")
                or cdp_res.get("error")
            ):
                return cdp_res
        except Exception:
            pass
    if (time.time() - float(extension_heartbeat.get("last_seen", 0.0))) > 25.0:
        return None
    req_id = uuid.uuid4().hex[:10]
    ev = threading.Event()
    pending_detail_requests[req_id] = {
        "video_id": str(video_id),
        "url": f"https://www.douyin.com/video/{video_id}",
        "dispatched": False,
        "event": ev,
        "result": None,
        "created_at": time.time(),
    }
    try:
        if ev.wait(timeout):
            res = pending_detail_requests[req_id].get("result")
            return res if isinstance(res, dict) else None
    finally:
        pending_detail_requests.pop(req_id, None)
    return None


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text or "").strip()


def classify_error(err_msg: str) -> Tuple[str, str]:
    clean = strip_ansi(err_msg)
    low = clean.lower()
    if any(
        k in low
        for k in (
            "已删除",
            "私密",
            "失效",
            "未找到视频数据",
            "private video",
            "video unavailable",
            "has been removed",
            "not available",
            "http error 404",
            "does not exist",
        )
    ):
        return "deleted_or_private", f"原作品已删除、设为私密或失效 ({clean[:120]})"
    if any(
        k in low
        for k in (
            "timed out",
            "timeout",
            "10061",
            "connection",
            "403",
            "429",
            "502",
            "503",
            "ssl",
            "reset by peer",
            "proxy",
            "限流",
            "temporary",
        )
    ):
        return "network_or_rate_limit", f"网络超时或触发限流（可重试）({clean[:120]})"
    return "unsupported", clean[:180] or "下载失败"


def get_ffmpeg_path() -> Optional[str]:
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return sys_ffmpeg
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    return None


def get_deno_path() -> Optional[str]:
    exe_dir = Path(sys.executable).resolve().parent
    for cand in (
        exe_dir / "Scripts" / "deno.exe",
        exe_dir / "Scripts" / "deno",
        exe_dir / "deno.exe",
        BASE_DIR / "runtime" / "Scripts" / "deno.exe",
    ):
        if cand.exists():
            return str(cand)
    try:
        import deno

        bin_path = deno.find_deno_bin()
        if bin_path and Path(bin_path).exists():
            return bin_path
    except Exception:
        pass
    return shutil.which("deno")


def _is_proxy_reachable(proxy_url: str, timeout: float = 0.25) -> bool:
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        host = parsed.hostname
        port = parsed.port
        if not host or not port:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _normalize_proxy_candidate(raw: str) -> List[str]:
    text = (raw or "").strip()
    if not text or ".pac" in text.lower():
        return []
    out: List[str] = []
    # Windows WinINet registry can return semicolon-separated mappings like "http=127.0.0.1:7890;https=127.0.0.1:7890"
    for part in re.split(r"[;\s]+", text):
        p = part.strip()
        if not p:
            continue
        if "=" in p and "://" not in p.split("=", 1)[0]:
            proto, val = p.split("=", 1)
            proto = proto.strip().lower()
            val = val.strip()
            if not val or proto == "ftp":
                continue
            if "socks" in proto:
                cand = val if "://" in val else f"socks5h://{val}"
            else:
                cand = val if "://" in val else f"http://{val}"
            out.append(cand)
        else:
            cand = p if "://" in p else f"http://{p}"
            out.append(cand)
    return out


def get_auto_proxy() -> str:
    candidates: List[str] = []
    try:
        proxies = urllib.request.getproxies()
        for key in ("https", "http", "all"):
            if proxies.get(key):
                candidates.extend(_normalize_proxy_candidate(str(proxies[key])))
    except Exception:
        pass
    for env_k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        v = os.environ.get(env_k)
        if v:
            candidates.extend(_normalize_proxy_candidate(v))

    seen = set()
    for c in candidates:
        if c in seen:
            continue
        seen.add(c)
        if _is_proxy_reachable(c, timeout=0.3):
            return c

    # Probe common local proxy client ports (Clash Verge / Clash / v2rayN / Shadowrocket)
    for port in (7897, 7890, 10809, 10808, 2080, 1081, 7891):
        cand = f"http://127.0.0.1:{port}"
        if cand not in seen and _is_proxy_reachable(cand, timeout=0.12):
            return cand
    return ""


def is_domestic_url(url: str) -> bool:
    u = url.lower()
    return any(dom in u for dom in DOMESTIC_DOMAINS)


def resolve_effective_proxy(req_proxy: Optional[str], url: str, settings: Dict[str, Any]) -> str:
    if is_domestic_url(url):
        return ""
    if req_proxy is not None and req_proxy.strip():
        return req_proxy.strip()
    saved_proxy = (settings.get("proxy") or "").strip()
    if saved_proxy:
        parsed = urllib.parse.urlparse(saved_proxy)
        if parsed.hostname in ("127.0.0.1", "localhost") and not _is_proxy_reachable(saved_proxy):
            return get_auto_proxy()
        return saved_proxy
    return get_auto_proxy()


def open_url_in_browser(url: str) -> None:
    try:
        if os.name == "nt":
            candidates = [
                Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
                Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft/Edge/Application/msedge.exe",
            ]
            for exe in candidates:
                if exe.exists():
                    subprocess.Popen([str(exe), url], close_fds=True)
                    return
            os.startfile(url)  # type: ignore[attr-defined]
            return
    except Exception:
        pass
    try:
        webbrowser.open(url)
    except Exception:
        pass


def open_app_window(url: str) -> None:
    """Open desktop --app window when APP_MODE=1 on Windows, else regular browser."""
    try:
        if os.name == "nt":
            candidates = [
                Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
                Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft/Edge/Application/msedge.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Edge/Application/msedge.exe",
                Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
            ]
            for exe in candidates:
                if exe.exists():
                    subprocess.Popen([str(exe), f"--app={url}", "--window-size=1320,860"], close_fds=True)
                    return
    except Exception:
        pass
    open_url_in_browser(url)


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    if os.environ.get("APP_MODE") == "1":
        threading.Timer(0.6, open_app_window, args=("http://127.0.0.1:8765",)).start()
    elif os.environ.get("AUTO_OPEN_BROWSER") == "1":
        threading.Timer(0.8, open_url_in_browser, args=("http://127.0.0.1:8765",)).start()
    yield


app = FastAPI(title="东东视频下载工具箱", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def load_settings() -> Dict[str, Any]:
    default_settings = {
        "download_dir": str(DOWNLOAD_DIR),
        "proxy": "",
        "max_quality": "best",
        "sleep_interval": 1,
        "max_sleep_interval": 3,
        "concurrent_fragments": 4,
        "batch_concurrency": 4,
        "theme_bg_mode": "anime",
        "theme_bg_opacity": 0.88,
        "cleanup_delay_min": 3.0,
        "cleanup_delay_max": 5.0,
        "cleanup_mode": "api",
    }
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            default_settings.update(saved)
        except Exception:
            pass
    return default_settings


def save_settings(data: Dict[str, Any]) -> None:
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db_lock, get_conn() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                title TEXT,
                platform TEXT,
                quality TEXT,
                status TEXT NOT NULL,
                progress REAL DEFAULT 0,
                speed TEXT DEFAULT '',
                eta TEXT DEFAULT '',
                downloaded_count INTEGER DEFAULT 0,
                skipped_count INTEGER DEFAULT 0,
                failed_count INTEGER DEFAULT 0,
                total_count INTEGER DEFAULT 1,
                error TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                urls_json TEXT DEFAULT '',
                is_playlist INTEGER DEFAULT 0,
                list_name TEXT DEFAULT '',
                created_at REAL NOT NULL
            )
            """
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        migrations = [
            ("urls_json", "TEXT DEFAULT ''"),
            ("is_playlist", "INTEGER DEFAULT 0"),
            ("skipped_count", "INTEGER DEFAULT 0"),
            ("failed_count", "INTEGER DEFAULT 0"),
            ("list_name", "TEXT DEFAULT ''"),
        ]
        for cname, cdef in migrations:
            if cname not in cols:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {cname} {cdef}")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                item_index INTEGER NOT NULL,
                url TEXT NOT NULL,
                title TEXT DEFAULT '',
                author TEXT DEFAULT '',
                kind TEXT DEFAULT 'video',
                status TEXT NOT NULL,
                error_category TEXT DEFAULT '',
                error TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                meta_json TEXT DEFAULT '',
                uncollect_status TEXT DEFAULT '',
                uncollect_error TEXT DEFAULT '',
                source_list TEXT DEFAULT ''
            )
            """
        )
        item_cols = {r[1] for r in conn.execute("PRAGMA table_info(task_items)").fetchall()}
        for cname, cdef in (
            ("uncollect_status", "TEXT DEFAULT ''"),
            ("uncollect_error", "TEXT DEFAULT ''"),
            ("source_list", "TEXT DEFAULT ''"),
        ):
            if cname not in item_cols:
                conn.execute(f"ALTER TABLE task_items ADD COLUMN {cname} {cdef}")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_task_items_task ON task_items(task_id, status)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS study_index (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_key TEXT UNIQUE NOT NULL,
                platform TEXT DEFAULT '',
                video_id TEXT DEFAULT '',
                author TEXT DEFAULT '',
                author_id TEXT DEFAULT '',
                title TEXT DEFAULT '',
                tags TEXT DEFAULT '',
                source_list TEXT DEFAULT '',
                kind TEXT DEFAULT 'video',
                url TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                unfavorited INTEGER DEFAULT 0,
                unliked INTEGER DEFAULT 0,
                downloaded_at TEXT NOT NULL
            )
            """
        )
        study_cols = {r[1] for r in conn.execute("PRAGMA table_info(study_index)").fetchall()}
        if "author_id" not in study_cols:
            conn.execute("ALTER TABLE study_index ADD COLUMN author_id TEXT DEFAULT ''")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cleanup_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT DEFAULT '',
                task_item_id INTEGER,
                platform TEXT NOT NULL,
                video_id TEXT NOT NULL,
                aweme_type INTEGER DEFAULT 0,
                url TEXT DEFAULT '',
                author TEXT DEFAULT '',
                title TEXT DEFAULT '',
                source_list TEXT DEFAULT '',
                collects_id TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                do_uncollect INTEGER DEFAULT 0,
                do_unlike INTEGER DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT DEFAULT '',
                created_at REAL NOT NULL,
                done_at REAL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cleanup_status ON cleanup_queue(platform, status)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS triage_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                video_key TEXT UNIQUE NOT NULL,
                platform TEXT DEFAULT 'Douyin',
                video_id TEXT NOT NULL,
                url TEXT DEFAULT '',
                title TEXT DEFAULT '',
                tags TEXT DEFAULT '',
                author TEXT DEFAULT '',
                author_id TEXT DEFAULT '',
                cover_url TEXT DEFAULT '',
                duration INTEGER DEFAULT 0,
                digg_count INTEGER DEFAULT 0,
                create_time INTEGER DEFAULT 0,
                kind TEXT DEFAULT 'video',
                aweme_type INTEGER DEFAULT 0,
                source_kind TEXT DEFAULT 'favorite',
                source_name TEXT DEFAULT '我的喜欢',
                collects_id TEXT DEFAULT '',
                decision TEXT DEFAULT 'pending',
                category TEXT DEFAULT '',
                download_status TEXT DEFAULT '',
                cleanup_status TEXT DEFAULT '',
                output_path TEXT DEFAULT '',
                meta_json TEXT DEFAULT '',
                imported_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_triage_decision ON triage_items(decision, category)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_triage_vid ON triage_items(video_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_triage_src ON triage_items(source_name)")

        # Non-destructive migration for Douyin folder sync tracking
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(triage_items)").fetchall()}
        if "synced_folder_name" not in existing_cols:
            conn.execute("ALTER TABLE triage_items ADD COLUMN synced_folder_name TEXT DEFAULT ''")
        if "synced_folder_at" not in existing_cols:
            conn.execute("ALTER TABLE triage_items ADD COLUMN synced_folder_at REAL DEFAULT 0")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS folder_sync_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                triage_item_id INTEGER DEFAULT 0,
                video_id TEXT NOT NULL,
                aweme_type INTEGER DEFAULT 0,
                folder_name TEXT NOT NULL,
                collects_id TEXT DEFAULT '',
                status TEXT DEFAULT 'pending',
                error TEXT DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_folder_sync_status ON folder_sync_queue(status, folder_name)")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS triage_categories (
                name TEXT PRIMARY KEY,
                sort_order INTEGER DEFAULT 50,
                source_type TEXT DEFAULT 'manual'
            )
            """
        )
        cat_cnt = conn.execute("SELECT COUNT(*) FROM triage_categories").fetchone()[0]
        if cat_cnt == 0:
            for default_cat, sort_ord in (("AI与技术学习", 10), ("干货与技能", 15), ("生活娱乐", 20), ("整理归档", 30)):
                conn.execute(
                    "INSERT OR IGNORE INTO triage_categories (name, sort_order, source_type) VALUES (?, ?, 'system')",
                    (default_cat, sort_ord),
                )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS triage_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keywords TEXT NOT NULL,
                category TEXT NOT NULL,
                action TEXT DEFAULT 'keep',
                enabled INTEGER DEFAULT 1
            )
            """
        )
        rule_cnt = conn.execute("SELECT COUNT(*) FROM triage_rules").fetchone()[0]
        if rule_cnt == 0:
            conn.executemany(
                "INSERT INTO triage_rules (keywords, category, action, enabled) VALUES (?, ?, ?, 1)",
                [
                    ("AI|人工智能|ChatGPT|DeepSeek|编程|Python|Agent|大模型|工作流|开源|教程", "AI与技术学习", "keep"),
                    ("副业|创业|商业|营销|剪辑|自媒体|设计|摄影", "干货与技能", "keep"),
                    ("美食|探店|做饭|穿搭|风景|壁纸", "生活娱乐", "keep"),
                ],
            )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS triage_sync_state (
                bucket_key TEXT PRIMARY KEY,
                source_name TEXT DEFAULT '',
                cursor TEXT DEFAULT '0',
                has_more INTEGER DEFAULT 1,
                total_hint INTEGER DEFAULT 0,
                fetched_count INTEGER DEFAULT 0,
                updated_at REAL NOT NULL
            )
            """
        )

        # Recover orphaned tasks that remained queued/downloading across an abrupt exit
        conn.execute(
            """
            UPDATE tasks
            SET status = 'failed',
                error = CASE WHEN error = '' THEN '程序上次中断，任务未完成（可点击重试或删除）' ELSE error END
            WHERE status IN ('queued', 'downloading')
            """
        )
        conn.execute(
            """
            UPDATE task_items
            SET status = 'failed',
                error = CASE WHEN error = '' THEN '程序上次中断' ELSE error END
            WHERE status IN ('queued', 'downloading')
            """
        )
        conn.execute(
            "UPDATE triage_items SET download_status = 'pending' WHERE download_status = 'queued'"
        )
        conn.commit()


init_db()

cancel_flags: Dict[str, threading.Event] = {}
task_requests: Dict[str, "DownloadRequest"] = {}
recent_batch_submissions: Dict[str, Tuple[str, float]] = {}


class ParseRequest(BaseModel):
    url: str
    proxy: Optional[str] = None
    cookie_platform: Optional[str] = None
    headers: Optional[Dict[str, str]] = None


class DownloadRequest(BaseModel):
    urls: List[str]
    quality: str = "best"
    format_id: Optional[str] = None
    proxy: Optional[str] = None
    cookie_platform: Optional[str] = None
    is_playlist: bool = False
    sleep_interval: Optional[int] = None
    headers: Optional[Dict[str, str]] = None
    title_hint: Optional[str] = None
    uncollect_after: bool = False
    unlike_after: bool = False
    list_name: str = ""
    collects_id: str = ""
    aweme_type: int = 0


class BatchItem(BaseModel):
    url: str
    video_id: Optional[str] = None
    title: Optional[str] = None
    author: Optional[str] = None
    author_id: Optional[str] = None
    kind: str = "video"
    aweme_type: int = 0
    video_candidates: Optional[List[Dict[str, Any]]] = None
    image_urls: Optional[List[str]] = None
    live_video_urls: Optional[List[str]] = None
    audio_url: Optional[str] = None
    custom_source_list: str = ""
    triage_id: Optional[int] = None


class BatchDownloadRequest(BaseModel):
    items: List[BatchItem]
    quality: str = "best"
    list_name: str = ""
    collects_id: str = ""
    cookie_platform: Optional[str] = None
    headers: Optional[Dict[str, str]] = None
    uncollect_after: bool = False
    unlike_after: bool = False


class CleanupReportRequest(BaseModel):
    status: str  # done | paused | failed
    did_uncollect: bool = False
    did_unlike: bool = False
    error: str = ""


class RetryFailedRequest(BaseModel):
    only_retryable: bool = True


class CookieRequest(BaseModel):
    platform: str
    content: str


class CookieItem(BaseModel):
    domain: str
    path: str = "/"
    secure: bool = False
    expirationDate: Optional[float] = None
    name: str
    value: str
    httpOnly: bool = False


class CookieSyncRequest(BaseModel):
    platform: str
    cookies: List[CookieItem]


class SettingsRequest(BaseModel):
    download_dir: str
    proxy: str = ""
    max_quality: str = "best"
    sleep_interval: int = 1
    max_sleep_interval: int = 3
    concurrent_fragments: int = 4
    batch_concurrency: int = 2
    theme_bg_mode: str = "anime"
    theme_bg_opacity: float = 0.88
    cleanup_delay_min: float = 3.0
    cleanup_delay_max: float = 5.0
    cleanup_mode: str = "api"


class OpenFolderRequest(BaseModel):
    path: Optional[str] = None


def extract_clean_url(raw: str) -> str:
    m = re.search(r"https?://[^\s\"'<>]+", raw or "")
    return m.group(0).rstrip(".,;!?，。；！？）】」") if m else (raw or "").strip()


DOUYIN_CDN_HINTS = (
    "douyinvod.com",
    "bytevod.com",
    "douyinstatic.com",
    "snssdk.com/aweme/v1/play",
)


def resolve_douyin_cdn_video_url(url: str) -> Optional[str]:
    """Convert a sniffed Douyin CDN stream URL containing __vid into a canonical Douyin video page URL."""
    if not url:
        return None
    u_low = url.lower()
    if not any(h in u_low for h in DOUYIN_CDN_HINTS):
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        for key in ("__vid", "item_id", "aweme_id", "vid"):
            for val in qs.get(key) or []:
                v_clean = val.strip()
                if re.fullmatch(r"\d{15,22}", v_clean):
                    return f"https://www.douyin.com/video/{v_clean}"
    except Exception:
        pass
    return None


def is_raw_direct_media_url(url: str) -> bool:
    u_low = (url or "").lower()
    if ".m3u8" in u_low:
        return False
    if any(h in u_low for h in DOUYIN_CDN_HINTS):
        return True
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.path.lower().endswith((".mp4", ".mov", ".webm", ".m4v", ".flv")):
            return True
        qs_low = parsed.query.lower()
        if "mime_type=video_mp4" in qs_low or "mime_type=video%2fmp4" in qs_low:
            return True
    except Exception:
        pass
    return False


def detect_platform_from_url(url: str) -> Optional[str]:
    u = url.lower()
    if "douyin.com" in u or "iesdouyin.com" in u or any(h in u for h in DOUYIN_CDN_HINTS):
        return "douyin"
    if "tiktok.com" in u:
        return "tiktok"
    if "bilibili.com" in u or "b23.tv" in u:
        return "bilibili"
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    return None


def get_cookie_file(platform: Optional[str], url: str = "") -> Optional[str]:
    target = platform or detect_platform_from_url(url)
    if target:
        p = COOKIE_DIR / f"{target}.txt"
        if p.exists() and p.stat().st_size > 0:
            return str(p)
        return None
    global_p = COOKIE_DIR / "global.txt"
    if global_p.exists() and global_p.stat().st_size > 0:
        return str(global_p)
    return None


def build_format_selector(quality: str, format_id: Optional[str] = None) -> str:
    if format_id:
        return f"{format_id}+bestaudio/best"
    if quality == "best":
        return "bestvideo*+bestaudio/best"
    try:
        height = int(quality)
        return f"bestvideo*[height<={height}]+bestaudio/best[height<={height}]/best"
    except ValueError:
        return "bestvideo*+bestaudio/best"


def build_base_ydl_opts(
    url: str,
    proxy: str,
    cookie_file: Optional[str],
    headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "windowsfilenames": True,
        "trim_file_name": 120,
        "socket_timeout": 20,
        "hls_prefer_native": True,
        "retries": 5,
        "fragment_retries": 5,
    }
    ffmpeg_bin = get_ffmpeg_path()
    if ffmpeg_bin:
        opts["ffmpeg_location"] = ffmpeg_bin

    deno_bin = get_deno_path()
    if deno_bin:
        opts["js_runtimes"] = {"deno": {"path": deno_bin}}

    if proxy:
        opts["proxy"] = proxy
    if cookie_file:
        opts["cookiefile"] = cookie_file
    if headers:
        opts["http_headers"] = {k: v for k, v in headers.items() if k and v}
    return opts


def record_in_archive(key: str) -> None:
    with archive_lock:
        try:
            existing = set()
            if ARCHIVE_FILE.exists():
                existing = set(ARCHIVE_FILE.read_text(encoding="utf-8", errors="ignore").splitlines())
            if key not in existing:
                with open(ARCHIVE_FILE, "a", encoding="utf-8") as fp:
                    fp.write(f"{key}\n")
        except Exception:
            pass


def is_in_archive(key: str) -> bool:
    with archive_lock:
        try:
            if not ARCHIVE_FILE.exists():
                return False
            return key in set(ARCHIVE_FILE.read_text(encoding="utf-8", errors="ignore").splitlines())
        except Exception:
            return False


def update_task(task_id: str, **kwargs: Any) -> None:
    if not kwargs:
        return
    cols = ", ".join(f"{k} = ?" for k in kwargs)
    vals = list(kwargs.values()) + [task_id]
    with db_lock, get_conn() as conn:
        conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", vals)
        conn.commit()


def update_task_item(item_id: int, **kwargs: Any) -> None:
    if not kwargs:
        return
    cols = ", ".join(f"{k} = ?" for k in kwargs)
    vals = list(kwargs.values()) + [item_id]
    with db_lock, get_conn() as conn:
        conn.execute(f"UPDATE task_items SET {cols} WHERE id = ?", vals)
        conn.commit()


def sync_task_counts(task_id: str) -> Tuple[int, int, int, int]:
    with db_lock, get_conn() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) as cnt FROM task_items WHERE task_id = ? GROUP BY status",
            (task_id,),
        ).fetchall()
        counts = {r["status"]: r["cnt"] for r in rows}
        completed = counts.get("completed", 0)
        skipped = counts.get("skipped", 0)
        failed = counts.get("failed", 0)
        total = sum(counts.values()) or 1
        done = completed + skipped + failed
        pct = round(done * 100.0 / total, 1)
        conn.execute(
            """
            UPDATE tasks SET downloaded_count = ?, skipped_count = ?, failed_count = ?, total_count = ?, progress = ?
            WHERE id = ?
            """,
            (completed, skipped, failed, total, pct, task_id),
        )
        conn.commit()
    return completed, skipped, failed, total


def extract_hashtags(text: str) -> str:
    if not text:
        return ""
    tags = []
    for m in re.findall(r"#([^\s#@.,;!?，。；！？\[\]()（）]+)", text):
        t = m.strip()
        if t and t not in tags:
            tags.append(t)
    return " ".join(f"#{t}" for t in tags[:20])


def verify_saved_path_ready(path_str: str) -> bool:
    if not path_str:
        return False
    try:
        p = Path(path_str)
        if p.is_file():
            return p.stat().st_size > 1024
        if p.is_dir():
            return any(f.is_file() and f.stat().st_size > 256 for f in p.iterdir())
    except Exception:
        return False
    return False


def append_unfav_backup(row: Dict[str, Any]) -> None:
    with backup_lock:
        try:
            exists = UNFAV_HISTORY_FILE.exists() and UNFAV_HISTORY_FILE.stat().st_size > 0
            with open(UNFAV_HISTORY_FILE, "a", encoding="utf-8-sig", newline="") as fp:
                w = csv.writer(fp)
                if not exists:
                    w.writerow(["操作时间", "平台", "动作", "博主", "标题/内容", "来源列表", "原链接", "本地路径"])
                actions = []
                if row.get("did_uncollect"):
                    actions.append("取消收藏")
                if row.get("did_unlike"):
                    actions.append("取消点赞")
                w.writerow(
                    [
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        row.get("platform", ""),
                        " + ".join(actions) or "清理",
                        row.get("author", ""),
                        row.get("title", ""),
                        row.get("source_list", ""),
                        row.get("url", ""),
                        row.get("output_path", ""),
                    ]
                )
        except Exception:
            pass


def _to_file_uri(path_str: str) -> str:
    try:
        if not path_str:
            return ""
        # On Windows paths like D:\AIGC\..., Path.as_uri works; handle cross-platform safely
        if re.match(r"^[A-Za-z]:\\", path_str):
            return "file:///" + urllib.parse.quote(path_str.replace("\\", "/"), safe="/:")
        return Path(path_str).resolve().as_uri()
    except Exception:
        return ""


def regenerate_study_exports(out_dir: Optional[Path] = None) -> None:
    with index_lock:
        try:
            settings = load_settings()
            target_dir = out_dir or Path(settings.get("download_dir", str(DOWNLOAD_DIR)))
            target_dir.mkdir(parents=True, exist_ok=True)
            with db_lock, get_conn() as conn:
                rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM study_index ORDER BY id DESC"
                    ).fetchall()
                ]

            csv_path = target_dir / "学习索引.csv"
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as fp:
                w = csv.writer(fp)
                w.writerow(
                    [
                        "下载时间",
                        "平台",
                        "类型",
                        "博主/作者",
                        "博主ID",
                        "视频内容/文案",
                        "标签",
                        "来源收藏夹/列表",
                        "已取消收藏",
                        "已取消点赞",
                        "原链接",
                        "本地文件/目录",
                    ]
                )
                for r in rows:
                    w.writerow(
                        [
                            r.get("downloaded_at", ""),
                            r.get("platform", ""),
                            "图文" if r.get("kind") == "note" else "视频",
                            r.get("author", ""),
                            r.get("author_id", ""),
                            r.get("title", ""),
                            r.get("tags", ""),
                            r.get("source_list", ""),
                            "是" if r.get("unfavorited") else "否",
                            "是" if r.get("unliked") else "否",
                            r.get("url", ""),
                            r.get("output_path", ""),
                        ]
                    )

            data_json = json.dumps(
                [
                    {
                        "time": r.get("downloaded_at", ""),
                        "platform": r.get("platform", ""),
                        "kind": r.get("kind", "video"),
                        "author": r.get("author", "") or "未知作者",
                        "author_id": r.get("author_id", ""),
                        "title": r.get("title", ""),
                        "tags": r.get("tags", ""),
                        "source": r.get("source_list", ""),
                        "unfav": bool(r.get("unfavorited")),
                        "unlike": bool(r.get("unliked")),
                        "url": r.get("url", ""),
                        "path": r.get("output_path", ""),
                        "uri": _to_file_uri(r.get("output_path", "")),
                    }
                    for r in rows
                ],
                ensure_ascii=False,
            ).replace("</", "<\\/")

            html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>东东视频下载工具箱 - 学习索引</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; background:#0d1017; color:#e8ecf4; padding:20px; }}
  .wrap {{ max-width:1180px; margin:0 auto; }}
  h1 {{ margin:0 0 6px; font-size:22px; }}
  .sub {{ color:#939db2; font-size:13px; margin-bottom:16px; }}
  .bar {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:16px; background:#161a24; padding:12px; border-radius:12px; border:1px solid #262d3d; }}
  input, select {{ background:#0f1219; color:#e8ecf4; border:1px solid #262d3d; border-radius:8px; padding:8px 10px; font-size:14px; outline:none; }}
  input {{ flex:1; min-width:240px; }}
  .stats {{ font-size:13px; color:#939db2; margin-bottom:12px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(340px, 1fr)); gap:12px; }}
  .card {{ background:#161a24; border:1px solid #262d3d; border-radius:12px; padding:14px; display:flex; flex-direction:column; gap:8px; }}
  .top {{ display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }}
  .author {{ font-weight:700; color:#93c5fd; font-size:14px; }}
  .badges {{ display:flex; gap:5px; flex-wrap:wrap; }}
  .b {{ font-size:11px; padding:2px 7px; border-radius:999px; background:#252b3b; color:#d4d9e6; }}
  .b.ok {{ background:rgba(34,197,94,0.16); color:#86efac; }}
  .b.note {{ background:rgba(245,158,11,0.18); color:#fcd34d; }}
  .desc {{ font-size:13px; line-height:1.5; word-break:break-word; flex:1; }}
  .tags {{ display:flex; gap:5px; flex-wrap:wrap; }}
  .tag {{ font-size:11px; color:#60a5fa; background:#1b2438; padding:2px 7px; border-radius:6px; cursor:pointer; }}
  .tag:hover {{ background:#273553; }}
  .foot {{ display:flex; justify-content:space-between; align-items:center; gap:8px; font-size:12px; color:#939db2; border-top:1px solid #232938; padding-top:8px; flex-wrap:wrap; }}
  a.btn, button.btn {{ background:#4f7cff; color:#fff; text-decoration:none; border:none; padding:5px 10px; border-radius:7px; font-size:12px; cursor:pointer; }}
  button.btn.sub {{ background:#262c3b; color:#e8ecf4; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>📚 东东视频下载工具箱 · 学习索引</h1>
  <div class="sub">自动按分类、收藏夹与博主 ID 归类并记录文案、标签、来源与清理状态（共 {len(rows)} 条记录 · 工具箱内支持直接导出 Excel）</div>
  <div class="bar">
    <input id="q" placeholder="搜索博主、博主ID、视频内容、#标签 或 收藏夹名..." oninput="render()" />
    <select id="f-author" onchange="render()"><option value="">全部博主</option></select>
    <select id="f-source" onchange="render()"><option value="">全部来源列表</option></select>
    <select id="f-kind" onchange="render()">
      <option value="">全部类型</option>
      <option value="video">视频</option>
      <option value="note">图文笔记</option>
    </select>
  </div>
  <div class="stats" id="stats"></div>
  <div class="grid" id="grid"></div>
</div>
<script>
const ITEMS = {data_json};
function esc(s){{return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}}
function uniq(arr){{return [...new Set(arr.filter(Boolean))].sort();}}
const authorSel=document.getElementById('f-author');
uniq(ITEMS.map(x=>x.author)).forEach(a=>{{const o=document.createElement('option');o.value=a;o.textContent=a;authorSel.appendChild(o);}});
const srcSel=document.getElementById('f-source');
uniq(ITEMS.map(x=>x.source)).forEach(s=>{{const o=document.createElement('option');o.value=s;o.textContent=s;srcSel.appendChild(o);}});
function filterTag(t){{document.getElementById('q').value=t;render();}}
function copyPath(p){{navigator.clipboard?.writeText(p);}}
function render(){{
  const q=document.getElementById('q').value.trim().toLowerCase();
  const fa=authorSel.value;
  const fs=srcSel.value;
  const fk=document.getElementById('f-kind').value;
  const list=ITEMS.filter(x=>{{
    if(fa && x.author!==fa) return false;
    if(fs && x.source!==fs) return false;
    if(fk && x.kind!==fk) return false;
    if(q && !(x.author+' '+(x.author_id||'')+' '+x.title+' '+x.tags+' '+x.source+' '+x.platform).toLowerCase().includes(q)) return false;
    return true;
  }});
  document.getElementById('stats').textContent=`显示 ${{list.length}} / ${{ITEMS.length}} 条`;
  document.getElementById('grid').innerHTML=list.map(x=>{{
    const tagHtml=(x.tags||'').split(/\\s+/).filter(Boolean).map(t=>`<span class="tag" onclick="filterTag('${{esc(t)}}')">${{esc(t)}}</span>`).join('');
    const authorDisplay=x.author_id ? `@${{esc(x.author)}} [${{esc(x.author_id)}}]` : `@${{esc(x.author)}}`;
    return `<div class="card">
      <div class="top">
        <span class="author">${{authorDisplay}}</span>
        <div class="badges">
          <span class="b">${{esc(x.platform||'Web')}}</span>
          ${{x.kind==='note'?'<span class="b note">图文</span>':''}}
          ${{x.source?`<span class="b">${{esc(x.source)}}</span>`:''}}
          ${{x.unfav?'<span class="b ok">已取消收藏</span>':''}}
          ${{x.unlike?'<span class="b ok">已取消点赞</span>':''}}
        </div>
      </div>
      <div class="desc">${{esc(x.title)}}</div>
      ${{tagHtml?`<div class="tags">${{tagHtml}}</div>`:''}}
      <div class="foot">
        <span>${{esc(x.time)}}</span>
        <div style="display:flex;gap:6px;">
          ${{x.url?`<a class="btn sub" href="${{esc(x.url)}}" target="_blank" style="text-decoration:none;padding:4px 8px;border-radius:6px;background:#262c3b;color:#e8ecf4;">原链接</a>`:''}}
          ${{x.uri?`<a class="btn" href="${{esc(x.uri)}}" target="_blank">打开文件</a>`:''}}
        </div>
      </div>
    </div>`;
  }}).join('');
}}
render();
</script>
</body>
</html>"""
            html_path = target_dir / "学习索引.html"
            tmp_html = html_path.with_suffix(".html.tmp")
            tmp_html.write_text(html_doc, encoding="utf-8")
            tmp_html.replace(html_path)
        except Exception:
            pass


def _merge_source_lists(old_src: str, new_src: str) -> str:
    parts = [p.strip() for p in re.split(r"\s*·\s*", old_src or "") if p.strip()]
    ns = (new_src or "").strip()
    if ns and ns not in parts:
        parts.append(ns)
    return " · ".join(parts)


def record_study_entry(
    out_dir: Path,
    platform: str,
    video_id: str,
    author: str,
    title: str,
    url: str,
    output_path: str,
    kind: str = "video",
    source_list: str = "",
    author_id: str = "",
) -> None:
    if not output_path:
        return
    clean_plat = platform or detect_platform_from_url(url) or "Web"
    vid = str(video_id or "")
    vkey = f"{clean_plat.lower()} {vid}" if vid else f"{clean_plat.lower()} {url}"
    tags = extract_hashtags(title)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_lock, get_conn() as conn:
        existing = conn.execute(
            "SELECT id, source_list, author, author_id, title FROM study_index WHERE video_key = ?",
            (vkey,),
        ).fetchone()
        if existing:
            merged_src = _merge_source_lists(existing["source_list"], source_list)
            conn.execute(
                """
                UPDATE study_index
                SET author = ?, author_id = ?, title = ?, tags = ?, source_list = ?, output_path = ?, downloaded_at = ?, kind = ?
                WHERE id = ?
                """,
                (
                    author or existing["author"] or "未知作者",
                    author_id or existing["author_id"] or "",
                    title or existing["title"] or "",
                    tags,
                    merged_src,
                    output_path,
                    now_str,
                    kind or "video",
                    existing["id"],
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO study_index (video_key, platform, video_id, author, author_id, title, tags, source_list, kind, url, output_path, downloaded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    vkey,
                    clean_plat,
                    vid,
                    author or "未知作者",
                    author_id or "",
                    title or "",
                    tags,
                    source_list or "",
                    kind or "video",
                    url,
                    output_path,
                    now_str,
                ),
            )
        conn.commit()
    regenerate_study_exports(out_dir)


def find_existing_video_on_disk(
    out_dir: Path,
    platform_dir: str,
    video_id: str,
    list_folder: str,
) -> Tuple[Optional[Path], Optional[Path], Optional[Dict[str, str]]]:
    """Check if video_id exists inside target list_folder OR anywhere else on disk.
    Returns (in_target_path, elsewhere_path, study_meta).
    """
    study_meta: Optional[Dict[str, str]] = None
    db_path: Optional[Path] = None
    if video_id:
        with db_lock, get_conn() as conn:
            row = conn.execute(
                "SELECT author, author_id, title, output_path FROM study_index WHERE video_id = ? AND LOWER(platform) = ? ORDER BY id DESC LIMIT 1",
                (str(video_id), platform_dir.lower()),
            ).fetchone()
            if row:
                study_meta = {
                    "author": row["author"] or "",
                    "author_id": row["author_id"] or "",
                    "title": row["title"] or "",
                }
                if row["output_path"] and verify_saved_path_ready(row["output_path"]):
                    db_path = Path(row["output_path"])

        needle = f"[{video_id}]"
        target_root = out_dir / platform_dir / list_folder
        if target_root.exists():
            try:
                for p in target_root.rglob("*"):
                    if not p.name.endswith(".part") and needle in p.name and verify_saved_path_ready(str(p)):
                        return p, p, study_meta
            except Exception:
                pass

        if db_path is not None:
            return None, db_path, study_meta

        plat_root = out_dir / platform_dir
        if plat_root.exists():
            try:
                for p in plat_root.rglob("*"):
                    if not p.name.endswith(".part") and needle in p.name and verify_saved_path_ready(str(p)):
                        return None, p, study_meta
            except Exception:
                pass
    return None, None, study_meta


def enqueue_cleanup_item(
    task_id: str,
    task_item_id: Optional[int],
    platform: str,
    video_id: str,
    aweme_type: int,
    url: str,
    author: str,
    title: str,
    source_list: str,
    collects_id: str,
    output_path: str,
    do_uncollect: bool,
    do_unlike: bool,
) -> Optional[int]:
    if not (do_uncollect or do_unlike):
        return None
    if platform.lower() != "douyin" or not video_id:
        return None
    # STRICT safety gate: ONLY enqueue when file is actually verified on disk and non-empty
    if not verify_saved_path_ready(output_path):
        if task_item_id:
            update_task_item(task_item_id, uncollect_status="skipped", uncollect_error="本地文件未通过完整性校验，已跳过取消操作")
        return None

    with db_lock, get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO cleanup_queue
            (task_id, task_item_id, platform, video_id, aweme_type, url, author, title, source_list, collects_id, output_path, do_uncollect, do_unlike, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                task_id,
                task_item_id,
                "douyin",
                str(video_id),
                int(aweme_type or 0),
                url,
                author or "未知作者",
                title or "",
                source_list or "",
                collects_id or "",
                output_path,
                1 if do_uncollect else 0,
                1 if do_unlike else 0,
                time.time(),
            ),
        )
        cid = cur.lastrowid
        conn.commit()
    if task_item_id:
        update_task_item(task_item_id, uncollect_status="pending", uncollect_error="")
    return cid


def _clone_urllib_request(req: urllib.request.Request) -> urllib.request.Request:
    return urllib.request.Request(
        req.full_url,
        data=req.data,
        headers=dict(req.header_items()),
        origin_req_host=req.origin_req_host,
        unverifiable=req.unverifiable,
        method=req.get_method(),
    )


def _open_with_proxy_fallback(req: urllib.request.Request, proxy: str, timeout: float = 15.0):
    http_proxy = proxy if (proxy and not proxy.lower().startswith("socks")) else ""
    first = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": http_proxy, "https": http_proxy} if http_proxy else {})
    )
    try:
        return first.open(_clone_urllib_request(req), timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError):
        fresh_req = _clone_urllib_request(req)
        if http_proxy:
            second = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        else:
            alt_p = get_auto_proxy()
            if alt_p and not alt_p.lower().startswith("socks"):
                second = urllib.request.build_opener(urllib.request.ProxyHandler({"http": alt_p, "https": alt_p}))
            else:
                second = urllib.request.build_opener()
        return second.open(fresh_req, timeout=timeout)


def scan_webpage_media_urls(page_url: str, proxy: str = "", headers: Optional[Dict[str, str]] = None) -> List[str]:
    req_headers = {
        "User-Agent": (headers or {}).get(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        ),
        "Referer": (headers or {}).get("Referer", page_url),
    }
    html = ""
    try:
        from curl_cffi import requests as creq

        proxies = {"http": proxy, "https": proxy} if proxy else None
        resp = creq.get(page_url, headers=req_headers, proxies=proxies, impersonate="chrome", timeout=12)
        html = resp.text
    except Exception:
        req = urllib.request.Request(page_url, headers=req_headers)
        with _open_with_proxy_fallback(req, proxy, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

    unescaped = html.replace("\\/", "/").replace("\\u002F", "/")
    candidates: List[str] = []
    for pat in (
        r'https?://[^\s"\'<>\\]+?\.m3u8(?:\?[^\s"\'<>\\]*)?',
        r'https?://[^\s"\'<>\\]+?\.mp4(?:\?[^\s"\'<>\\]*)?',
    ):
        for found in re.findall(pat, unescaped, re.IGNORECASE):
            if found not in candidates:
                candidates.append(found)
    return candidates


def download_via_ffmpeg_m3u8(
    stream_url: str,
    out_dir: Path,
    title: str,
    headers: Optional[Dict[str, str]],
    proxy: str,
    cancel_event: threading.Event,
    list_name: str = "",
) -> Path:
    ffmpeg_bin = get_ffmpeg_path()
    if not ffmpeg_bin:
        raise RuntimeError("未找到 FFmpeg 组件")

    list_folder = normalize_list_folder_name(list_name)
    dest_dir = out_dir / "WebStream" / list_folder / "嗅探视频"
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_title = sanitize_filename(title or "video", 70)
    target = dest_dir / f"{safe_title} [{int(time.time()) % 100000}].mp4"

    hdr_lines = []
    if headers:
        for k, v in headers.items():
            if k and v and k.lower() in ("referer", "user-agent", "origin", "cookie"):
                hdr_lines.append(f"{k}: {v}")

    def _run_ffmpeg(use_proxy: str) -> Tuple[int, str]:
        cmd = [ffmpeg_bin, "-y", "-loglevel", "error"]
        if hdr_lines:
            cmd.extend(["-headers", "\r\n".join(hdr_lines) + "\r\n"])
        if use_proxy:
            cmd.extend(["-http_proxy", use_proxy])
        cmd.extend(["-i", stream_url, "-c", "copy", "-bsf:a", "aac_adtstoasc", str(target)])
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        while proc.poll() is None:
            if cancel_event.is_set():
                proc.terminate()
                raise InterruptedError("用户取消了下载")
            time.sleep(0.3)
        err_s = (proc.stderr.read().decode("utf-8", errors="ignore") if proc.stderr else "") or "FFmpeg 转换流失败"
        return proc.returncode, err_s

    rc, err = _run_ffmpeg(proxy)
    if rc != 0 or not target.exists() or target.stat().st_size < 1024:
        alt_p = "" if proxy else get_auto_proxy()
        if alt_p != proxy:
            rc2, err2 = _run_ffmpeg(alt_p)
            if rc2 == 0 and target.exists() and target.stat().st_size >= 1024:
                return target
            err = err2
        raise RuntimeError(err[:250])
    return target


def download_direct_media_stream(
    stream_url: str,
    out_dir: Path,
    title: str,
    headers: Optional[Dict[str, str]],
    proxy: str,
    cancel_event: threading.Event,
    progress_cb: Optional[Any] = None,
    list_name: str = "",
) -> Path:
    """Stream-download a raw MP4/CDN URL (like douyinvod.com) using a short Windows-safe filename."""
    u_low = stream_url.lower()
    is_dy_cdn = any(h in u_low for h in DOUYIN_CDN_HINTS)
    platform_dir = "Douyin" if is_dy_cdn else "WebStream"
    list_folder = normalize_list_folder_name(list_name)
    dest_dir = out_dir / platform_dir / list_folder / "嗅探视频"
    dest_dir.mkdir(parents=True, exist_ok=True)

    clean_hint = (title or "").strip()
    if (
        not clean_hint
        or clean_hint.startswith("http")
        or re.fullmatch(r"[A-Za-z0-9_-]{24,}", clean_hint)
        or clean_hint.endswith("- 抖音")
    ):
        clean_hint = "抖音视频" if is_dy_cdn else "网页视频"
    safe_title = sanitize_filename(clean_hint, 45)
    short_hash = hashlib.sha1(stream_url.encode("utf-8", errors="ignore")).hexdigest()[:10]
    target = dest_dir / f"{safe_title} [{short_hash}].mp4"
    tmp_target = dest_dir / f"{safe_title} [{short_hash}].part"

    req_headers: Dict[str, str] = {
        "User-Agent": (headers or {}).get(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        ),
        "Accept": "*/*",
    }
    if is_dy_cdn:
        req_headers["Referer"] = "https://www.douyin.com/"
    elif headers and headers.get("Referer"):
        req_headers["Referer"] = headers["Referer"]
    if headers and headers.get("Cookie"):
        req_headers["Cookie"] = headers["Cookie"]

    req = urllib.request.Request(stream_url, headers=req_headers)
    downloaded = 0
    started = time.time()
    try:
        with _open_with_proxy_fallback(req, proxy, timeout=25) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            with open(tmp_target, "wb") as fp:
                while True:
                    if cancel_event.is_set():
                        raise InterruptedError("用户取消了下载")
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    fp.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        elapsed = max(0.001, time.time() - started)
                        spd = f"{downloaded / elapsed / 1024 / 1024:.2f} MB/s"
                        pct = round((downloaded / total) * 100, 1) if total > 0 else 0.0
                        progress_cb(safe_title, platform_dir, pct, spd, "", None)
        if not tmp_target.exists() or tmp_target.stat().st_size < 1024:
            raise RuntimeError("直链视频下载内容为空或链接已失效")
        tmp_target.replace(target)
        return target
    except Exception:
        try:
            if tmp_target.exists():
                tmp_target.unlink()
        except Exception:
            pass
        raise


def download_single_ytdlp_url(
    single_url: str,
    out_dir: Path,
    settings: Dict[str, Any],
    quality: str,
    format_id: Optional[str],
    req_proxy: Optional[str],
    cookie_platform: Optional[str],
    headers: Optional[Dict[str, str]],
    title_hint: Optional[str],
    is_playlist: bool,
    use_archive: bool,
    cancel_event: threading.Event,
    progress_cb: Optional[Any] = None,
    info_out: Optional[Dict[str, Any]] = None,
    list_name: str = "",
) -> Tuple[Optional[str], bool]:
    """Download one URL via yt-dlp (with M3U8 & generic HTML fallback). Returns (filepath, was_downloaded)."""
    downloaded_any = False
    last_output_path = ""
    final_merged_path = ""

    def _fill_yt_info(info: Dict[str, Any]) -> None:
        if info_out is not None and info:
            info_out.clear()
            info_out.update(
                {
                    "video_id": str(info.get("id") or ""),
                    "platform": info.get("extractor_key") or detect_platform_from_url(single_url) or "Web",
                    "author": info.get("uploader") or info.get("channel") or "未知作者",
                    "author_id": str(info.get("uploader_id") or info.get("channel_id") or ""),
                    "title": info.get("title") or title_hint or "",
                }
            )

    def progress_hook(d: Dict[str, Any]) -> None:
        nonlocal downloaded_any, last_output_path
        if cancel_event.is_set():
            raise yt_dlp.utils.DownloadCancelled("用户取消了下载")
        status = d.get("status")
        info = d.get("info_dict") or {}
        title = info.get("title") or title_hint or Path(d.get("filename", "")).stem
        platform = info.get("extractor_key") or detect_platform_from_url(single_url) or "Web"
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = round((downloaded / total) * 100, 1) if total > 0 else 0.0
            speed = strip_ansi(d.get("_speed_str", ""))
            eta = strip_ansi(d.get("_eta_str", ""))
            if progress_cb:
                progress_cb(title, platform, pct, speed, eta, None)
        elif status == "finished":
            downloaded_any = True
            last_output_path = d.get("filename", "")
            _fill_yt_info(info)
            if progress_cb:
                progress_cb(title, platform, 99.0, "", "", last_output_path)

    def postprocessor_hook(d: Dict[str, Any]) -> None:
        nonlocal final_merged_path
        if d.get("status") == "finished":
            fp = (d.get("info_dict") or {}).get("filepath") or d.get("filepath")
            if fp:
                final_merged_path = fp

    safe_list_tmpl = normalize_list_folder_name(list_name).replace("%", "％")

    def _is_net_err(msg: str) -> bool:
        low = msg.lower()
        return any(k in low for k in ("proxy", "10061", "10054", "timed out", "timeout", "connection", "tunnel", "reset", "unreachable", "name or service", "nodename"))

    def _run_once(url_to_get: str, use_cookies: bool, proxy_override: Optional[str] = None) -> None:
        nonlocal final_merged_path
        proxy = resolve_effective_proxy(req_proxy, url_to_get, settings) if proxy_override is None else proxy_override
        cookie_file = get_cookie_file(cookie_platform, url_to_get) if use_cookies else None

        ydl_opts = build_base_ydl_opts(url_to_get, proxy, cookie_file, headers)
        ydl_opts.update(
            {
                "format": build_format_selector(quality, format_id),
                "merge_output_format": "mp4",
                "outtmpl": str(
                    out_dir
                    / "%(extractor_key)s"
                    / safe_list_tmpl
                    / "%(uploader,channel|未知作者)s%(uploader_id,channel_id& [{0}]|)s"
                    / "%(title).55s [%(id).24s].%(ext)s"
                ),
                "ignoreerrors": is_playlist,
                "concurrent_fragment_downloads": settings.get("concurrent_fragments", 4),
                "progress_hooks": [progress_hook],
                "postprocessor_hooks": [postprocessor_hook],
                "noplaylist": not is_playlist,
            }
        )
        if use_archive:
            ydl_opts["download_archive"] = str(ARCHIVE_FILE)

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url_to_get, download=True)
            if info:
                _fill_yt_info(info)
            if info and info.get("id") and info.get("extractor_key"):
                record_in_archive(f"{info['extractor_key'].lower()} {info['id']}")
            if info and not final_merged_path:
                prepared = ydl.prepare_filename(info)
                mp4_candidate = str(Path(prepared).with_suffix(".mp4"))
                if Path(mp4_candidate).exists():
                    final_merged_path = mp4_candidate
                elif Path(prepared).exists():
                    final_merged_path = prepared

    cookie_available = bool(get_cookie_file(cookie_platform, single_url))
    initial_proxy = resolve_effective_proxy(req_proxy, single_url, settings)
    try:
        _run_once(single_url, use_cookies=cookie_available, proxy_override=initial_proxy)
    except Exception as yt_err:
        err_txt = strip_ansi(str(yt_err))
        recovered = False
        if _is_net_err(err_txt):
            # Flip between proxy & direct (TUN / corporate proxy / abroad direct) automatically
            alt_proxy = "" if initial_proxy else get_auto_proxy()
            if alt_proxy != initial_proxy:
                try:
                    _run_once(single_url, use_cookies=cookie_available, proxy_override=alt_proxy)
                    recovered = True
                except Exception as yt_err2:
                    err_txt = strip_ansi(str(yt_err2))
        if not recovered and cookie_available and detect_platform_from_url(single_url) == "youtube":
            _run_once(single_url, use_cookies=False, proxy_override=initial_proxy)
        elif not recovered and ".m3u8" in single_url.lower():
            proxy = resolve_effective_proxy(req_proxy, single_url, settings)
            saved = download_via_ffmpeg_m3u8(
                single_url,
                out_dir,
                title_hint or "stream",
                headers,
                proxy,
                cancel_event,
                list_name=list_name,
            )
            downloaded_any = True
            final_merged_path = str(saved)
        elif not recovered and not detect_platform_from_url(single_url):
            proxy = resolve_effective_proxy(req_proxy, single_url, settings)
            found_media = scan_webpage_media_urls(single_url, proxy=proxy, headers=headers)
            if not found_media:
                raise RuntimeError(err_txt)
            req_headers = dict(headers or {})
            req_headers.setdefault("Referer", single_url)
            headers = req_headers
            _run_once(found_media[0], use_cookies=False)
        elif not recovered:
            raise RuntimeError(err_txt)

    chosen = final_merged_path or last_output_path
    return chosen or None, downloaded_any


def update_triage_after_task(
    triage_id: Optional[int],
    download_status: str,
    output_path: str = "",
    author: str = "",
    author_id: str = "",
    title: str = "",
) -> None:
    if not triage_id:
        return
    try:
        tid_int = int(triage_id)
    except Exception:
        return
    now_ts = time.time()
    with db_lock, get_conn() as conn:
        conn.execute(
            """
            UPDATE triage_items
            SET download_status = ?,
                output_path = CASE WHEN ? != '' THEN ? ELSE output_path END,
                author = CASE WHEN ? != '' AND ? != '未知作者' THEN ? ELSE author END,
                author_id = CASE WHEN ? != '' THEN ? ELSE author_id END,
                title = CASE WHEN ? != '' THEN ? ELSE title END,
                updated_at = ?
            WHERE id = ?
            """,
            (
                download_status,
                output_path, output_path,
                author, author, author,
                author_id, author_id,
                title, title,
                now_ts,
                tid_int,
            ),
        )
        conn.commit()


def run_batch_items_worker(
    task_id: str,
    quality: str,
    cookie_platform: Optional[str],
    headers: Optional[Dict[str, str]],
    uncollect_after: bool = False,
    unlike_after: bool = False,
    list_name: str = "",
    collects_id: str = "",
) -> None:
    settings = load_settings()
    out_dir = Path(settings.get("download_dir", str(DOWNLOAD_DIR)))
    out_dir.mkdir(parents=True, exist_ok=True)
    concurrency = max(1, min(int(settings.get("batch_concurrency", 4)), 8))
    sleep_sec = max(0.0, float(settings.get("sleep_interval", 1)))
    cancel_event = cancel_flags[task_id]

    with db_lock, get_conn() as conn:
        pending_rows = conn.execute(
            "SELECT * FROM task_items WHERE task_id = ? AND status = 'queued' ORDER BY item_index ASC",
            (task_id,),
        ).fetchall()
        pending = [dict(r) for r in pending_rows]

    if not pending:
        update_task(task_id, status="completed", progress=100.0)
        cancel_flags.pop(task_id, None)
        return

    # Pure Douyin CDN batch downloads don't need slow per-item sleeps
    if all("douyin" in str(it.get("url") or "").lower() for it in pending[:20]):
        concurrency = max(concurrency, 4)
        sleep_sec = min(sleep_sec, 0.15)

    update_task(task_id, status="downloading", speed=f"{concurrency} 并发极速模式")

    list_folder_cache = normalize_list_folder_name(list_name)

    def process_one(item: Dict[str, Any]) -> None:
        if cancel_event.is_set():
            return
        item_id = item["id"]
        url = item["url"]
        item_source = item.get("source_list") or list_name
        item_list_folder = normalize_list_folder_name(item_source) if item_source else list_folder_cache
        meta: Dict[str, Any] = {}
        if item.get("meta_json"):
            try:
                meta = json.loads(item["meta_json"])
            except Exception:
                meta = {}
        triage_id = meta.get("triage_id")

        raw_url = url
        canonical_dy = resolve_douyin_cdn_video_url(raw_url)
        if canonical_dy:
            url = canonical_dy

        item_uncollect = bool(meta.get("uncollect_after") if "uncollect_after" in meta else uncollect_after)
        item_unlike = bool(meta.get("unlike_after") if "unlike_after" in meta else unlike_after)

        # Per-collection deduplication: skip ONLY if already in THIS collection folder;
        # if previously downloaded elsewhere on disk, copy into this collection + author_id folder!
        if is_douyin_single_url(url):
            dy_vid = meta.get("video_id") or resolve_douyin_video_id(url)
            if dy_vid:
                in_target, elsewhere, study_meta = find_existing_video_on_disk(
                    out_dir, "Douyin", str(dy_vid), item_list_folder
                )
                if in_target:
                    update_task_item(
                        item_id,
                        status="skipped",
                        output_path=str(in_target),
                        error="已在目标目录，自动跳过" if triage_id else "已在当前收藏夹目录，自动跳过（未触发取消操作）",
                    )
                    update_triage_after_task(triage_id, "downloaded", output_path=str(in_target))
                    if triage_id and (item_uncollect or item_unlike):
                        enqueue_cleanup_item(
                            task_id=task_id,
                            task_item_id=item_id,
                            platform="douyin",
                            video_id=str(dy_vid),
                            aweme_type=int(meta.get("aweme_type") or 0),
                            url=url,
                            author=meta.get("author") or item.get("author") or "未知作者",
                            title=meta.get("title") or item.get("title") or "",
                            source_list=item_source,
                            collects_id=str(meta.get("collects_id") or collects_id or ""),
                            output_path=str(in_target),
                            do_uncollect=item_uncollect,
                            do_unlike=item_unlike,
                        )
                    sync_task_counts(task_id)
                    return
                if elsewhere:
                    try:
                        author_val = meta.get("author") or item.get("author") or (study_meta or {}).get("author") or ""
                        author_id_val = str(meta.get("author_id") or (study_meta or {}).get("author_id") or "")
                        title_val = meta.get("title") or item.get("title") or (study_meta or {}).get("title") or ""
                        kind_val = meta.get("kind") or item.get("kind") or ("note" if elsewhere.is_dir() else "video")
                        aweme_type_val = int(meta.get("aweme_type") or (68 if elsewhere.is_dir() else 0))
                        if not author_id_val or not author_val or author_val == "未知作者":
                            try:
                                det = fetch_douyin_detail(url)
                                author_val = det.get("uploader") or author_val
                                author_id_val = det.get("author_id") or author_id_val
                                title_val = det.get("title") or title_val
                            except Exception:
                                pass
                        if not author_val:
                            author_val = elsewhere.parent.name or "未知作者"
                        dest_dir = get_douyin_dest_dir(out_dir, item_source, author_val, author_id_val)
                        dest_dir.mkdir(parents=True, exist_ok=True)
                        target_copy = dest_dir / elsewhere.name
                        if target_copy.exists() and verify_saved_path_ready(str(target_copy)):
                            update_task_item(
                                item_id,
                                status="skipped",
                                output_path=str(target_copy),
                                error="已在当前收藏夹目录，自动跳过（未触发取消操作）",
                            )
                            update_triage_after_task(triage_id, "downloaded", output_path=str(target_copy))
                            sync_task_counts(task_id)
                            return
                        if elsewhere.is_dir():
                            shutil.copytree(elsewhere, target_copy, dirs_exist_ok=True)
                        else:
                            shutil.copy2(elsewhere, target_copy)
                        if verify_saved_path_ready(str(target_copy)):
                            record_in_archive(f"douyin {dy_vid}")
                            update_task_item(
                                item_id,
                                status="completed",
                                output_path=str(target_copy),
                                author=author_val[:60],
                                title=title_val[:120],
                                error="已从历史下载复制到当前收藏夹",
                            )
                            update_triage_after_task(
                                triage_id,
                                "downloaded",
                                output_path=str(target_copy),
                                author=author_val,
                                author_id=author_id_val,
                                title=title_val,
                            )
                            update_task(task_id, output_path=str(target_copy))
                            record_study_entry(
                                out_dir=out_dir,
                                platform="Douyin",
                                video_id=str(dy_vid),
                                author=author_val,
                                author_id=author_id_val,
                                title=title_val,
                                url=url,
                                output_path=str(target_copy),
                                kind=kind_val,
                                source_list=item_source,
                            )
                            enqueue_cleanup_item(
                                task_id=task_id,
                                task_item_id=item_id,
                                platform="douyin",
                                video_id=str(dy_vid),
                                aweme_type=aweme_type_val,
                                url=url,
                                author=author_val,
                                title=title_val,
                                source_list=item_source,
                                collects_id=str(meta.get("collects_id") or collects_id or ""),
                                output_path=str(target_copy),
                                do_uncollect=item_uncollect,
                                do_unlike=item_unlike,
                            )
                            sync_task_counts(task_id)
                            return
                    except Exception:
                        pass

        update_task_item(item_id, status="downloading", error="", error_category="")

        try:
            if is_douyin_single_url(url):
                dy_info: Dict[str, Any] = {}
                try:
                    saved_path = download_douyin_video(
                        url,
                        out_dir,
                        quality=quality,
                        pre_meta=meta or None,
                        list_name=item_source,
                        cancel_check=cancel_event.is_set,
                        info_out=dy_info,
                        detail_fetcher=lambda vid: request_live_douyin_detail(vid, timeout=10.0),
                    )
                except Exception as dy_err:
                    if canonical_dy and is_raw_direct_media_url(raw_url):
                        proxy = resolve_effective_proxy(None, raw_url, settings)
                        saved_path = download_direct_media_stream(
                            raw_url,
                            out_dir,
                            item.get("title") or "抖音视频",
                            headers,
                            proxy,
                            cancel_event,
                            list_name=item_source,
                        )
                    else:
                        raise dy_err
                vid_m = re.search(r"\[(\d+)\](?:\.mp4)?$", saved_path.name)
                vid_str = str(dy_info.get("video_id") or (vid_m.group(1) if vid_m else meta.get("video_id") or ""))
                if vid_str:
                    record_in_archive(f"douyin {vid_str}")
                author_val = dy_info.get("author") or item.get("author") or "未知作者"
                author_id_val = str(dy_info.get("author_id") or meta.get("author_id") or "")
                title_val = dy_info.get("title") or item.get("title") or ""
                kind_val = dy_info.get("kind") or item.get("kind") or "video"
                aweme_type_val = int(dy_info.get("aweme_type") or meta.get("aweme_type") or 0)
                update_task_item(item_id, status="completed", output_path=str(saved_path), author=author_val[:60], title=title_val[:120], error="")
                update_triage_after_task(
                    triage_id,
                    "downloaded",
                    output_path=str(saved_path),
                    author=author_val,
                    author_id=author_id_val,
                    title=title_val,
                )
                update_task(task_id, output_path=str(saved_path))

                record_study_entry(
                    out_dir=out_dir,
                    platform="Douyin",
                    video_id=vid_str,
                    author=author_val,
                    author_id=author_id_val,
                    title=title_val,
                    url=url,
                    output_path=str(saved_path),
                    kind=kind_val,
                    source_list=item_source,
                )
                enqueue_cleanup_item(
                    task_id=task_id,
                    task_item_id=item_id,
                    platform="douyin",
                    video_id=vid_str,
                    aweme_type=aweme_type_val,
                    url=url,
                    author=author_val,
                    title=title_val,
                    source_list=item_source,
                    collects_id=str(meta.get("collects_id") or collects_id or ""),
                    output_path=str(saved_path),
                    do_uncollect=item_uncollect,
                    do_unlike=item_unlike,
                )
            elif is_raw_direct_media_url(raw_url):
                proxy = resolve_effective_proxy(None, raw_url, settings)
                saved_path = download_direct_media_stream(
                    raw_url,
                    out_dir,
                    item.get("title") or "video",
                    headers,
                    proxy,
                    cancel_event,
                    list_name=item_source,
                )
                plat = "Douyin" if any(h in raw_url.lower() for h in DOUYIN_CDN_HINTS) else "WebStream"
                update_task_item(item_id, status="completed", output_path=str(saved_path), error="")
                update_task(task_id, output_path=str(saved_path))
                record_study_entry(
                    out_dir=out_dir,
                    platform=plat,
                    video_id=saved_path.stem.split("[")[-1].rstrip("]"),
                    author=item.get("author") or "嗅探视频",
                    author_id=str(meta.get("author_id") or ""),
                    title=item.get("title") or saved_path.stem,
                    url=raw_url,
                    output_path=str(saved_path),
                    kind="video",
                    source_list=item_source,
                )
            elif "douyin.com" in url.lower():
                raise RuntimeError("请使用抖音作品链接或通过浏览器插件收集当前列表后批量下载")
            else:
                # Per-collection reuse/dedup for YouTube / Bilibili / TikTok / Web
                known_row = None
                with db_lock, get_conn() as conn:
                    known_row = conn.execute(
                        "SELECT video_id, platform, author, author_id, title FROM study_index WHERE url = ? ORDER BY id DESC LIMIT 1",
                        (url,),
                    ).fetchone()
                if known_row and known_row["video_id"] and known_row["platform"]:
                    in_target, elsewhere, _ = find_existing_video_on_disk(
                        out_dir, known_row["platform"], known_row["video_id"], item_list_folder
                    )
                    if in_target:
                        update_task_item(item_id, status="skipped", output_path=str(in_target), error="已在当前列表目录，自动跳过")
                        sync_task_counts(task_id)
                        return
                    if elsewhere and not elsewhere.is_dir():
                        dest_dir = out_dir / known_row["platform"] / item_list_folder / format_author_folder(
                            known_row["author"] or "未知作者", known_row["author_id"] or ""
                        )
                        dest_dir.mkdir(parents=True, exist_ok=True)
                        target_copy = dest_dir / elsewhere.name
                        shutil.copy2(elsewhere, target_copy)
                        if verify_saved_path_ready(str(target_copy)):
                            update_task_item(
                                item_id,
                                status="completed",
                                output_path=str(target_copy),
                                author=(known_row["author"] or "")[:60],
                                title=(known_row["title"] or "")[:120],
                                error="已从历史下载复制到当前列表",
                            )
                            update_task(task_id, output_path=str(target_copy))
                            record_study_entry(
                                out_dir=out_dir,
                                platform=known_row["platform"],
                                video_id=known_row["video_id"],
                                author=known_row["author"] or "未知作者",
                                author_id=known_row["author_id"] or "",
                                title=known_row["title"] or "",
                                url=url,
                                output_path=str(target_copy),
                                kind="video",
                                source_list=item_source,
                            )
                            sync_task_counts(task_id)
                            return

                yt_info: Dict[str, Any] = {}
                chosen, was_dl = download_single_ytdlp_url(
                    single_url=url,
                    out_dir=out_dir,
                    settings=settings,
                    quality=quality,
                    format_id=None,
                    req_proxy=None,
                    cookie_platform=cookie_platform,
                    headers=headers,
                    title_hint=item.get("title") or None,
                    is_playlist=False,
                    use_archive=False,
                    cancel_event=cancel_event,
                    info_out=yt_info,
                    list_name=item_source,
                )
                if chosen:
                    author_val = yt_info.get("author") or item.get("author") or "未知作者"
                    author_id_val = str(yt_info.get("author_id") or meta.get("author_id") or "")
                    title_val = yt_info.get("title") or item.get("title") or ""
                    update_task_item(item_id, status="completed", output_path=chosen, author=author_val[:60], title=title_val[:120], error="")
                    update_task(task_id, output_path=chosen)
                    record_study_entry(
                        out_dir=out_dir,
                        platform=yt_info.get("platform") or detect_platform_from_url(url) or "Web",
                        video_id=yt_info.get("video_id") or "",
                        author=author_val,
                        author_id=author_id_val,
                        title=title_val,
                        url=url,
                        output_path=chosen,
                        kind="video",
                        source_list=item_source,
                    )
                elif not was_dl:
                    update_task_item(item_id, status="skipped", error="已在去重记录中，自动跳过")
                else:
                    update_task_item(item_id, status="completed", error="")
        except (InterruptedError, yt_dlp.utils.DownloadCancelled):
            update_task_item(item_id, status="cancelled", error="已取消")
            update_triage_after_task(triage_id, "pending")
        except Exception as e:
            cat, friendly = classify_error(str(e))
            update_task_item(item_id, status="failed", error_category=cat, error=friendly)
            update_triage_after_task(triage_id, "deleted_or_private" if cat == "deleted_or_private" else "failed")
        finally:
            sync_task_counts(task_id)
            if sleep_sec > 0 and not cancel_event.is_set():
                time.sleep(sleep_sec)

    try:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [pool.submit(process_one, it) for it in pending]
            for fut in as_completed(futures):
                if cancel_event.is_set():
                    break
                try:
                    fut.result()
                except Exception:
                    pass

        completed, skipped, failed, total = sync_task_counts(task_id)
        if cancel_event.is_set():
            update_task(task_id, status="cancelled", error="用户已取消批量下载")
        else:
            summary = f"已完成 {completed} · 去重跳过 {skipped}" + (f" · 失败 {failed}" if failed else "")
            update_task(
                task_id,
                status="completed",
                progress=100.0,
                speed="",
                eta="",
                error=summary if failed else "",
            )
    except Exception as e:
        update_task(task_id, status="failed", error=strip_ansi(str(e))[:300])
    finally:
        cancel_flags.pop(task_id, None)


def run_download_task(task_id: str, req: DownloadRequest) -> None:
    settings = load_settings()
    out_dir = Path(settings.get("download_dir", str(DOWNLOAD_DIR)))
    out_dir.mkdir(parents=True, exist_ok=True)
    cancel_event = cancel_flags[task_id]

    try:
        update_task(task_id, status="downloading")

        # Single URL & not playlist -> direct fast execution with live speed/ETA
        if len(req.urls) == 1 and not req.is_playlist:
            raw_single = req.urls[0]
            canonical_dy = resolve_douyin_cdn_video_url(raw_single)
            single = canonical_dy or raw_single
            if is_douyin_single_url(single):
                try:
                    def dy_cb(pct: float, title: str, speed: str, eta: str) -> None:
                        update_task(
                            task_id,
                            status="downloading",
                            title=title[:120],
                            platform="Douyin",
                            progress=pct,
                            speed=speed,
                            eta=eta,
                        )

                    dy_info: Dict[str, Any] = {}
                    try:
                        saved_path = download_douyin_video(
                            single,
                            out_dir,
                            quality=req.quality,
                            format_id=req.format_id,
                            list_name=req.list_name,
                            progress_cb=dy_cb,
                            cancel_check=cancel_event.is_set,
                            info_out=dy_info,
                            detail_fetcher=request_live_douyin_detail,
                        )
                    except Exception as dy_inner:
                        if canonical_dy and is_raw_direct_media_url(raw_single):
                            proxy = resolve_effective_proxy(req.proxy, raw_single, settings)
                            def raw_fb_cb(title: str, plat: str, pct: float, speed: str, eta: str, _fp: Any) -> None:
                                update_task(task_id, status="downloading", title=title[:120], platform=plat, progress=pct, speed=speed, eta=eta)
                            saved_path = download_direct_media_stream(
                                raw_single,
                                out_dir,
                                req.title_hint or "抖音视频",
                                req.headers,
                                proxy,
                                cancel_event,
                                progress_cb=raw_fb_cb,
                                list_name=req.list_name,
                            )
                        else:
                            raise dy_inner
                    vid_m = re.search(r"\[(\d+)\](?:\.mp4)?$", saved_path.name)
                    vid_str = str(dy_info.get("video_id") or (vid_m.group(1) if vid_m else ""))
                    if vid_str:
                        record_in_archive(f"douyin {vid_str}")
                    record_study_entry(
                        out_dir=out_dir,
                        platform="Douyin",
                        video_id=vid_str,
                        author=dy_info.get("author") or "未知作者",
                        author_id=str(dy_info.get("author_id") or ""),
                        title=dy_info.get("title") or req.title_hint or "",
                        url=single,
                        output_path=str(saved_path),
                        kind=dy_info.get("kind") or "video",
                        source_list=req.list_name,
                    )
                    enqueue_cleanup_item(
                        task_id=task_id,
                        task_item_id=None,
                        platform="douyin",
                        video_id=vid_str,
                        aweme_type=int(dy_info.get("aweme_type") or req.aweme_type or 0),
                        url=single,
                        author=dy_info.get("author") or "未知作者",
                        title=dy_info.get("title") or req.title_hint or "",
                        source_list=req.list_name,
                        collects_id=req.collects_id,
                        output_path=str(saved_path),
                        do_uncollect=req.uncollect_after,
                        do_unlike=req.unlike_after,
                    )
                    update_task(
                        task_id,
                        status="completed",
                        progress=100.0,
                        speed="",
                        eta="",
                        output_path=str(saved_path),
                        downloaded_count=1,
                        error="",
                    )
                    return
                except InterruptedError:
                    raise yt_dlp.utils.DownloadCancelled("用户取消了下载")
                except Exception as dy_err:
                    cookie_file = get_cookie_file(req.cookie_platform, single)
                    if not cookie_file:
                        raise dy_err

            if is_raw_direct_media_url(raw_single):
                proxy = resolve_effective_proxy(req.proxy, raw_single, settings)
                def direct_cb(title: str, plat: str, pct: float, speed: str, eta: str, _fp: Any) -> None:
                    update_task(task_id, status="downloading", title=title[:120], platform=plat, progress=pct, speed=speed, eta=eta)
                saved_path = download_direct_media_stream(
                    raw_single,
                    out_dir,
                    req.title_hint or "video",
                    req.headers,
                    proxy,
                    cancel_event,
                    progress_cb=direct_cb,
                    list_name=req.list_name,
                )
                plat = "Douyin" if any(h in raw_single.lower() for h in DOUYIN_CDN_HINTS) else "WebStream"
                record_study_entry(
                    out_dir=out_dir,
                    platform=plat,
                    video_id=saved_path.stem.split("[")[-1].rstrip("]"),
                    author="嗅探视频",
                    title=req.title_hint or saved_path.stem,
                    url=raw_single,
                    output_path=str(saved_path),
                    kind="video",
                    source_list=req.list_name,
                )
                update_task(
                    task_id,
                    status="completed",
                    progress=100.0,
                    speed="",
                    eta="",
                    output_path=str(saved_path),
                    downloaded_count=1,
                    error="",
                )
                return

            if "douyin.com" in single.lower() and not is_douyin_single_url(single):
                raise RuntimeError("抖音个人主页/喜欢/收藏列表请用浏览器插件的「开始精准抓取」收集后再确认下载")

            def yt_cb(title: str, platform: str, pct: float, speed: str, eta: str, out_fp: Optional[str]) -> None:
                kw: Dict[str, Any] = {
                    "status": "downloading",
                    "title": title[:120] if title else None,
                    "platform": platform,
                    "progress": pct,
                    "speed": speed,
                    "eta": eta,
                }
                if out_fp:
                    kw["output_path"] = out_fp
                update_task(task_id, **kw)

            yt_info: Dict[str, Any] = {}
            chosen, was_dl = download_single_ytdlp_url(
                single_url=single,
                out_dir=out_dir,
                settings=settings,
                quality=req.quality,
                format_id=req.format_id,
                req_proxy=req.proxy,
                cookie_platform=req.cookie_platform,
                headers=req.headers,
                title_hint=req.title_hint,
                is_playlist=False,
                use_archive=False,
                cancel_event=cancel_event,
                progress_cb=yt_cb,
                info_out=yt_info,
                list_name=req.list_name,
            )
            if not was_dl:
                raise RuntimeError("未下载到文件，请检查链接是否有效或网络代理是否畅通")
            if chosen:
                record_study_entry(
                    out_dir=out_dir,
                    platform=yt_info.get("platform") or detect_platform_from_url(single) or "Web",
                    video_id=yt_info.get("video_id") or "",
                    author=yt_info.get("author") or "未知作者",
                    author_id=str(yt_info.get("author_id") or ""),
                    title=yt_info.get("title") or req.title_hint or "",
                    url=single,
                    output_path=chosen,
                    kind="video",
                    source_list=req.list_name,
                )
            update_task(
                task_id,
                status="completed",
                progress=100.0,
                speed="",
                eta="",
                output_path=chosen or "",
                downloaded_count=1,
                error="",
            )
            return

        # Playlist URL or multi-URL pasted in Web UI
        if len(req.urls) == 1 and req.is_playlist:
            single = req.urls[0]
            if "douyin.com" in single.lower() and not is_douyin_single_url(single):
                raise RuntimeError("抖音个人主页/喜欢/收藏列表请用浏览器插件的「开始精准抓取」收集后再确认下载")

            def pl_cb(title: str, platform: str, pct: float, speed: str, eta: str, out_fp: Optional[str]) -> None:
                kw: Dict[str, Any] = {
                    "status": "downloading",
                    "title": title[:120] if title else None,
                    "platform": platform,
                    "progress": pct,
                    "speed": speed,
                    "eta": eta,
                }
                if out_fp:
                    kw["output_path"] = out_fp
                update_task(task_id, **kw)

            chosen, _ = download_single_ytdlp_url(
                single_url=single,
                out_dir=out_dir,
                settings=settings,
                quality=req.quality,
                format_id=req.format_id,
                req_proxy=req.proxy,
                cookie_platform=req.cookie_platform,
                headers=req.headers,
                title_hint=req.title_hint,
                is_playlist=True,
                use_archive=True,
                cancel_event=cancel_event,
                progress_cb=pl_cb,
                list_name=req.list_name,
            )
            update_task(
                task_id,
                status="completed",
                progress=100.0,
                speed="",
                eta="",
                output_path=chosen or "",
                error="",
            )
            return

        # Multi-URL batch pasted in Web UI -> populate task_items & run steady worker pool
        with db_lock, get_conn() as conn:
            conn.executemany(
                """
                INSERT INTO task_items (task_id, item_index, url, title, author, kind, status, meta_json, source_list)
                VALUES (?, ?, ?, '', '', 'video', 'queued', '{}', ?)
                """,
                [(task_id, idx, u, req.list_name or "") for idx, u in enumerate(req.urls)],
            )
            conn.commit()
        run_batch_items_worker(task_id, req.quality, req.cookie_platform, req.headers, list_name=req.list_name)

    except yt_dlp.utils.DownloadCancelled:
        update_task(task_id, status="cancelled", error="已取消")
        cancel_flags.pop(task_id, None)
    except Exception as e:
        update_task(task_id, status="failed", error=strip_ansi(str(e))[:320])
        cancel_flags.pop(task_id, None)


@app.get("/api/health")
def health() -> Dict[str, Any]:
    s = load_settings()
    last_seen = float(extension_heartbeat.get("last_seen", 0.0))
    douyin_last_seen = float(extension_heartbeat.get("douyin_last_seen", 0.0))
    now = time.time()
    ext_ok = (now - last_seen) < 120.0 if last_seen > 0 else False
    ext_douyin_ok = (now - douyin_last_seen) < 35.0 if douyin_last_seen > 0 else False
    cdp_st = douyin_cdp.status()
    return {
        "ok": True,
        "app_name": "东东视频下载工具箱",
        "version": "2.9.3",
        "ffmpeg": bool(get_ffmpeg_path()),
        "deno": bool(get_deno_path()),
        "auto_proxy": get_auto_proxy(),
        "download_dir": s.get("download_dir", str(DOWNLOAD_DIR)),
        "extension_dir": str(BASE_DIR / "browser-extension"),
        "extension_connected": ext_ok,
        "douyin_tab_connected": bool(cdp_st["ready"] or ext_douyin_ok),
        "douyin_logged_in": bool(cdp_st["logged_in"]),
        "douyin_cdp_ready": bool(cdp_st["ready"]),
        "douyin_mode": cdp_st["mode"],
        "douyin_verify_needed": bool(cdp_st["verify_needed"]),
        "douyin_verify_reason": cdp_st["verify_reason"],
        "douyin_has_profile": bool(cdp_st["has_profile"]),
        "extension_last_seen": last_seen,
        "douyin_last_seen": douyin_last_seen,
    }


@app.post("/api/extension/ping")
def extension_ping(page_url: str = "") -> Dict[str, Any]:
    touch_extension(page_url)
    return {"ok": True, "extension_connected": True, "ts": time.time()}


DOUYIN_PROFILE_DIR = DATA_DIR / "douyin_profile"


def _find_chromium_binary() -> str:
    if os.name == "nt":
        for rel in (
            r"Google\Chrome\Application\chrome.exe",
            r"Microsoft\Edge\Application\msedge.exe",
        ):
            for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
                base = os.environ.get(env_key, "")
                if not base:
                    continue
                cand = os.path.join(base, rel)
                if os.path.isfile(cand):
                    return cand
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                return found
    return ""


def _ensure_cdp_cleanup_worker() -> None:
    global _cdp_cleanup_thread
    if _cdp_cleanup_thread is not None and _cdp_cleanup_thread.is_alive():
        return
    t = threading.Thread(target=_local_cdp_cleanup_loop, daemon=True)
    _cdp_cleanup_thread = t
    t.start()


def _local_cdp_cleanup_loop() -> None:
    import random
    last_recover_ts = 0.0
    consec_risk = 0
    while True:
        try:
            time.sleep(2.5)
            if cleanup_paused_state.get("paused"):
                consec_risk = 0
                continue
            with db_lock, get_conn() as conn:
                row = conn.execute(
                    """
                    SELECT id, task_id, task_item_id, platform, video_id, aweme_type, url, author, title,
                           source_list, collects_id, output_path, do_uncollect, do_unlike
                    FROM cleanup_queue
                    WHERE platform = 'douyin' AND status = 'pending'
                    ORDER BY id ASC
                    LIMIT 1
                    """
                ).fetchone()
            if not row:
                consec_risk = 0
                continue
            if not douyin_cdp.is_ready():
                now_ts = time.time()
                if douyin_cdp.has_saved_profile() and (now_ts - last_recover_ts) >= 15.0:
                    last_recover_ts = now_ts
                    douyin_cdp._log_diag("cleanup_loop: CDP not ready with pending items, attempting auto-recovery")
                    douyin_cdp.ensure_background_ready()
                continue
            job = dict(row)
            try:
                res = douyin_cdp.cleanup_action(
                    video_id=str(job["video_id"]),
                    aweme_type=int(job.get("aweme_type") or 0),
                    do_uncollect=bool(job.get("do_uncollect")),
                    do_unlike=bool(job.get("do_unlike")),
                )
            except Exception as e:
                res = {"ok": False, "paused": False, "error": str(e)}

            if res.get("paused"):
                consec_risk += 1
                reason = str(res.get("error") or "触发抖音验证或登录态异常")
                if consec_risk < 3:
                    douyin_cdp._log_diag(f"cleanup_loop: transient risk {consec_risk}/3 ({reason}); keeping pending and backing off 6s")
                    time.sleep(6.0)
                    continue
                consec_risk = 0
                report_cleanup_result(
                    int(job["id"]),
                    CleanupReportRequest(
                        status="paused",
                        did_uncollect=bool(res.get("didUncollect")),
                        did_unlike=bool(res.get("didUnlike")),
                        error=reason,
                    ),
                )
                threading.Thread(target=lambda r=reason: douyin_cdp.show_for_verification(r), daemon=True).start()
            elif res.get("ok"):
                consec_risk = 0
                report_cleanup_result(
                    int(job["id"]),
                    CleanupReportRequest(
                        status="done",
                        did_uncollect=bool(res.get("didUncollect")),
                        did_unlike=bool(res.get("didUnlike")),
                    ),
                )
            else:
                err_msg = str(res.get("error") or "取消操作未成功")
                if any(k in err_msg for k in ("未找到抖音页面标签", "本地抖音窗口未运行", "本地窗口无响应")):
                    time.sleep(5.0)
                    continue
                consec_risk = 0
                report_cleanup_result(
                    int(job["id"]),
                    CleanupReportRequest(
                        status="failed",
                        did_uncollect=bool(res.get("didUncollect")),
                        did_unlike=bool(res.get("didUnlike")),
                        error=err_msg,
                    ),
                )

            s = load_settings()
            d_min = max(1.5, float(s.get("cleanup_delay_min", 3.0) or 3.0))
            d_max = max(d_min + 0.5, float(s.get("cleanup_delay_max", 5.0) or 5.0))
            time.sleep(random.uniform(d_min, d_max))
        except Exception as outer_e:
            try:
                douyin_cdp._log_diag(f"cleanup_loop outer error (auto-continuing): {outer_e}")
            except Exception:
                pass
            time.sleep(3.0)


class DouyinSyncStartRequest(BaseModel):
    mode: str = "backfill_all"  # backfill_all | likes | collects
    collects_id: str = ""
    folder_name: str = ""
    max_items: int = 10000
    cache_covers: bool = True


def _upsert_synced_triage_items(items: List[Dict[str, Any]], source_type: str, source_list: str, collects_id: str) -> Tuple[int, int]:
    """Insert new items or refresh stale metadata/covers WITHOUT touching user decision/category/cleanup/download status."""
    if not items:
        return 0, 0
    now = time.time()
    src_kind = "collects" if source_type == "collects" else "favorite"
    src_name = source_list or ("我的喜欢" if src_kind == "favorite" else "收藏夹")
    added = 0
    updated = 0
    with db_lock, get_conn() as conn:
        for it in items:
            vid = str(it.get("video_id") or "").strip()
            if not vid:
                continue
            vkey = f"douyin {vid}"
            title = str(it.get("title") or f"抖音作品 {vid}")
            tags = " ".join(extract_hashtags(title)) if callable(globals().get("extract_hashtags")) else ""
            new_cover = str(it.get("cover_url") or "")
            new_author = str(it.get("author") or "").strip()
            new_author_id = str(it.get("author_id") or "").strip()
            new_dur = int(it.get("duration") or 0)
            new_digg = int(it.get("digg_count") or 0)
            new_ct = int(it.get("create_time") or 0)
            new_kind = str(it.get("kind") or "video")
            new_aw_type = int(it.get("aweme_type") or 0)
            new_meta = {
                "aweme_type": new_aw_type,
                "image_urls": it.get("image_urls") or [],
                "image_url_groups": it.get("image_url_groups") or [],
                "video_candidates": it.get("video_candidates") or [],
                "cover_urls": it.get("cover_urls") or ([new_cover] if new_cover else []),
                "audio_url": it.get("audio_url") or "",
                "create_time": new_ct,
            }
            existing = conn.execute(
                "SELECT id, title, tags, cover_url, author, author_id, duration, digg_count, create_time, meta_json FROM triage_items WHERE video_key = ?",
                (vkey,),
            ).fetchone()
            if existing:
                old_meta: Dict[str, Any] = {}
                if existing["meta_json"]:
                    try:
                        old_meta = json.loads(existing["meta_json"])
                    except Exception:
                        old_meta = {}
                merged_meta = dict(old_meta)
                merged_meta["aweme_type"] = new_aw_type or old_meta.get("aweme_type", 0)
                if new_meta["image_urls"]:
                    merged_meta["image_urls"] = new_meta["image_urls"]
                if new_meta["image_url_groups"]:
                    merged_meta["image_url_groups"] = new_meta["image_url_groups"]
                if new_meta["video_candidates"]:
                    merged_meta["video_candidates"] = new_meta["video_candidates"]
                if new_meta["cover_urls"]:
                    merged_meta["cover_urls"] = new_meta["cover_urls"]
                if new_meta["audio_url"]:
                    merged_meta["audio_url"] = new_meta["audio_url"]
                if new_ct > 0:
                    merged_meta["create_time"] = new_ct

                good_author = new_author if (new_author and new_author != "未知作者") else ""
                conn.execute(
                    """
                    UPDATE triage_items
                    SET title = CASE WHEN (title = '' OR title LIKE '抖音作品 %') AND ? != '' THEN ? ELSE title END,
                        tags = CASE WHEN tags = '' AND ? != '' THEN ? ELSE tags END,
                        cover_url = CASE WHEN ? != '' THEN ? ELSE cover_url END,
                        author = CASE WHEN ? != '' THEN ? ELSE author END,
                        author_id = CASE WHEN ? != '' THEN ? ELSE author_id END,
                        duration = CASE WHEN ? > 0 THEN ? ELSE duration END,
                        digg_count = CASE WHEN ? > 0 THEN ? ELSE digg_count END,
                        create_time = CASE WHEN ? > 0 THEN ? ELSE create_time END,
                        kind = CASE WHEN ? != '' THEN ? ELSE kind END,
                        aweme_type = CASE WHEN ? > 0 THEN ? ELSE aweme_type END,
                        meta_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        title, title,
                        tags, tags,
                        new_cover, new_cover,
                        good_author, good_author,
                        new_author_id, new_author_id,
                        new_dur, new_dur,
                        new_digg, new_digg,
                        new_ct, new_ct,
                        new_kind, new_kind,
                        new_aw_type, new_aw_type,
                        json.dumps(merged_meta, ensure_ascii=False),
                        now,
                        existing["id"],
                    ),
                )
                updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO triage_items (
                        video_key, platform, video_id, url, title, tags, author, author_id,
                        cover_url, duration, digg_count, create_time, kind, aweme_type,
                        source_kind, source_name, collects_id,
                        decision, category, download_status, cleanup_status, output_path,
                        meta_json, imported_at, updated_at
                    ) VALUES (?, 'Douyin', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', '', '', '', ?, ?, ?)
                    """,
                    (
                        vkey,
                        vid,
                        str(it.get("url") or f"https://www.douyin.com/video/{vid}"),
                        title,
                        tags,
                        new_author or "未知作者",
                        new_author_id,
                        new_cover,
                        new_dur,
                        new_digg,
                        new_ct,
                        new_kind,
                        new_aw_type,
                        src_kind,
                        src_name,
                        str(collects_id or ""),
                        json.dumps(new_meta, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                added += 1
        conn.commit()
    return added, updated


def _insert_synced_triage_items(items: List[Dict[str, Any]], source_type: str, source_list: str, collects_id: str) -> int:
    added, _ = _upsert_synced_triage_items(items, source_type, source_list, collects_id)
    return added


def _sync_single_source(mode: str, collects_id: str, folder_name: str, max_items: int, cache_covers: bool) -> bool:
    import random
    douyin_sync_state["current_folder"] = folder_name
    is_collects = (mode == "collects")
    target_kind = "collects" if is_collects else "favorite"
    target_url = (
        "https://www.douyin.com/user/self?showTab=favorite_collection"
        if is_collects
        else "https://www.douyin.com/user/self?showTab=like"
    )
    douyin_cdp._log_diag(f"sync_page_scroll start mode={mode} folder={folder_name} url={target_url}")
    douyin_cdp.reset_capture_buffer()
    nav_ok = douyin_cdp.navigate_to_url(target_url)
    if not nav_ok:
        douyin_sync_state["error"] = "无法打开抖音列表页面，请先点击左上角「📱 登录抖音」确认窗口正常"
        return False

    seen_ids: set = set()
    local_fetched = 0
    idle_rounds = 0
    last_meta: Dict[str, Any] = {}
    # Give Douyin SPA up to ~4s to bootstrap and fire the initial signed list request
    time.sleep(2.5)
    for round_idx in range(400):
        if douyin_sync_state.get("stop_flag"):
            return False
        pack = douyin_cdp.drain_captured_with_meta(target_kind)
        last_meta = pack
        raw_items = pack.get("items") or []
        if not raw_items and idle_rounds >= 2:
            raw_items = douyin_cdp.scrape_dom_cards()
        fresh = [it for it in raw_items if it.get("video_id") and it["video_id"] not in seen_ids]
        for it in fresh:
            seen_ids.add(it["video_id"])
        if fresh:
            idle_rounds = 0
            added, updated = _upsert_synced_triage_items(fresh, mode, folder_name, collects_id)
            local_fetched += len(fresh)
            douyin_sync_state["fetched"] = int(douyin_sync_state["fetched"]) + len(fresh)
            douyin_sync_state["added"] = int(douyin_sync_state["added"]) + added
            douyin_sync_state["updated"] = int(douyin_sync_state["updated"]) + updated
            if cache_covers:
                saved = cache_covers_batch(DATA_DIR, fresh, max_workers=6)
                douyin_sync_state["covers_cached"] = int(douyin_sync_state["covers_cached"]) + saved
            if local_fetched >= max_items:
                break
        else:
            idle_rounds += 1

        has_more = bool(pack.get("has_more", True))
        if local_fetched > 0 and not has_more and idle_rounds >= 2:
            douyin_cdp._log_diag(f"sync_page_scroll done folder={folder_name} fetched={local_fetched} has_more=False")
            break
        if local_fetched > 0 and idle_rounds >= 6:
            douyin_cdp._log_diag(f"sync_page_scroll idle stop folder={folder_name} fetched={local_fetched} rounds={idle_rounds}")
            break
        if local_fetched == 0 and idle_rounds >= 9:
            st_http = int(last_meta.get("last_status") or 0)
            b_len = int(last_meta.get("last_bytes") or 0)
            st_code = int(last_meta.get("last_code") or 0)
            l_cnt = int(last_meta.get("last_count") or 0)
            l_keys = str(last_meta.get("last_keys") or "")
            p_url = str(last_meta.get("page_url") or "")
            douyin_cdp._log_diag(
                f"sync_page_scroll empty folder={folder_name} http={st_http} bytes={b_len} code={st_code} cnt={l_cnt} keys={l_keys} page={p_url}"
            )
            if st_http in (403, 429) or st_code in (8, 2154, 10000, 3002060, 2096):
                err = f"抖音需要登录或安全验证 (HTTP {st_http} / code={st_code})"
                douyin_sync_state["error"] = err
                threading.Thread(target=lambda r=err: douyin_cdp.show_for_verification(r), daemon=True).start()
            elif st_http > 0:
                douyin_sync_state["error"] = f"未读到「{folder_name}」列表（HTTP {st_http} / {b_len}B / code={st_code} / cnt={l_cnt} / keys={l_keys}）"
            else:
                douyin_sync_state["error"] = f"未拦截到「{folder_name}」列表请求（当前页：{p_url[:60]}），请确认抖音窗口已登录"
            return False

        # Trigger Douyin's own legitimate signed pagination by scrolling the real page
        douyin_cdp.scroll_page_step()
        time.sleep(random.uniform(1.0, 1.45))
    return True


def _run_douyin_sync_thread(req: DouyinSyncStartRequest) -> None:
    douyin_sync_state.update({
        "running": True,
        "stop_flag": False,
        "mode": req.mode,
        "collects_id": req.collects_id,
        "folder_name": req.folder_name or ("全量补全" if req.mode == "backfill_all" else ("我的喜欢" if req.mode == "likes" else "收藏夹")),
        "current_folder": "",
        "fetched": 0,
        "added": 0,
        "updated": 0,
        "covers_cached": 0,
        "cursor": "0",
        "done": False,
        "error": "",
    })
    try:
        if not douyin_cdp.is_ready():
            ok = douyin_cdp.ensure_background_ready()
            if not ok:
                douyin_sync_state["error"] = "请先点击左上角「📱 登录抖音」完成扫码登录"
                return
        if req.mode == "backfill_all":
            ok_likes = _sync_single_source("likes", "", "我的喜欢", req.max_items, req.cache_covers)
            if ok_likes and not douyin_sync_state.get("stop_flag"):
                _sync_single_source("collects", "all", "全部收藏", req.max_items, req.cache_covers)
        else:
            src_list = "我的喜欢" if req.mode == "likes" else (req.folder_name or (f"收藏夹_{req.collects_id}" if req.collects_id else "全部收藏"))
            _sync_single_source(req.mode, req.collects_id, src_list, req.max_items, req.cache_covers)
        douyin_sync_state["done"] = True
    except Exception as e:
        douyin_sync_state["error"] = f"同步异常: {e}"
    finally:
        douyin_sync_state["running"] = False


@app.get("/api/douyin/login-status")
def douyin_login_status() -> Dict[str, Any]:
    last_seen = float(extension_heartbeat.get("last_seen", 0.0))
    ext_connected = (time.time() - last_seen) < 120.0 if last_seen > 0 else False
    st = douyin_cdp.status()
    return {
        "ok": True,
        **st,
        "connected": bool(st["ready"] or ext_connected),
        "ext_connected": ext_connected,
    }


@app.post("/api/douyin/login-open")
def douyin_login_open() -> Dict[str, Any]:
    _ensure_cdp_cleanup_worker()
    if douyin_cdp.is_available():
        return douyin_cdp.start_visible_login()
    target = "https://www.douyin.com/user/self?from_tab_name=main&showTab=like"
    browser = _find_chromium_binary()
    if browser:
        try:
            proc = subprocess.Popen([browser, f"--app={target}", "--window-size=1200,820", "--new-window"], close_fds=True)
            time.sleep(0.25)
            rc = proc.poll()
            if rc is not None and rc != 0:
                raise RuntimeError(f"browser exited with code {rc}")
            return {"ok": True, "mode": "app_window", "browser": browser, "url": target}
        except Exception:
            pass
    try:
        if os.name == "nt":
            os.startfile(target)  # type: ignore[attr-defined]
            return {"ok": True, "mode": "startfile", "url": target}
    except Exception as e:
        return {"ok": False, "error": f"无法打开抖音窗口: {e}"}
    open_url_in_browser(target)
    return {"ok": True, "mode": "system", "url": target}


@app.post("/api/douyin/login-verify")
def douyin_login_verify() -> Dict[str, Any]:
    if not douyin_cdp.status().get("running"):
        if douyin_cdp.has_saved_profile():
            douyin_cdp.ensure_background_ready()
        else:
            return {"ok": False, "logged_in": False, "error": "尚未登录抖音，请先点击「📱 登录抖音」"}
    try:
        chk = douyin_cdp.check_login_status()
        return {"ok": True, **chk, **douyin_cdp.status()}
    except Exception as e:
        return {"ok": False, "logged_in": False, "error": str(e), **douyin_cdp.status()}


@app.get("/api/douyin/folders")
def douyin_list_folders() -> Dict[str, Any]:
    if not douyin_cdp.is_ready():
        if not douyin_cdp.ensure_background_ready():
            return {"ok": False, "folders": [], "error": "请先点击左上角「📱 登录抖音」完成登录"}
    try:
        folders = douyin_cdp.list_collects_folders()
        return {"ok": True, "folders": folders}
    except Exception as e:
        return {"ok": False, "folders": [], "error": str(e)}


@app.post("/api/douyin/sync-start")
def douyin_sync_start(req: DouyinSyncStartRequest) -> Dict[str, Any]:
    if douyin_sync_state.get("running"):
        return {"ok": True, "already_running": True, "state": douyin_sync_state}
    threading.Thread(target=_run_douyin_sync_thread, args=(req,), daemon=True).start()
    return {"ok": True, "state": douyin_sync_state}


@app.get("/api/douyin/sync-status")
def douyin_sync_status() -> Dict[str, Any]:
    return {
        "ok": True,
        **douyin_sync_state,
        "cover_cache_count": count_cached_cover_files(DATA_DIR),
    }


def _run_cache_existing_covers_thread() -> None:
    douyin_sync_state.update({
        "running": True,
        "stop_flag": False,
        "mode": "cache_only",
        "collects_id": "",
        "folder_name": "本地缓存已有封面",
        "current_folder": "静态图片 CDN 并发落盘（0 接口调用）",
        "fetched": 0,
        "added": 0,
        "updated": 0,
        "covers_cached": 0,
        "cursor": "0",
        "done": False,
        "error": "",
    })
    try:
        with db_lock, get_conn() as conn:
            rows = conn.execute(
                "SELECT video_id, kind, cover_url, meta_json FROM triage_items WHERE cover_url != '' OR meta_json != ''"
            ).fetchall()
        batch: List[Dict[str, Any]] = []
        for r in rows:
            meta: Dict[str, Any] = {}
            if r["meta_json"]:
                try:
                    meta = json.loads(r["meta_json"])
                except Exception:
                    meta = {}
            c_url = str(r["cover_url"] or "")
            imgs = meta.get("image_urls") or []
            img_groups = meta.get("image_url_groups") or []
            c_urls = meta.get("cover_urls") or ([c_url] if c_url else [])
            if c_url or imgs or img_groups or c_urls:
                batch.append({
                    "video_id": str(r["video_id"] or ""),
                    "kind": str(r["kind"] or "video"),
                    "cover_url": c_url,
                    "cover_urls": c_urls,
                    "image_urls": imgs,
                    "image_url_groups": img_groups,
                })
        chunk_size = 24
        for i in range(0, len(batch), chunk_size):
            if douyin_sync_state.get("stop_flag"):
                break
            chunk = batch[i:i + chunk_size]
            saved = cache_covers_batch(DATA_DIR, chunk, max_workers=6)
            douyin_sync_state["fetched"] = int(douyin_sync_state["fetched"]) + len(chunk)
            douyin_sync_state["covers_cached"] = int(douyin_sync_state["covers_cached"]) + saved
        douyin_sync_state["done"] = True
    except Exception as e:
        douyin_sync_state["error"] = f"本地缓存异常: {e}"
    finally:
        douyin_sync_state["running"] = False


@app.post("/api/douyin/cache-existing-covers")
def cache_existing_covers() -> Dict[str, Any]:
    if douyin_sync_state.get("running"):
        return {"ok": True, "already_running": True, "state": douyin_sync_state}
    threading.Thread(target=_run_cache_existing_covers_thread, daemon=True).start()
    return {"ok": True, "state": douyin_sync_state}


@app.post("/api/douyin/sync-stop")
def douyin_sync_stop() -> Dict[str, Any]:
    douyin_sync_state["stop_flag"] = True
    return {"ok": True}


@app.post("/api/douyin/cleanup-worker-start")
def douyin_cleanup_worker_start() -> Dict[str, Any]:
    """Start local extension-free CDP cleanup worker if logged in, falling back to connected browser tab."""
    _ensure_cdp_cleanup_worker()
    if douyin_cdp.is_ready():
        return {"ok": True, "mode": "local_cdp"}
    if douyin_cdp.has_saved_profile() and douyin_cdp.ensure_background_ready():
        return {"ok": True, "mode": "local_cdp"}
    douyin_last = float(extension_heartbeat.get("douyin_last_seen", 0.0))
    if douyin_last > 0 and (time.time() - douyin_last) < 35.0:
        return {"ok": True, "mode": "tab_connected"}
    return {
        "ok": False,
        "error": "尚未登录抖音，请先点击左上角「📱 登录抖音」扫码一次（之后会自动后台静默运行，无需再开浏览器）",
    }


@app.post("/api/parse")
def parse_url(req: ParseRequest) -> Dict[str, Any]:
    target_url = extract_clean_url(req.url)
    if not target_url:
        raise HTTPException(status_code=400, detail="请输入有效的视频或网页链接")

    canonical_dy = resolve_douyin_cdn_video_url(target_url)
    if canonical_dy:
        target_url = canonical_dy

    if is_douyin_single_url(target_url):
        try:
            detail = fetch_douyin_detail(target_url)
            detail["resolved_url"] = target_url
            return detail
        except Exception as dy_err:
            cookie_file = get_cookie_file(req.cookie_platform, target_url)
            if not cookie_file:
                raise HTTPException(status_code=400, detail=f"抖音解析失败: {dy_err}")

    if is_raw_direct_media_url(target_url):
        is_dy = any(h in target_url.lower() for h in DOUYIN_CDN_HINTS)
        return {
            "title": "抖音视频直链" if is_dy else "网页直链视频",
            "uploader": "嗅探视频",
            "platform": "Douyin" if is_dy else "WebStream",
            "duration": None,
            "thumbnail": None,
            "is_playlist": False,
            "entry_count": 1,
            "resolved_url": target_url,
            "formats": [
                {
                    "format_id": "",
                    "height": 1080,
                    "ext": "mp4",
                    "label": "原画直链 (MP4)",
                    "has_audio": True,
                }
            ],
        }

    settings = load_settings()
    proxy = resolve_effective_proxy(req.proxy, target_url, settings)
    cookie_file = get_cookie_file(req.cookie_platform, target_url)

    def _extract(use_cookie: bool, proxy_override: Optional[str] = None) -> Dict[str, Any]:
        eff_proxy = proxy if proxy_override is None else proxy_override
        ydl_opts = build_base_ydl_opts(target_url, eff_proxy, cookie_file if use_cookie else None, req.headers)
        ydl_opts.update(
            {
                "extract_flat": "in_playlist",
                "noplaylist": True,
                "ignore_no_formats_error": True,
            }
        )
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            return ydl.extract_info(target_url, download=False)

    info = None
    try:
        info = _extract(use_cookie=bool(cookie_file), proxy_override=proxy)
    except Exception as e:
        err_msg = strip_ansi(str(e))
        low = err_msg.lower()
        if any(k in low for k in ("proxy", "10061", "10054", "timed out", "timeout", "connection", "tunnel", "reset", "unreachable")):
            alt_proxy = "" if proxy else get_auto_proxy()
            if alt_proxy != proxy:
                try:
                    info = _extract(use_cookie=bool(cookie_file), proxy_override=alt_proxy)
                    proxy = alt_proxy
                except Exception as e_alt:
                    err_msg = strip_ansi(str(e_alt))
        if not info and cookie_file and detect_platform_from_url(target_url) == "youtube":
            try:
                info = _extract(use_cookie=False, proxy_override=proxy)
            except Exception as e2:
                err_msg = strip_ansi(str(e2))
        if not info and not detect_platform_from_url(target_url):
            try:
                found = scan_webpage_media_urls(target_url, proxy=proxy, headers=req.headers)
                if found:
                    return {
                        "title": "网页嗅探视频流",
                        "uploader": urllib.parse.urlparse(target_url).netloc,
                        "platform": "WebStream",
                        "duration": None,
                        "thumbnail": None,
                        "is_playlist": False,
                        "entry_count": 1,
                        "resolved_url": found[0],
                        "formats": [
                            {
                                "format_id": "",
                                "height": 1080,
                                "ext": "mp4",
                                "label": f"自动嗅探流 ({'M3U8' if '.m3u8' in found[0].lower() else 'MP4'})",
                                "has_audio": True,
                            }
                        ],
                    }
            except Exception:
                pass
        if not info:
            raise HTTPException(status_code=400, detail=f"解析失败: {err_msg}")

    if not info:
        raise HTTPException(status_code=404, detail="未找到可解析的视频内容")

    formats_out = []
    seen = set()
    for f in info.get("formats", []) or []:
        vcodec = f.get("vcodec", "none")
        height = f.get("height")
        ext = f.get("ext", "")
        if vcodec != "none" and height:
            label = f"{height}p ({ext})"
            if label not in seen:
                seen.add(label)
                formats_out.append(
                    {
                        "format_id": f.get("format_id"),
                        "height": height,
                        "ext": ext,
                        "label": label,
                        "has_audio": f.get("acodec", "none") != "none",
                    }
                )
    formats_out.sort(key=lambda x: x["height"], reverse=True)

    return {
        "title": info.get("title", "未知标题"),
        "uploader": info.get("uploader") or info.get("channel") or "未知作者",
        "platform": info.get("extractor_key", "Generic"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "is_playlist": info.get("_type") == "playlist",
        "entry_count": len(info.get("entries", [])) if info.get("_type") == "playlist" else 1,
        "resolved_url": target_url,
        "formats": formats_out,
    }


@app.post("/api/download")
def start_download(req: DownloadRequest) -> Dict[str, Any]:
    clean_urls = []
    for u in req.urls:
        extracted = extract_clean_url(u)
        if extracted:
            clean_urls.append(extracted)
    if not clean_urls:
        raise HTTPException(status_code=400, detail="请提供至少一个有效的视频或列表链接")
    req.urls = clean_urls

    task_id = str(uuid.uuid4())[:8]
    display_url = clean_urls[0] if len(clean_urls) == 1 else f"{clean_urls[0]} 等 {len(clean_urls)} 个作品"
    title_init = req.title_hint or (f"批量下载 ({len(clean_urls)} 个作品)" if len(clean_urls) > 1 else "准备解析并下载...")
    platform_init = detect_platform_from_url(clean_urls[0]) or "自动识别"
    with db_lock, get_conn() as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, url, title, platform, quality, status, total_count, urls_json, is_playlist, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                display_url,
                title_init,
                platform_init,
                req.quality,
                "queued",
                len(clean_urls),
                json.dumps(clean_urls, ensure_ascii=False),
                1 if req.is_playlist else 0,
                time.time(),
            ),
        )
        conn.commit()

    task_requests[task_id] = req
    cancel_flags[task_id] = threading.Event()
    t = threading.Thread(target=run_download_task, args=(task_id, req), daemon=True)
    t.start()
    return {"task_id": task_id, "status": "queued"}


@app.post("/api/batch")
def start_batch_download(req: BatchDownloadRequest) -> Dict[str, Any]:
    if not req.items:
        raise HTTPException(status_code=400, detail="批量清单为空")

    seen_urls = set()
    clean_items: List[BatchItem] = []
    for item in req.items:
        u = extract_clean_url(item.url)
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        item.url = u
        clean_items.append(item)

    if not clean_items:
        raise HTTPException(status_code=400, detail="清单中没有有效链接")

    list_label = req.list_name.strip() or "网页收集清单"
    batch_sig = hashlib.sha1(
        (
            f"{list_label}|{int(req.uncollect_after)}|{int(req.unlike_after)}|"
            + "\n".join(f"{it.url}|{it.custom_source_list}|{it.triage_id}" for it in clean_items)
        ).encode("utf-8", errors="ignore")
    ).hexdigest()
    now_ts = time.time()
    prev = recent_batch_submissions.get(batch_sig)
    if prev and (now_ts - prev[1]) < 12.0:
        prev_tid = prev[0]
        with db_lock, get_conn() as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (prev_tid,)).fetchone()
            if row and row["status"] in ("queued", "downloading"):
                return {"task_id": prev_tid, "status": row["status"], "total": len(clean_items), "deduped": True}

    task_id = str(uuid.uuid4())[:8]
    title_init = f"{list_label}（共 {len(clean_items)} 个作品）"
    display_url = clean_items[0].url if len(clean_items) == 1 else f"{list_label} · {len(clean_items)} 个作品"
    platform_init = detect_platform_from_url(clean_items[0].url) or "自动识别"

    with db_lock, get_conn() as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, url, title, platform, quality, status, total_count, list_name, created_at)
            VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)
            """,
            (task_id, display_url, title_init, platform_init, req.quality, len(clean_items), list_label, now_ts),
        )
        rows = []
        for idx, it in enumerate(clean_items):
            row_source = (it.custom_source_list or "").strip() or list_label
            meta = {
                "video_id": it.video_id,
                "title": it.title,
                "author": it.author,
                "author_id": it.author_id,
                "kind": it.kind,
                "aweme_type": it.aweme_type,
                "video_candidates": it.video_candidates,
                "image_urls": it.image_urls,
                "live_video_urls": it.live_video_urls,
                "audio_url": it.audio_url,
                "uncollect_after": req.uncollect_after,
                "unlike_after": req.unlike_after,
                "collects_id": req.collects_id,
                "custom_source_list": row_source,
                "triage_id": it.triage_id,
            }
            rows.append(
                (
                    task_id,
                    idx,
                    it.url,
                    (it.title or "")[:120],
                    (it.author or "")[:60],
                    it.kind or "video",
                    "queued",
                    json.dumps(meta, ensure_ascii=False),
                    row_source,
                )
            )
        conn.executemany(
            """
            INSERT INTO task_items (task_id, item_index, url, title, author, kind, status, meta_json, source_list)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()

    recent_batch_submissions[batch_sig] = (task_id, now_ts)
    cancel_flags[task_id] = threading.Event()
    t = threading.Thread(
        target=run_batch_items_worker,
        args=(
            task_id,
            req.quality,
            req.cookie_platform,
            req.headers,
            req.uncollect_after,
            req.unlike_after,
            list_label,
            req.collects_id,
        ),
        daemon=True,
    )
    t.start()
    return {"task_id": task_id, "status": "queued", "total": len(clean_items)}


@app.get("/api/tasks/{task_id}/items")
def get_task_items(task_id: str, status: Optional[str] = None, limit: int = 300, offset: int = 0) -> Dict[str, Any]:
    with db_lock, get_conn() as conn:
        summary_rows = conn.execute(
            "SELECT status, error_category, COUNT(*) as cnt FROM task_items WHERE task_id = ? GROUP BY status, error_category",
            (task_id,),
        ).fetchall()
        if status:
            items = conn.execute(
                "SELECT id, item_index, url, title, author, kind, status, error_category, error, output_path, uncollect_status, uncollect_error, source_list FROM task_items WHERE task_id = ? AND status = ? ORDER BY item_index ASC LIMIT ? OFFSET ?",
                (task_id, status, limit, offset),
            ).fetchall()
        else:
            items = conn.execute(
                "SELECT id, item_index, url, title, author, kind, status, error_category, error, output_path, uncollect_status, uncollect_error, source_list FROM task_items WHERE task_id = ? ORDER BY item_index ASC LIMIT ? OFFSET ?",
                (task_id, limit, offset),
            ).fetchall()

    summary = {
        "completed": 0,
        "skipped": 0,
        "failed": 0,
        "queued": 0,
        "downloading": 0,
        "cancelled": 0,
        "deleted_or_private": 0,
        "network_or_rate_limit": 0,
    }
    for r in summary_rows:
        st = r["status"]
        summary[st] = summary.get(st, 0) + r["cnt"]
        if st == "failed" and r["error_category"]:
            cat = r["error_category"]
            summary[cat] = summary.get(cat, 0) + r["cnt"]

    return {"summary": summary, "items": [dict(r) for r in items]}


@app.get("/api/tasks/{task_id}/report")
def export_task_report(task_id: str) -> PlainTextResponse:
    with db_lock, get_conn() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        failed = conn.execute(
            "SELECT item_index, url, title, author, error_category, error FROM task_items WHERE task_id = ? AND status = 'failed' ORDER BY item_index ASC",
            (task_id,),
        ).fetchall()

    lines = [
        f"任务名称: {task['title']}",
        f"总计: {task['total_count']} | 完成: {task['downloaded_count']} | 去重跳过: {task['skipped_count']} | 失败: {task['failed_count']}",
        "=" * 60,
    ]
    if not failed:
        lines.append("没有失败条目。")
    else:
        for r in failed:
            lines.append(f"[{r['item_index'] + 1}] {r['author'] or '未知作者'} - {r['title'] or '未命名'}")
            lines.append(f"    链接: {r['url']}")
            lines.append(f"    原因: {r['error']}")
    return PlainTextResponse(
        "\n".join(lines),
        headers={"Content-Disposition": f'attachment; filename="report_{task_id}.txt"'},
    )


@app.post("/api/tasks/{task_id}/retry-failed")
def retry_failed_items(task_id: str, req: Optional[RetryFailedRequest] = None) -> Dict[str, Any]:
    only_retryable = req.only_retryable if req is not None else True
    with db_lock, get_conn() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if only_retryable:
            cur = conn.execute(
                "UPDATE task_items SET status = 'queued', error = '', error_category = '' WHERE task_id = ? AND status IN ('failed', 'cancelled') AND error_category != 'deleted_or_private'",
                (task_id,),
            )
        else:
            cur = conn.execute(
                "UPDATE task_items SET status = 'queued', error = '', error_category = '' WHERE task_id = ? AND status IN ('failed', 'cancelled')",
                (task_id,),
            )
        count = cur.rowcount
        conn.commit()

    if count == 0:
        return {"status": "nothing_to_retry", "count": 0}

    update_task(task_id, status="queued", error="")
    cancel_flags[task_id] = threading.Event()
    t = threading.Thread(
        target=run_batch_items_worker,
        args=(task_id, task["quality"] or "best", None, None, False, False, task["list_name"] or "", ""),
        daemon=True,
    )
    t.start()
    return {"status": "retrying", "count": count}


@app.post("/api/tasks/{task_id}/retry")
def retry_task(task_id: str) -> Dict[str, Any]:
    with db_lock, get_conn() as conn:
        has_items = conn.execute("SELECT 1 FROM task_items WHERE task_id = ? LIMIT 1", (task_id,)).fetchone()
    if has_items:
        return retry_failed_items(task_id, RetryFailedRequest(only_retryable=False))

    req = task_requests.get(task_id)
    if not req:
        with db_lock, get_conn() as conn:
            row = conn.execute(
                "SELECT url, quality, urls_json, is_playlist FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="任务不存在")
        urls = [row["url"]]
        if row["urls_json"]:
            try:
                parsed_urls = json.loads(row["urls_json"])
                if isinstance(parsed_urls, list) and parsed_urls:
                    urls = parsed_urls
            except Exception:
                pass
        req = DownloadRequest(urls=urls, quality=row["quality"] or "best", is_playlist=bool(row["is_playlist"]))

    update_task(task_id, status="queued", progress=0.0, error="", speed="", eta="")
    cancel_flags[task_id] = threading.Event()
    t = threading.Thread(target=run_download_task, args=(task_id, req), daemon=True)
    t.start()
    return {"task_id": task_id, "status": "queued"}


@app.get("/api/tasks")
def list_tasks() -> List[Dict[str, Any]]:
    with db_lock, get_conn() as conn:
        rows = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT 100").fetchall()
    return [dict(r) for r in rows]


@app.delete("/api/tasks")
def clear_finished_tasks(all: bool = False) -> Dict[str, str]:
    with db_lock, get_conn() as conn:
        if all:
            for tid, ev in list(cancel_flags.items()):
                ev.set()
            cancel_flags.clear()
            task_requests.clear()
            conn.execute("DELETE FROM task_items")
            conn.execute("DELETE FROM tasks")
        else:
            conn.execute(
                "DELETE FROM task_items WHERE task_id IN (SELECT id FROM tasks WHERE status IN ('completed', 'failed', 'cancelled'))"
            )
            conn.execute("DELETE FROM tasks WHERE status IN ('completed', 'failed', 'cancelled')")
        conn.commit()
    return {"status": "cleared"}


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: str) -> Dict[str, str]:
    ev = cancel_flags.pop(task_id, None)
    if ev:
        ev.set()
    task_requests.pop(task_id, None)
    with db_lock, get_conn() as conn:
        row = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="任务不存在")
        conn.execute("DELETE FROM task_items WHERE task_id = ?", (task_id,))
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        conn.commit()
    return {"status": "deleted", "task_id": task_id}


@app.post("/api/tasks/{task_id}/cancel")
def cancel_task(task_id: str) -> Dict[str, str]:
    ev = cancel_flags.get(task_id)
    if ev:
        ev.set()
    update_task(task_id, status="cancelled", error="已取消")
    return {"status": "cancelled"}


@app.post("/api/cookies")
def save_cookie(req: CookieRequest) -> Dict[str, str]:
    safe_name = re.sub(r"[^a-zA-Z0-9_-]", "", req.platform) or "global"
    target = COOKIE_DIR / f"{safe_name}.txt"
    target.write_text(req.content.strip(), encoding="utf-8")
    return {"status": "saved", "platform": safe_name}


@app.post("/api/cookies/sync")
def sync_cookies_from_extension(req: CookieSyncRequest) -> Dict[str, Any]:
    safe_name = re.sub(r"[^a-zA-Z0-9_-]", "", req.platform) or "global"
    lines = ["# Netscape HTTP Cookie File"]
    for c in req.cookies:
        domain = c.domain
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        secure = "TRUE" if c.secure else "FALSE"
        expiry = str(int(c.expirationDate or (time.time() + 86400 * 30)))
        lines.append(f"{domain}\t{include_sub}\t{c.path or '/'}\t{secure}\t{expiry}\t{c.name}\t{c.value}")
    target = COOKIE_DIR / f"{safe_name}.txt"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"status": "synced", "platform": safe_name, "count": len(req.cookies)}


@app.get("/api/cookies")
def list_cookies() -> List[str]:
    return [p.stem for p in COOKIE_DIR.glob("*.txt") if p.stat().st_size > 0]


@app.get("/api/settings")
def get_settings() -> Dict[str, Any]:
    s = load_settings()
    s["auto_proxy"] = get_auto_proxy()
    s["ffmpeg_ready"] = bool(get_ffmpeg_path())
    s["deno_ready"] = bool(get_deno_path())
    return s


@app.post("/api/settings")
def update_settings(req: SettingsRequest) -> Dict[str, str]:
    save_settings(req.model_dump())
    return {"status": "saved"}


@app.post("/api/open-folder")
def open_folder(req: OpenFolderRequest) -> Dict[str, str]:
    settings = load_settings()
    target = Path(req.path) if req.path else Path(settings.get("download_dir", str(DOWNLOAD_DIR)))
    if os.name == "nt":
        if target.is_file():
            subprocess.Popen(["explorer", "/select,", str(target)])
        else:
            target.mkdir(parents=True, exist_ok=True)
            os.startfile(str(target))  # type: ignore[attr-defined]
    return {"status": "opened", "path": str(target)}


@app.get("/api/cleanup/pending")
def get_cleanup_pending(platform: str = "douyin", limit: int = 1) -> Dict[str, Any]:
    if cleanup_paused_state.get("paused"):
        return {
            "paused": True,
            "reason": cleanup_paused_state.get("reason", ""),
            "items": [],
        }
    with db_lock, get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, task_id, task_item_id, platform, video_id, aweme_type, url, author, title,
                   source_list, collects_id, output_path, do_uncollect, do_unlike
            FROM cleanup_queue
            WHERE platform = ? AND status = 'pending'
            ORDER BY id ASC
            LIMIT ?
            """,
            (platform.lower(), max(1, min(limit, 10))),
        ).fetchall()
    return {"paused": False, "reason": "", "items": [dict(r) for r in rows]}


@app.post("/api/cleanup/{cleanup_id}/report")
def report_cleanup_result(cleanup_id: int, req: CleanupReportRequest) -> Dict[str, Any]:
    with db_lock, get_conn() as conn:
        row = conn.execute("SELECT * FROM cleanup_queue WHERE id = ?", (cleanup_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="清理任务不存在")
        row_dict = dict(row)

        now_ts = time.time()
        vid_ref = str(row_dict.get("video_id") or "")
        if req.status == "paused":
            cleanup_paused_state["paused"] = True
            cleanup_paused_state["reason"] = req.error or "触发抖音风控/验证码，已暂停自动取消"
            conn.execute(
                "UPDATE cleanup_queue SET status = 'paused', error = ? WHERE id = ?",
                (cleanup_paused_state["reason"], cleanup_id),
            )
            if row_dict.get("task_item_id"):
                conn.execute(
                    "UPDATE task_items SET uncollect_status = 'paused', uncollect_error = ? WHERE id = ?",
                    (cleanup_paused_state["reason"], row_dict["task_item_id"]),
                )
            if vid_ref:
                conn.execute(
                    "UPDATE triage_items SET cleanup_status = 'paused', updated_at = ? WHERE video_id = ?",
                    (now_ts, vid_ref),
                )
        elif req.status == "done":
            conn.execute(
                "UPDATE cleanup_queue SET status = 'done', error = ?, done_at = ? WHERE id = ?",
                (req.error or "", now_ts, cleanup_id),
            )
            if row_dict.get("task_item_id"):
                conn.execute(
                    "UPDATE task_items SET uncollect_status = 'done', uncollect_error = '' WHERE id = ?",
                    (row_dict["task_item_id"],),
                )
            if vid_ref:
                conn.execute(
                    "UPDATE triage_items SET cleanup_status = 'done', updated_at = ? WHERE video_id = ?",
                    (now_ts, vid_ref),
                )
            vkey = f"{row_dict['platform'].lower()} {row_dict['video_id']}"
            conn.execute(
                """
                UPDATE study_index
                SET unfavorited = CASE WHEN ? THEN 1 ELSE unfavorited END,
                    unliked = CASE WHEN ? THEN 1 ELSE unliked END
                WHERE video_key = ?
                """,
                (1 if req.did_uncollect else 0, 1 if req.did_unlike else 0, vkey),
            )
        else:
            conn.execute(
                "UPDATE cleanup_queue SET status = 'failed', error = ?, done_at = ? WHERE id = ?",
                ((req.error or "取消失败")[:200], now_ts, cleanup_id),
            )
            if row_dict.get("task_item_id"):
                conn.execute(
                    "UPDATE task_items SET uncollect_status = 'failed', uncollect_error = ? WHERE id = ?",
                    ((req.error or "取消失败")[:200], row_dict["task_item_id"]),
                )
            if vid_ref:
                conn.execute(
                    "UPDATE triage_items SET cleanup_status = 'failed', updated_at = ? WHERE video_id = ?",
                    (now_ts, vid_ref),
                )
        conn.commit()

    if req.status == "done" and (req.did_uncollect or req.did_unlike):
        append_unfav_backup(
            {
                **row_dict,
                "did_uncollect": req.did_uncollect,
                "did_unlike": req.did_unlike,
            }
        )
        regenerate_study_exports()

    return {"status": "recorded", "paused": cleanup_paused_state["paused"]}


@app.get("/api/cleanup/status")
def get_cleanup_status() -> Dict[str, Any]:
    with db_lock, get_conn() as conn:
        rows = conn.execute("SELECT status, COUNT(*) as cnt FROM cleanup_queue GROUP BY status").fetchall()
        counts = {r["status"]: r["cnt"] for r in rows}
        err_row = conn.execute(
            "SELECT error FROM cleanup_queue WHERE status IN ('paused', 'failed') AND error != '' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    douyin_last = float(extension_heartbeat.get("douyin_last_seen", 0.0))
    now = time.time()
    ext_douyin_connected = (now - douyin_last) < 35.0 if douyin_last > 0 else False
    cdp_st = douyin_cdp.status()
    douyin_connected = bool(cdp_st["ready"] or ext_douyin_connected)
    return {
        "paused": cleanup_paused_state["paused"],
        "reason": cleanup_paused_state["reason"],
        "pending": counts.get("pending", 0),
        "done": counts.get("done", 0),
        "paused_count": counts.get("paused", 0),
        "failed": counts.get("failed", 0),
        "backup_exists": UNFAV_HISTORY_FILE.exists(),
        "douyin_tab_connected": douyin_connected,
        "douyin_cdp_ready": bool(cdp_st["ready"]),
        "douyin_verify_needed": bool(cdp_st["verify_needed"]),
        "douyin_tab_age": int(now - douyin_last) if douyin_last > 0 else -1,
        "last_error": err_row["error"] if err_row else "",
    }


@app.post("/api/cleanup/pause")
def pause_cleanup() -> Dict[str, Any]:
    cleanup_paused_state["paused"] = True
    cleanup_paused_state["reason"] = "已手动暂停自动取消"
    return {"paused": True, "reason": cleanup_paused_state["reason"]}


@app.post("/api/cleanup/resume")
def resume_cleanup() -> Dict[str, Any]:
    cleanup_paused_state["paused"] = False
    cleanup_paused_state["reason"] = ""
    with db_lock, get_conn() as conn:
        cur = conn.execute(
            "UPDATE cleanup_queue SET status = 'pending', error = '' WHERE status IN ('paused', 'failed')"
        )
        count = cur.rowcount
        conn.commit()
    _ensure_cdp_cleanup_worker()
    return {"paused": False, "resumed_count": count}


# ---------- Sync Local Categories to Douyin Collection Folders (v2.9.0) ----------
folder_sync_state: Dict[str, Any] = {
    "paused": False,
    "reason": "",
    "current_folder": "",
    "current_video": "",
}
_folder_sync_lock = threading.Lock()
_folder_sync_thread: Optional[threading.Thread] = None
_folder_sync_folder_cache: Dict[str, str] = {}


def sanitize_douyin_folder_name(name: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", str(name or "")).strip()
    return clean[:16] if clean else "整理归档"


def _folder_sync_loop() -> None:
    import random
    consecutive_risk = 0
    while True:
        try:
            if folder_sync_state.get("paused"):
                time.sleep(1.0)
                continue
            with db_lock, get_conn() as conn:
                row = conn.execute(
                    "SELECT * FROM folder_sync_queue WHERE status = 'pending' ORDER BY folder_name ASC, id ASC LIMIT 1"
                ).fetchone()
            if not row:
                folder_sync_state["current_folder"] = ""
                folder_sync_state["current_video"] = ""
                time.sleep(1.2)
                continue
            item = dict(row)
            qid = int(item["id"])
            vid = str(item["video_id"] or "")
            aw_type = int(item.get("aweme_type") or 0)
            fname = sanitize_douyin_folder_name(item.get("folder_name") or "")
            folder_sync_state["current_folder"] = fname
            folder_sync_state["current_video"] = vid

            # Ensure background CDP browser is ready
            if not douyin_cdp.is_ready():
                if douyin_cdp.has_saved_profile() and douyin_cdp.is_available():
                    try:
                        douyin_cdp.ensure_background_ready()
                    except Exception:
                        pass
                if not douyin_cdp.is_ready():
                    time.sleep(3.0)
                    continue

            # Resolve or create Douyin collection folder (cached per folder name)
            cid = str(item.get("collects_id") or "").strip() or _folder_sync_folder_cache.get(fname, "")
            if not cid:
                fres = douyin_cdp.create_collects_folder(fname)
                if fres.get("paused"):
                    consecutive_risk += 1
                    err_msg = str(fres.get("error") or "触发风控/登录态异常")
                    if consecutive_risk >= 3:
                        folder_sync_state["paused"] = True
                        folder_sync_state["reason"] = err_msg
                        with db_lock, get_conn() as conn:
                            conn.execute(
                                "UPDATE folder_sync_queue SET status = 'paused', error = ?, updated_at = ? WHERE id = ?",
                                (err_msg, time.time(), qid),
                            )
                            conn.commit()
                    time.sleep(2.5)
                    continue
                if not fres.get("ok") or not fres.get("collects_id"):
                    consecutive_risk = 0
                    err_msg = str(fres.get("error") or "创建抖音收藏夹失败")
                    with db_lock, get_conn() as conn:
                        conn.execute(
                            "UPDATE folder_sync_queue SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                            (err_msg, time.time(), qid),
                        )
                        conn.commit()
                    time.sleep(1.5)
                    continue
                cid = str(fres["collects_id"])
                _folder_sync_folder_cache[fname] = cid

            # Add video to target Douyin collection folder (without touching likes)
            ares = douyin_cdp.add_video_to_collects_folder(vid, aw_type, cid)
            now_ts = time.time()
            if ares.get("paused"):
                consecutive_risk += 1
                err_msg = str(ares.get("error") or "触发风控/限流")
                if consecutive_risk >= 3:
                    folder_sync_state["paused"] = True
                    folder_sync_state["reason"] = err_msg
                    with db_lock, get_conn() as conn:
                        conn.execute(
                            "UPDATE folder_sync_queue SET status = 'paused', collects_id = ?, error = ?, updated_at = ? WHERE id = ?",
                            (cid, err_msg, now_ts, qid),
                        )
                        conn.commit()
                time.sleep(2.5)
                continue

            consecutive_risk = 0
            if ares.get("ok"):
                with db_lock, get_conn() as conn:
                    conn.execute(
                        "UPDATE folder_sync_queue SET status = 'done', collects_id = ?, error = '', updated_at = ? WHERE id = ?",
                        (cid, now_ts, qid),
                    )
                    conn.execute(
                        "UPDATE triage_items SET synced_folder_name = ?, synced_folder_at = ?, updated_at = ? WHERE video_id = ?",
                        (fname, now_ts, now_ts, vid),
                    )
                    conn.commit()
            else:
                err_msg = str(ares.get("error") or "加入收藏夹失败")
                with db_lock, get_conn() as conn:
                    conn.execute(
                        "UPDATE folder_sync_queue SET status = 'failed', collects_id = ?, error = ?, updated_at = ? WHERE id = ?",
                        (cid, err_msg, now_ts, qid),
                    )
                    conn.commit()

            # Gentle random pacing (1.5 ~ 3.0s) to avoid triggering Douyin rate limits
            time.sleep(random.uniform(1.5, 3.0))
        except Exception as exc:
            time.sleep(2.0)


def _ensure_folder_sync_worker() -> None:
    global _folder_sync_thread
    with _folder_sync_lock:
        if _folder_sync_thread is not None and _folder_sync_thread.is_alive():
            return
        _folder_sync_thread = threading.Thread(target=_folder_sync_loop, daemon=True, name="folder-sync-worker")
        _folder_sync_thread.start()


class FolderSyncStartRequest(BaseModel):
    category: str = ""


@app.post("/api/triage/sync-folders/start")
def start_folder_sync(req: FolderSyncStartRequest) -> Dict[str, Any]:
    target_cat = (req.category or "").strip()
    now_ts = time.time()
    queued = 0
    skipped_dead = 0
    skipped_synced = 0
    with db_lock, get_conn() as conn:
        if target_cat:
            rows = conn.execute(
                "SELECT id, video_id, aweme_type, category, download_status, synced_folder_name FROM triage_items WHERE decision = 'keep' AND category = ? ORDER BY id ASC",
                (target_cat,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, video_id, aweme_type, category, download_status, synced_folder_name FROM triage_items WHERE decision = 'keep' AND category != '' ORDER BY category ASC, id ASC"
            ).fetchall()

        existing_pending = {
            (str(r[0]), str(r[1]))
            for r in conn.execute("SELECT video_id, folder_name FROM folder_sync_queue WHERE status = 'pending'").fetchall()
        }
        for r in rows:
            vid = str(r["video_id"] or "").strip()
            if not vid:
                continue
            fname = sanitize_douyin_folder_name(r["category"])
            if r["download_status"] == "deleted_or_private":
                skipped_dead += 1
                conn.execute(
                    "INSERT INTO folder_sync_queue (triage_item_id, video_id, aweme_type, folder_name, status, error, created_at, updated_at) VALUES (?, ?, ?, ?, 'skipped', '原作品已失效或设为私密', ?, ?)",
                    (int(r["id"]), vid, int(r["aweme_type"] or 0), fname, now_ts, now_ts),
                )
                continue
            if str(r["synced_folder_name"] or "").strip() == fname:
                skipped_synced += 1
                continue
            if (vid, fname) in existing_pending:
                continue
            existing_pending.add((vid, fname))
            conn.execute(
                "INSERT INTO folder_sync_queue (triage_item_id, video_id, aweme_type, folder_name, status, error, created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', '', ?, ?)",
                (int(r["id"]), vid, int(r["aweme_type"] or 0), fname, now_ts, now_ts),
            )
            queued += 1
        conn.commit()
    folder_sync_state["paused"] = False
    folder_sync_state["reason"] = ""
    _folder_sync_folder_cache.clear()
    if queued > 0:
        _ensure_folder_sync_worker()
    return {
        "ok": True,
        "queued": queued,
        "skipped_dead": skipped_dead,
        "skipped_synced": skipped_synced,
        "category": target_cat,
    }


@app.get("/api/triage/sync-folders/status")
def get_folder_sync_status() -> Dict[str, Any]:
    with db_lock, get_conn() as conn:
        rows = conn.execute("SELECT status, COUNT(*) as cnt FROM folder_sync_queue GROUP BY status").fetchall()
        counts = {r["status"]: r["cnt"] for r in rows}
        err_row = conn.execute(
            "SELECT error FROM folder_sync_queue WHERE error != '' ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
    pending = int(counts.get("pending", 0))
    done = int(counts.get("done", 0))
    failed = int(counts.get("failed", 0))
    skipped = int(counts.get("skipped", 0))
    paused_cnt = int(counts.get("paused", 0))
    total = pending + done + failed + skipped + paused_cnt
    return {
        "paused": bool(folder_sync_state.get("paused")),
        "reason": str(folder_sync_state.get("reason") or ""),
        "running": bool(pending > 0 and not folder_sync_state.get("paused")),
        "pending": pending,
        "done": done,
        "failed": failed,
        "skipped": skipped,
        "paused_count": paused_cnt,
        "total": total,
        "current_folder": str(folder_sync_state.get("current_folder") or ""),
        "current_video": str(folder_sync_state.get("current_video") or ""),
        "last_error": str(err_row["error"] if err_row else ""),
    }


@app.post("/api/triage/sync-folders/pause")
def pause_folder_sync() -> Dict[str, Any]:
    folder_sync_state["paused"] = True
    folder_sync_state["reason"] = "已手动暂停同步"
    return {"paused": True}


@app.post("/api/triage/sync-folders/resume")
def resume_folder_sync() -> Dict[str, Any]:
    folder_sync_state["paused"] = False
    folder_sync_state["reason"] = ""
    with db_lock, get_conn() as conn:
        cur = conn.execute(
            "UPDATE folder_sync_queue SET status = 'pending', error = '' WHERE status IN ('paused', 'failed')"
        )
        resumed = cur.rowcount
        conn.commit()
    _ensure_folder_sync_worker()
    return {"paused": False, "resumed_count": resumed}


@app.post("/api/triage/sync-folders/clear")
def clear_folder_sync() -> Dict[str, Any]:
    folder_sync_state["paused"] = False
    folder_sync_state["reason"] = ""
    with db_lock, get_conn() as conn:
        conn.execute("DELETE FROM folder_sync_queue")
        conn.commit()
    return {"ok": True}



@app.post("/api/cleanup/verify-sample")
def verify_cleanup_sample(count: int = 5, requeue: bool = True) -> Dict[str, Any]:
    """Spot-check recently cleaned Douyin videos via live detail API (user_digged / collect_stat)."""
    if not douyin_cdp.is_ready():
        if not (douyin_cdp.has_saved_profile() and douyin_cdp.ensure_background_ready()):
            return {
                "ok": False,
                "error": "请先点击左上角「📱 登录抖音」完成连接后再抽查核验",
            }
    limit = max(1, min(int(count or 5), 10))
    with db_lock, get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, video_id, title, do_uncollect, do_unlike
            FROM cleanup_queue
            WHERE platform = 'douyin' AND status = 'done'
            ORDER BY done_at DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    if not rows:
        return {"ok": True, "checked": 0, "confirmed_clean": 0, "still_dirty": 0, "details": [], "message": "暂无已清理记录可供抽查"}

    details: List[Dict[str, Any]] = []
    confirmed = 0
    dirty_ids: List[int] = []
    for r in rows:
        job = dict(r)
        vid = str(job["video_id"])
        chk = douyin_cdp.verify_cleaned_state(vid, timeout=10.0)
        if not chk.get("ok"):
            details.append({"video_id": vid, "title": job.get("title", ""), "status": "unknown", "error": chk.get("error", "")})
            if chk.get("risk"):
                break
            continue
        still_liked = bool(job.get("do_unlike")) and int(chk.get("user_digged") or 0) == 1
        still_collected = bool(job.get("do_uncollect")) and int(chk.get("collect_stat") or 0) == 1
        if chk.get("deleted") or (not still_liked and not still_collected):
            confirmed += 1
            details.append({"video_id": vid, "title": job.get("title", ""), "status": "clean"})
        else:
            dirty_ids.append(int(job["id"]))
            details.append({
                "video_id": vid,
                "title": job.get("title", ""),
                "status": "dirty",
                "still_liked": still_liked,
                "still_collected": still_collected,
            })
        time.sleep(0.5)

    if requeue and dirty_ids:
        with db_lock, get_conn() as conn:
            for jid in dirty_ids:
                conn.execute("UPDATE cleanup_queue SET status = 'pending', error = '抽查发现未彻底取消，已自动重排' WHERE id = ?", (jid,))
            conn.commit()

    return {
        "ok": True,
        "checked": len(details),
        "confirmed_clean": confirmed,
        "still_dirty": len(dirty_ids),
        "requeued": len(dirty_ids) if requeue else 0,
        "details": details,
    }


@app.get("/api/cleanup/history")
def download_unfav_history() -> FileResponse:
    if not UNFAV_HISTORY_FILE.exists():
        with open(UNFAV_HISTORY_FILE, "w", encoding="utf-8-sig", newline="") as fp:
            csv.writer(fp).writerow(["操作时间", "平台", "动作", "博主", "标题/内容", "来源列表", "原链接", "本地路径"])
    return FileResponse(str(UNFAV_HISTORY_FILE), filename="unfavorited_history.csv", media_type="text/csv")


@app.get("/api/cleanup/history-xlsx")
def download_unfav_history_xlsx() -> StreamingResponse:
    wb = Workbook()
    ws = wb.active
    ws.title = "清理备份记录"
    headers = ["操作时间", "平台", "动作", "博主", "标题/内容", "来源列表", "原链接", "本地路径"]
    ws.append(headers)
    if UNFAV_HISTORY_FILE.exists():
        with open(UNFAV_HISTORY_FILE, "r", encoding="utf-8-sig", newline="") as fp:
            rdr = csv.reader(fp)
            first = True
            for row in rdr:
                if first and row and row[0] == "操作时间":
                    first = False
                    continue
                first = False
                if row:
                    ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fn_enc = urllib.parse.quote("清理备份记录.xlsx")
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fn_enc}"},
    )


@app.get("/api/study-index")
def get_study_index(limit: int = 200) -> Dict[str, Any]:
    with db_lock, get_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM study_index").fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM study_index ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 1000)),),
        ).fetchall()
    return {"total": total, "items": [dict(r) for r in rows]}


@app.get("/api/study-index/csv")
def download_study_index_csv() -> FileResponse:
    settings = load_settings()
    target_dir = Path(settings.get("download_dir", str(DOWNLOAD_DIR)))
    csv_path = target_dir / "学习索引.csv"
    if not csv_path.exists():
        regenerate_study_exports(target_dir)
    return FileResponse(str(csv_path), filename="学习索引.csv", media_type="text/csv")


@app.get("/api/study-index/xlsx")
def download_study_index_xlsx() -> StreamingResponse:
    with db_lock, get_conn() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM study_index ORDER BY id DESC").fetchall()]
    wb = Workbook()
    ws = wb.active
    ws.title = "已下载学习索引"
    ws.append(["下载时间", "平台", "类型", "博主/作者", "博主ID", "视频内容/文案", "标签", "来源分类", "已取消收藏", "已取消点赞", "原链接", "本地路径"])
    for r in rows:
        ws.append([
            r.get("downloaded_at", ""),
            r.get("platform", ""),
            "图文" if r.get("kind") == "note" else "视频",
            r.get("author", ""),
            r.get("author_id", ""),
            r.get("title", ""),
            r.get("tags", ""),
            r.get("source_list", ""),
            "是" if r.get("unfavorited") else "否",
            "是" if r.get("unliked") else "否",
            r.get("url", ""),
            r.get("output_path", ""),
        ])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fn_enc = urllib.parse.quote("学习索引.xlsx")
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fn_enc}"},
    )


@app.post("/api/study-index/open")
def open_study_index() -> Dict[str, str]:
    settings = load_settings()
    target_dir = Path(settings.get("download_dir", str(DOWNLOAD_DIR)))
    regenerate_study_exports(target_dir)
    html_path = target_dir / "学习索引.html"
    if os.name == "nt":
        open_url_in_browser(html_path.as_uri())
    return {"status": "opened", "path": str(html_path)}


app.include_router(
    build_triage_router(
        {
            "BASE_DIR": BASE_DIR,
            "DATA_DIR": DATA_DIR,
            "DOWNLOAD_DIR": DOWNLOAD_DIR,
            "db_lock": db_lock,
            "get_conn": get_conn,
            "load_settings": load_settings,
            "save_settings": save_settings,
            "extract_hashtags": extract_hashtags,
            "normalize_list_folder_name": normalize_list_folder_name,
            "verify_saved_path_ready": verify_saved_path_ready,
            "enqueue_cleanup_item": enqueue_cleanup_item,
            "cleanup_paused_state": cleanup_paused_state,
            "touch_extension": touch_extension,
            "pending_detail_requests": pending_detail_requests,
            "fetch_douyin_detail": fetch_douyin_detail,
            "request_live_douyin_detail": request_live_douyin_detail,
            "get_auto_proxy": get_auto_proxy,
            "start_batch_download_fn": start_batch_download,
            "BatchDownloadRequest": BatchDownloadRequest,
            "BatchItem": BatchItem,
            "open_url_in_browser": open_url_in_browser,
        }
    )
)

static_dir = Path(__file__).resolve().parent / "static"
static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(static_dir / "index.html"))
