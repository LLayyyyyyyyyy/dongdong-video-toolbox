const API_BASE = "http://127.0.0.1:8765";

// Per-tab detected direct media streams: tabId -> Array<{url, kind, referer, userAgent, time}>
const tabStreams = new Map();
let helperCleanupTabId = null;

function sanitizeStreamUrl(url) {
  if (!url || !url.startsWith("http")) return null;
  if (url.startsWith(API_BASE)) return null;
  const low = url.toLowerCase();
  if (
    low.includes(".m3u8") ||
    (low.includes(".mp4") && !low.includes("range=") && !low.includes("bytestart=")) ||
    low.includes("mime_type=video_mp4") ||
    low.includes("mime_type=video%2fmp4") ||
    low.includes("douyinvod.com") ||
    low.includes("bytevod.com")
  ) {
    if (low.includes(".ts") || low.includes(".m4s") || low.includes("favicon")) return null;
    if (low.includes("doubleclick") || low.includes("googleads") || low.includes("analytics")) return null;
    return url;
  }
  return null;
}

function recordStream(tabId, streamInfo) {
  if (tabId == null || tabId < 0) return;
  const list = tabStreams.get(tabId) || [];
  if (list.some((x) => x.url === streamInfo.url)) return;
  list.unshift(streamInfo);
  if (list.length > 25) list.length = 25;
  tabStreams.set(tabId, list);
  try {
    chrome.tabs.sendMessage(tabId, { type: "STREAMS_UPDATED" }, () => {
      void chrome.runtime.lastError;
    });
  } catch {}
}

chrome.tabs.onRemoved.addListener((tabId) => {
  tabStreams.delete(tabId);
  if (helperCleanupTabId === tabId) helperCleanupTabId = null;
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.url) {
    tabStreams.delete(tabId);
  }
});

chrome.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    if (details.tabId == null || details.tabId < 0) return;
    const clean = sanitizeStreamUrl(details.url);
    if (!clean) return;
    const headers = details.requestHeaders || [];
    let referer = "";
    let userAgent = "";
    for (const h of headers) {
      const nl = (h.name || "").toLowerCase();
      if (nl === "referer") referer = h.value || "";
      if (nl === "user-agent") userAgent = h.value || "";
    }
    const kind = clean.toLowerCase().includes(".m3u8") ? "M3U8" : "MP4";
    recordStream(details.tabId, {
      url: clean,
      kind,
      referer,
      userAgent,
      time: Date.now(),
    });
  },
  { urls: ["<all_urls>"] },
  ["requestHeaders", "extraHeaders"]
);

function detectPlatform(url) {
  const u = (url || "").toLowerCase();
  if (u.includes("youtube.com") || u.includes("youtu.be")) return "youtube";
  if (u.includes("bilibili.com") || u.includes("b23.tv")) return "bilibili";
  if (u.includes("tiktok.com")) return "tiktok";
  if (u.includes("douyin.com") || u.includes("iesdouyin.com")) return "douyin";
  return null;
}

function getCookieDomains(platform) {
  if (platform === "youtube") return ["youtube.com", "google.com"];
  if (platform === "bilibili") return ["bilibili.com", "bilivideo.com"];
  if (platform === "tiktok") return ["tiktok.com"];
  if (platform === "douyin") return ["douyin.com"];
  return [];
}

async function syncCookiesForUrl(pageUrl) {
  const plat = detectPlatform(pageUrl);
  if (!plat || plat === "douyin") return;
  const domains = getCookieDomains(plat);
  if (!domains.length) return;
  try {
    const all = [];
    for (const dom of domains) {
      const got = await chrome.cookies.getAll({ domain: dom });
      if (got && got.length) all.push(...got);
    }
    if (!all.length) return;
    await fetch(`${API_BASE}/api/cookies/sync`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        platform: plat,
        cookies: all.map((c) => ({
          domain: c.domain,
          path: c.path || "/",
          secure: Boolean(c.secure),
          expirationDate: c.expirationDate || null,
          name: c.name,
          value: c.value,
          httpOnly: Boolean(c.httpOnly),
        })),
      }),
    });
  } catch {}
}

async function apiJson(path, opts = {}) {
  const res = await fetch(`${API_BASE}${path}`, opts);
  if (!res.ok) {
    let detail = `本地服务错误 (${res.status})`;
    try {
      const j = await res.json();
      if (j.detail) detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
    } catch {}
    throw new Error(detail);
  }
  return res.json();
}

function waitForTabLoad(tabId, timeoutMs = 15000) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (ok) => {
      if (done) return;
      done = true;
      chrome.tabs.onUpdated.removeListener(onUpd);
      clearTimeout(timer);
      resolve(ok);
    };
    const onUpd = (id, info) => {
      if (id === tabId && info.status === "complete") {
        setTimeout(() => finish(true), 1200);
      }
    };
    const timer = setTimeout(() => finish(false), timeoutMs);
    chrome.tabs.onUpdated.addListener(onUpd);
  });
}

