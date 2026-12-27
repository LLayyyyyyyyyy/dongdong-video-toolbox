import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _direct_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _no_redirect_direct_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _open_resilient(req: urllib.request.Request, timeout: float = 12.0, no_redirect: bool = False):
    """Try direct connection first; automatically fall back to system/corporate proxy if direct fails."""
    direct = _no_redirect_direct_opener() if no_redirect else _direct_opener()
    try:
        return direct.open(req, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError):
        fallback = urllib.request.build_opener(_NoRedirectHandler()) if no_redirect else urllib.request.build_opener()
        return fallback.open(req, timeout=timeout)


def sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\r\n\t\x00-\x1f]', "_", name or "").strip(" .")
    if not cleaned:
        cleaned = "untitled"
    return cleaned[:max_len]


def extract_douyin_author_id(author_obj: Dict[str, Any]) -> str:
    if not isinstance(author_obj, dict):
        return ""
    for key in ("unique_id", "short_id", "uid", "user_id", "id"):
        val = str(author_obj.get(key) or "").strip()
        if val and val not in ("0", "None", "null", "undefined"):
            return val
    sec_uid = str(author_obj.get("sec_uid") or "").strip()
    if sec_uid:
        return sec_uid[:12]
    return ""


def normalize_list_folder_name(list_name: str = "") -> str:
    raw = str(list_name or "").strip()
    raw = re.sub(r"^(?:收藏夹\s*[:：]\s*)", "", raw).strip()
    if not raw or raw in ("当前页面视频", "当前作品", "当前列表", "单视频", "网页收集清单"):
        return "单视频下载"
    if raw == "全部收藏":
        return "我的收藏"
    if raw == "博主主页作品":
        return "博主主页"
    m_num = re.match(r"^收藏夹\s*\((\d+)\)$", raw)
    if m_num:
        return sanitize_filename(f"收藏夹_{m_num.group(1)}", 50)
    return sanitize_filename(raw, 50)


def format_author_folder(author: str, author_id: str = "") -> str:
    clean_author = sanitize_filename(author or "未知作者", 45)
    raw_id = str(author_id or "").strip()
    if raw_id and raw_id not in ("0", "None", "null", "undefined"):
        clean_id = sanitize_filename(raw_id, 32)
        if clean_id and clean_id != "untitled":
            return f"{clean_author} [{clean_id}]"
    return clean_author


def get_douyin_dest_dir(out_dir: Path, list_name: str = "", author: str = "未知作者", author_id: str = "") -> Path:
    list_folder = normalize_list_folder_name(list_name)
    author_folder = format_author_folder(author, author_id)
    return out_dir / "Douyin" / list_folder / author_folder


def is_douyin_single_url(url: str) -> bool:
    u = url.lower()
    if "v.douyin.com" in u or "iesdouyin.com/share/video" in u or "iesdouyin.com/share/note" in u:
        return True
    if "douyin.com" in u and (
        "/video/" in u or "/note/" in u or "modal_id=" in u
    ):
        return True
    return False


def resolve_douyin_video_id(url: str) -> Optional[str]:
    for pat in (r"/(?:video|note)/(\d+)", r"modal_id=(\d+)"):
        m = re.search(pat, url)
        if m:
            return m.group(1)

    if "v.douyin.com" in url.lower():
        current = url
        for _ in range(5):
            req = urllib.request.Request(current, headers={"User-Agent": MOBILE_UA})
            try:
                with _open_resilient(req, timeout=10, no_redirect=True) as resp:
                    current = resp.url
                    break
            except urllib.error.HTTPError as e:
                loc = e.headers.get("Location")
                if not loc:
                    break
                current = urllib.parse.urljoin(current, loc)
                for pat in (r"/(?:video|note)/(\d+)", r"modal_id=(\d+)"):
                    m = re.search(pat, current)
                    if m:
                        return m.group(1)
    return None


