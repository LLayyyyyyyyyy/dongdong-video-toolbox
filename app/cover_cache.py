import hashlib
import os
import re
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_IMAGE_EXTS = (".jpg", ".webp", ".png", ".gif")
_write_locks: Dict[str, threading.Lock] = {}
_write_locks_guard = threading.Lock()


def sanitize_vid(raw: Any) -> str:
    return re.sub(r"[^0-9A-Za-z_-]", "", str(raw or ""))[:64]


def _get_lock(key: str) -> threading.Lock:
    with _write_locks_guard:
        lk = _write_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _write_locks[key] = lk
        return lk


def detect_image_ext(data: bytes, ctype: str = "") -> str:
    """Validate real image magic bytes and return safe file extension (rejects HTML/JSON/HEIC)."""
    if not data or len(data) < 256:
        return ""
    ct = (ctype or "").lower()
    if "html" in ct or "json" in ct or "text/" in ct or "heic" in ct or "heif" in ct:
        return ""
    head = data[:16]
    # Reject HEIC/HEIF ftyp boxes that Chromium on Windows often fails to render
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
        return ""
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return ""


def ext_to_media_type(ext: str) -> str:
    e = (ext or "").lower()
    if e == ".png":
        return "image/png"
    if e == ".webp":
        return "image/webp"
    if e == ".gif":
        return "image/gif"
    return "image/jpeg"


def covers_dir(data_dir: Path) -> Path:
    d = Path(data_dir) / "covers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def find_cached_cover_path(data_dir: Path, video_id: str) -> Optional[Path]:
    vid = sanitize_vid(video_id)
    if not vid:
        return None
    base = Path(data_dir) / "covers"
    if not base.is_dir():
        return None
    for ext in _IMAGE_EXTS:
        p = base / f"{vid}{ext}"
        if p.is_file() and p.stat().st_size >= 256:
            return p
    return None


def find_cached_note_frame_paths(data_dir: Path, video_id: str) -> List[Path]:
    vid = sanitize_vid(video_id)
    if not vid:
        return []
    base = Path(data_dir) / "covers"
    if not base.is_dir():
        return []
    out: List[Path] = []
    for idx in range(3):
        hit = None
        for ext in _IMAGE_EXTS:
            p = base / f"{vid}_n{idx}{ext}"
            if p.is_file() and p.stat().st_size >= 256:
                hit = p
                break
        if hit is not None:
            out.append(hit)
    return out


def find_cached_url_cover_path(data_dir: Path, url: str) -> Optional[Path]:
    if not url:
        return None
    h = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()
    udir = Path(data_dir) / "covers" / "_u"
    if not udir.is_dir():
        return None
    for ext in _IMAGE_EXTS:
        p = udir / f"{h}{ext}"
        if p.is_file() and p.stat().st_size >= 256:
            return p
    return None


def save_url_cover_bytes(data_dir: Path, url: str, data: bytes, ctype: str = "") -> Optional[Path]:
    ext = detect_image_ext(data, ctype)
    if not ext or not url:
        return None
    h = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()
    udir = covers_dir(data_dir) / "_u"
    udir.mkdir(parents=True, exist_ok=True)
    dst = udir / f"{h}{ext}"
    tmp = udir / f"{h}{ext}.{os.getpid()}.tmp"
    with _get_lock(str(dst)):
        try:
            tmp.write_bytes(data)
            os.replace(tmp, dst)
            return dst
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return None