async function runTabClickCleanup({ videoId, url, doUncollect, doUnlike }) {
  const targetUrl = url && url.includes("douyin.com") ? url : `https://www.douyin.com/video/${videoId}`;
  try {
    let tab = null;
    if (helperCleanupTabId != null) {
      try {
        tab = await chrome.tabs.get(helperCleanupTabId);
      } catch {
        helperCleanupTabId = null;
      }
    }
    if (!tab) {
      tab = await chrome.tabs.create({ url: targetUrl, active: false });
      helperCleanupTabId = tab.id;
    } else {
      await chrome.tabs.update(tab.id, { url: targetUrl });
    }

    const loaded = await waitForTabLoad(tab.id, 15000);
    if (!loaded) {
      return { ok: false, paused: false, error: "辅助标签页打开超时" };
    }

    const [res] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      args: [Boolean(doUncollect), Boolean(doUnlike)],
      func: async (wantUncollect, wantUnlike) => {
        const txt = document.body?.innerText || "";
        if (
          document.querySelector("#captcha-verify, .captcha_verify_container, [id*='verify_check']") ||
          /滑块验证|安全验证|请完成验证/.test(txt)
        ) {
          return { ok: false, paused: true, error: "辅助页检测到验证码，已暂停自动清理" };
        }
        if (/登录后查看|立即登录/.test(txt) && document.querySelector("form input[type='tel']")) {
          return { ok: false, paused: true, error: "抖音登录态失效，已暂停自动清理" };
        }

        const isActiveIcon = (el) => {
          if (!el) return false;
          const html = el.outerHTML || "";
          const aria = el.getAttribute("aria-pressed") || el.getAttribute("data-active") || "";
          if (aria === "true") return true;
          const svg = el.querySelector("svg, path");
          if (svg) {
            const st = getComputedStyle(svg);
            const fill = (svg.getAttribute("fill") || st.fill || "").toLowerCase();
            if (fill.includes("254, 44, 85") || fill.includes("fe2c55") || fill.includes("250, 204, 21") || fill.includes("ffb")) {
              return true;
            }
          }
          return /active|collected|liked|is-active/i.test(html);
        };

        let didUncollect = false;
        let didUnlike = false;
        const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

        if (wantUncollect) {
          const cBtn =
            document.querySelector('[data-e2e="video-player-collect"]') ||
            document.querySelector('[data-e2e*="collect"]');
          if (cBtn && isActiveIcon(cBtn)) {
            cBtn.click();
            didUncollect = true;
            await sleep(700);
          } else if (cBtn) {
            // Already uncollected on page
            didUncollect = true;
          }
        }

        if (wantUnlike) {
          const dBtn =
            document.querySelector('[data-e2e="video-player-digg"]') ||
            document.querySelector('[data-e2e*="digg"]');
          if (dBtn && isActiveIcon(dBtn)) {
            dBtn.click();
            didUnlike = true;
            await sleep(600);
          } else if (dBtn) {
            didUnlike = true;
          }
        }

        return {
          ok: (!wantUncollect || didUncollect) && (!wantUnlike || didUnlike),
          paused: false,
          didUncollect,
          didUnlike,
          error: !didUncollect && !didUnlike ? "未在页面找到可点击的收藏或红心按钮" : "",
        };
      },
    });
    return res?.result || { ok: false, error: "辅助脚本未返回结果" };
  } catch (e) {
    return { ok: false, error: e.message || "辅助点击清理失败" };
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    try {
      switch (msg.type) {
        case "PING_EXTENSION": {
          const u = encodeURIComponent(msg.pageUrl || "");
          const data = await apiJson(`/api/extension/ping?page_url=${u}`, { method: "POST" });
          sendResponse({ ok: true, data });
          break;
        }
        case "CHECK_SERVER": {
          const data = await apiJson("/api/health");
          sendResponse({ ok: true, data });
          break;
        }
        case "GET_TAB_STREAMS": {
          const tid = msg.tabId ?? sender?.tab?.id;
          sendResponse({ ok: true, streams: tid != null ? tabStreams.get(tid) || [] : [] });
          break;
        }
        case "PARSE_VIDEO": {
          await syncCookiesForUrl(msg.pageUrl || msg.url);
          const data = await apiJson("/api/parse", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              url: msg.url,
              cookie_platform: detectPlatform(msg.pageUrl || msg.url),
              headers: msg.headers || null,
            }),
          });
          sendResponse({ ok: true, data });
          break;
        }
        case "DOWNLOAD_VIDEO": {
          await syncCookiesForUrl(msg.pageUrl || (msg.urls && msg.urls[0]) || "");
          const data = await apiJson("/api/download", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              urls: msg.urls,
              quality: msg.quality || "best",
              format_id: msg.format_id || null,
              cookie_platform: detectPlatform(msg.pageUrl || (msg.urls && msg.urls[0]) || ""),
              headers: msg.headers || null,
              title_hint: msg.title_hint || null,
              list_name: msg.list_name || "",
              collects_id: msg.collects_id || "",
              uncollect_after: Boolean(msg.uncollect_after),
              unlike_after: Boolean(msg.unlike_after),
            }),
          });
          sendResponse({ ok: true, data });
          break;
        }
        case "BATCH_ITEMS": {
          await syncCookiesForUrl(msg.pageUrl || "");
          const data = await apiJson("/api/batch", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              items: msg.items || [],
              quality: msg.quality || "best",
              list_name: msg.list_name || "",
              collects_id: msg.collects_id || "",
              cookie_platform: detectPlatform(msg.pageUrl || ""),
              headers: msg.headers || null,
              uncollect_after: Boolean(msg.uncollect_after),
              unlike_after: Boolean(msg.unlike_after),
            }),
          });
          sendResponse({ ok: true, data });
          break;
        }
        case "SYNC_TRIAGE_ITEMS": {
          const data = await apiJson("/api/triage/import", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              items: msg.items || [],
              folders: msg.folders || null,
              sync_state: msg.sync_state || null,
              page_url: msg.pageUrl || "",
            }),
          });
          sendResponse({ ok: true, data });
          break;
        }
        case "GET_TRIAGE_SYNC_STATE": {
          const b = encodeURIComponent(msg.bucketKey || "");
          const data = await apiJson(`/api/triage/sync-state?bucket_key=${b}`);
          sendResponse({ ok: true, data });
          break;
        }
        case "RESET_TRIAGE_SYNC": {
          const b = encodeURIComponent(msg.bucketKey || "");
          const data = await apiJson(`/api/triage/sync-state/reset?bucket_key=${b}`, { method: "POST" });
          sendResponse({ ok: true, data });
          break;
        }
        case "POLL_BRIDGE": {
          const u = encodeURIComponent(msg.pageUrl || "");
          const data = await apiJson(`/api/bridge/poll?page_url=${u}`);
          sendResponse({ ok: true, data });
          break;
        }
        case "SUBMIT_BRIDGE_DETAIL": {
          const rid = encodeURIComponent(msg.reqId || "");
          const data = await apiJson(`/api/bridge/detail/${rid}`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(msg.detail || {}),
          });
          sendResponse({ ok: true, data });
          break;
        }
        case "TAB_CLICK_CLEANUP": {
          const r = await runTabClickCleanup(msg);
          sendResponse(r);
          break;
        }
        case "GET_CLEANUP_PENDING": {
          const data = await apiJson("/api/cleanup/pending?platform=douyin&limit=1");
          sendResponse({ ok: true, data });
          break;
        }
        case "REPORT_CLEANUP": {
          const data = await apiJson(`/api/cleanup/${msg.id}/report`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              status: msg.status,
              did_uncollect: Boolean(msg.did_uncollect),
              did_unlike: Boolean(msg.did_unlike),
              error: msg.error || "",
            }),
          });
          sendResponse({ ok: true, data });
          break;
        }
        case "GET_CLEANUP_STATUS": {
          const data = await apiJson("/api/cleanup/status");
          sendResponse({ ok: true, data });
          break;
        }
        case "PAUSE_CLEANUP": {
          const data = await apiJson("/api/cleanup/pause", { method: "POST" });
          sendResponse({ ok: true, data });
          break;
        }
        case "RESUME_CLEANUP": {
          const data = await apiJson("/api/cleanup/resume", { method: "POST" });
          sendResponse({ ok: true, data });
          break;
        }
        case "OPEN_DASHBOARD": {
          chrome.tabs.create({ url: API_BASE });
          sendResponse({ ok: true });
          break;
        }
        case "OPEN_STUDY_INDEX": {
          await apiJson("/api/study-index/open", { method: "POST" });
          sendResponse({ ok: true });
          break;
        }
        default:
          sendResponse({ ok: false, error: "未知指令" });
      }
    } catch (err) {
      sendResponse({
        ok: false,
        error: err.message && err.message.includes("Failed to fetch")
          ? "未连接本地客户端（请先打开桌面上的「东东视频下载工具箱」）"
          : err.message || "请求失败",
      });
    }
  })();
  return true;
});

async function sendBackgroundHeartbeat() {
  try {
    await apiJson("/api/extension/ping?page_url=service_worker", { method: "POST" });
  } catch {}
}

sendBackgroundHeartbeat();
setInterval(sendBackgroundHeartbeat, 15000);
chrome.runtime.onStartup.addListener(sendBackgroundHeartbeat);
chrome.runtime.onInstalled.addListener(sendBackgroundHeartbeat);