def _parse_aweme_item(item: Dict[str, Any], video_id: str) -> Dict[str, Any]:
    desc = (item.get("desc") or "").strip() or f"douyin_{video_id}"
    author_obj = item.get("author") or {}
    author = (author_obj.get("nickname") or "未知作者").strip()
    author_id = extract_douyin_author_id(author_obj)
    vinfo = item.get("video") or {}
    duration = int((vinfo.get("duration") or 0) / 1000) or None

    cover_urls = ((vinfo.get("cover") or {}).get("url_list") or []) or (
        (vinfo.get("origin_cover") or {}).get("url_list") or []
    )
    thumbnail = cover_urls[0] if cover_urls else None

    # Check if this is an image-note (图文笔记)
    raw_images = item.get("images") or []
    image_urls: List[str] = []
    live_video_urls: List[str] = []
    if raw_images:
        for img in raw_images:
            urls = (img.get("url_list") or []) or (img.get("download_url_list") or [])
            if urls:
                # Prefer non-webp or highest quality url if available
                picked = next((u for u in urls if ".jpeg" in u.lower() or ".jpg" in u.lower() or ".png" in u.lower()), urls[0])
                image_urls.append(picked)
            # Live photo slide inside note
            ivid = (img.get("video") or {}).get("play_addr", {}).get("url_list") or []
            if ivid:
                live_video_urls.append(ivid[0])
        if not thumbnail and image_urls:
            thumbnail = image_urls[0]

    music_urls = ((item.get("music") or {}).get("play_url") or {}).get("url_list") or []
    audio_url = music_urls[0] if music_urls else None

    formats: List[Dict[str, Any]] = []
    seen_heights = set()

    if not image_urls:
        for br in vinfo.get("bit_rate") or []:
            # Skip bytevc2/H.266 unplayable streams if standard streams exist
            if br.get("is_bytevc2") or "bytevc2" in str(br.get("gear_name", "")).lower():
                continue
            pa = br.get("play_addr") or {}
            urls = pa.get("url_list") or []
            height = pa.get("height") or 720
            if urls and height not in seen_heights:
                seen_heights.add(height)
                formats.append(
                    {
                        "format_id": f"dy_{height}",
                        "height": height,
                        "ext": "mp4",
                        "label": f"{height}p (mp4)",
                        "has_audio": True,
                        "url": urls[0].replace("playwm", "play"),
                    }
                )

        play_urls = (vinfo.get("play_addr") or {}).get("url_list") or []
        if not formats and play_urls:
            raw_play = play_urls[0]
            parsed = urllib.parse.urlparse(raw_play)
            qs = urllib.parse.parse_qs(parsed.query)
            vid_uri = (qs.get("video_id") or [None])[0]
            if vid_uri:
                for h, ratio in ((1080, "1080p"), (720, "720p"), (540, "540p")):
                    formats.append(
                        {
                            "format_id": f"dy_{h}",
                            "height": h,
                            "ext": "mp4",
                            "label": f"{h}p (mp4)",
                            "has_audio": True,
                            "url": f"https://aweme.snssdk.com/aweme/v1/play/?line=0&ratio={ratio}&video_id={urllib.parse.quote(vid_uri)}",
                        }
                    )
            else:
                formats.append(
                    {
                        "format_id": "dy_best",
                        "height": 720,
                        "ext": "mp4",
                        "label": "默认高清 (mp4)",
                        "has_audio": True,
                        "url": raw_play.replace("playwm", "play"),
                    }
                )

        formats.sort(key=lambda x: x["height"], reverse=True)
    else:
        formats.append(
            {
                "format_id": "dy_note",
                "height": 1080,
                "ext": "jpg+mp3",
                "label": f"图文笔记 ({len(image_urls)}张高清图{' + 配乐' if audio_url else ''})",
                "has_audio": bool(audio_url),
                "url": image_urls[0],
            }
        )

    if not formats and not image_urls:
        raise ValueError("原作品可能已被删除、设为私密或暂无视频流")

    stats = item.get("statistics") or {}
    digg_count = int(stats.get("digg_count") or 0)
    create_time = int(item.get("create_time") or 0)

    return {
        "video_id": video_id,
        "kind": "note" if image_urls else "video",
        "title": desc,
        "uploader": author,
        "author_id": author_id,
        "platform": "Douyin",
        "duration": duration,
        "digg_count": digg_count,
        "create_time": create_time,
        "thumbnail": thumbnail,
        "is_playlist": False,
        "entry_count": 1,
        "formats": formats,
        "image_urls": image_urls,
        "live_video_urls": live_video_urls,
        "audio_url": audio_url,
    }