def _is_safe_http(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    low = url.lower()
    if not low.startswith(("http://", "https://")):
        return False
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return False
    return True


def _pick_ordered_urls(urls: List[str]) -> List[str]:
    """Prefer jpeg/png/webp URLs before heic/heif or unknown formats."""
    preferred: List[str] = []
    other: List[str] = []
    seen = set()
    for raw in urls:
        u = str(raw or "").strip()
        if not u or u in seen or not _is_safe_http(u):
            continue
        seen.add(u)
        low = u.lower()
        if ".heic" in low or ".heif" in low or "format=heic" in low or "tplv-dy-resize-walign-adapt-aq" in low and ".heic" in low:
            other.append(u)
        elif any(k in low for k in (".jpeg", ".jpg", ".png", ".webp", "format=jpeg", "format=webp")):
            preferred.append(u)
        else:
            preferred.append(u)
    return preferred + other


def download_image_bytes(
    urls: List[str],
    opener: Optional[Callable[[urllib.request.Request, float], Any]] = None,
    timeout: float = 10.0,
) -> Tuple[bytes, str]:
    candidates = _pick_ordered_urls(urls)
    for u in candidates:
        req = urllib.request.Request(
            u,
            headers={
                "User-Agent": _UA,
                "Referer": "https://www.douyin.com/",
                "Accept": "image/avif,image/webp,image/png,image/jpeg,*/*;q=0.8",
            },
        )
        try:
            cm = opener(req, timeout) if opener is not None else urllib.request.urlopen(req, timeout=timeout)
            with cm as resp:
                data = resp.read(5 * 1024 * 1024)
                ctype = resp.headers.get("Content-Type") or ""
            ext = detect_image_ext(data, ctype)
            if ext:
                return data, ext
        except Exception:
            continue
    return b"", ""


def _atomic_write(dst: Path, data: bytes) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _get_lock(str(dst)):
        try:
            tmp.write_bytes(data)
            os.replace(tmp, dst)
            return True
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return False


def cache_item_covers(
    data_dir: Path,
    item: Dict[str, Any],
    opener: Optional[Callable[[urllib.request.Request, float], Any]] = None,
    timeout: float = 10.0,
) -> int:
    """Download cover (and up to 3 images for 图文 posts) to local data/covers/. Returns files saved."""
    vid = sanitize_vid(item.get("video_id") or "")
    if not vid:
        return 0
    base = covers_dir(data_dir)
    saved = 0

    kind = str(item.get("kind") or "video")
    raw_imgs = item.get("image_url_groups") or item.get("image_urls") or []
    if kind == "note" and isinstance(raw_imgs, list) and raw_imgs:
        # Support each entry being either a str URL or a list of candidate URLs
        norm_groups: List[List[str]] = []
        for entry in raw_imgs:
            if isinstance(entry, list):
                g = [str(x) for x in entry if x]
                if g:
                    norm_groups.append(g)
            elif entry:
                norm_groups.append([str(entry)])
        if norm_groups:
            idxs = [0]
            if len(norm_groups) >= 3:
                idxs = [0, len(norm_groups) // 2, len(norm_groups) - 1]
            elif len(norm_groups) == 2:
                idxs = [0, 1]
            for pos, src_idx in enumerate(idxs):
                existing = None
                for ext in _IMAGE_EXTS:
                    cand_p = base / f"{vid}_n{pos}{ext}"
                    if cand_p.is_file() and cand_p.stat().st_size >= 256:
                        existing = cand_p
                        break
                if existing is not None:
                    continue
                data, ext = download_image_bytes(norm_groups[src_idx], opener=opener, timeout=timeout)
                if data and ext:
                    dst = base / f"{vid}_n{pos}{ext}"
                    if _atomic_write(dst, data):
                        saved += 1
                        if pos == 0 and find_cached_cover_path(data_dir, vid) is None:
                            _atomic_write(base / f"{vid}{ext}", data)

    # Video cover (or fallback cover if note didn't have image_urls)
    if find_cached_cover_path(data_dir, vid) is None:
        urls: List[str] = []
        c_list = item.get("cover_urls") or []
        if isinstance(c_list, list):
            urls.extend(str(u) for u in c_list if u)
        if item.get("cover_url"):
            urls.append(str(item["cover_url"]))
        if urls:
            data, ext = download_image_bytes(urls, opener=opener, timeout=timeout)
            if data and ext and _atomic_write(base / f"{vid}{ext}", data):
                saved += 1
    return saved


def cache_covers_batch(
    data_dir: Path,
    items: List[Dict[str, Any]],
    max_workers: int = 6,
    opener: Optional[Callable[[urllib.request.Request, float], Any]] = None,
    timeout: float = 10.0,
) -> int:
    if not items:
        return 0
    total_saved = 0
    workers = max(1, min(int(max_workers or 6), 10))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(cache_item_covers, data_dir, it, opener, timeout) for it in items]
        for f in as_completed(futs):
            try:
                total_saved += int(f.result() or 0)
            except Exception:
                pass
    return total_saved


def count_cached_cover_files(data_dir: Path) -> int:
    base = Path(data_dir) / "covers"
    if not base.is_dir():
        return 0
    try:
        return sum(1 for p in base.iterdir() if p.is_file() and p.suffix.lower() in _IMAGE_EXTS)
    except Exception:
        return 0
