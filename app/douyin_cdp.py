import base64
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    from websockets.sync.client import connect as ws_connect
except Exception:  # pragma: no cover
    ws_connect = None  # type: ignore[assignment]

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open_ws(ws_url: str, open_timeout: float = 4.0, close_timeout: float = 2.0, max_size: int = 16 * 1024 * 1024):
    """Connect to local CDP WebSocket while explicitly bypassing any system/env HTTP proxy."""
    try:
        return ws_connect(ws_url, open_timeout=open_timeout, close_timeout=close_timeout, max_size=max_size, proxy=None)
    except TypeError:
        return ws_connect(ws_url, open_timeout=open_timeout, close_timeout=close_timeout, max_size=max_size)


DOUYIN_HOME_URL = "https://www.douyin.com/user/self?from_tab_name=main&showTab=like"
DOUYIN_ORIGIN = "https://www.douyin.com"


def _find_chromium_binary() -> str:
    if os.name == "nt":
        candidates: List[Path] = []
        for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env, "")
            if not base:
                continue
            candidates.append(Path(base) / r"Google\Chrome\Application\chrome.exe")
        for env in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            base = os.environ.get(env, "")
            if not base:
                continue
            candidates.append(Path(base) / r"Microsoft\Edge\Application\msedge.exe")
        for p in candidates:
            if p.is_file():
                return str(p)
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                return found
    return ""


def _pick_free_port(preferred: int = 9223) -> int:
    for port in (preferred, 0):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            return int(s.getsockname()[1])
        except OSError:
            pass
        finally:
            s.close()
    return preferred


def _is_heic_url(u: str) -> bool:
    low = (u or "").lower()
    return ".heic" in low or ".heif" in low or "format=heic" in low