def fetch_douyin_detail(url: str) -> Dict[str, Any]:
    video_id = resolve_douyin_video_id(url)
    if not video_id:
        raise ValueError("无法从抖音链接中识别作品 ID，请确认链接是否正确或未失效")

    paths = [f"share/note/{video_id}/", f"share/video/{video_id}/"] if "/note/" in url.lower() else [
        f"share/video/{video_id}/",
        f"share/note/{video_id}/",
    ]

    last_err = "该抖音作品可能已被删除或设为私密"
    for share_path in paths:
        share_url = f"https://www.iesdouyin.com/{share_path}"
        req = urllib.request.Request(
            share_url,
            headers={
                "User-Agent": MOBILE_UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        )
        try:
            with _open_resilient(req, timeout=12) as resp:
                html = resp.read().decode("utf-8", errors="ignore")
        except Exception as e:
            last_err = str(e)
            continue

        m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", html, re.S)
        if not m:
            continue

        data = json.loads(m.group(1))
        item = None
        for v in (data.get("loaderData") or {}).values():
            if isinstance(v, dict) and "videoInfoRes" in v:
                items = (v.get("videoInfoRes") or {}).get("item_list") or []
                if items:
                    item = items[0]
                    break
        if item:
            return _parse_aweme_item(item, video_id)

    raise ValueError(last_err)


def pick_douyin_stream_urls(detail: Dict[str, Any], quality: str = "best", format_id: Optional[str] = None) -> List[str]:
    formats = detail.get("formats") or []
    if not formats:
        return []
    ordered: List[str] = []
    if format_id:
        for f in formats:
            if f.get("format_id") == format_id and f.get("url"):
                ordered.append(f["url"])
    if quality != "best":
        try:
            max_h = int(quality)
            for f in formats:
                if (f.get("height") or 0) <= max_h and f.get("url") and f["url"] not in ordered:
                    ordered.append(f["url"])
        except ValueError:
            pass
    for f in formats:
        if f.get("url") and f["url"] not in ordered:
            ordered.append(f["url"])
    return ordered


def _guess_image_ext(url: str, content_type: str) -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    lower = url.lower().split("?")[0]
    for ext in (".png", ".webp", ".jpeg", ".jpg"):
        if lower.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def _download_binary_direct(
    stream_url: str,
    target_path: Path,
    headers: Optional[Dict[str, str]] = None,
    progress_cb: Optional[Callable[[float, str, str, str], None]] = None,
    title: str = "",
    cancel_check: Optional[Callable[[], bool]] = None,
    expect_video: bool = True,
) -> Path:
    tmp_path = target_path.with_name(target_path.name + ".part")
    req_headers = {"User-Agent": MOBILE_UA}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(stream_url, headers=req_headers)
    try:
        with _open_resilient(req, timeout=20) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype or (expect_video and "image/" in ctype):
                raise ValueError(f"返回内容类型异常: {ctype}")
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            start_t = time.time()
            last_ui = 0.0

            with open(tmp_path, "wb") as fp:
                while True:
                    if cancel_check and cancel_check():
                        raise InterruptedError("用户取消了下载")
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    fp.write(chunk)
                    downloaded += len(chunk)
                    now = time.time()
                    if progress_cb and (now - last_ui >= 0.35 or (total and downloaded >= total)):
                        last_ui = now
                        elapsed = max(now - start_t, 0.1)
                        speed_bps = downloaded / elapsed
                        speed_str = f"{speed_bps / (1024 * 1024):.2f} MiB/s"
                        pct = round(downloaded * 100.0 / total, 1) if total > 0 else 50.0
                        eta_s = int((total - downloaded) / speed_bps) if total > 0 and speed_bps > 0 else 0
                        eta_str = f"{eta_s}s" if total > 0 else ""
                        progress_cb(pct, title, speed_str, eta_str)

            if not tmp_path.exists() or tmp_path.stat().st_size < 256:
                raise ValueError("下载文件为空")

            # Adjust extension if downloading images
            final_path = target_path
            if not expect_video and target_path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                real_ext = _guess_image_ext(stream_url, ctype)
                final_path = target_path.with_suffix(real_ext)
            if final_path.exists():
                final_path.unlink()
            tmp_path.rename(final_path)
            return final_path
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _download_note_bundle(
    detail: Dict[str, Any],
    out_dir: Path,
    list_name: str = "",
    progress_cb: Optional[Callable[[float, str, str, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Path:
    author_dir = get_douyin_dest_dir(out_dir, list_name, detail["uploader"], detail.get("author_id", ""))
    note_dir = author_dir / f"{sanitize_filename(detail['title'], 65)} [{detail['video_id']}]"
    note_dir.mkdir(parents=True, exist_ok=True)

    image_urls: List[str] = detail.get("image_urls") or []
    live_urls: List[str] = detail.get("live_video_urls") or []
    audio_url: Optional[str] = detail.get("audio_url")
    total_parts = len(image_urls) + len(live_urls) + (1 if audio_url else 0)
    done_parts = 0

    for idx, img_url in enumerate(image_urls, start=1):
        if cancel_check and cancel_check():
            raise InterruptedError("用户取消了下载")
        _download_binary_direct(
            img_url,
            note_dir / f"{idx:02d}.jpg",
            headers={"User-Agent": DESKTOP_UA, "Referer": "https://www.douyin.com/"},
            expect_video=False,
            cancel_check=cancel_check,
        )
        done_parts += 1
        if progress_cb and total_parts > 0:
            progress_cb(round(done_parts * 100.0 / total_parts, 1), detail["title"], "", "")

    for idx, lv_url in enumerate(live_urls, start=1):
        if cancel_check and cancel_check():
            raise InterruptedError("用户取消了下载")
        try:
            _download_binary_direct(
                lv_url,
                note_dir / f"live_{idx:02d}.mp4",
                headers={"User-Agent": DESKTOP_UA, "Referer": "https://www.douyin.com/"},
                expect_video=True,
                cancel_check=cancel_check,
            )
        except Exception:
            pass
        done_parts += 1
        if progress_cb and total_parts > 0:
            progress_cb(round(done_parts * 100.0 / total_parts, 1), detail["title"], "", "")

    if audio_url:
        if cancel_check and cancel_check():
            raise InterruptedError("用户取消了下载")
        try:
            ext = ".m4a" if ".m4a" in audio_url.lower() else ".mp3"
            _download_binary_direct(
                audio_url,
                note_dir / f"audio{ext}",
                headers={"User-Agent": DESKTOP_UA, "Referer": "https://www.douyin.com/"},
                expect_video=False,
                cancel_check=cancel_check,
            )
        except Exception:
            pass

    if progress_cb:
        progress_cb(100.0, detail["title"], "", "")
    return note_dir


def _attempt_download_from_detail(
    detail: Dict[str, Any],
    vid: str,
    out_dir: Path,
    quality: str,
    format_id: Optional[str],
    list_name: str,
    progress_cb: Optional[Callable[[float, str, str, str], None]],
    cancel_check: Optional[Callable[[], bool]],
    prefer_desktop: bool = False,
) -> Path:
    if detail.get("kind") == "note" and detail.get("image_urls"):
        return _download_note_bundle(
            detail,
            out_dir,
            list_name=list_name,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )

    candidates = pick_douyin_stream_urls(detail, quality, format_id)
    if not candidates:
        raise ValueError("未找到可用的抖音无水印下载地址")

    author_dir = get_douyin_dest_dir(out_dir, list_name, detail["uploader"], detail.get("author_id", ""))
    author_dir.mkdir(parents=True, exist_ok=True)
    title_clean = sanitize_filename(detail.get("title") or f"douyin_{vid}", 70)
    target_path = author_dir / f"{title_clean} [{detail.get('video_id') or vid}].mp4"
    req_hdrs = {"User-Agent": DESKTOP_UA, "Referer": "https://www.douyin.com/"} if prefer_desktop else {"User-Agent": MOBILE_UA}

    last_err: Optional[Exception] = None
    for cu in candidates:
        try:
            saved = _download_binary_direct(
                cu,
                target_path,
                headers=req_hdrs,
                progress_cb=progress_cb,
                title=detail.get("title") or title_clean,
                cancel_check=cancel_check,
                expect_video=True,
            )
            if progress_cb:
                progress_cb(100.0, detail.get("title") or title_clean, "", "")
            return saved
        except InterruptedError:
            raise
        except Exception as e:
            last_err = e
            continue
    raise ValueError(f"抖音视频下载失败: {last_err}")


def download_douyin_video(
    url: str,
    out_dir: Path,
    quality: str = "best",
    format_id: Optional[str] = None,
    pre_meta: Optional[Dict[str, Any]] = None,
    list_name: str = "",
    progress_cb: Optional[Callable[[float, str, str, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    info_out: Optional[Dict[str, Any]] = None,
    detail_fetcher: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
) -> Path:
    vid = (pre_meta or {}).get("video_id") or resolve_douyin_video_id(url) or ""

    def _fill_info(det: Dict[str, Any]) -> None:
        if info_out is not None:
            info_out.clear()
            info_out.update(
                {
                    "video_id": str(det.get("video_id") or vid),
                    "kind": det.get("kind") or "video",
                    "aweme_type": 68 if det.get("kind") == "note" else int(det.get("aweme_type") or 0),
                    "title": det.get("title") or "",
                    "author": det.get("uploader") or det.get("author") or "未知作者",
                    "author_id": str(det.get("author_id") or ""),
                }
            )

    # 1. Fast path: pre-captured stream URLs from logged-in browser API (works even when allow_download=false)
    if pre_meta and (pre_meta.get("image_urls") or pre_meta.get("video_candidates")):
        detail = {
            "video_id": vid,
            "kind": pre_meta.get("kind") or ("note" if pre_meta.get("image_urls") else "video"),
            "aweme_type": pre_meta.get("aweme_type") or (68 if pre_meta.get("kind") == "note" else 0),
            "title": pre_meta.get("title") or f"douyin_{vid}",
            "uploader": pre_meta.get("author") or "未知作者",
            "author_id": str(pre_meta.get("author_id") or ""),
            "image_urls": pre_meta.get("image_urls") or [],
            "live_video_urls": pre_meta.get("live_video_urls") or [],
            "audio_url": pre_meta.get("audio_url"),
            "formats": pre_meta.get("video_candidates") or [],
        }
        if not detail["author_id"]:
            try:
                enriched = fetch_douyin_detail(url)
                if enriched.get("author_id"):
                    detail["author_id"] = enriched["author_id"]
                if detail["uploader"] == "未知作者" and enriched.get("uploader"):
                    detail["uploader"] = enriched["uploader"]
            except Exception:
                pass
        try:
            saved = _attempt_download_from_detail(
                detail, vid, out_dir, quality, format_id, list_name, progress_cb, cancel_check, prefer_desktop=True
            )
            _fill_info(detail)
            return saved
        except InterruptedError:
            raise
        except Exception:
            pass

    # 2. Fresh iesdouyin mobile share detail (cookie-free & watermark-free & ignores download-disabled flag)
    share_err: Optional[Exception] = None
    try:
        detail = fetch_douyin_detail(url)
        saved = _attempt_download_from_detail(
            detail, vid or detail.get("video_id", ""), out_dir, quality, format_id, list_name, progress_cb, cancel_check, prefer_desktop=False
        )
        _fill_info(detail)
        return saved
    except InterruptedError:
        raise
    except Exception as e:
        share_err = e

    # 3. Live logged-in extension bridge fallback (refreshes expired URLs & downloads login-only/age-gated videos)
    if detail_fetcher and vid:
        try:
            live_meta = detail_fetcher(vid)
            if isinstance(live_meta, dict):
                if live_meta.get("deleted"):
                    raise ValueError(live_meta.get("error") or "原作品已被作者删除或设为私密")
                if live_meta.get("image_urls") or live_meta.get("video_candidates"):
                    live_detail = {
                        "video_id": vid,
                        "kind": live_meta.get("kind") or ("note" if live_meta.get("image_urls") else "video"),
                        "aweme_type": live_meta.get("aweme_type") or (68 if live_meta.get("kind") == "note" else 0),
                        "title": live_meta.get("title") or (pre_meta or {}).get("title") or f"douyin_{vid}",
                        "uploader": live_meta.get("author") or (pre_meta or {}).get("author") or "未知作者",
                        "author_id": str(live_meta.get("author_id") or (pre_meta or {}).get("author_id") or ""),
                        "image_urls": live_meta.get("image_urls") or [],
                        "live_video_urls": live_meta.get("live_video_urls") or [],
                        "audio_url": live_meta.get("audio_url"),
                        "formats": live_meta.get("video_candidates") or [],
                    }
                    saved = _attempt_download_from_detail(
                        live_detail, vid, out_dir, quality, format_id, list_name, progress_cb, cancel_check, prefer_desktop=True
                    )
                    _fill_info(live_detail)
                    return saved
        except InterruptedError:
            raise
        except Exception as bridge_err:
            raise ValueError(str(bridge_err))

    raise ValueError(str(share_err or "抖音视频下载失败"))