def _pick_urls(obj: Any) -> List[str]:
    if not isinstance(obj, dict):
        return []
    ulist = obj.get("url_list") or obj.get("download_url_list") or []
    if not isinstance(ulist, list):
        return []
    pref: List[str] = []
    other: List[str] = []
    for raw in ulist:
        u = str(raw or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        if _is_heic_url(u):
            other.append(u)
        else:
            pref.append(u)
    return pref + other


def _to_int(v: Any, default: int = 0) -> int:
    try:
        if v is None or v == "":
            return default
        return int(float(v))
    except Exception:
        return default


def _normalize_aweme_item(aw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(aw, dict):
        return None
    vid = str(aw.get("aweme_id") or aw.get("id") or "").strip()
    if not vid:
        return None
    author_obj = aw.get("author") or {}
    if not isinstance(author_obj, dict):
        author_obj = {}
    author = str(author_obj.get("nickname") or "").strip()
    if not author:
        author = "未知作者"
    author_id = str(
        author_obj.get("unique_id")
        or author_obj.get("short_id")
        or author_obj.get("uid")
        or (str(author_obj.get("sec_uid") or "")[:12])
        or ""
    ).strip()
    desc = str(aw.get("desc") or "").strip()
    aw_type = _to_int(aw.get("aweme_type"))
    images = aw.get("images") or ((aw.get("image_post_info") or {}).get("images") if isinstance(aw.get("image_post_info"), dict) else []) or []
    is_note = bool(images) or aw_type in (68, 150)

    image_urls: List[str] = []
    image_url_groups: List[List[str]] = []
    if is_note and isinstance(images, list):
        for img in images:
            if not isinstance(img, dict):
                continue
            group = _pick_urls(img) + _pick_urls(img.get("display_image")) + _pick_urls(img.get("owner_watermark_image"))
            dedup: List[str] = []
            for u in group:
                if u not in dedup:
                    dedup.append(u)
            if dedup:
                image_urls.append(dedup[0])
                image_url_groups.append(dedup[:4])

    video = aw.get("video") or {}
    if not isinstance(video, dict):
        video = {}
    cover_urls: List[str] = []
    for k in ("cover", "origin_cover", "dynamic_cover"):
        for u in _pick_urls(video.get(k)):
            if u not in cover_urls:
                cover_urls.append(u)
    if not cover_urls and image_urls:
        cover_urls.append(image_urls[0])
    elif image_urls and image_urls[0] not in cover_urls:
        cover_urls.append(image_urls[0])
    cover_url = cover_urls[0] if cover_urls else ""

    candidates: List[Dict[str, Any]] = []
    seen_heights = set()
    if not is_note:
        seen_urls = set()
        for br in (video.get("bit_rate") or []):
            if not isinstance(br, dict):
                continue
            gname = str(br.get("gear_name") or "").lower()
            if br.get("is_bytevc2") or "bytevc2" in gname:
                continue
            is_hevc = bool(br.get("is_bytevc1") or br.get("is_h265") or "bytevc1" in gname or "h265" in gname or "hevc" in gname)
            pa = br.get("play_addr") or {}
            ulist = pa.get("url_list") or []
            h = _to_int(pa.get("height"), 720)
            for raw_u in ulist:
                if raw_u and isinstance(raw_u, str) and raw_u.startswith(("http://", "https://")):
                    u_clean = raw_u.replace("playwm", "play")
                    if u_clean in seen_urls or (h, is_hevc) in seen_heights:
                        continue
                    seen_urls.add(u_clean)
                    seen_heights.add((h, is_hevc))
                    candidates.append({
                        "format_id": f"dy_{h}_{'h265' if is_hevc else 'h264'}",
                        "height": h,
                        "is_h265": is_hevc,
                        "url": u_clean,
                    })
                    break
        play_addr = video.get("play_addr") or {}
        for u in (play_addr.get("url_list") or []):
            if u and isinstance(u, str) and u.startswith(("http://", "https://")):
                u_clean = u.replace("playwm", "play")
                if u_clean not in seen_urls:
                    seen_urls.add(u_clean)
                    candidates.append({
                        "format_id": "dy_best",
                        "height": _to_int(video.get("height"), 720),
                        "is_h265": False,
                        "url": u_clean,
                    })
                    break
        # Browser <video> compatibility first (H.264 before H.265), then highest resolution
        candidates.sort(key=lambda c: (1 if c.get("is_h265") else 0, -_to_int(c.get("height"))))

    music = aw.get("music") or {}
    audio_list = _pick_urls(music.get("play_url")) if isinstance(music, dict) else []
    audio_url = audio_list[0] if audio_list else ""

    dur_ms = _to_int(video.get("duration") or aw.get("duration"))
    duration = int(round(dur_ms / 1000)) if dur_ms >= 1000 else int(dur_ms)
    stats = aw.get("statistics") or {}
    digg_count = _to_int(stats.get("digg_count")) if isinstance(stats, dict) else 0
    create_time = _to_int(aw.get("create_time"))

    url = f"https://www.douyin.com/note/{vid}" if is_note else f"https://www.douyin.com/video/{vid}"
    return {
        "video_id": vid,
        "aweme_type": aw_type,
        "kind": "note" if is_note else "video",
        "url": url,
        "title": desc[:240] or f"抖音作品 {vid}",
        "author": author,
        "author_id": author_id,
        "cover_url": cover_url,
        "cover_urls": cover_urls[:6],
        "video_candidates": candidates[:4],
        "image_urls": image_urls,
        "image_url_groups": image_url_groups,
        "audio_url": audio_url,
        "duration": duration,
        "digg_count": digg_count,
        "create_time": create_time,
    }


_DOUYIN_HARVEST_JS = r"""
(() => {
  if (window.__ddHarvestInstalled) return true;
  window.__ddHarvestInstalled = true;
  window.__ddTemplates = window.__ddTemplates || {};
  window.__ddCommonParams = window.__ddCommonParams || {
    device_platform: "webapp",
    aid: "6383",
    channel: "channel_pc_web",
    pc_client_type: "1",
    version_code: "290100",
    version_name: "29.1.0",
    cookie_enabled: "true",
    platform: "PC",
  };
  window.__ddSecUserId = window.__ddSecUserId || "";
  window.__ddCsrf = window.__ddCsrf || "";
  window.__ddExtraHeaders = window.__ddExtraHeaders || {};
  window.__ddCaptured = window.__ddCaptured || [];
  window.__ddCaptureMeta = window.__ddCaptureMeta || {
    hasMore: true,
    lastTs: 0,
    lastCount: 0,
    lastStatus: 0,
    lastBytes: 0,
    lastCode: 0,
    lastKind: "",
    lastUrl: "",
    lastKeys: "",
  };

  const slimUrlObj = (obj) => {
    if (!obj || typeof obj !== "object") return null;
    if (Array.isArray(obj.url_list) && obj.url_list.length) return { url_list: obj.url_list.slice(0, 6) };
    return null;
  };
  const slimAweme = (raw) => {
    if (!raw || typeof raw !== "object") return null;
    const aw = raw.aweme_info && typeof raw.aweme_info === "object" ? raw.aweme_info : raw;
    if (!aw.aweme_id && !aw.id) return null;
    const v = aw.video && typeof aw.video === "object" ? aw.video : null;
    const a = aw.author && typeof aw.author === "object" ? aw.author : null;
    const imgs = Array.isArray(aw.images) ? aw.images : (aw.image_post_info && Array.isArray(aw.image_post_info.images) ? aw.image_post_info.images : []);
    return {
      aweme_id: String(aw.aweme_id || aw.id || ""),
      aweme_type: aw.aweme_type || 0,
      desc: String(aw.desc || "").slice(0, 260),
      create_time: aw.create_time || 0,
      duration: aw.duration || 0,
      author: a ? {
        nickname: String(a.nickname || ""),
        unique_id: String(a.unique_id || ""),
        short_id: String(a.short_id || ""),
        uid: String(a.uid || ""),
        sec_uid: String(a.sec_uid || "").slice(0, 20),
      } : {},
      statistics: aw.statistics ? { digg_count: aw.statistics.digg_count || 0 } : {},
      images: imgs.slice(0, 12).map((im) => ({
        url_list: Array.isArray(im && im.url_list) ? im.url_list.slice(0, 4) : [],
        display_image: slimUrlObj(im && im.display_image),
      })),
      video: v ? {
        duration: v.duration || 0,
        height: v.height || 0,
        cover: slimUrlObj(v.cover),
        origin_cover: slimUrlObj(v.origin_cover),
        dynamic_cover: slimUrlObj(v.dynamic_cover),
        play_addr: slimUrlObj(v.play_addr),
        bit_rate: Array.isArray(v.bit_rate) ? v.bit_rate.slice(0, 8).map((b) => ({
          is_bytevc2: !!(b && b.is_bytevc2),
          is_bytevc1: !!(b && (b.is_bytevc1 || b.is_h265)),
          is_h265: !!(b && (b.is_h265 || b.is_bytevc1)),
          gear_name: String((b && b.gear_name) || ""),
          play_addr: b && b.play_addr ? { height: b.play_addr.height || 0, url_list: Array.isArray(b.play_addr.url_list) ? b.play_addr.url_list.slice(0, 3) : [] } : null,
        })) : [],
      } : {},
      music: aw.music && aw.music.play_url ? { play_url: slimUrlObj(aw.music.play_url) } : {},
    };
  };

  const parseBig = (raw) => {
    if (!raw || typeof raw !== "string") return null;
    const safe = raw.replace(/([:\[,]\s*)(-?\d{16,})(\s*[,\]\}])/g, '$1"$2"$3');
    return JSON.parse(safe);
  };
  const classify = (u) => {
    const s = String(u || "").toLowerCase();
    if (s.includes("/aweme/v1/web/aweme/favorite")) return "favorite";
    if (s.includes("/aweme/v1/web/collects/video/list") || s.includes("/aweme/v1/web/aweme/listcollection")) return "collects";
    if (s.includes("/aweme/v1/web/collects/list")) return "collects_folders";
    if (s.includes("/aweme/v1/web/collects/create")) return "action_collects_create";
    if (s.includes("/aweme/v1/web/collects/video/move")) return "action_collects_move";
    if (s.includes("/aweme/v1/web/aweme/detail")) return "detail";
    if (s.includes("/aweme/v1/web/aweme/collect/")) return "action_collect";
    if (s.includes("/aweme/v1/web/commit/item/digg/")) return "action_digg";
    if (s.includes("/aweme/v1/web/user/profile/self")) return "profile_self";
    return "";
  };
  const harvestHeaders = (raw) => {
    if (!raw) return {};
    const out = {};
    const entries = raw instanceof Headers ? Array.from(raw.entries()) : (Array.isArray(raw) ? raw : Object.entries(raw));
    for (const [k, v] of entries) {
      const kl = String(k || "").toLowerCase();
      const val = String(v || "");
      if (!val) continue;
      if (kl === "x-secsdk-csrf-token") { window.__ddCsrf = val; out[kl] = val; }
      else if (kl === "uifid" || kl === "accept" || kl === "content-type") out[kl] = val;
      else if (kl.startsWith("bd-ticket-guard-")) { window.__ddExtraHeaders[kl] = val; out[kl] = val; }
    }
    return out;
  };
  const saveTpl = (kind, rawUrl, hdrs) => {
    const safeH = harvestHeaders(hdrs);
    try {
      const s = String(rawUrl || "");
      const u = /^https?:\/\//i.test(s) ? new URL(s) : new URL(s, location.href);
      if (kind) {
        window.__ddTemplates[kind] = {
          origin: u.origin,
          pathname: u.pathname,
          params: Object.fromEntries(u.searchParams.entries()),
          headers: safeH,
        };
      }
      for (const k of ["device_platform","aid","channel","pc_client_type","version_code","version_name","cookie_enabled","platform","webid","msToken","uifid","fp","sec_user_id"]) {
        if (u.searchParams.has(k) && u.searchParams.get(k)) {
          window.__ddCommonParams[k] = u.searchParams.get(k);
          if (k === "sec_user_id" && !window.__ddSecUserId) window.__ddSecUserId = u.searchParams.get(k);
        }
      }
    } catch {}
  };
  const captureJson = (kind, j, status = 200, bytes = 0, rawUrl = "") => {
    if (kind === "favorite" || kind === "collects") {
      window.__ddCaptureMeta.lastTs = Date.now();
      window.__ddCaptureMeta.lastStatus = Number(status || 0);
      window.__ddCaptureMeta.lastBytes = Number(bytes || 0);
      window.__ddCaptureMeta.lastKind = kind;
      window.__ddCaptureMeta.lastUrl = String(rawUrl || "").slice(0, 180);
    }
    if (!j || typeof j !== "object") return;
    if (kind === "profile_self" && j.user && j.user.sec_uid) {
      window.__ddSecUserId = String(j.user.sec_uid);
      window.__ddCommonParams.sec_user_id = String(j.user.sec_uid);
    }
    if (kind === "detail") {
      const sc = Number(j.status_code ?? 0);
      if (j.aweme_detail && typeof j.aweme_detail === "object") {
        window.__ddCapturedDetail = { ok: true, detail: slimAweme(j.aweme_detail), status_code: sc };
      } else if (j.filter_detail && j.filter_detail.filter_reason) {
        window.__ddCapturedDetail = { ok: false, deleted: true, error: "原作品已失效或设为私密（" + j.filter_detail.filter_reason + "）" };
      } else if ([8, 2154, 10000, 3002060, 2096].includes(sc)) {
        window.__ddCapturedDetail = { ok: false, risk: true, error: "抖音风控或登录态异常 (code=" + sc + ")" };
      } else if ([2, 10200, 2053].includes(sc)) {
        window.__ddCapturedDetail = { ok: false, deleted: true, error: "原作品已删除或设为私密 (code=" + sc + ")" };
      }
    }
    if (kind === "favorite" || kind === "collects") {
      window.__ddCaptureMeta.lastCode = Number(j.status_code ?? 0);
      window.__ddCaptureMeta.lastKeys = Object.keys(j).slice(0, 12).join(",");
      if (typeof j.has_more !== "undefined") {
        window.__ddCaptureMeta.hasMore = (j.has_more === 1 || j.has_more === true);
      }
      const list = j.aweme_list || j.collects_video_list || j.aweme_infos || j.list || (j.data && (j.data.aweme_list || j.data.list)) || [];
      if (Array.isArray(list) && list.length) {
        const slimmed = list.map(slimAweme).filter(Boolean);
        window.__ddCaptureMeta.lastCount = slimmed.length;
        if (slimmed.length) {
          window.__ddCaptured.push({ kind, list: slimmed, ts: Date.now(), has_more: window.__ddCaptureMeta.hasMore });
          if (window.__ddCaptured.length > 80) window.__ddCaptured.shift();
        }
      }
    }
  };
  const origFetch = window.fetch;
  if (typeof origFetch === "function") {
    window.__ddOrigFetch = origFetch;
    window.fetch = async function (...args) {
      const reqUrl = typeof args[0] === "string" ? args[0] : (args[0] && args[0].url) || "";
      const init = args[1] || {};
      const kind = classify(reqUrl);
      if (kind || String(reqUrl).includes("/aweme/")) saveTpl(kind, reqUrl, init.headers || (args[0] && args[0].headers));
      const resp = await origFetch.apply(this, args);
      try {
        const tok = resp && resp.headers && resp.headers.get && resp.headers.get("x-secsdk-csrf-token");
        if (tok) window.__ddCsrf = tok;
        if (kind && !kind.startsWith("action_") && resp) {
          resp.clone().text().then((t) => {
            let parsed = null;
            try { parsed = parseBig(t); } catch {}
            captureJson(kind, parsed, resp.status, t ? t.length : 0, reqUrl);
          }).catch(() => {});
        }
      } catch {}
      return resp;
    };
  }
  const origOpen = XMLHttpRequest.prototype.open;
  const origSet = XMLHttpRequest.prototype.setRequestHeader;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u, ...rest) {
    this.__ddUrl = u;
    this.__ddHdrs = {};
    return origOpen.call(this, m, u, ...rest);
  };
  XMLHttpRequest.prototype.setRequestHeader = function (k, v) {
    if (this.__ddHdrs && k) { this.__ddHdrs[k] = v; harvestHeaders({ [k]: v }); }
    return origSet.call(this, k, v);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    const kind = classify(this.__ddUrl);
    if (kind || (this.__ddUrl && String(this.__ddUrl).includes("/aweme/"))) saveTpl(kind, this.__ddUrl, this.__ddHdrs);
    this.addEventListener("load", function () {
      try {
        const tok = this.getResponseHeader && this.getResponseHeader("x-secsdk-csrf-token");
        if (tok) window.__ddCsrf = tok;
        if (kind && !kind.startsWith("action_")) {
          let parsed = null;
          let byteLen = 0;
          if (this.responseType === "json" && this.response && typeof this.response === "object") {
            parsed = this.response;
          } else {
            const t = this.responseText || "";
            byteLen = t.length;
            try { parsed = parseBig(t); } catch {}
          }
          captureJson(kind, parsed, this.status, byteLen, this.__ddUrl || "");
        }
      } catch {}
    });
    return origSend.apply(this, args);
  };
  return true;
})();
"""


_DOUYIN_COMMON_JS = r"""
const __ddBaseParams = () => ({
  device_platform: "webapp",
  aid: "6383",
  channel: "channel_pc_web",
  pc_client_type: "1",
  version_code: "290100",
  version_name: "29.1.0",
  cookie_enabled: "true",
  platform: "PC",
  ...(window.__ddCommonParams || {}),
});
const __ddBuildUrl = (path, overrides = {}, kind = "") => {
  const tpl = kind && window.__ddTemplates ? window.__ddTemplates[kind] : null;
  const rawOrigin = (tpl && tpl.origin && tpl.origin !== "null")
    ? tpl.origin
    : ((location.origin && location.origin !== "null") ? location.origin : "https://www.douyin.com");
  const base = tpl ? (rawOrigin + tpl.pathname) : (rawOrigin + path);
  const p = new URLSearchParams({ ...__ddBaseParams(), ...(tpl ? tpl.params : {}) });
  p.delete("a_bogus");
  p.delete("X-Bogus");
  p.delete("_signature");
  for (const [k, v] of Object.entries(overrides || {})) {
    if (v === null || typeof v === "undefined" || v === "") p.delete(k);
    else p.set(k, String(v));
  }
  return base + "?" + p.toString();
};
const __ddParseBig = (txt) => {
  if (!txt) return null;
  const safe = String(txt).replace(/([:\[,]\s*)(-?\d{16,})(\s*[,\]\}])/g, '$1"$2"$3');
  return JSON.parse(safe);
};
const __ddResolveSecUserId = async () => {
  if (window.__ddSecUserId) return window.__ddSecUserId;
  if (window.__ddCommonParams && window.__ddCommonParams.sec_user_id) {
    window.__ddSecUserId = String(window.__ddCommonParams.sec_user_id);
    return window.__ddSecUserId;
  }
  try {
    const rd = document.getElementById("RENDER_DATA");
    if (rd && rd.textContent) {
      const m = decodeURIComponent(rd.textContent).match(/"secUid"\s*:\s*"(MS4wLjABAAAA[^"]+)"/);
      if (m && m[1]) { window.__ddSecUserId = m[1]; return m[1]; }
    }
  } catch {}
  try {
    const m = (document.documentElement.innerHTML || "").match(/"secUid"\s*:\s*"(MS4wLjABAAAA[^"]+)"/);
    if (m && m[1]) { window.__ddSecUserId = m[1]; return m[1]; }
  } catch {}
  try {
    const url = __ddBuildUrl("/aweme/v1/web/user/profile/self/", {}, "profile_self");
    const r = await fetch(url, { credentials: "include" });
    const j = __ddParseBig(await r.text());
    if (j && j.user && j.user.sec_uid) {
      window.__ddSecUserId = String(j.user.sec_uid);
      if (window.__ddCommonParams) window.__ddCommonParams.sec_user_id = window.__ddSecUserId;
      return window.__ddSecUserId;
    }
  } catch {}
  return "";
};
const __ddGetCsrf = async (url, force = false) => {
  if (force) window.__ddCsrf = "";
  if (window.__ddCsrf) return window.__ddCsrf;
  try {
    const r = await fetch(url, { method: "HEAD", credentials: "include", headers: { "x-secsdk-csrf-request": "1" } });
    const tok = r.headers && r.headers.get && r.headers.get("x-secsdk-csrf-token");
    if (tok) window.__ddCsrf = tok;
  } catch {}
  return window.__ddCsrf || "";
};
"""


class DouyinCDPManager:
    """Manages an isolated Chrome/Edge profile via CDP (websockets) with zero browser extension required."""

    def __init__(self, profile_dir: Path, browser_finder: Optional[Callable[[], str]] = None):
        self.profile_dir = Path(profile_dir)
        self.browser_finder = browser_finder or _find_chromium_binary
        self._lock = threading.RLock()
        self._cdp_lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._port: int = 0
        self._mode: str = "offline"  # offline | visible | headless
        self._logged_in: bool = False
        self._verify_needed: bool = False
        self._verify_reason: str = ""
        self._last_error: str = ""
        self._last_check_ts: float = 0.0
        self._watcher_started: bool = False
        self._msg_id: int = 0
        self._auto_hide_on_login: bool = False
        self._visible_opened_at: float = 0.0

    def has_saved_profile(self) -> bool:
        try:
            return self.profile_dir.exists() and any(self.profile_dir.iterdir())
        except Exception:
            return False

    def is_available(self) -> bool:
        return bool(ws_connect is not None and self.browser_finder())

    def _is_proc_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def status(self) -> Dict[str, Any]:
        with self._lock:
            alive = self._is_proc_alive()
            if not alive and self._mode != "offline":
                self._mode = "offline"
                self._port = 0
            return {
                "cdp_supported": bool(ws_connect is not None),
                "browser_found": bool(self.browser_finder()),
                "running": alive,
                "mode": self._mode,
                "port": self._port if alive else 0,
                "has_profile": self.has_saved_profile(),
                "logged_in": self._logged_in,
                "ready": bool(alive and self._logged_in and not self._verify_needed),
                "verify_needed": self._verify_needed,
                "verify_reason": self._verify_reason,
                "last_error": self._last_error,
                "profile_dir": str(self.profile_dir),
            }

    def is_ready(self) -> bool:
        with self._lock:
            return bool(self._is_proc_alive() and self._logged_in and not self._verify_needed)

    def _log_diag(self, msg: str) -> None:
        try:
            log_file = self.profile_dir.parent / "cdp_debug.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(log_file, "a", encoding="utf-8") as fp:
                fp.write(f"[{ts}] {msg}\n")
        except Exception:
            pass

    def _read_devtools_port(self) -> int:
        p = self.profile_dir / "DevToolsActivePort"
        if not p.is_file():
            return 0
        try:
            first = p.read_text("utf-8", errors="ignore").splitlines()[0].strip()
            val = int(first)
            return val if 1 <= val <= 65535 else 0
        except Exception:
            return 0

    def _stop_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._port = 0
        self._mode = "offline"
        if proc is not None and proc.poll() is None:
            pid = proc.pid
            try:
                if os.name == "nt" and pid:
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=4,
                        check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                else:
                    proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def stop(self) -> None:
        with self._lock:
            self._stop_proc_locked()

    def _kill_profile_orphans(self) -> None:
        """Terminate ONLY orphaned Chromium processes whose command line references this exact profile_dir."""
        target = str(self.profile_dir).replace("'", "''")
        try:
            if os.name == "nt":
                ps_cmd = (
                    f"Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
                    f"Where-Object {{ ($_.Name -eq 'chrome.exe' -or $_.Name -eq 'msedge.exe') -and $_.CommandLine -like '*{target}*' }} | "
                    f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
                )
                subprocess.run(
                    ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            for fname in ("lockfile", "SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
                try:
                    p = self.profile_dir / fname
                    if p.exists() or p.is_symlink():
                        p.unlink()
                except Exception:
                    pass
            self._log_diag("Cleaned orphaned profile processes and lock files")
        except Exception as e:
            self._log_diag(f"Failed to clean profile orphans: {e}")

    def _launch_locked(self, headless: bool, url: str = DOUYIN_HOME_URL, _retry_count: int = 0) -> bool:
        browser = self.browser_finder()
        if not browser:
            self._last_error = "未检测到 Chrome 或 Edge 浏览器"
            self._log_diag(self._last_error)
            return False
        if ws_connect is None:
            self._last_error = "缺少 websockets 组件"
            self._log_diag(self._last_error)
            return False

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        # First check if a previous CDP browser using this exact profile is already listening
        existing_port = self._read_devtools_port()
        if existing_port and self._get_douyin_ws_url(existing_port, allow_any=True) and headless:
            self._port = existing_port
            self._mode = "headless"
            self._last_error = ""
            self._ensure_watcher_locked()
            self._log_diag(f"Attached to existing CDP port {existing_port}")
            return True

        self._stop_proc_locked()
        port = _pick_free_port(9223)

        args = [
            browser,
            f"--user-data-dir={self.profile_dir}",
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-features=TranslateUI",
            "--proxy-bypass-list=<-loopback>",
        ]
        if headless:
            args += [
                "--headless=new",
                "--window-size=1280,800",
                "--disable-gpu",
                "--mute-audio",
                url,
            ]
        else:
            args += [
                f"--app={url}",
                "--window-size=1100,780",
                "--new-window",
            ]

        try:
            proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            deadline = time.time() + 15.0
            ready = False
            active_port = port
            while time.time() < deadline:
                if self._get_douyin_ws_url(active_port, allow_any=True):
                    ready = True
                    break
                alt_port = self._read_devtools_port()
                if alt_port and alt_port != active_port and self._get_douyin_ws_url(alt_port, allow_any=True):
                    active_port = alt_port
                    ready = True
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.25)
            if not ready:
                rc = proc.poll()
                try:
                    if rc is None:
                        proc.terminate()
                except Exception:
                    pass
                # exit=21 (profile in use), exit=0 (handed off to non-CDP instance), or timeout -> clean ONLY our own profile orphans & retry up to 2 times
                if rc in (0, 21, None) and _retry_count < 2:
                    self._log_diag(f"Got exit={rc} (retry {_retry_count + 1}/2); cleaning orphaned douyin_profile processes and retrying")
                    self._kill_profile_orphans()
                    time.sleep(0.8)
                    return self._launch_locked(headless=headless, url=url, _retry_count=_retry_count + 1)
                self._last_error = f"浏览器调试端口启动超时 (exit={rc}, port={port})"
                self._log_diag(self._last_error + f" | browser={browser} | profile={self.profile_dir}")
                return False

            self._proc = proc
            self._port = active_port
            self._mode = "headless" if headless else "visible"
            self._last_error = ""
            ws_first = self._get_douyin_ws_url(active_port, allow_any=True)
            if ws_first:
                self._install_harvester_on_ws(ws_first)
            self._ensure_watcher_locked()
            self._log_diag(f"Launched CDP browser ok mode={self._mode} port={active_port}")
            return True
        except Exception as e:
            self._last_error = f"启动抖音窗口失败: {e}"
            self._log_diag(self._last_error)
            return False

    def _get_douyin_ws_url(self, port: int, allow_any: bool = False) -> str:
        if not port:
            return ""
        try:
            with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}/json/list", timeout=1.5) as resp:
                targets = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not isinstance(targets, list):
                return ""
            for t in targets:
                if t.get("type") == "page" and "douyin.com" in str(t.get("url") or ""):
                    return str(t.get("webSocketDebuggerUrl") or "")
            if allow_any:
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        return str(t.get("webSocketDebuggerUrl"))
        except Exception:
            return ""
        return ""

    def _install_harvester_on_ws(self, ws_url: str) -> None:
        if ws_connect is None or not ws_url:
            return
        try:
            with _open_ws(ws_url, open_timeout=3.0, close_timeout=1.5, max_size=4 * 1024 * 1024) as ws:
                for method, params in (
                    ("Page.enable", {}),
                    ("Page.addScriptToEvaluateOnNewDocument", {"source": _DOUYIN_HARVEST_JS}),
                    ("Runtime.evaluate", {"expression": _DOUYIN_HARVEST_JS, "returnByValue": True}),
                ):
                    self._msg_id += 1
                    rid = self._msg_id
                    ws.send(json.dumps({"id": rid, "method": method, "params": params}))
                    deadline = time.time() + 2.5
                    while time.time() < deadline:
                        raw = ws.recv(timeout=max(0.3, deadline - time.time()))
                        if json.loads(raw).get("id") == rid:
                            break
        except Exception:
            pass

    def eval_js(self, expression: str, timeout: float = 15.0, install_harvester: bool = True) -> Any:
        if ws_connect is None:
            raise RuntimeError("websockets 不可用")
        with self._lock:
            port = self._port
            if not self._is_proc_alive() or not port:
                raise RuntimeError("本地抖音窗口未运行")
        ws_url = self._get_douyin_ws_url(port, allow_any=False)
        if not ws_url:
            if self.navigate_to_url(DOUYIN_HOME_URL, timeout=10.0):
                time.sleep(1.5)
                ws_url = self._get_douyin_ws_url(port, allow_any=False)
        if not ws_url:
            raise RuntimeError("未找到抖音页面标签")

        full_expr = (_DOUYIN_HARVEST_JS + ";\n" + expression) if install_harvester else expression
        with self._cdp_lock:
            self._msg_id += 1
            req_id = self._msg_id
            with _open_ws(ws_url, open_timeout=4.0, close_timeout=2.0, max_size=32 * 1024 * 1024) as ws:
                ws.send(json.dumps({
                    "id": req_id,
                    "method": "Runtime.evaluate",
                    "params": {
                        "expression": full_expr,
                        "awaitPromise": True,
                        "returnByValue": True,
                    },
                }))
                deadline = time.time() + timeout
                while time.time() < deadline:
                    raw = ws.recv(timeout=max(0.5, deadline - time.time()))
                    msg = json.loads(raw)
                    if msg.get("id") == req_id:
                        if "error" in msg:
                            raise RuntimeError(str(msg["error"]))
                        res = (msg.get("result") or {}).get("result") or {}
                        exc = (msg.get("result") or {}).get("exceptionDetails")
                        if exc:
                            raise RuntimeError(str(exc.get("text") or "JS execution error"))
                        return res.get("value")
        raise TimeoutError("CDP JS 执行超时")

    def drain_captured_items(self) -> List[Dict[str, Any]]:
        """Drain passively captured aweme_list entries collected from Douyin's own page requests."""
        return self.drain_captured_with_meta().get("items") or []

    def navigate_to_url(self, url: str, timeout: float = 12.0) -> bool:
        """Install harvester on document-start and navigate on the SAME CDP session so it wraps fetch/XHR before page JS runs."""
        if ws_connect is None:
            return False
        with self._lock:
            port = self._port
            if not self._is_proc_alive() or not port:
                return False
        ws_url = self._get_douyin_ws_url(port, allow_any=True)
        if not ws_url:
            return False
        try:
            with self._cdp_lock:
                with _open_ws(ws_url, open_timeout=4.0, close_timeout=2.0, max_size=16 * 1024 * 1024) as ws:
                    def _send_and_wait(method: str, params: Optional[Dict[str, Any]] = None, wait_s: float = 3.0) -> None:
                        self._msg_id += 1
                        rid = self._msg_id
                        ws.send(json.dumps({"id": rid, "method": method, "params": params or {}}))
                        dl = time.time() + wait_s
                        while time.time() < dl:
                            raw = ws.recv(timeout=max(0.3, dl - time.time()))
                            if json.loads(raw).get("id") == rid:
                                return
                    _send_and_wait("Page.enable", {}, 2.5)
                    _send_and_wait("Page.addScriptToEvaluateOnNewDocument", {"source": _DOUYIN_HARVEST_JS}, 2.5)
                    _send_and_wait("Page.navigate", {"url": url}, max(3.0, min(timeout, 8.0)))
                    # Wait on this SAME session until Page.loadEventFired so document-start script stays active
                    dl = time.time() + min(timeout, 5.0)
                    while time.time() < dl:
                        try:
                            raw = ws.recv(timeout=max(0.25, dl - time.time()))
                            if json.loads(raw).get("method") == "Page.loadEventFired":
                                break
                        except Exception:
                            break
                    self._log_diag(f"navigate_to_url ok: {url}")
                    return True
        except Exception as e:
            self._log_diag(f"navigate_to_url failed: {url} err={e}")
        return False

    def reset_capture_buffer(self) -> None:
        try:
            self.eval_js(
                "window.__ddCaptured = []; window.__ddCaptureMeta = { hasMore: true, lastTs: 0, lastCount: 0, lastStatus: 0, lastBytes: 0, lastCode: 0, lastKind: '', lastUrl: '', lastKeys: '' }; true;",
                timeout=6.0,
            )
        except Exception:
            pass

    def drain_captured_with_meta(self, target_kind: str = "") -> Dict[str, Any]:
        """Drain passively captured list responses along with has_more and HTTP/byte/key diagnostics."""
        empty = {"items": [], "has_more": True, "last_ts": 0, "last_status": 0, "last_bytes": 0, "last_code": 0, "last_count": 0, "last_keys": "", "last_kind": "", "last_url": "", "page_url": ""}
        try:
            raw = self.eval_js(
                """(() => {
                  const arr = (window.__ddCaptured || []).slice();
                  window.__ddCaptured = [];
                  const meta = Object.assign({}, window.__ddCaptureMeta || {});
                  return { arr, meta, page_url: String(location.href || '') };
                })()""",
                timeout=8.0,
            )
            if not isinstance(raw, dict):
                return empty
            meta = raw.get("meta") or {}
            out: List[Dict[str, Any]] = []
            seen = set()
            for entry in (raw.get("arr") or []):
                ekind = str(entry.get("kind") or "")
                if target_kind and ekind and ekind != target_kind:
                    continue
                for aw in (entry.get("list") or []):
                    try:
                        norm = _normalize_aweme_item(aw)
                    except Exception:
                        norm = None
                    if norm and norm["video_id"] not in seen:
                        seen.add(norm["video_id"])
                        out.append(norm)
            st_http = _to_int(meta.get("lastStatus"))
            st_code = _to_int(meta.get("lastCode"))
            if out or (st_http == 200 and st_code == 0 and _to_int(meta.get("lastBytes")) > 1000):
                with self._lock:
                    if self._verify_needed:
                        self._verify_needed = False
                        self._verify_reason = ""
            return {
                "items": out,
                "has_more": bool(meta.get("hasMore", True)),
                "last_ts": _to_int(meta.get("lastTs")),
                "last_status": st_http,
                "last_bytes": _to_int(meta.get("lastBytes")),
                "last_code": st_code,
                "last_count": _to_int(meta.get("lastCount")),
                "last_keys": str(meta.get("lastKeys") or ""),
                "last_kind": str(meta.get("lastKind") or ""),
                "last_url": str(meta.get("lastUrl") or ""),
                "page_url": str(raw.get("page_url") or ""),
            }
        except Exception as e:
            self._log_diag(f"drain_captured_with_meta err={e}")
            return empty

    def scrape_dom_cards(self) -> List[Dict[str, Any]]:
        """Fallback: read video_id, cover_url, and title directly from rendered Douyin profile cards."""
        try:
            raw = self.eval_js(
                r"""(() => {
                  const seen = new Set();
                  const out = [];
                  const links = document.querySelectorAll('a[href*="/video/"], a[href*="/note/"]');
                  for (const a of links) {
                    const href = String(a.getAttribute('href') || '');
                    const m = href.match(/\/(video|note)\/(\d{15,22})/);
                    if (!m) continue;
                    const kind = m[1];
                    const vid = m[2];
                    if (seen.has(vid)) continue;
                    seen.add(vid);
                    const img = a.querySelector('img') || (a.parentElement && a.parentElement.querySelector('img'));
                    const cover = img ? String(img.currentSrc || img.src || img.getAttribute('data-src') || '') : '';
                    if (!cover || !cover.startsWith('http')) continue;
                    const title = String(a.getAttribute('title') || (img && img.getAttribute('alt')) || a.textContent || '').trim().slice(0, 200);
                    out.push({ video_id: vid, kind, cover_url: cover, cover_urls: [cover], title });
                  }
                  return out;
                })()""",
                timeout=8.0,
            )
            if not isinstance(raw, list):
                return []
            items: List[Dict[str, Any]] = []
            for r in raw:
                vid = str(r.get("video_id") or "").strip()
                cov = str(r.get("cover_url") or "").strip()
                if not vid or not cov:
                    continue
                is_note = (r.get("kind") == "note")
                items.append({
                    "video_id": vid,
                    "aweme_type": 68 if is_note else 4,
                    "kind": "note" if is_note else "video",
                    "url": f"https://www.douyin.com/{'note' if is_note else 'video'}/{vid}",
                    "title": str(r.get("title") or f"抖音作品 {vid}"),
                    "author": "",
                    "author_id": "",
                    "cover_url": cov,
                    "cover_urls": [cov],
                    "video_candidates": [],
                    "image_urls": [cov] if is_note else [],
                    "image_url_groups": [[cov]] if is_note else [],
                    "audio_url": "",
                    "duration": 0,
                    "digg_count": 0,
                    "create_time": 0,
                })
            return items
        except Exception as e:
            self._log_diag(f"scrape_dom_cards err={e}")
            return []

    def scroll_page_step(self) -> None:
        """Scroll window and any scrollable Douyin container to trigger legitimate signed pagination."""
        try:
            self.eval_js(
                """(() => {
                  const sh = Math.max(document.body.scrollHeight || 0, document.documentElement.scrollHeight || 0);
                  window.scrollTo(0, sh);
                  const divs = document.querySelectorAll('div, main, section');
                  for (let i = 0; i < divs.length; i++) {
                    const el = divs[i];
                    if (el.scrollHeight > el.clientHeight + 250) {
                      const st = getComputedStyle(el);
                      if (st.overflowY === 'auto' || st.overflowY === 'scroll') {
                        el.scrollTop = el.scrollHeight;
                      }
                    }
                  }
                  return true;
                })()""",
                timeout=6.0,
            )
        except Exception:
            pass

    def _ensure_watcher_locked(self) -> None:
        if self._watcher_started:
            return
        self._watcher_started = True
        t = threading.Thread(target=self._watch_loop, daemon=True)
        t.start()

    def _watch_loop(self) -> None:
        while True:
            time.sleep(2.5)
            with self._lock:
                alive = self._is_proc_alive()
                mode = self._mode
                need_check = alive and (mode == "visible" or self._verify_needed or (time.time() - self._last_check_ts) > 25.0)
            if not need_check:
                continue
            try:
                chk = self.check_login_status()
                with self._lock:
                    self._last_check_ts = time.time()
                    if chk.get("logged_in") and not chk.get("risk"):
                        was_visible = (self._mode == "visible")
                        should_hide = was_visible and self._auto_hide_on_login and (time.time() - self._visible_opened_at) >= 6.0
                        self._logged_in = True
                        self._verify_needed = False
                        self._verify_reason = ""
                        self._last_error = ""
                        # Only auto-hide to headless background after a fresh login or verification finishes
                        if should_hide:
                            self._auto_hide_on_login = False
                            threading.Thread(target=self._switch_to_headless_safe, daemon=True).start()
                    elif chk.get("risk"):
                        self._verify_needed = True
                        self._verify_reason = str(chk.get("risk"))
            except Exception:
                pass

    def _switch_to_headless_safe(self) -> None:
        time.sleep(1.5)
        with self._lock:
            if self._mode != "visible" or not self._logged_in or self._verify_needed:
                return
            self._launch_locked(headless=True, url=DOUYIN_HOME_URL)

    def start_visible_login(self, url: str = DOUYIN_HOME_URL, auto_hide: Optional[bool] = None) -> Dict[str, Any]:
        with self._lock:
            if auto_hide is None:
                # If user manually opens Douyin while already logged in, keep the window open so they can inspect it
                auto_hide = bool((not self._logged_in) or self._verify_needed)
            self._auto_hide_on_login = bool(auto_hide)
            self._visible_opened_at = time.time()
            if self._mode == "visible" and self._is_proc_alive():
                return {"ok": True, "mode": "cdp_visible", "port": self._port, "url": url, "already_open": True}
            ok = self._launch_locked(headless=False, url=url)
            if not ok:
                return {"ok": False, "error": self._last_error}
            return {"ok": True, "mode": "cdp_visible", "port": self._port, "url": url, "auto_hide": self._auto_hide_on_login}

    def ensure_background_ready(self) -> bool:
        with self._lock:
            alive = self._is_proc_alive()
            if alive and self._logged_in and not self._verify_needed:
                return True
            if not alive:
                if not self.has_saved_profile() or not self.is_available():
                    return False
                if not self._launch_locked(headless=True, url=DOUYIN_HOME_URL):
                    return False
        # Give the browser a moment to load cookies / re-check login state
        for _ in range(8):
            try:
                chk = self.check_login_status()
                if chk.get("logged_in"):
                    with self._lock:
                        self._logged_in = True
                        self._verify_needed = False
                        self._verify_reason = ""
                    return True
            except Exception:
                pass
            time.sleep(0.8)
        return False

    def show_for_verification(self, reason: str = "请完成抖音登录或安全验证") -> Dict[str, Any]:
        with self._lock:
            self._verify_needed = True
            self._verify_reason = reason
            self._auto_hide_on_login = True
            self._visible_opened_at = time.time()
            if self._mode == "visible" and self._is_proc_alive():
                return {"ok": True, "mode": "cdp_visible", "reason": reason}
            ok = self._launch_locked(headless=False, url=DOUYIN_HOME_URL)
            return {"ok": ok, "mode": "cdp_visible" if ok else "offline", "reason": reason, "error": self._last_error}

    def check_login_status(self) -> Dict[str, Any]:
        js = f"""
        (async () => {{
          {_DOUYIN_COMMON_JS}
          try {{
            const hasDomLogin = (() => {{
              const ck = String(document.cookie || "");
              const hasCookie = /sessionid_ss=|sessionid=|sid_guard=/.test(ck);
              const txt = String((document.body && document.body.innerText) || "");
              const hasProfileTxt = /抖音号[：:]\\s*\\w+/.test(txt) || txt.includes("退出登录");
              const isSelf = String(location.pathname || "").startsWith("/user/self") && hasProfileTxt;
              return hasCookie || isSelf || hasProfileTxt;
            }})();
            const url = __ddBuildUrl("/aweme/v1/web/collects/list/", {{ cursor: 0, count: 1 }}, "collects_folders");
            const r = await fetch(url, {{ credentials: "include" }});
            const txt = await r.text();
            let j = null;
            try {{ j = __ddParseBig(txt); }} catch {{}}
            if (j && typeof j === "object") {{
              const sc = Number(j.status_code);
              if (sc === 0) return {{ logged_in: true, risk: "" }};
              if (j.verify_data || j.vc_type) {{
                return {{ logged_in: false, risk: "触发抖音安全验证" }};
              }}
              if ([8, 2154, 10000, 3002060, 2096].includes(sc)) {{
                if (hasDomLogin) return {{ logged_in: true, risk: "" }};
                return {{ logged_in: false, risk: "抖音登录态异常 (code=" + sc + " " + (j.status_msg || "") + ")" }};
              }}
            }}
            if (r.status === 403 || r.status === 429) {{
              if (hasDomLogin) return {{ logged_in: true, risk: "" }};
              return {{ logged_in: false, risk: "HTTP " + r.status + " 风控/限流" }};
            }}
            if (hasDomLogin) return {{ logged_in: true, risk: "" }};
            return {{ logged_in: false, risk: "" }};
          }} catch (e) {{
            return {{ logged_in: false, risk: "", error: String(e) }};
          }}
        }})()
        """
        res = self.eval_js(js, timeout=10.0)
        out = res if isinstance(res, dict) else {"logged_in": False, "risk": ""}
        with self._lock:
            self._last_check_ts = time.time()
            if out.get("logged_in"):
                self._logged_in = True
                self._verify_needed = False
                self._verify_reason = ""
            elif out.get("risk"):
                if "code=8" in str(out.get("risk")):
                    self._logged_in = False
        return out

    def fetch_detail_live(self, video_id: str, timeout: float = 12.0) -> Optional[Dict[str, Any]]:
        vid = str(video_id or "").strip()
        if not vid:
            return None
        js = f"""
        (async () => {{
          {_DOUYIN_COMMON_JS}
          const url = __ddBuildUrl("/aweme/v1/web/aweme/detail/", {{ aweme_id: {json.dumps(vid)} }}, "detail");
          const r = await fetch(url, {{ credentials: "include" }});
          const txt = await r.text();
          let j = null;
          try {{ j = __ddParseBig(txt); }} catch {{}}
          if (r.status === 403 || r.status === 429) {{
            return {{ ok: false, risk: true, error: "HTTP " + r.status + " 触发风控/限流" }};
          }}
          if (!j || typeof j !== "object") {{
            return {{ ok: false, error: "详情接口返回为空" }};
          }}
          const sc = Number(j.status_code);
          if ([8, 2154, 10000, 3002060, 2096].includes(sc)) {{
            return {{ ok: false, risk: true, error: "抖音风控或登录态异常 (code=" + sc + " " + (j.status_msg || "") + ")" }};
          }}
          if (j.filter_detail && j.filter_detail.filter_reason) {{
            return {{ ok: false, deleted: true, error: "原作品已失效或设为私密（" + j.filter_detail.filter_reason + "）" }};
          }}
          if (!j.aweme_detail) {{
            if ([2, 10200, 2053].includes(sc) || (sc !== 8 && j.status_msg)) {{
              return {{ ok: false, deleted: true, error: "原作品已删除或设为私密 (code=" + sc + ")" }};
            }}
            return {{ ok: false, error: "作品详情为空" }};
          }}
          return {{ ok: true, detail: j.aweme_detail }};
        }})()
        """
        raw = None
        try:
            raw = self.eval_js(js, timeout=min(timeout, 3.0))
        except Exception:
            raw = None
        if isinstance(raw, dict):
            if raw.get("ok") and isinstance(raw.get("detail"), dict):
                return _normalize_aweme_item(raw["detail"])
            if raw.get("deleted") or raw.get("risk"):
                return {
                    "video_id": vid,
                    "deleted": bool(raw.get("deleted")),
                    "risk": bool(raw.get("risk")),
                    "error": str(raw.get("error") or ""),
                }
        # Manual fetch() often returns empty body without a_bogus; load real video page in a temporary tab
        tab_res = self.fetch_detail_via_tab(vid, timeout=max(12.0, min(timeout, 15.0)))
        if tab_res is not None:
            return tab_res
        if isinstance(raw, dict):
            return {
                "video_id": vid,
                "deleted": bool(raw.get("deleted")),
                "risk": bool(raw.get("risk")),
                "error": str(raw.get("error") or ""),
            }
        return None

    def _parse_detail_payload(self, vid: str, j: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(j, dict):
            return None
        sc = _to_int(j.get("status_code"), 0)
        if isinstance(j.get("aweme_detail"), dict):
            return _normalize_aweme_item(j["aweme_detail"])
        fd = j.get("filter_detail")
        if isinstance(fd, dict) and fd.get("filter_reason"):
            return {"video_id": vid, "deleted": True, "risk": False, "error": f"原作品已失效或设为私密（{fd.get('filter_reason')}）"}
        if sc in (8, 2154, 10000, 3002060, 2096):
            return {"video_id": vid, "deleted": False, "risk": True, "error": f"抖音风控或登录态异常 (code={sc})"}
        if sc in (2, 10200, 2053):
            return {"video_id": vid, "deleted": True, "risk": False, "error": f"原作品已删除或设为私密 (code={sc})"}
        return None

    def fetch_detail_via_tab(self, video_id: str, timeout: float = 11.0, page_base_url: str = "") -> Optional[Dict[str, Any]]:
        """Open a temporary CDP tab so Douyin's own JS signs /aweme/detail/, capture via CDP Network + JS hook, then close the tab."""
        vid = str(video_id or "").strip()
        if not vid or ws_connect is None:
            return None
        with self._lock:
            port = self._port
            if not self._is_proc_alive() or not port:
                return None
        target_url = f"{page_base_url.rstrip('/')}/video/{vid}" if page_base_url else f"https://www.douyin.com/video/{vid}"
        tab_id = ""
        ws_url = ""
        locked = False
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT")
            with _LOCAL_OPENER.open(req, timeout=4.0) as resp:
                info = json.loads(resp.read().decode("utf-8", errors="replace"))
            tab_id = str(info.get("id") or "")
            ws_url = str(info.get("webSocketDebuggerUrl") or "")
            if not ws_url:
                return None
            locked = self._cdp_lock.acquire(timeout=4.0)
            if not locked:
                self._log_diag(f"fetch_detail_via_tab lock busy vid={vid}")
                return {"video_id": vid, "deleted": False, "risk": False, "error": "本地抖音引擎正忙（可能正在执行批量清理），请稍后重试"}
            detail_req_ids: List[str] = []
            finished_req_ids: set = set()
            checked_req_ids: set = set()
            with _open_ws(ws_url, open_timeout=4.0, close_timeout=2.0, max_size=16 * 1024 * 1024) as ws:
                def _handle_event(msg: Dict[str, Any]) -> None:
                    meth = msg.get("method")
                    params = msg.get("params") or {}
                    if meth == "Network.responseReceived":
                        r_url = str(((params.get("response") or {}).get("url") or "")).lower()
                        rid_ev = str(params.get("requestId") or "")
                        if rid_ev and "/aweme/v1/web/aweme/detail" in r_url and rid_ev not in detail_req_ids:
                            detail_req_ids.append(rid_ev)
                    elif meth == "Network.loadingFinished":
                        rid_ev = str(params.get("requestId") or "")
                        if rid_ev:
                            finished_req_ids.add(rid_ev)

                def _call(method: str, params: Optional[Dict[str, Any]] = None, wait_s: float = 3.0) -> Any:
                    self._msg_id += 1
                    rid = self._msg_id
                    ws.send(json.dumps({"id": rid, "method": method, "params": params or {}}))
                    dl = time.time() + wait_s
                    while time.time() < dl:
                        raw_m = ws.recv(timeout=max(0.25, dl - time.time()))
                        msg = json.loads(raw_m)
                        if msg.get("id") == rid:
                            return msg.get("result")
                        _handle_event(msg)
                    return None

                def _drain_events() -> None:
                    dl = time.time() + 0.08
                    while time.time() < dl:
                        try:
                            raw_m = ws.recv(timeout=0.05)
                            msg = json.loads(raw_m)
                            _handle_event(msg)
                        except Exception:
                            break

                _call("Network.enable", {"maxResourceBufferSize": 8 * 1024 * 1024}, 2.0)
                _call("Page.enable", {}, 2.5)
                _call("Page.addScriptToEvaluateOnNewDocument", {"source": _DOUYIN_HARVEST_JS}, 2.5)
                _call("Page.navigate", {"url": target_url}, 5.0)
                deadline = time.time() + max(4.0, timeout)
                while time.time() < deadline:
                    time.sleep(0.25)
                    _drain_events()
                    # 1. Direct CDP Network response capture (wait for loadingFinished before getResponseBody)
                    for req_id_cap in list(detail_req_ids):
                        if req_id_cap in checked_req_ids:
                            continue
                        if req_id_cap not in finished_req_ids and (deadline - time.time()) > 1.2:
                            continue
                        body_res = _call("Network.getResponseBody", {"requestId": req_id_cap}, 2.0)
                        if isinstance(body_res, dict) and body_res.get("body"):
                            checked_req_ids.add(req_id_cap)
                            raw_body = body_res["body"]
                            if body_res.get("base64Encoded"):
                                try:
                                    raw_body = base64.b64decode(raw_body).decode("utf-8", errors="replace")
                                except Exception:
                                    raw_body = ""
                            if raw_body:
                                try:
                                    j_net = json.loads(raw_body)
                                except Exception:
                                    j_net = None
                                parsed_net = self._parse_detail_payload(vid, j_net)
                                if parsed_net is not None:
                                    self._log_diag(f"fetch_detail_via_tab ok(network) vid={vid}")
                                    return parsed_net
                        elif req_id_cap in finished_req_ids:
                            checked_req_ids.add(req_id_cap)
                    # 2. JS hook capture fallback
                    ev = _call(
                        "Runtime.evaluate",
                        {
                            "expression": "window.__ddCapturedDetail || null",
                            "returnByValue": True,
                        },
                        2.0,
                    )
                    val = ((ev or {}).get("result") or {}).get("value") if isinstance(ev, dict) else None
                    if isinstance(val, dict):
                        if val.get("ok") and isinstance(val.get("detail"), dict):
                            norm = _normalize_aweme_item(val["detail"])
                            if norm:
                                self._log_diag(f"fetch_detail_via_tab ok(hook) vid={vid}")
                                return norm
                        if val.get("deleted") or val.get("risk"):
                            return {
                                "video_id": vid,
                                "deleted": bool(val.get("deleted")),
                                "risk": bool(val.get("risk")),
                                "error": str(val.get("error") or ""),
                            }
                # 3. Last-resort DOM/SSR fallback: <video> src or RENDER_DATA
                dom_ev = _call(
                    "Runtime.evaluate",
                    {
                        "expression": """(() => {
                          const v = document.querySelector('video');
                          const src = v ? String(v.currentSrc || v.src || '') : '';
                          if (src && src.startsWith('http')) return { kind: 'video', src, poster: String(v.poster || '') };
                          const srcEl = document.querySelector('video source');
                          const s2 = srcEl ? String(srcEl.src || '') : '';
                          if (s2 && s2.startsWith('http')) return { kind: 'video', src: s2, poster: v ? String(v.poster || '') : '' };
                          const rd = document.getElementById('RENDER_DATA');
                          if (rd && rd.textContent) {
                            try {
                              const decoded = decodeURIComponent(rd.textContent);
                              return { kind: 'render_data', text: decoded.slice(0, 500000) };
                            } catch {}
                          }
                          return null;
                        })()""",
                        "returnByValue": True,
                    },
                    2.5,
                )
                dval = ((dom_ev or {}).get("result") or {}).get("value") if isinstance(dom_ev, dict) else None
                if isinstance(dval, dict) and dval.get("kind") == "video" and dval.get("src"):
                    self._log_diag(f"fetch_detail_via_tab ok(dom) vid={vid}")
                    return {
                        "video_id": vid,
                        "aweme_type": 4,
                        "kind": "video",
                        "url": target_url,
                        "title": "",
                        "author": "",
                        "author_id": "",
                        "cover_url": str(dval.get("poster") or ""),
                        "cover_urls": [str(dval["poster"])] if dval.get("poster") else [],
                        "video_candidates": [{"format_id": "dy_dom", "height": 720, "url": str(dval["src"])}],
                        "image_urls": [],
                        "image_url_groups": [],
                        "audio_url": "",
                        "duration": 0,
                        "digg_count": 0,
                        "create_time": 0,
                    }
                if isinstance(dval, dict) and dval.get("kind") == "render_data" and dval.get("text"):
                    m_url = re.search(r'"playAddr"\s*:\s*\[\s*\{\s*"src"\s*:\s*"(https?:[^"]+)"', dval["text"])
                    if m_url:
                        raw_u = m_url.group(1).replace("\\u002F", "/").replace("\\u0026", "&")
                        if raw_u.startswith("//"):
                            raw_u = "https:" + raw_u
                        self._log_diag(f"fetch_detail_via_tab ok(render_data) vid={vid}")
                        return {
                            "video_id": vid,
                            "aweme_type": 4,
                            "kind": "video",
                            "url": target_url,
                            "title": "",
                            "author": "",
                            "author_id": "",
                            "cover_url": "",
                            "cover_urls": [],
                            "video_candidates": [{"format_id": "dy_ssr", "height": 720, "url": raw_u}],
                            "image_urls": [],
                            "image_url_groups": [],
                            "audio_url": "",
                            "duration": 0,
                            "digg_count": 0,
                            "create_time": 0,
                        }
                self._log_diag(f"fetch_detail_via_tab timeout vid={vid}")
        except Exception as e:
            self._log_diag(f"fetch_detail_via_tab err vid={vid}: {e}")
        finally:
            if locked:
                try:
                    self._cdp_lock.release()
                except Exception:
                    pass
            if tab_id:
                try:
                    with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}/json/close/{tab_id}", timeout=2.0):
                        pass
                except Exception:
                    pass
        return None

    def cleanup_action(self, video_id: str, aweme_type: int, do_uncollect: bool, do_unlike: bool) -> Dict[str, Any]:
        js = f"""
        (async () => {{
          {_DOUYIN_COMMON_JS}
          const postRetry = async (url, body, kind) => {{
            const tplH = (kind && window.__ddTemplates && window.__ddTemplates[kind] && window.__ddTemplates[kind].headers) || {{}};
            const sendOnce = async (forceCsrf) => {{
              const tok = await __ddGetCsrf(url, forceCsrf);
              const hdrs = {{
                "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
                "accept": "application/json, text/plain, */*",
                ...(window.__ddExtraHeaders || {{}}),
                ...tplH,
              }};
              if (tok) hdrs["x-secsdk-csrf-token"] = tok;
              const r = await fetch(url, {{ method: "POST", credentials: "include", headers: hdrs, body }});
              const txt = await r.text();
              let j = null;
              try {{ j = __ddParseBig(txt); }} catch {{}}
              return {{ status: r.status, ok: r.ok, json: j, text: txt }};
            }};
            let res = await sendOnce(false);
            const sc = res.json ? Number(res.json.status_code) : NaN;
            if (res.status === 403 || sc === 8) {{
              await new Promise((r) => setTimeout(r, 700));
              res = await sendOnce(true);
            }}
            return res;
          }};
          const isRisk = (res) => {{
            if (res.status === 403 || res.status === 429) return "HTTP " + res.status + " 风控/限流";
            if (res.json) {{
              const sc = Number(res.json.status_code);
              if (sc === 8) return "抖音登录态失效或令牌过期 (code=8 " + (res.json.status_msg || "用户未登录") + ")";
              if ([2154, 10000, 3002060, 2096].includes(sc)) return "抖音风控异常 (code=" + sc + ")";
              if (res.json.verify_data || res.json.vc_type) return "触发抖音安全验证";
            }}
            return "";
          }};
          let didUncollect = false, didUnlike = false;
          const errors = [];
          if ({json.dumps(bool(do_uncollect))}) {{
            const url = __ddBuildUrl("/aweme/v1/web/aweme/collect/", {{}}, "action_collect");
            const body = new URLSearchParams({{ aweme_id: {json.dumps(str(video_id))}, aweme_type: {json.dumps(str(aweme_type or 0))}, action: "0" }}).toString();
            const res = await postRetry(url, body, "action_collect");
            const risk = isRisk(res);
            if (risk) return {{ ok: false, paused: true, didUncollect, didUnlike, error: risk }};
            if (res.ok && res.json && Number(res.json.status_code) === 0) didUncollect = true;
            else errors.push("取消收藏失败(" + res.status + ")");
          }}
          if ({json.dumps(bool(do_unlike))}) {{
            if ({json.dumps(bool(do_uncollect))}) await new Promise((r) => setTimeout(r, 650 + Math.floor(Math.random() * 450)));
            const url = __ddBuildUrl("/aweme/v1/web/commit/item/digg/", {{}}, "action_digg");
            const body = new URLSearchParams({{ aweme_id: {json.dumps(str(video_id))}, item_type: "0", type: "0" }}).toString();
            const res = await postRetry(url, body, "action_digg");
            const risk = isRisk(res);
            if (risk) return {{ ok: false, paused: true, didUncollect, didUnlike, error: risk }};
            if (res.ok && res.json && Number(res.json.status_code) === 0) didUnlike = true;
            else errors.push("取消点赞失败(" + res.status + ")");
          }}
          const fullyOk = (!{json.dumps(bool(do_uncollect))} || didUncollect) && (!{json.dumps(bool(do_unlike))} || didUnlike);
          return {{ ok: fullyOk, paused: false, didUncollect, didUnlike, error: errors.join("；") }};
        }})()
        """
        res = self.eval_js(js, timeout=22.0)
        return res if isinstance(res, dict) else {"ok": False, "paused": False, "error": "本地窗口无响应"}

    def verify_cleaned_state(self, video_id: str, timeout: float = 10.0) -> Dict[str, Any]:
        vid = str(video_id or "").strip()
        if not vid:
            return {"ok": False, "error": "缺少作品 ID"}
        js = f"""
        (async () => {{
          {_DOUYIN_COMMON_JS}
          const url = __ddBuildUrl("/aweme/v1/web/aweme/detail/", {{ aweme_id: {json.dumps(vid)} }}, "detail");
          const r = await fetch(url, {{ credentials: "include" }});
          const txt = await r.text();
          let j = null;
          try {{ j = __ddParseBig(txt); }} catch {{}}
          if (r.status === 403 || r.status === 429) {{
            return {{ ok: false, risk: true, error: "HTTP " + r.status + " 限流/风控" }};
          }}
          if (!j || typeof j !== "object") return {{ ok: false, error: "接口返回为空" }};
          const sc = Number(j.status_code);
          if ([8, 2154, 10000, 3002060, 2096].includes(sc)) {{
            return {{ ok: false, risk: true, error: "抖音登录态异常 (code=" + sc + ")" }};
          }}
          if (j.filter_detail && j.filter_detail.filter_reason) {{
            return {{ ok: true, deleted: true, user_digged: 0, collect_stat: 0, title: "" }};
          }}
          if (!j.aweme_detail) {{
            if ([2, 10200, 2053].includes(sc)) {{
              return {{ ok: true, deleted: true, user_digged: 0, collect_stat: 0, title: "" }};
            }}
            return {{ ok: false, error: "详情为空" }};
          }}
          const d = j.aweme_detail;
          return {{
            ok: true,
            deleted: false,
            user_digged: Number(d.user_digged || 0),
            collect_stat: Number(d.collect_stat || 0),
            title: String(d.desc || "").slice(0, 60),
          }};
        }})()
        """
        res = self.eval_js(js, timeout=timeout)
        return res if isinstance(res, dict) else {"ok": False, "error": "本地窗口无响应"}

    def list_collects_folders(self) -> List[Dict[str, Any]]:
        js = f"""
        (async () => {{
          {_DOUYIN_COMMON_JS}
          const out = [];
          let cursor = 0;
          for (let i = 0; i < 15; i++) {{
            const url = __ddBuildUrl("/aweme/v1/web/collects/list/", {{ cursor, count: 50 }}, "collects_folders");
            const r = await fetch(url, {{ credentials: "include" }});
            const j = __ddParseBig(await r.text());
            if (!j || Number(j.status_code) !== 0) break;
            const list = j.collects_list || [];
            for (const f of list) {{
              out.push({{
                collects_id: String(f.collects_id_str || f.collects_id || ""),
                name: String(f.collects_name || "未命名收藏夹"),
                total: Number(f.total_number || 0),
              }});
            }}
            if (!j.has_more || !list.length) break;
            cursor = j.cursor ?? cursor + list.length;
          }}
          return out;
        }})()
        """
        res = self.eval_js(js, timeout=18.0)
        return res if isinstance(res, list) else []

    def create_collects_folder(self, name: str) -> Dict[str, Any]:
        """Reuse existing Douyin collection folder with the same name, or create a new one via logged-in CDP session."""
        clean_name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", str(name or "")).strip()[:16]
        if not clean_name:
            clean_name = "整理归档"

        # 1) Reuse existing folder if same name already exists
        existing = self.list_collects_folders()
        for f in existing:
            if str(f.get("name") or "").strip() == clean_name and f.get("collects_id"):
                return {"ok": True, "collects_id": str(f["collects_id"]), "name": clean_name, "created": False}

        # 2) Create new folder via Douyin web API with CSRF retry
        js = f"""
        (async () => {{
          {_DOUYIN_COMMON_JS}
          const tplH = (window.__ddTemplates && window.__ddTemplates["action_collects_create"] && window.__ddTemplates["action_collects_create"].headers) || {{}};
          const sendOnce = async (forceCsrf) => {{
            const url = __ddBuildUrl("/aweme/v1/web/collects/create/", {{}}, "action_collects_create");
            const tok = await __ddGetCsrf(url, forceCsrf);
            const hdrs = {{
              "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
              "accept": "application/json, text/plain, */*",
              ...(window.__ddExtraHeaders || {{}}),
              ...tplH,
            }};
            if (tok) hdrs["x-secsdk-csrf-token"] = tok;
            const body = new URLSearchParams({{ collects_name: {json.dumps(clean_name)} }}).toString();
            const r = await fetch(url, {{ method: "POST", credentials: "include", headers: hdrs, body }});
            const txt = await r.text();
            let j = null;
            try {{ j = __ddParseBig(txt); }} catch {{}}
            return {{ status: r.status, ok: r.ok, json: j, text: txt }};
          }};
          let res = await sendOnce(false);
          if ((res.status === 403) || (res.json && Number(res.json.status_code) === 8)) {{
            res = await sendOnce(true);
          }}
          if (res.status === 403 || res.status === 429) {{
            return {{ ok: false, paused: true, error: "HTTP " + res.status + " 风控/限流" }};
          }}
          const j = res.json || null;
          if (j) {{
            const sc = Number(j.status_code);
            if ([8, 2154, 10000, 3002060, 2096].includes(sc)) {{
              return {{ ok: false, paused: true, error: "抖音登录态失效或触发风控 (code=" + sc + ")" }};
            }}
            if (sc === 0) {{
              const cid = String(
                j.collects_id_str || j.collects_id ||
                (j.collects_info && (j.collects_info.collects_id_str || j.collects_info.collects_id)) ||
                ""
              );
              return {{ ok: true, collects_id: cid, name: {json.dumps(clean_name)}, created: true }};
            }}
            return {{ ok: false, paused: false, error: "创建收藏夹失败 (code=" + sc + " " + (j.status_msg || "") + ")" }};
          }}
          return {{ ok: false, paused: false, error: "创建收藏夹接口返回为空 (" + res.status + ")" }};
        }})()
        """
        res = self.eval_js(js, timeout=20.0)
        if not isinstance(res, dict):
            return {"ok": False, "paused": False, "error": "本地窗口无响应"}
        if res.get("ok") and not res.get("collects_id"):
            # Re-fetch folders to pick up the newly created collects_id
            for f in self.list_collects_folders():
                if str(f.get("name") or "").strip() == clean_name and f.get("collects_id"):
                    res["collects_id"] = str(f["collects_id"])
                    break
        if res.get("ok") and not res.get("collects_id"):
            return {"ok": False, "paused": False, "error": "已提交创建但未查到收藏夹 ID，请稍后刷新重试"}
        return res

    def add_video_to_collects_folder(self, video_id: str, aweme_type: int, collects_id: str) -> Dict[str, Any]:
        """Collect a video (without touching likes) and add/move it into a specific Douyin collection folder."""
        vid = str(video_id or "").strip()
        cid = str(collects_id or "").strip()
        if not vid or not cid:
            return {"ok": False, "paused": False, "error": "缺少作品 ID 或收藏夹 ID"}
        js = f"""
        (async () => {{
          {_DOUYIN_COMMON_JS}
          const postRetry = async (url, body, kind) => {{
            const tplH = (kind && window.__ddTemplates && window.__ddTemplates[kind] && window.__ddTemplates[kind].headers) || {{}};
            const sendOnce = async (forceCsrf) => {{
              const tok = await __ddGetCsrf(url, forceCsrf);
              const hdrs = {{
                "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
                "accept": "application/json, text/plain, */*",
                ...(window.__ddExtraHeaders || {{}}),
                ...tplH,
              }};
              if (tok) hdrs["x-secsdk-csrf-token"] = tok;
              const r = await fetch(url, {{ method: "POST", credentials: "include", headers: hdrs, body }});
              const txt = await r.text();
              let j = null;
              try {{ j = __ddParseBig(txt); }} catch {{}}
              return {{ status: r.status, ok: r.ok, json: j, text: txt }};
            }};
            let res = await sendOnce(false);
            if ((res.status === 403) || (res.json && Number(res.json.status_code) === 8)) {{
              res = await sendOnce(true);
            }}
            return res;
          }};
          const isRisk = (res) => {{
            if (res.status === 403 || res.status === 429) return "HTTP " + res.status + " 风控/限流";
            if (res.json) {{
              const sc = Number(res.json.status_code);
              if (sc === 8) return "抖音登录态失效或令牌过期 (code=8)";
              if ([2154, 10000, 3002060, 2096].includes(sc)) return "抖音风控异常 (code=" + sc + ")";
              if (res.json.verify_data || res.json.vc_type) return "触发抖音安全验证";
            }}
            return "";
          }};

          // Step 1: Ensure item is collected (does NOT touch likes/digg)
          const cUrl = __ddBuildUrl("/aweme/v1/web/aweme/collect/", {{}}, "action_collect");
          const cBody = new URLSearchParams({{
            aweme_id: {json.dumps(vid)},
            aweme_type: {json.dumps(str(aweme_type or 0))},
            action: "1",
          }}).toString();
          const cRes = await postRetry(cUrl, cBody, "action_collect");
          const cRisk = isRisk(cRes);
          if (cRisk) return {{ ok: false, paused: true, error: cRisk }};
          if (cRes.json && Number(cRes.json.status_code) !== 0) {{
            // Ignore "already collected" style messages and still try moving into folder
            const msg = String(cRes.json.status_msg || "");
            if (!/已收藏|重复|already/i.test(msg)) {{
              return {{ ok: false, paused: false, error: "收藏失败 (code=" + cRes.json.status_code + " " + msg + ")" }};
            }}
          }}

          await new Promise((r) => setTimeout(r, 350 + Math.floor(Math.random() * 250)));

          // Step 2: Add/move video into target collection folder
          const mUrl = __ddBuildUrl("/aweme/v1/web/collects/video/move/", {{}}, "action_collects_move");
          const mBody = new URLSearchParams({{
            aweme_ids: {json.dumps(vid)},
            to_collects_id: {json.dumps(cid)},
            collects_id: {json.dumps(cid)},
            action: "1",
          }}).toString();
          const mRes = await postRetry(mUrl, mBody, "action_collects_move");
          const mRisk = isRisk(mRes);
          if (mRisk) return {{ ok: false, paused: true, error: mRisk }};
          if (mRes.ok && mRes.json && Number(mRes.json.status_code) === 0) {{
            return {{ ok: true, paused: false, error: "" }};
          }}
          const mCode = mRes.json ? mRes.json.status_code : mRes.status;
          const mMsg = (mRes.json && mRes.json.status_msg) ? mRes.json.status_msg : "";
          return {{ ok: false, paused: false, error: "加入收藏夹失败 (" + mCode + (mMsg ? " " + mMsg : "") + ")" }};
        }})()
        """
        res = self.eval_js(js, timeout=22.0)
        return res if isinstance(res, dict) else {"ok": False, "paused": False, "error": "本地窗口无响应"}

    def fetch_list_page(self, mode: str, collects_id: str = "", cursor: str = "0") -> Dict[str, Any]:
        is_collects = (mode == "collects")
        is_all_collects = is_collects and (not collects_id or str(collects_id) == "all")
        if is_collects:
            path = "/aweme/v1/web/aweme/listcollection/" if is_all_collects else "/aweme/v1/web/collects/video/list/"
            kind = "collects"
        else:
            path = "/aweme/v1/web/aweme/favorite/"
            kind = "favorite"
        params: Dict[str, Any] = {"count": 20}
        if is_collects:
            params["cursor"] = str(cursor or "0")
            if not is_all_collects:
                params["collects_id"] = str(collects_id)
        else:
            params["max_cursor"] = str(cursor or "0")
        js = f"""
        (async () => {{
          {_DOUYIN_COMMON_JS}
          const overrides = {json.dumps(params)};
          const kind = {json.dumps(kind)};
          if (kind === "favorite") {{
            const secUid = await __ddResolveSecUserId();
            if (secUid) overrides.sec_user_id = secUid;
          }}
          const url = __ddBuildUrl({json.dumps(path)}, overrides, kind);
          const r = await fetch(url, {{ credentials: "include" }});
          const txt = await r.text();
          let j = null;
          try {{ j = __ddParseBig(txt); }} catch {{}}
          if (r.status === 403 || r.status === 429) {{
            return {{ ok: false, paused: true, error: "HTTP " + r.status + " 风控/限流" }};
          }}
          if (!j || typeof j !== "object") return {{ ok: false, error: "列表接口返回为空 (HTTP " + r.status + " / " + (txt ? txt.length : 0) + "B)" }};
          const sc = Number(j.status_code);
          if ([8, 2154, 10000, 3002060, 2096].includes(sc)) {{
            return {{ ok: false, paused: true, error: "抖音登录态异常 (code=" + sc + " " + (j.status_msg || "") + ")" }};
          }}
          if (!Number.isNaN(sc) && sc !== 0) {{
            return {{ ok: false, error: "抖音接口返回错误 (code=" + sc + " " + (j.status_msg || "") + ")" }};
          }}
          const list = j.aweme_list || j.collects_video_list || j.aweme_infos || j.list || [];
          const nextCursor = kind === "favorite"
            ? String(j.max_cursor ?? "")
            : String(j.cursor ?? j.max_cursor ?? "");
          const hasMore = j.has_more === 1 || j.has_more === true;
          return {{ ok: true, list, has_more: hasMore, next_cursor: nextCursor }};
        }})()
        """
        raw = self.eval_js(js, timeout=20.0)
        if not isinstance(raw, dict):
            return {"ok": False, "items": [], "error": "本地窗口无响应"}
        if not raw.get("ok"):
            return raw
        items: List[Dict[str, Any]] = []
        for aw in (raw.get("list") or []):
            norm = _normalize_aweme_item(aw)
            if norm:
                items.append(norm)
        return {
            "ok": True,
            "items": items,
            "has_more": bool(raw.get("has_more")),
            "next_cursor": str(raw.get("next_cursor") or ""),
        }
