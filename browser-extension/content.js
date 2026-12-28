(() => {
  if (window.top !== window) return;
  if (document.getElementById("udl-floating-host")) return;

  const VIDEO_SITE_RE = /(youtube\.com|youtu\.be|douyin\.com|iesdouyin\.com|tiktok\.com|bilibili\.com|b23\.tv)/i;
  const IS_DOUYIN = location.hostname.toLowerCase().includes("douyin.com");

  let root = null;
  let shadow = null;
  let panelOpen = false;
  let detectedStreams = [];
  let lastParsedUrl = "";
  let autoScrollTimer = null;
  let noGrowthTicks = 0;
  let lastTrackState = { count: 0, height: 0, top: 0 };

  // Bucketed isolation: bucketKey -> { label, collectsId, itemsMap: Map<id, item>, hasMore, apiTotal, apiCaptured }
  const buckets = new Map();
  // collects_id_str -> { id, name, total }
  const collectsFolders = new Map();
  let activeCollectsId = "";
  let domActiveFolder = { name: "", total: 0 };
  let lastScannedSidebarFolders = [];
  let manualSelectedFolder = { id: "", name: "", total: 0, source: "" };
  let activePostSecUid = "";

  // Manual subset picker state
  let pickerOpen = false;
  let pickerCustomMode = false;
  const selectedIds = new Set();

  // Confirmation overlay callback
  let pendingConfirmAction = null;
  let batchSubmitting = false;
  let triageCollecting = false;
  let triageSyncBusy = false;
  let triageStreamBuffer = [];
  let triageFoldersBuffer = null;
  let triageSyncCursor = "0";
  let triageSyncHasMore = true;
  let triageSyncTotalHint = 0;
  let triageSyncFetchedCount = 0;
  let triageActiveBucket = null;
  let quarkLayerHost = null;
  let quarkLayerShadow = null;

  // Safe Douyin cleanup & live detail bridge polling state
  let cleanupBusy = false;
  let cleanupTimer = null;
  let cmdSeq = 0;
  const cmdWaiters = new Map();

  function sendHookCmd(cmd, payload = {}, timeoutMs = 45000) {
    return new Promise((resolve) => {
      const reqId = `udl_${++cmdSeq}_${Date.now()}`;
      const timer = setTimeout(() => {
        cmdWaiters.delete(reqId);
        resolve({ ok: false, error: "页面接口响应超时" });
      }, timeoutMs);
      cmdWaiters.set(reqId, (data) => {
        clearTimeout(timer);
        resolve(data);
      });
      window.postMessage({ __udl_cmd: true, cmd, reqId, payload }, "*");
    });
  }

  function getBucket(key, label = "", collectsId = "") {
    if (!buckets.has(key)) {
      buckets.set(key, {
        key,
        label: label || key,
        collectsId: collectsId || "",
        itemsMap: new Map(),
        hasMore: true,
        apiTotal: 0,
        apiCaptured: false,
      });
    }
    const b = buckets.get(key);
    if (label) b.label = label;
    if (collectsId) b.collectsId = collectsId;
    return b;
  }

  function extractRichAwemeItem(raw) {
    if (!raw || typeof raw !== "object") return null;
    const id = String(raw.aweme_id || raw.awemeId || "");
    if (!id) return null;

    const title = String(raw.desc || "").trim() || `douyin_${id}`;
    const au = raw.author || {};
    const author = String(au.nickname || "未知作者").trim() || "未知作者";
    const pickId = (v) => {
      const s = String(v || "").trim();
      return s && s !== "0" && s !== "null" && s !== "undefined" ? s : "";
    };
    const author_id =
      pickId(au.unique_id) ||
      pickId(au.short_id) ||
      pickId(au.uid) ||
      (au.sec_uid ? String(au.sec_uid).slice(0, 12) : "");
    const rawImages = Array.isArray(raw.images) ? raw.images : [];
    const isNote = rawImages.length > 0;
    const awemeType = Number(raw.aweme_type ?? (isNote ? 68 : 0));

    const image_urls = [];
    const live_video_urls = [];
    if (isNote) {
      for (const img of rawImages) {
        const urls = img?.url_list || img?.download_url_list || [];
        if (urls.length) {
          const picked = urls.find((u) => /\.(jpe?g|png)/i.test(u)) || urls[0];
          image_urls.push(picked);
        }
        const lv = img?.video?.play_addr?.url_list || [];
        if (lv.length) live_video_urls.push(lv[0]);
      }
    }

    const musicUrls = raw.music?.play_url?.url_list || [];
    const audio_url = musicUrls.length ? musicUrls[0] : null;

    const video_candidates = [];
    const seenHeights = new Set();
    if (!isNote) {
      const bitRates = Array.isArray(raw.video?.bit_rate) ? raw.video.bit_rate : [];
      for (const br of bitRates) {
        if (br?.is_bytevc2 || String(br?.gear_name || "").toLowerCase().includes("bytevc2")) continue;
        const pa = br?.play_addr || {};
        const urls = pa.url_list || [];
        const h = Number(pa.height || 720);
        if (urls.length && !seenHeights.has(h)) {
          seenHeights.add(h);
          video_candidates.push({
            format_id: `dy_${h}`,
            height: h,
            url: String(urls[0]).replace("playwm", "play"),
          });
        }
      }
      const fallbackUrls = raw.video?.play_addr?.url_list || [];
      if (!video_candidates.length && fallbackUrls.length) {
        video_candidates.push({
          format_id: "dy_best",
          height: Number(raw.video?.height || 720),
          url: String(fallbackUrls[0]).replace("playwm", "play"),
        });
      }
      video_candidates.sort((a, b) => b.height - a.height);
    }

    const coverList = raw.video?.cover?.url_list || raw.video?.origin_cover?.url_list || [];
    const cover_url = coverList[0] || image_urls[0] || "";
    const duration = Math.round(Number(raw.video?.duration || 0) / 1000);
    const digg_count = Number(raw.statistics?.digg_count || 0);
    const create_time = Number(raw.create_time || 0);

    return {
      url: isNote ? `https://www.douyin.com/note/${id}` : `https://www.douyin.com/video/${id}`,
      video_id: id,
      title,
      author,
      author_id,
      cover_url,
      duration,
      digg_count,
      create_time,
      kind: isNote ? "note" : "video",
      aweme_type: awemeType,
      video_candidates: video_candidates.slice(0, 4),
      image_urls,
      live_video_urls,
      audio_url,
    };
  }

  function normalizeFolderText(raw) {
    return String(raw || "")
      .replace(/[\u200B-\u200D\uFEFF]/g, "")
      .replace(/🔒|🔓/g, "")
      .replace(/\s+/g, " ")
      .trim();
  }

  function matchFolderIdByName(name) {
    if (!name) return "";
    const norm = normalizeFolderText(name);
    const cleanTarget = norm.replace(/\.{2,}$|…+$/g, "").trim();
    if (!cleanTarget) return "";
    for (const [id, info] of collectsFolders.entries()) {
      const fn = normalizeFolderText(info.name);
      if (fn === norm || fn === cleanTarget) return id;
    }
    for (const [id, info] of collectsFolders.entries()) {
      const fn = normalizeFolderText(info.name);
      if (cleanTarget.length >= 2 && (fn.startsWith(cleanTarget) || cleanTarget.startsWith(fn))) return id;
    }
    return "";
  }

  function parseBgAlpha(bgStr) {
    if (!bgStr || bgStr === "transparent") return 0;
    const m = bgStr.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
    if (!m) return 0;
    const a = typeof m[4] === "undefined" ? 1 : parseFloat(m[4]);
    const lum = (Number(m[1]) + Number(m[2]) + Number(m[3])) / 3;
    return a > 0.04 ? a * (lum > 10 ? 1 : 0.3) : 0;
  }

  function getElementRowBgScore(el) {
    let best = parseBgAlpha(getComputedStyle(el).backgroundColor);
    const children = el.children || [];
    for (let i = 0; i < Math.min(children.length, 3); i++) {
      best = Math.max(best, parseBgAlpha(getComputedStyle(children[i]).backgroundColor));
    }
    return best;
  }

  function parseSidebarRowInfo(el) {
    const lines = (el.innerText || "")
      .split(/\r?\n/)
      .map((s) => normalizeFolderText(s))
      .filter(Boolean);
    if (!lines.length) return null;
    if (lines.some((ln) => ln.replace(/^[+\s]+/, "") === "新建收藏夹")) return null;
    const name = lines[0];
    if (!name || name === "视频" || name === "音乐" || name === "合集" || name === "短剧") return null;
    let count = 0;
    for (let j = 1; j < lines.length; j++) {
      const rawNum = lines[j].replace(/[,\s]/g, "");
      if (/^\d+$/.test(rawNum)) {
        count = Number(rawNum);
        break;
      }
    }
    return { name, total: count };
  }

  function scanDouyinSidebarFolders() {
    if (!IS_DOUYIN) return { folders: [], active: null };
    // Look for "新建收藏夹" anchor (tolerating leading "+" icon or whitespace)
    const createBtn = Array.from(document.querySelectorAll("div, button, span, li")).find((el) => {
      if (el.offsetParent === null || el.children.length > 4) return false;
      const txt = normalizeFolderText(el.textContent).replace(/^[+\s]+/, "");
      return txt === "新建收藏夹";
    });
    if (!createBtn) return { folders: [], active: null };

    // Climb to list container containing multiple sibling folder rows
    let listEl = createBtn.parentElement;
    for (let i = 0; i < 6 && listEl; i++) {
      const validChildren = Array.from(listEl.children).filter((ch) => {
        if (ch.offsetParent === null) return false;
        const r = ch.getBoundingClientRect();
        return r.width >= 60 && r.height >= 28;
      });
      if (validChildren.length >= 2) {
        const parsedCount = validChildren.filter((ch) => Boolean(parseSidebarRowInfo(ch))).length;
        if (parsedCount >= 1) break;
      }
      listEl = listEl.parentElement;
    }
    if (!listEl) return { folders: [], active: null };

    const items = [];
    for (const child of Array.from(listEl.children)) {
      if (child.offsetParent === null) continue;
      const rect = child.getBoundingClientRect();
      if (rect.width < 60 || rect.height < 28) continue;
      const info = parseSidebarRowInfo(child);
      if (!info) continue;

      const bgAlpha = getElementRowBgScore(child);
      const clsStr = `${child.className || ""} ${child.getAttribute("aria-selected") || ""} ${child.getAttribute("data-active") || ""} ${child.firstElementChild?.className || ""}`;
      const markedActive =
        child.getAttribute("aria-selected") === "true" ||
        child.getAttribute("data-active") === "true" ||
        /(^|[\s_-])(active|selected|current)([\s_-]|$)/i.test(clsStr);

      items.push({ el: child, name: info.name, total: info.total, bgAlpha, markedActive });
    }

    let active = items.find((x) => x.markedActive) || null;
    if (!active && items.length > 0) {
      const sorted = [...items].sort((a, b) => b.bgAlpha - a.bgAlpha);
      if (sorted[0].bgAlpha > 0.04 && (sorted.length === 1 || sorted[0].bgAlpha > sorted[1].bgAlpha + 0.012)) {
        active = sorted[0];
      }
    }

    lastScannedSidebarFolders = items.map((x) => ({ name: x.name, total: x.total }));

    // Update collectsFolders counts when matched by name
    for (const it of items) {
      const matchedId = matchFolderIdByName(it.name);
      if (matchedId) {
        const f = collectsFolders.get(matchedId);
        if (f && it.total >= 0) f.total = it.total;
      }
    }

    return { folders: items, active };
  }

  function applySelectedFolder(name, total = 0, explicitId = "", source = "click") {
    const cleanName = normalizeFolderText(name);
    const matchedId = explicitId || matchFolderIdByName(cleanName);
    domActiveFolder = { name: cleanName, total: Number(total || 0) };
    manualSelectedFolder = { id: matchedId || "", name: cleanName, total: Number(total || 0), source };
    activeCollectsId = matchedId || "";
    pickerCustomMode = false;
    selectedIds.clear();
    updateCollectorUI();
  }

  // Receive responses & intercepted API data from MAIN world page_hook.js
  window.addEventListener("message", (ev) => {
    if (ev.source !== window || !ev.data) return;

    if (ev.data.__udl_cmd_res && ev.data.reqId) {
      const waiter = cmdWaiters.get(ev.data.reqId);
      if (waiter) {
        cmdWaiters.delete(ev.data.reqId);
        waiter(ev.data);
      }
      return;
    }

    if (!ev.data.__udl_hook) return;
    const { kind, reqUrl, data, reqCollectsId } = ev.data;

    if (kind === "collects_folders") {
      const list = data.collects_list || [];
      for (const c of list) {
        const cid = String(c.collects_id_str || c.collects_id || "");
        if (cid) {
          collectsFolders.set(cid, {
            id: cid,
            name: normalizeFolderText(c.collects_name) || `收藏夹_${cid}`,
            total: Number(c.total_number || 0),
          });
        }
      }
      const targetName = manualSelectedFolder.name || domActiveFolder.name;
      if (targetName) {
        const mid = matchFolderIdByName(targetName);
        if (mid) {
          activeCollectsId = mid;
          if (manualSelectedFolder.name) manualSelectedFolder.id = mid;
        }
      }
      updateCollectorUI();
      return;
    }

    if (kind === "detail") {
      const item = extractRichAwemeItem(data.aweme_detail);
      if (item) {
        const b = getBucket("detail", "当前作品");
        b.itemsMap.set(item.video_id, item);
      }
      return;
    }

    let bucketKey = "";
    let label = "";
    let collectsId = "";
    try {
      const u = new URL(reqUrl, location.origin);
      if (kind === "favorite") {
        bucketKey = "favorite";
        label = "我的喜欢";
      } else if (kind === "collects") {
        collectsId = reqCollectsId || u.searchParams.get("collects_id") || "all";
        const folder = collectsFolders.get(collectsId);
        const curName = manualSelectedFolder.name || domActiveFolder.name;
        const matchesCurrent =
          !curName ||
          !folder ||
          normalizeFolderText(folder.name) === normalizeFolderText(curName) ||
          normalizeFolderText(folder.name).startsWith(normalizeFolderText(curName).replace(/\.{2,}$|…+$/g, ""));
        if (matchesCurrent && !manualSelectedFolder.id) {
          activeCollectsId = collectsId;
        } else if (manualSelectedFolder.id && collectsId === manualSelectedFolder.id) {
          activeCollectsId = collectsId;
        }
        bucketKey = `collects:${collectsId}`;
        label = folder ? `收藏夹: ${folder.name}` : collectsId === "all" ? "全部收藏" : `收藏夹 (${collectsId})`;
      } else if (kind === "post") {
        const secUid = u.searchParams.get("sec_user_id") || location.pathname;
        activePostSecUid = secUid;
        bucketKey = `post:${secUid}`;
        label = "博主主页作品";
      } else if (kind === "history") {
        bucketKey = "history";
        label = "观看历史";
      }
    } catch {
      return;
    }

    const rawList =
      data.aweme_list ||
      data.collects_video_list ||
      data.aweme_infos ||
      data.list ||
      [];
    if (!Array.isArray(rawList)) return;

    const bucket = getBucket(bucketKey, label, collectsId);
    bucket.apiCaptured = true;
    if (typeof data.has_more !== "undefined") {
      bucket.hasMore = data.has_more === 1 || data.has_more === true;
    }
    if (typeof data.total === "number" && data.total > 0) {
      bucket.apiTotal = data.total;
    } else if (kind === "collects" && collectsId && collectsFolders.has(collectsId)) {
      bucket.apiTotal = collectsFolders.get(collectsId).total || bucket.apiTotal;
    }

    for (const raw of rawList) {
      const mapped = extractRichAwemeItem(raw);
      if (mapped) {
        bucket.itemsMap.set(mapped.video_id, mapped);
        if (triageCollecting) {
          triageStreamBuffer.push({
            ...mapped,
            source_kind: kind === "collects" ? "collects" : (kind || "favorite"),
            source_name: (label || "我的喜欢").replace(/^收藏夹:\s*/, ""),
            collects_id: collectsId || "",
          });
        }
      }
    }
    if (triageCollecting) {
      triageSyncFetchedCount = bucket.itemsMap.size;
      if (ev.data.nextCursor !== undefined) triageSyncCursor = String(ev.data.nextCursor);
      if (typeof ev.data.pageHasMore !== "undefined") triageSyncHasMore = Boolean(ev.data.pageHasMore);
      if (bucket.apiTotal > 0) triageSyncTotalHint = bucket.apiTotal;
      triageActiveBucket = bucket;
      scheduleFlushTriageStream();
    }
    updateCollectorUI();
  });

  // Track user clicks on Douyin collection sidebar folders directly from the clicked DOM row!
  if (IS_DOUYIN) {
    document.addEventListener(
      "click",
      (ev) => {
        if (root && root.contains(ev.target)) return;
        const sbNow = scanDouyinSidebarFolders();
        const clickedRow = sbNow.folders.find((f) => f.el === ev.target || f.el.contains(ev.target));
        if (clickedRow) {
          applySelectedFolder(clickedRow.name, clickedRow.total);
        }
        // Re-check after Douyin finishes switching tabs/highlights
        setTimeout(() => {
          const { active } = scanDouyinSidebarFolders();
          if (clickedRow) {
            const refreshedId = matchFolderIdByName(clickedRow.name);
            if (refreshedId) {
              activeCollectsId = refreshedId;
              manualSelectedFolder.id = refreshedId;
            }
            updateCollectorUI();
          } else if (active && active.name !== domActiveFolder.name) {
            applySelectedFolder(active.name, active.total);
          } else if (!active && ev.target && /喜欢|收藏|作品|观看历史/.test(ev.target.textContent || "")) {
            manualSelectedFolder = { id: "", name: "", total: 0, source: "" };
            domActiveFolder = { name: "", total: 0 };
            activeCollectsId = "";
            updateCollectorUI();
          }
        }, 220);
      },
      true
    );
  }

  function detectDouyinTabInfo() {
    const href = location.href;
    const u = new URL(href);
    const showTab = u.searchParams.get("showTab") || "";
    const cidParam = u.searchParams.get("collects_id") || "";

    let tabName = "";
    let tabNum = 0;
    const tabCandidates = document.querySelectorAll('[role="tab"], [data-e2e*="tab"], div[class*="tab"] span');
    for (const el of tabCandidates) {
      if (el.offsetParent === null) continue;
      const txt = (el.textContent || "").trim();
      if (!txt || txt.length > 24) continue;
      const isSelected =
        el.getAttribute("aria-selected") === "true" ||
        el.getAttribute("data-active") === "true" ||
        /active|selected/i.test(el.className || "") ||
        /active|selected/i.test(el.parentElement?.className || "");
      if (isSelected && /^(作品|喜欢|收藏|观看历史|稍后再看)/.test(txt)) {
        tabName = txt;
        const nm = txt.match(/(\d+)/);
        if (nm) tabNum = Number(nm[1]);
        break;
      }
    }

    if (showTab === "like" || tabName.startsWith("喜欢")) {
      domActiveFolder = { name: "", total: 0 };
      manualSelectedFolder = { id: "", name: "", total: 0, source: "" };
      return { key: "favorite", label: "我的喜欢", listKind: "favorite", collectsId: "", domTotal: tabNum };
    }
    if (showTab === "favorite_collection" || tabName.startsWith("收藏")) {
      const sb = scanDouyinSidebarFolders();
      // Only let sidebar scan overwrite when user didn't explicitly pick a folder from click/dropdown
      if (!manualSelectedFolder.name && !manualSelectedFolder.id) {
        if (sb.active) {
          domActiveFolder = { name: sb.active.name, total: sb.active.total };
        } else {
          // CRITICAL: clear stale domActiveFolder so previous folder (e.g. 白银之城) never lingers!
          domActiveFolder = { name: "", total: 0 };
        }
      }

      const activeName = manualSelectedFolder.name || domActiveFolder.name;
      const matchedId = manualSelectedFolder.id || (activeName ? matchFolderIdByName(activeName) : "");
      const cid = matchedId || cidParam || (activeName ? "" : activeCollectsId) || "";
      const folderObj = cid ? collectsFolders.get(cid) : null;

      let label = "我的收藏";
      if (activeName) {
        label = `收藏夹: ${activeName}`;
      } else if (folderObj?.name) {
        label = `收藏夹: ${folderObj.name}`;
      } else if (cid && cid !== "all") {
        label = `收藏夹 (${cid})`;
      }

      const key = activeName && !cid
        ? `collects_name:${activeName}`
        : `collects:${cid || "all"}`;
      const expected = (manualSelectedFolder.name ? manualSelectedFolder.total : 0) || domActiveFolder.total || folderObj?.total || tabNum || 0;
      return { key, label, listKind: "collects", collectsId: cid || "all", domTotal: expected };
    }
    if (showTab === "record" || tabName.startsWith("观看历史")) {
      domActiveFolder = { name: "", total: 0 };
      manualSelectedFolder = { id: "", name: "", total: 0, source: "" };
      return { key: "history", label: "观看历史", listKind: "history", collectsId: "", domTotal: tabNum };
    }
    if (location.pathname.includes("/user/")) {
      domActiveFolder = { name: "", total: 0 };
      manualSelectedFolder = { id: "", name: "", total: 0, source: "" };
      const key = activePostSecUid ? `post:${activePostSecUid}` : `post:${location.pathname}`;
      return { key, label: "博主主页作品", listKind: "post", collectsId: "", domTotal: tabNum };
    }
    return { key: `page:${location.pathname}`, label: "当前页面视频", listKind: "", collectsId: "", domTotal: 0 };
  }

  function isDouyinListPage() {
    if (!IS_DOUYIN) return false;
    const href = location.href;
    if (/\/(video|note)\/\d+/.test(href) || /modal_id=\d+/.test(href)) return false;
    const activeFeed =
      document.querySelector('[data-e2e="feed-active-video"]') ||
      document.querySelector(".swiper-slide-active");
    if (activeFeed) return false;
    const info = detectDouyinTabInfo();
    return Boolean(info.listKind);
  }

  function getActiveContext() {
    if (IS_DOUYIN) {
      const info = detectDouyinTabInfo();
      const bucket = getBucket(info.key, info.label, info.collectsId);
      // Keep bucket label synced to the latest detected/selected folder name
      bucket.label = info.label;
      bucket.collectsId = info.collectsId;
      const expectedTotal = info.domTotal || bucket.apiTotal || 0;
      return { bucket, expectedTotal, isDouyin: true, listKind: info.listKind, collectsId: info.collectsId };
    }
    const host = location.hostname.toLowerCase();
    const key = `page:${location.pathname}${location.search}`;
    const label = host.includes("bilibili.com")
      ? "B站当前页列表"
      : host.includes("tiktok.com")
      ? "TikTok 当前列表"
      : host.includes("youtube.com")
      ? "YouTube 当前页"
      : "当前网页视频";
    const bucket = getBucket(key, label);
    return { bucket, expectedTotal: 0, isDouyin: false, listKind: "", collectsId: "" };
  }

  function scanVisibleDomCards(bucket) {
    const host = location.hostname.toLowerCase();
    const scopedRoot =
      Array.from(document.querySelectorAll('[role="tabpanel"], [data-e2e*="user-post-list"], [data-e2e*="like-list"], [data-e2e*="collect"]'))
        .find((el) => el.offsetParent !== null && el.querySelector('a[href*="/video/"], a[href*="/note/"]')) || document;
    const anchors = scopedRoot.querySelectorAll("a[href]");
    let added = 0;

    for (const a of anchors) {
      if (a.offsetParent === null) continue;
      const rect = a.getBoundingClientRect();
      if (rect.width < 36 || rect.height < 36) continue;
      if (rect.left < 120 && host.includes("douyin.com") && rect.height < 60) continue;

      const h = a.href || "";
      if (!h.startsWith("http")) continue;

      if (host.includes("douyin.com")) {
        const m = h.match(/\/(video|note)\/(\d+)/) || h.match(/modal_id=(\d+)/);
        if (m) {
          const id = m[2] || m[1];
          const isNote = h.includes("/note/");
          if (!bucket.itemsMap.has(id)) {
            const cardText = (a.innerText || a.getAttribute("title") || "").trim().split("\n").filter(Boolean).pop() || `douyin_${id}`;
            bucket.itemsMap.set(id, {
              url: isNote ? `https://www.douyin.com/note/${id}` : `https://www.douyin.com/video/${id}`,
              video_id: id,
              title: cardText,
              author: "",
              kind: isNote ? "note" : "video",
              aweme_type: isNote ? 68 : 0,
              video_candidates: [],
              image_urls: [],
              live_video_urls: [],
              audio_url: null,
            });
            added++;
          }
        }
      } else if (host.includes("tiktok.com")) {
        if (/tiktok\.com\/@[^/]+\/video\/\d+/i.test(h)) {
          const clean = h.split("?")[0];
          const id = clean.split("/").pop();
          if (!bucket.itemsMap.has(id)) {
            bucket.itemsMap.set(id, { url: clean, video_id: id, title: clean, author: "", kind: "video" });
            added++;
          }
        }
      } else if (host.includes("bilibili.com")) {
        const bm = h.match(/https?:\/\/(?:www\.)?bilibili\.com\/video\/(BV[0-9A-Za-z]+)/);
        if (bm && !bucket.itemsMap.has(bm[1])) {
          bucket.itemsMap.set(bm[1], { url: bm[0], video_id: bm[1], title: (a.innerText || bm[1]).trim(), author: "", kind: "video" });
          added++;
        }
      } else if (host.includes("youtube.com")) {
        if (/youtube\.com\/(?:watch\?v=|shorts\/)/i.test(h)) {
          const clean = h.replace(/&list=.*$/, "").replace(/&index=.*$/, "");
          if (!bucket.itemsMap.has(clean)) {
            bucket.itemsMap.set(clean, { url: clean, video_id: clean, title: (a.innerText || clean).trim(), author: "", kind: "video" });
            added++;
          }
        }
      }
    }
    return added;
  }

  function findActiveScrollContainer() {
    const visibleCards = Array.from(document.querySelectorAll('a[href*="/video/"], a[href*="/note/"], a[href*="/watch?v="]'))
      .filter((el) => {
        if (el.offsetParent === null) return false;
        const r = el.getBoundingClientRect();
        return r.width > 40 && r.height > 40;
      });

    if (visibleCards.length > 0) {
      let cur = visibleCards[visibleCards.length - 1].parentElement;
      while (cur && cur !== document.body && cur !== document.documentElement) {
        const st = getComputedStyle(cur);
        const oy = st.overflowY;
        if ((oy === "auto" || oy === "scroll" || oy === "overlay") && cur.scrollHeight > cur.clientHeight + 25) {
          return cur;
        }
        cur = cur.parentElement;
      }
    }

    let best = null;
    let bestArea = 0;
    for (const el of document.querySelectorAll("div, main, section")) {
      if (el.offsetParent === null) continue;
      const st = getComputedStyle(el);
      if ((st.overflowY === "auto" || st.overflowY === "scroll" || st.overflowY === "overlay") && el.scrollHeight > el.clientHeight + 60) {
        const r = el.getBoundingClientRect();
        const area = r.width * r.height;
        if (area > bestArea && r.width > 300) {
          bestArea = area;
          best = el;
        }
      }
    }
    return best || document.scrollingElement || document.documentElement;
  }

  function isKnownVideoSite() {
    return VIDEO_SITE_RE.test(location.hostname);
  }

  function hasVideoElement() {
    return Boolean(document.querySelector("video"));
  }

  function getActiveVideoUrl() {
    const href = location.href;
    const host = location.hostname.toLowerCase();

    if (host.includes("douyin.com")) {
      const m1 = href.match(/\/(video|note)\/(\d+)/) || href.match(/modal_id=(\d+)/);
      if (m1) {
        const kind = href.includes("/note/") ? "note" : "video";
        return `https://www.douyin.com/${kind}/${m1[2] || m1[1]}`;
      }

      const activeFeed =
        document.querySelector('[data-e2e="feed-active-video"]') ||
        document.querySelector(".swiper-slide-active") ||
        document.querySelector("xg-video-container")?.closest("[data-e2e]");
      if (activeFeed) {
        const link = activeFeed.querySelector('a[href*="/video/"], a[href*="/note/"]');
        if (link) {
          const lm = link.href.match(/\/(video|note)\/(\d+)/);
          if (lm) return `https://www.douyin.com/${lm[1]}/${lm[2]}`;
        }
        const awemeAttr =
          activeFeed.getAttribute("data-aweme-id") ||
          activeFeed.querySelector("[data-aweme-id]")?.getAttribute("data-aweme-id");
        if (awemeAttr) return `https://www.douyin.com/video/${awemeAttr}`;
      }
      if (isDouyinListPage()) return href;
      if (detectedStreams.length > 0) return detectedStreams[0].url;
      return href;
    }

    if (host.includes("tiktok.com")) {
      if (/\/video\/\d+/.test(href)) return href;
      const activeCard = document.querySelector('[data-e2e="recommend-list-item-container"] video')?.closest('[data-e2e="recommend-list-item-container"]');
      const link = activeCard?.querySelector('a[href*="/video/"]');
      return link ? link.href.split("?")[0] : href;
    }

    if (host.includes("youtube.com") || host.includes("youtu.be") || host.includes("bilibili.com")) {
      return href;
    }

    if (detectedStreams.length > 0) return detectedStreams[0].url;
    const vidEl = document.querySelector("video");
    const src = vidEl?.currentSrc || vidEl?.src;
    if (src && src.startsWith("http")) return src;
    return href;
  }

  function sendMsg(payload) {
    return new Promise((resolve) => {
      chrome.runtime.sendMessage(payload, (resp) => {
        if (chrome.runtime.lastError) {
          resolve({ ok: false, error: chrome.runtime.lastError.message });
        } else {
          resolve(resp || { ok: false, error: "无响应" });
        }
      });
    });
  }

  function createUI() {
    if (root) return;
    root = document.createElement("div");
    root.id = "udl-floating-host";
    shadow = root.attachShadow({ mode: "open" });

    shadow.innerHTML = `
      <style>
        :host {
          all: initial;
          position: fixed;
          right: 20px;
          bottom: 84px;
          z-index: 2147483647;
          font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
        }
        * { box-sizing: border-box; }
        .pill {
          display: inline-flex;
          align-items: center;
          gap: 6px;
          background: linear-gradient(135deg, #4f7cff, #3b5bdb);
          color: #fff;
          border: 1px solid rgba(255,255,255,0.22);
          border-radius: 999px;
          padding: 9px 15px;
          font-size: 13px;
          font-weight: 600;
          cursor: pointer;
          box-shadow: 0 6px 20px rgba(0, 0, 0, 0.35);
          user-select: none;
          transition: transform 0.15s;
        }
        .pill:hover { transform: translateY(-2px); }
        .badge {
          background: rgba(255,255,255,0.22);
          padding: 1px 6px;
          border-radius: 999px;
          font-size: 11px;
        }
        .panel {
          display: none;
          position: relative;
          width: 356px;
          max-height: 82vh;
          overflow-y: auto;
          background: #141720;
          color: #e6e8ef;
          border: 1px solid #2b3142;
          border-radius: 14px;
          padding: 14px;
          box-shadow: 0 12px 36px rgba(0,0,0,0.55);
          margin-bottom: 10px;
          font-size: 13px;
        }
        .panel.open { display: block; }
        .hdr {
          display: flex;
          justify-content: space-between;
          align-items: center;
          margin-bottom: 10px;
        }
        .title {
          font-weight: 600;
          font-size: 14px;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
          max-width: 270px;
        }
        .close-btn {
          background: transparent;
          border: none;
          color: #9aa1b2;
          font-size: 18px;
          cursor: pointer;
          line-height: 1;
          padding: 2px 6px;
        }
        .section {
          background: #1b1f2b;
          border: 1px solid #282e3f;
          border-radius: 10px;
          padding: 10px;
          margin-bottom: 10px;
        }
        .lbl { font-size: 12px; color: #9aa1b2; margin-bottom: 6px; display: block; }
        select, input[type="number"] {
          width: 100%;
          background: #101218;
          color: #e6e8ef;
          border: 1px solid #2e3446;
          border-radius: 8px;
          padding: 7px 9px;
          font-size: 12px;
          margin-bottom: 8px;
          outline: none;
        }
        .btn {
          width: 100%;
          background: #4f7cff;
          color: #fff;
          border: none;
          border-radius: 8px;
          padding: 8px 12px;
          font-size: 13px;
          font-weight: 600;
          cursor: pointer;
        }
        .btn:hover { background: #3d68e6; }
        .btn:disabled { opacity: 0.55; cursor: not-allowed; }
        .btn-sub {
          background: #262c3b;
          color: #e6e8ef;
          font-weight: 500;
          margin-top: 6px;
        }
        .btn-sub:hover { background: #32394c; }
        .btn-warn { background: #d97706; }
        .btn-ok { background: #16a34a; }
        .btn-ok:hover { background: #15803d; }
        .stream-item {
          display: flex;
          justify-content: space-between;
          align-items: center;
          gap: 6px;
          padding: 5px 0;
          border-top: 1px solid #262c3b;
          font-size: 11px;
        }
        .stream-item:first-child { border-top: none; }
        .stream-url {
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
          color: #b4bccf;
          flex: 1;
        }
        .mini-btn {
          background: #4f7cff;
          color: #fff;
          border: none;
          border-radius: 6px;
          padding: 4px 8px;
          font-size: 11px;
          cursor: pointer;
          flex-shrink: 0;
          white-space: nowrap;
        }
        .mini-btn.dark { background: #2b3142; color: #e6e8ef; }
        .mini-btn.dark:hover { background: #384056; }
        .status {
          font-size: 12px;
          margin-top: 6px;
          color: #93c5fd;
          word-break: break-word;
          line-height: 1.4;
        }
        .status.err { color: #fca5a5; }
        .status.ok { color: #86efac; }
        .row-flex { display: flex; justify-content: space-between; align-items: center; gap: 6px; }
        .meta-pill {
          font-size: 11px;
          padding: 2px 7px;
          border-radius: 999px;
          background: #262c3b;
          color: #93c5fd;
          white-space: nowrap;
        }
        .meta-pill.api { background: rgba(34,197,94,0.16); color: #86efac; }
        .chk-row {
          display: flex;
          gap: 12px;
          align-items: center;
          flex-wrap: wrap;
          margin: 6px 0 8px;
          font-size: 12px;
          color: #cbd5e1;
        }
        .chk-lbl {
          display: inline-flex;
          align-items: center;
          gap: 4px;
          cursor: pointer;
          user-select: none;
        }
        .chk-lbl input { margin: 0; accent-color: #f59e0b; cursor: pointer; }
        .picker-box {
          display: none;
          max-height: 170px;
          overflow-y: auto;
          background: #10131b;
          border: 1px solid #2b3142;
          border-radius: 8px;
          padding: 6px;
          margin: 6px 0 8px;
        }
        .picker-box.open { display: block; }
        .picker-item {
          display: flex;
          align-items: flex-start;
          gap: 6px;
          padding: 4px 3px;
          border-bottom: 1px solid #1e2330;
          font-size: 11px;
          line-height: 1.35;
          cursor: pointer;
        }
        .picker-item:last-child { border-bottom: none; }
        .picker-item input { margin-top: 2px; flex-shrink: 0; }
        .cleanup-bar {
          display: none;
          background: rgba(245, 158, 11, 0.12);
          border: 1px solid rgba(245, 158, 11, 0.35);
          border-radius: 8px;
          padding: 7px 9px;
          margin-top: 6px;
          font-size: 11px;
          color: #fde68a;
        }
        .cleanup-bar.show { display: block; }
        .confirm-overlay {
          display: none;
          position: absolute;
          inset: 0;
          background: rgba(12, 14, 20, 0.92);
          border-radius: 14px;
          padding: 18px;
          flex-direction: column;
          justify-content: center;
          gap: 12px;
          z-index: 10;
        }
        .confirm-overlay.open { display: flex; }
        .folder-select {
          flex: 1;
          min-width: 0;
          margin: 0;
          padding: 4px 6px;
          font-size: 12px;
          font-weight: 600;
          color: #e6e8ef;
          background: #10131b;
          border: 1px solid #353f57;
          border-radius: 7px;
        }
        .triage-cta {
          background: linear-gradient(135deg, #ec4899, #8b5cf6);
          color: #fff;
          border: none;
          border-radius: 10px;
          padding: 10px 12px;
          font-size: 13px;
          font-weight: 700;
          width: 100%;
          cursor: pointer;
          margin-bottom: 6px;
          box-shadow: 0 4px 14px rgba(236, 72, 153, 0.35);
        }
        .triage-cta:hover { filter: brightness(1.06); }
        .triage-cta.running { background: linear-gradient(135deg, #d97706, #ea580c); }
        details.more-box > summary {
          font-size: 12px;
          color: #93c5fd;
          cursor: pointer;
          user-select: none;
          padding: 5px 0;
          font-weight: 600;
        }
        .list-hint {
          display: none;
          font-size: 12px;
          line-height: 1.45;
          color: #93c5fd;
          background: rgba(79, 124, 255, 0.1);
          border: 1px solid rgba(79, 124, 255, 0.28);
          border-radius: 8px;
          padding: 8px 10px;
          margin-bottom: 10px;
        }
        .list-hint.show { display: block; }
      </style>

      <div class="panel" id="udl-panel">
        <div class="confirm-overlay" id="udl-confirm">
          <div style="font-weight:700; font-size:15px; color:#fde68a;">确认开始下载并自动清理？</div>
          <div id="udl-confirm-text" style="font-size:13px; line-height:1.55; color:#e6e8ef;"></div>
          <div style="font-size:11px; color:#9aa1b2;">安全机制：仅在本地文件完整落盘后才执行取消（去重跳过/失败项绝不取消），自动记录备份，遇验证码立即暂停。</div>
          <div class="row-flex" style="margin-top:4px;">
            <button class="btn btn-sub" id="udl-confirm-cancel" style="margin-top:0; width:42%;">取消</button>
            <button class="btn btn-warn" id="udl-confirm-ok" style="width:58%;">确认开始</button>
          </div>
        </div>

        <div class="hdr">
          <div class="title" id="udl-page-title">东东视频下载工具箱</div>
          <button class="close-btn" id="udl-close" title="收起">×</button>
        </div>

        <div class="list-hint" id="udl-list-hint">
          点下方紫色大按钮，即可边抓边存进整理台（万条视频也支持断点续存不卡顿）。
        </div>

        <div class="section" id="udl-single-section">
          <span class="lbl">当前视频清晰度（自动含音频 MP4）</span>
          <select id="udl-quality">
            <option value="preset:best">最高可用画质 (推荐)</option>
            <option value="preset:1080">最高 1080P</option>
            <option value="preset:720">最高 720P</option>
            <option value="preset:480">最高 480P</option>
          </select>
          <div class="chk-row" id="udl-single-clean-row" style="${IS_DOUYIN ? "" : "display:none;"}">
            <label class="chk-lbl"><input type="checkbox" id="udl-single-uncollect" /> 顺手取消收藏</label>
            <label class="chk-lbl"><input type="checkbox" id="udl-single-unlike" /> 顺手取消点赞</label>
          </div>
          <button class="btn" id="udl-dl-btn">⬇️ 下载这个视频</button>
          <button class="btn btn-sub" id="udl-parse-btn">解析可选清晰度</button>
        </div>

        <div class="section" id="udl-streams-box" style="display:none;">
          <span class="lbl">自动嗅探到的网页视频流</span>
          <div id="udl-streams-list"></div>
        </div>

        <div class="section" id="udl-batch-box">
          <div class="row-flex" style="margin-bottom:6px; gap:5px;">
            <span class="lbl" style="margin:0; font-weight:600; color:#e6e8ef; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; flex:1;" id="udl-list-label">当前列表</span>
            <select id="udl-folder-select" class="folder-select" style="display:none;" title="可手动切换目标收藏夹"></select>
            <button class="mini-btn dark" id="udl-refresh-btn" title="读取当前收藏夹/列表">🔄 刷新</button>
          </div>
          <div class="row-flex" style="margin-bottom:8px;">
            <span style="font-size:12px; color:#9aa1b2;">已捕获：<b id="udl-collect-count" style="color:#86efac;">0</b> 条 <span id="udl-expected-total"></span></span>
            <span class="meta-pill" id="udl-mode-tag">待收集</span>
            <button class="mini-btn dark" id="udl-reset-btn">重置</button>
          </div>

          <button class="triage-cta" id="udl-triage-collect-btn">📥 一键全量收集到整理台</button>
          <button class="btn btn-ok" id="udl-open-triage-btn" style="width:100%; margin-bottom:4px;">🗂 打开整理台去分类 & 下载</button>

          <details class="more-box" id="udl-more-tools">
            <summary>⚙️ 更多工具（向下滚动抓 / 勾选前几条直下）</summary>
            <div style="padding-top:6px;">
              <button class="btn btn-sub" id="udl-scroll-btn" style="margin-top:0;">开始向下滚动抓取（页面模式）</button>
              <div class="row-flex" style="margin-top:8px; font-size:12px; color:#cbd5e1;">
                <span style="white-space:nowrap;">只下载前</span>
                <input type="number" id="udl-limit-n" min="1" placeholder="全部 (如填 10)" style="margin:0; padding:4px 7px; width:108px;" />
                <span style="white-space:nowrap;">条</span>
                <button class="mini-btn dark" id="udl-toggle-picker" style="margin-left:auto;">展开勾选</button>
              </div>
              <div class="picker-box" id="udl-picker-box">
                <div class="row-flex" style="margin-bottom:5px; padding-bottom:4px; border-bottom:1px solid #262c3b;">
                  <button class="mini-btn dark" id="udl-pick-all">全选</button>
                  <button class="mini-btn dark" id="udl-pick-10">前10条</button>
                  <button class="mini-btn dark" id="udl-pick-none">清空</button>
                  <span style="font-size:11px; color:#86efac; margin-left:auto;" id="udl-pick-stat">0 条</span>
                </div>
                <div id="udl-picker-list"></div>
              </div>
              <div class="chk-row" id="udl-batch-clean-row" style="${IS_DOUYIN ? "" : "display:none;"}">
                <label class="chk-lbl"><input type="checkbox" id="udl-batch-uncollect" /> 下完取消收藏</label>
                <label class="chk-lbl"><input type="checkbox" id="udl-batch-unlike" /> 下完取消点赞</label>
              </div>
              <div class="row-flex" style="margin-top:6px;">
                <button class="btn btn-sub" id="udl-export-btn" style="margin-top:0; width:44%;">导出链接</button>
                <button class="btn btn-ok" id="udl-batch-dl-btn" style="width:54%;">直接批量下</button>
              </div>
            </div>
          </details>

          <div class="cleanup-bar" id="udl-cleanup-bar">
            <div class="row-flex">
              <span id="udl-cleanup-text"></span>
              <button class="mini-btn dark" id="udl-cleanup-toggle">暂停</button>
            </div>
            <div id="udl-cleanup-reason" style="margin-top:3px; color:#fca5a5;"></div>
          </div>
        </div>

        <div class="row-flex">
          <button class="btn btn-sub" id="udl-open-app" style="margin-top:0; font-size:12px; width:58%;">打开桌面工作台</button>
          <button class="btn btn-sub" id="udl-open-index" style="margin-top:0; font-size:12px; width:42%;">📚 学习索引</button>
        </div>
        <div class="status" id="udl-status"></div>
      </div>

      <button class="pill" id="udl-pill" title="东东视频下载工具箱 - 点击展开下载与整理面板">
        <span>✨</span>
        <span>东东工具箱</span>
        <span class="badge" id="udl-pill-badge" style="display:none;"></span>
      </button>
    `;

    document.documentElement.appendChild(root);

    const panel = shadow.getElementById("udl-panel");
    shadow.getElementById("udl-close").addEventListener("click", () => {
      panelOpen = false;
      panel.classList.remove("open");
    });

    shadow.getElementById("udl-pill").addEventListener("click", () => {
      panelOpen = !panelOpen;
      panel.classList.toggle("open", panelOpen);
      if (panelOpen) refreshPanelData();
    });

    shadow.getElementById("udl-parse-btn").addEventListener("click", () => parseCurrentVideo(true));
    shadow.getElementById("udl-dl-btn").addEventListener("click", downloadCurrentVideo);
    shadow.getElementById("udl-triage-collect-btn").addEventListener("click", collectAllToTriage);
    shadow.getElementById("udl-open-triage-btn").addEventListener("click", () => sendMsg({ type: "OPEN_DASHBOARD" }));
    shadow.getElementById("udl-refresh-btn").addEventListener("click", exactRefreshCurrentList);
    shadow.getElementById("udl-scroll-btn").addEventListener("click", toggleAutoScroll);
    shadow.getElementById("udl-export-btn").addEventListener("click", exportManifestTxt);
    shadow.getElementById("udl-batch-dl-btn").addEventListener("click", downloadCollectedBatch);
    shadow.getElementById("udl-reset-btn").addEventListener("click", resetCurrentBucket);
    shadow.getElementById("udl-open-app").addEventListener("click", () => sendMsg({ type: "OPEN_DASHBOARD" }));
    shadow.getElementById("udl-open-index").addEventListener("click", () => sendMsg({ type: "OPEN_STUDY_INDEX" }));
    shadow.getElementById("udl-folder-select").addEventListener("change", (ev) => {
      const sel = ev.target;
      const opt = sel.options[sel.selectedIndex];
      if (!opt) return;
      const fid = opt.getAttribute("data-id") || "";
      const fname = opt.getAttribute("data-name") || "";
      const ftotal = Number(opt.getAttribute("data-total") || "0");
      if (!fname && !fid) {
        manualSelectedFolder = { id: "", name: "", total: 0, source: "" };
        domActiveFolder = { name: "", total: 0 };
        activeCollectsId = "";
        updateCollectorUI();
        return;
      }
      applySelectedFolder(fname, ftotal, fid, "dropdown");
      exactRefreshCurrentList();
    });

    shadow.getElementById("udl-limit-n").addEventListener("input", () => {
      pickerCustomMode = false;
      updateCollectorUI();
    });
    shadow.getElementById("udl-toggle-picker").addEventListener("click", () => {
      pickerOpen = !pickerOpen;
      shadow.getElementById("udl-picker-box").classList.toggle("open", pickerOpen);
      shadow.getElementById("udl-toggle-picker").textContent = pickerOpen ? "收起勾选" : "展开勾选";
      if (pickerOpen) {
        if (!pickerCustomMode) {
          const allItems = Array.from(getActiveContext().bucket.itemsMap.values());
          const lim = Number(shadow.getElementById("udl-limit-n").value || 0);
          selectedIds.clear();
          (lim > 0 ? allItems.slice(0, lim) : allItems).forEach((it) => selectedIds.add(it.video_id));
        }
        renderPickerList();
      }
    });
    shadow.getElementById("udl-pick-all").addEventListener("click", () => {
      pickerCustomMode = true;
      selectedIds.clear();
      Array.from(getActiveContext().bucket.itemsMap.values()).forEach((it) => selectedIds.add(it.video_id));
      renderPickerList();
      updateCollectorUI();
    });
    shadow.getElementById("udl-pick-10").addEventListener("click", () => {
      pickerCustomMode = true;
      selectedIds.clear();
      Array.from(getActiveContext().bucket.itemsMap.values()).slice(0, 10).forEach((it) => selectedIds.add(it.video_id));
      renderPickerList();
      updateCollectorUI();
    });
    shadow.getElementById("udl-pick-none").addEventListener("click", () => {
      pickerCustomMode = true;
      selectedIds.clear();
      renderPickerList();
      updateCollectorUI();
    });

    shadow.getElementById("udl-confirm-cancel").addEventListener("click", () => {
      shadow.getElementById("udl-confirm").classList.remove("open");
      pendingConfirmAction = null;
    });
    shadow.getElementById("udl-confirm-ok").addEventListener("click", () => {
      shadow.getElementById("udl-confirm").classList.remove("open");
      const fn = pendingConfirmAction;
      pendingConfirmAction = null;
      if (typeof fn === "function") fn();
    });

    shadow.getElementById("udl-cleanup-toggle").addEventListener("click", async () => {
      const st = await sendMsg({ type: "GET_CLEANUP_STATUS" });
      if (st.ok && st.data?.paused) {
        await sendMsg({ type: "RESUME_CLEANUP" });
        setStatus("✓ 已恢复自动取消队列", "ok");
      } else {
        await sendMsg({ type: "PAUSE_CLEANUP" });
        setStatus("已暂停自动取消操作", "");
      }
      refreshCleanupStatusBar();
    });
  }

  function getSelectedTargetItems(bucket) {
    const allItems = Array.from(bucket.itemsMap.values());
    if (pickerCustomMode) {
      return allItems.filter((it) => selectedIds.has(it.video_id));
    }
    const limEl = shadow?.getElementById("udl-limit-n");
    const lim = limEl ? parseInt(limEl.value || "0", 10) : 0;
    if (lim > 0) return allItems.slice(0, lim);
    return allItems;
  }

  function renderPickerList() {
    if (!shadow || !pickerOpen) return;
    const { bucket } = getActiveContext();
    const items = Array.from(bucket.itemsMap.values());
    const box = shadow.getElementById("udl-picker-list");
    shadow.getElementById("udl-pick-stat").textContent = `已选 ${selectedIds.size} 条`;

    box.innerHTML = items.slice(0, 200).map((it, idx) => {
      const checked = selectedIds.has(it.video_id) ? "checked" : "";
      const tag = it.kind === "note" ? "[图文]" : "[视频]";
      const author = it.author ? `@${it.author} · ` : "";
      const title = (it.title || it.video_id).replace(/</g, "&lt;").replace(/>/g, "&gt;");
      return `<label class="picker-item">
        <input type="checkbox" data-vid="${it.video_id}" ${checked} />
        <span><b>${idx + 1}.</b> ${tag} ${author}${title}</span>
      </label>`;
    }).join("") + (items.length > 200 ? `<div style="font-size:11px;color:#9aa1b2;padding:4px;">仅展示前 200 条（可用「只下载前 N 条」或全部下载）</div>` : "");

    box.querySelectorAll("input[type='checkbox']").forEach((chk) => {
      chk.addEventListener("change", () => {
        pickerCustomMode = true;
        const vid = chk.getAttribute("data-vid");
        if (chk.checked) selectedIds.add(vid);
        else selectedIds.delete(vid);
        shadow.getElementById("udl-pick-stat").textContent = `已选 ${selectedIds.size} 条`;
        updateCollectorUI();
      });
    });
  }

  function setStatus(text, kind = "") {
    if (!shadow) return;
    const el = shadow.getElementById("udl-status");
    el.textContent = text;
    el.className = "status" + (kind ? " " + kind : "");
  }

  function updateListPageVisibility() {
    if (!shadow) return;
    const listMode = isDouyinListPage();
    const singleSec = shadow.getElementById("udl-single-section");
    const listHint = shadow.getElementById("udl-list-hint");
    if (singleSec) singleSec.style.display = listMode ? "none" : "block";
    if (listHint) listHint.classList.toggle("show", listMode);
  }

  function escapeAttr(val) {
    return String(val || "").replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function renderFolderDropdown(ctx) {
    if (!shadow) return;
    const lblEl = shadow.getElementById("udl-list-label");
    const selEl = shadow.getElementById("udl-folder-select");
    if (!lblEl || !selEl) return;

    if (!IS_DOUYIN || ctx.listKind !== "collects") {
      selEl.style.display = "none";
      lblEl.style.display = "";
      lblEl.textContent = ctx.bucket.label;
      return;
    }

    // Merge API folders (with exact 64-bit IDs) and visible sidebar rows
    const merged = [];
    const seenNames = new Set();
    for (const [id, info] of collectsFolders.entries()) {
      const nm = normalizeFolderText(info.name);
      if (!nm) continue;
      merged.push({ id, name: nm, total: Number(info.total || 0), key: `id:${id}` });
      seenNames.add(nm);
    }
    for (const sbItem of lastScannedSidebarFolders) {
      const nm = normalizeFolderText(sbItem.name);
      if (!nm || seenNames.has(nm)) continue;
      const mid = matchFolderIdByName(nm);
      if (mid && merged.some((m) => m.id === mid)) continue;
      merged.push({ id: mid || "", name: nm, total: Number(sbItem.total || 0), key: mid ? `id:${mid}` : `name:${nm}` });
      seenNames.add(nm);
    }

    if (!merged.length) {
      selEl.style.display = "none";
      lblEl.style.display = "";
      lblEl.textContent = ctx.bucket.label;
      return;
    }

    const activeName = normalizeFolderText(manualSelectedFolder.name || domActiveFolder.name);
    const activeId = ctx.collectsId && ctx.collectsId !== "all" ? ctx.collectsId : "";

    let selectedKey = "";
    if (activeId) {
      const hit = merged.find((m) => m.id === activeId);
      if (hit) selectedKey = hit.key;
    }
    if (!selectedKey && activeName) {
      const hit = merged.find((m) => m.name === activeName || m.name.startsWith(activeName.replace(/\.{2,}$|…+$/g, "")));
      if (hit) selectedKey = hit.key;
    }

    const sig = merged.map((m) => `${m.key}:${m.name}:${m.total}`).join("|");
    if (selEl.getAttribute("data-sig") !== sig) {
      const opts = [
        `<option value="" data-id="" data-name="" data-total="0">请选择目标收藏夹...</option>`,
        ...merged.map(
          (m) =>
            `<option value="${escapeAttr(m.key)}" data-id="${escapeAttr(m.id)}" data-name="${escapeAttr(m.name)}" data-total="${m.total}">收藏夹: ${escapeAttr(m.name)}${m.total ? " (" + m.total + ")" : ""}</option>`
        ),
      ];
      selEl.innerHTML = opts.join("");
      selEl.setAttribute("data-sig", sig);
    }
    selEl.value = selectedKey;
    selEl.style.display = "";
    lblEl.style.display = "none";
  }

  function updateCollectorUI() {
    if (!shadow) return;
    updateListPageVisibility();
    const ctx = getActiveContext();
    const { bucket, expectedTotal } = ctx;
    if (!bucket.apiCaptured) {
      scanVisibleDomCards(bucket);
    }
    renderFolderDropdown(ctx);
    shadow.getElementById("udl-collect-count").textContent = String(bucket.itemsMap.size);
    shadow.getElementById("udl-expected-total").textContent = expectedTotal > 0 ? `/ 预计 ${expectedTotal} 条` : "";

    const tag = shadow.getElementById("udl-mode-tag");
    if (bucket.apiCaptured) {
      tag.textContent = "接口精准捕获 ✓";
      tag.className = "meta-pill api";
    } else {
      tag.textContent = "页面可见识别";
      tag.className = "meta-pill";
    }

    const targets = getSelectedTargetItems(bucket);
    const dlBtn = shadow.getElementById("udl-batch-dl-btn");
    dlBtn.textContent = `核对并下载 (${targets.length})`;
    if (pickerOpen && !pickerCustomMode) renderPickerList();
  }

  async function exactRefreshCurrentList() {
    if (!shadow) return;
    const btn = shadow.getElementById("udl-refresh-btn");
    btn.disabled = true;
    btn.textContent = "刷新中...";

    // Reset current context cache & re-detect sidebar folder immediately
    pickerCustomMode = false;
    selectedIds.clear();
    const initialCtx = getActiveContext();
    initialCtx.bucket.itemsMap.clear();
    initialCtx.bucket.apiCaptured = false;
    initialCtx.bucket.hasMore = true;
    noGrowthTicks = 0;

    if (!IS_DOUYIN) {
      scanVisibleDomCards(initialCtx.bucket);
      updateCollectorUI();
      btn.disabled = false;
      btn.textContent = "🔄 刷新";
      setStatus(`✓ 已刷新当前页可见作品（共 ${initialCtx.bucket.itemsMap.size} 条）`, "ok");
      return;
    }

    setStatus("正在从抖音接口精确读取收藏夹与列表...", "");

    // Step 1: Refresh all collection folders so 64-bit IDs & names are exact
    if (initialCtx.listKind === "collects") {
      await sendHookCmd("REFRESH_FOLDERS", {}, 15000);
      const sb = scanDouyinSidebarFolders();
      if (manualSelectedFolder.source === "dropdown" && (manualSelectedFolder.name || manualSelectedFolder.id)) {
        const mid = manualSelectedFolder.id || matchFolderIdByName(manualSelectedFolder.name);
        if (mid) {
          manualSelectedFolder.id = mid;
          activeCollectsId = mid;
        }
      } else if (sb.active) {
        manualSelectedFolder = { id: "", name: "", total: 0, source: "" };
        domActiveFolder = { name: sb.active.name, total: sb.active.total };
        const mid = matchFolderIdByName(sb.active.name);
        activeCollectsId = mid || "";
        if (mid) manualSelectedFolder = { id: mid, name: sb.active.name, total: sb.active.total, source: "click" };
      } else if (manualSelectedFolder.source === "click" && (manualSelectedFolder.name || manualSelectedFolder.id)) {
        const mid = manualSelectedFolder.id || matchFolderIdByName(manualSelectedFolder.name);
        if (mid) {
          manualSelectedFolder.id = mid;
          activeCollectsId = mid;
        }
      } else {
        manualSelectedFolder = { id: "", name: "", total: 0, source: "" };
        domActiveFolder = { name: "", total: 0 };
        activeCollectsId = "";
      }
    }

    const ctx = getActiveContext();
    ctx.bucket.itemsMap.clear();
    ctx.bucket.apiCaptured = false;

    // Step 2: Try direct paginated API fetch inside the logged-in page context
    let listRes = { ok: false };
    if (ctx.listKind) {
      listRes = await sendHookCmd(
        "FETCH_LIST",
        {
          listKind: ctx.listKind,
          collectsId: ctx.collectsId,
          secUserId: activePostSecUid || "",
          maxPages: ctx.expectedTotal > 0 ? Math.min(Math.ceil(ctx.expectedTotal / 15) + 2, 60) : 25,
        },
        45000
      );
    }

    // Step 3: If direct API was blocked/empty, fall back to clean visible DOM card scan
    if (!ctx.bucket.itemsMap.size) {
      scanVisibleDomCards(ctx.bucket);
    }
    updateCollectorUI();

    btn.disabled = false;
    btn.textContent = "🔄 刷新";

    const got = ctx.bucket.itemsMap.size;
    const exp = ctx.expectedTotal || listRes.expectedTotal || 0;
    if (listRes.ok && got > 0) {
      setStatus(`✓ 刷新完成：${ctx.bucket.label} · 精准读取 ${got}${exp ? " / " + exp : ""} 条`, "ok");
    } else if (got > 0) {
      setStatus(
        `已读取当前可见 ${got}${exp ? " / 预计 " + exp : ""} 条${listRes.error ? "（" + listRes.error + "）" : ""}；如需拉满可点「开始精准抓取」`,
        exp && got < exp ? "" : "ok"
      );
    } else {
      setStatus(listRes.error || "暂未读取到作品，请确认已切换到具体收藏夹或列表", "err");
    }
  }

  function resetCurrentBucket() {
    const { bucket } = getActiveContext();
    bucket.itemsMap.clear();
    bucket.hasMore = true;
    bucket.apiCaptured = false;
    pickerCustomMode = false;
    selectedIds.clear();
    noGrowthTicks = 0;
    updateCollectorUI();
    setStatus("已重置当前列表计数，点「🔄 刷新」或下滑即可重新收集");
  }

  async function refreshPanelData() {
    if (!shadow) return;
    shadow.getElementById("udl-page-title").textContent = document.title || "东东视频下载工具箱";

    const stResp = await sendMsg({ type: "GET_TAB_STREAMS" });
    if (stResp.ok) {
      detectedStreams = stResp.streams || [];
      renderStreams();
    }
    updateCollectorUI();
    if (IS_DOUYIN) refreshCleanupStatusBar();

    if (!isDouyinListPage()) {
      const activeUrl = getActiveVideoUrl();
      if (activeUrl !== lastParsedUrl) {
        parseCurrentVideo(false);
      }
    }
  }

  function formatStreamDisplay(s) {
    try {
      const u = new URL(s.url);
      if (u.hostname.toLowerCase().includes("douyinvod.com")) {
        const vid = u.searchParams.get("__vid") || u.searchParams.get("video_id") || "";
        if (vid) return `[抖音原视频 #${vid.slice(-6)}]`;
        return "[抖音视频流]";
      }
    } catch {}
    return `[${s.kind}] ${s.url}`;
  }

  function renderStreams() {
    if (!shadow) return;
    const box = shadow.getElementById("udl-streams-box");
    const list = shadow.getElementById("udl-streams-list");
    const badge = shadow.getElementById("udl-pill-badge");

    if (detectedStreams.length > 0) {
      badge.style.display = "inline-block";
      badge.textContent = `${detectedStreams.length}`;
      box.style.display = "block";
      list.innerHTML = detectedStreams
        .slice(0, 5)
        .map(
          (s, idx) => `
          <div class="stream-item">
            <span class="stream-url" title="${escapeAttr(s.url)}">${escapeAttr(formatStreamDisplay(s))}</span>
            <button class="mini-btn" data-idx="${idx}">下载</button>
          </div>`
        )
        .join("");

      list.querySelectorAll(".mini-btn").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const item = detectedStreams[Number(btn.getAttribute("data-idx"))];
          if (!item) return;
          const isDyCdn = item.url.toLowerCase().includes("douyinvod.com");
          setStatus("正在提交嗅探流下载...");
          const r = await sendMsg({
            type: "DOWNLOAD_VIDEO",
            urls: [item.url],
            pageUrl: location.href,
            quality: "best",
            title_hint: isDyCdn ? "" : document.title,
            headers: {
              Referer: isDyCdn ? "https://www.douyin.com/" : item.referer || location.href,
              "User-Agent": item.userAgent || navigator.userAgent,
            },
          });
          setStatus(r.ok ? "✓ 已加入下载队列！" : r.error, r.ok ? "ok" : "err");
        });
      });
    } else {
      badge.style.display = "none";
      box.style.display = "none";
    }
  }

  async function parseCurrentVideo(manual) {
    if (!shadow) return;
    const url = getActiveVideoUrl();
    const sel = shadow.getElementById("udl-quality");
    const parseBtn = shadow.getElementById("udl-parse-btn");
    parseBtn.disabled = true;
    if (manual) setStatus("正在解析可选清晰度...");

    const resp = await sendMsg({
      type: "PARSE_VIDEO",
      url,
      pageUrl: location.href,
      headers: { Referer: location.href, "User-Agent": navigator.userAgent },
    });
    parseBtn.disabled = false;

    if (!resp.ok) {
      if (manual) setStatus(resp.error, "err");
      return;
    }
    lastParsedUrl = url;
    const data = resp.data || {};
    if (data.title) {
      shadow.getElementById("udl-page-title").textContent = data.title;
    }

    const baseOpts = [
      { value: "preset:best", label: "最高可用画质 (推荐)" },
      { value: "preset:1080", label: "最高 1080P" },
      { value: "preset:720", label: "最高 720P" },
      { value: "preset:480", label: "最高 480P" },
    ];
    const parsedOpts = (data.formats || []).map((f) => ({
      value: `fmt:${f.format_id}`,
      label: `${f.label}${f.has_audio ? "" : " (自动合并音频)"}`,
    }));

    sel.innerHTML = [...baseOpts, ...parsedOpts]
      .map((o) => `<option value="${o.value}">${o.label}</option>`)
      .join("");

    if (manual) setStatus(`✓ 已解析 ${parsedOpts.length} 个清晰度选项`, "ok");
  }

  async function downloadCurrentVideo() {
    if (!shadow) return;
    const btn = shadow.getElementById("udl-dl-btn");
    const val = shadow.getElementById("udl-quality").value || "preset:best";
    let quality = "best";
    let format_id = null;
    if (val.startsWith("preset:")) quality = val.slice(7);
    if (val.startsWith("fmt:")) format_id = val.slice(4);

    const url = getActiveVideoUrl();
    const matchedStream = detectedStreams.find((s) => s.url === url);
    const ctx = getActiveContext();
    const uncollect_after = IS_DOUYIN && shadow.getElementById("udl-single-uncollect").checked;
    const unlike_after = IS_DOUYIN && shadow.getElementById("udl-single-unlike").checked;

    btn.disabled = true;
    setStatus("正在提交下载任务...");
    const resp = await sendMsg({
      type: "DOWNLOAD_VIDEO",
      urls: [url],
      pageUrl: location.href,
      quality,
      format_id,
      title_hint: document.title,
      list_name: ctx.bucket?.label || "",
      collects_id: ctx.collectsId || "",
      uncollect_after,
      unlike_after,
      headers: matchedStream
        ? {
            Referer: matchedStream.referer || location.href,
            "User-Agent": matchedStream.userAgent || navigator.userAgent,
          }
        : { Referer: location.href, "User-Agent": navigator.userAgent },
    });
    btn.disabled = false;

    const suffix = uncollect_after || unlike_after ? "（下载落盘后将自动清理）" : "";
    setStatus(resp.ok ? `✓ 已加入下载队列${suffix}` : resp.error, resp.ok ? "ok" : "err");
  }

  function stopAutoScroll(reasonMsg = "", isOk = true) {
    if (autoScrollTimer) {
      clearInterval(autoScrollTimer);
      autoScrollTimer = null;
    }
    if (shadow) {
      const btn = shadow.getElementById("udl-scroll-btn");
      btn.textContent = "开始精准抓取（自动下滑到底）";
      btn.classList.remove("btn-warn");
    }
    if (reasonMsg) setStatus(reasonMsg, isOk ? "ok" : "");
  }

  function toggleAutoScroll() {
    if (!shadow) return;
    if (autoScrollTimer) {
      stopAutoScroll("已暂停抓取，可核对数量后点击下载或导出清单", false);
      return;
    }

    const { bucket } = getActiveContext();
    if (!bucket.apiCaptured) scanVisibleDomCards(bucket);
    updateCollectorUI();

    const btn = shadow.getElementById("udl-scroll-btn");
    btn.textContent = "停止抓取（正在自动向下滚动...）";
    btn.classList.add("btn-warn");
    noGrowthTicks = 0;

    const container = findActiveScrollContainer();
    lastTrackState = {
      count: bucket.itemsMap.size,
      height: container.scrollHeight,
      top: container.scrollTop,
    };

    setStatus("正在自动向下滚动并实时捕获清单...", "");

    autoScrollTimer = setInterval(() => {
      const ctx = getActiveContext();
      const b = ctx.bucket;
      const scroller = findActiveScrollContainer();

      if (!b.apiCaptured) scanVisibleDomCards(b);

      const step = Math.max(scroller.clientHeight * 0.85, 650);
      const beforeTop = scroller.scrollTop;
      scroller.scrollTop = Math.min(scroller.scrollTop + step, scroller.scrollHeight);
      window.scrollBy(0, step);
      scroller.dispatchEvent(new Event("scroll", { bubbles: true }));
      scroller.dispatchEvent(new WheelEvent("wheel", { deltaY: step, bubbles: true, cancelable: true }));

      if (scroller.scrollTop === beforeTop) {
        const cards = Array.from(document.querySelectorAll('a[href*="/video/"], a[href*="/note/"]'))
          .filter((el) => el.offsetParent !== null && el.getBoundingClientRect().height > 40);
        if (cards.length > 0) {
          cards[cards.length - 1].scrollIntoView({ behavior: "smooth", block: "end" });
        }
      }

      updateCollectorUI();

      const curCount = b.itemsMap.size;
      const curHeight = scroller.scrollHeight;
      const curTop = scroller.scrollTop;

      if (curCount > lastTrackState.count || curHeight > lastTrackState.height || Math.abs(curTop - lastTrackState.top) > 20) {
        noGrowthTicks = 0;
        lastTrackState = { count: curCount, height: curHeight, top: curTop };
      } else {
        noGrowthTicks++;
        if (noGrowthTicks === 2 || noGrowthTicks === 5) {
          scroller.scrollTop = Math.max(0, scroller.scrollTop - 280);
          setTimeout(() => {
            scroller.scrollTop = scroller.scrollHeight;
          }, 220);
        }
      }

      const atBottom = scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 40;
      const reachedEndText = /暂时没有更多了|没有更多作品|已经到底了/.test(scroller.innerText?.slice(-300) || "");

      if (
        (b.apiCaptured && b.hasMore === false && atBottom && noGrowthTicks >= 2) ||
        (reachedEndText && noGrowthTicks >= 3) ||
        noGrowthTicks >= 10
      ) {
        const totalTxt = ctx.expectedTotal > 0 ? ` / 预计 ${ctx.expectedTotal}` : "";
        stopAutoScroll(`✓ 抓取结束！共捕获 ${curCount}${totalTxt} 条，请核对后点击「核对并下载」`, true);
      }
    }, 1050);
  }

  function exportManifestTxt() {
    const { bucket } = getActiveContext();
    if (!bucket.apiCaptured) scanVisibleDomCards(bucket);
    const items = getSelectedTargetItems(bucket);
    if (!items.length) {
      setStatus("当前清单为空，请先点击「🔄 刷新」或「开始精准抓取」", "err");
      return;
    }
    const content = items.map((it) => it.url).join("\n") + "\n";
    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    const safeLabel = bucket.label.replace(/[\\/:*?"<>|]/g, "_");
    a.download = `${safeLabel}_${items.length}条.txt`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1500);
    setStatus(`✓ 已导出 ${items.length} 条链接备份`, "ok");
  }

  async function doSubmitBatch(items, bucket, collectsId, quality, uncollect_after, unlike_after) {
    if (batchSubmitting) return;
    batchSubmitting = true;
    const dlBtn = shadow?.getElementById("udl-batch-dl-btn");
    if (dlBtn) dlBtn.disabled = true;
    try {
      setStatus(`正在提交 ${items.length} 个作品到稳健批量队列...`);
      const resp = await sendMsg({
        type: "BATCH_ITEMS",
        items,
        quality,
        list_name: bucket.label,
        collects_id: collectsId || "",
        pageUrl: location.href,
        uncollect_after,
        unlike_after,
      });
      if (resp.ok) {
        if (resp.data?.deduped) {
          setStatus("✓ 相同队列已在下载中，未重复提交", "ok");
        } else {
          const extra = uncollect_after || unlike_after ? "，完成后自动按 2–4s 间隔清理并备份" : "";
          setStatus(`✓ 已提交 ${resp.data?.total || items.length} 条到稳健队列（自动按收藏夹+博主ID分类+生成学习索引${extra}）`, "ok");
        }
        if (IS_DOUYIN && (uncollect_after || unlike_after)) {
          refreshCleanupStatusBar();
        }
      } else {
        setStatus(resp.error, "err");
      }
    } finally {
      setTimeout(() => {
        batchSubmitting = false;
        if (dlBtn) dlBtn.disabled = false;
      }, 1500);
    }
  }

  async function downloadCollectedBatch() {
    if (!shadow || batchSubmitting) return;
    if (autoScrollTimer) stopAutoScroll();

    const ctx = getActiveContext();
    if (!ctx.bucket.apiCaptured) scanVisibleDomCards(ctx.bucket);
    const items = getSelectedTargetItems(ctx.bucket);
    if (!items.length) {
      setStatus("当前没有选中的作品，请先刷新或抓取后再下载", "err");
      return;
    }

    const val = shadow.getElementById("udl-quality").value || "preset:best";
    const quality = val.startsWith("preset:") ? val.slice(7) : "1080";
    const uncollect_after = IS_DOUYIN && shadow.getElementById("udl-batch-uncollect").checked;
    const unlike_after = IS_DOUYIN && shadow.getElementById("udl-batch-unlike").checked;

    if (uncollect_after || unlike_after) {
      const acts = [];
      if (uncollect_after) acts.push("彻底取消收藏");
      if (unlike_after) acts.push("取消点赞");
      shadow.getElementById("udl-confirm-text").textContent =
        `将下载「${ctx.bucket.label}」中的 ${items.length} 条作品，并在每条完整落盘后自动【${acts.join(" + ")}】并写入本地备份记录。`;
      pendingConfirmAction = () =>
        doSubmitBatch(items, ctx.bucket, ctx.collectsId, quality, uncollect_after, unlike_after);
      shadow.getElementById("udl-confirm").classList.add("open");
      return;
    }

    await doSubmitBatch(items, ctx.bucket, ctx.collectsId, quality, false, false);
  }

  async function refreshCleanupStatusBar() {
    if (!shadow || !IS_DOUYIN) return;
    const res = await sendMsg({ type: "GET_CLEANUP_STATUS" });
    if (!res.ok || !res.data) return;
    const d = res.data;
    const bar = shadow.getElementById("udl-cleanup-bar");
    const activeTotal = (d.pending || 0) + (d.done || 0) + (d.paused_count || 0) + (d.failed || 0);
    if (activeTotal > 0 || d.paused) {
      bar.classList.add("show");
      shadow.getElementById("udl-cleanup-text").textContent =
        `自动清理：已完成 ${d.done || 0} · 待处理 ${d.pending || 0}${d.paused_count ? " · 已暂停 " + d.paused_count : ""}${d.failed ? " · 失败 " + d.failed : ""}`;
      shadow.getElementById("udl-cleanup-toggle").textContent = d.paused ? "恢复" : "暂停";
      shadow.getElementById("udl-cleanup-reason").textContent = d.paused ? d.reason || "已暂停" : "";
    } else {
      bar.classList.remove("show");
    }
  }

  let flushTimer = null;
  function scheduleFlushTriageStream() {
    if (flushTimer || triageSyncBusy) return;
    flushTimer = setTimeout(() => {
      flushTimer = null;
      flushTriageStreamNow();
    }, 350);
  }

  async function flushTriageStreamNow() {
    if (triageSyncBusy) return;
    if (!triageStreamBuffer.length && !triageFoldersBuffer) return;
    triageSyncBusy = true;
    try {
      while (triageStreamBuffer.length > 0 || triageFoldersBuffer) {
        const chunk = triageStreamBuffer.splice(0, 80);
        const folders = triageFoldersBuffer;
        triageFoldersBuffer = null;
        const b = triageActiveBucket;
        await sendMsg({
          type: "SYNC_TRIAGE_ITEMS",
          items: chunk,
          folders,
          pageUrl: location.href,
          sync_state: b
            ? {
                bucket_key: b.key,
                source_name: b.label,
                cursor: triageSyncCursor,
                has_more: triageSyncHasMore,
                total_hint: triageSyncTotalHint,
                fetched_count: triageSyncFetchedCount,
              }
            : null,
        });
      }
    } finally {
      triageSyncBusy = false;
    }
  }

  async function collectAllToTriage() {
    if (!shadow) return;
    const btn = shadow.getElementById("udl-triage-collect-btn");
    if (triageCollecting) {
      triageCollecting = false;
      await sendHookCmd("ABORT_COLLECT", {}, 3000);
      await flushTriageStreamNow();
      btn.classList.remove("running");
      btn.textContent = "📥 继续断点收集到整理台";
      setStatus("⏸ 已暂停收集（已抓到的作品与进度均已自动安全保存）", "");
      return;
    }

    const ctx = getActiveContext();
    triageCollecting = true;
    triageActiveBucket = ctx.bucket;
    triageStreamBuffer = [];
    btn.classList.add("running");
    btn.textContent = "⏸ 暂停收集（正在边抓边存...）";
    setStatus("⏳ 正在读取目录与断点进度，随后自动全量收集到整理台...", "");

    try {
      if (IS_DOUYIN && ctx.listKind === "collects") {
        await sendHookCmd("REFRESH_FOLDERS", {}, 15000);
      }
      if (collectsFolders.size > 0) {
        triageFoldersBuffer = Array.from(collectsFolders.values()).map((f) => ({
          id: f.id,
          name: f.name,
          total: f.total,
        }));
      }

      // Refresh context after folder scan
      const liveCtx = getActiveContext();
      triageActiveBucket = liveCtx.bucket;

      let startCursor = 0;
      const syncResp = await sendMsg({ type: "GET_TRIAGE_SYNC_STATE", bucketKey: liveCtx.bucket.key });
      if (syncResp.ok && syncResp.data?.state?.has_more && syncResp.data.state.cursor && syncResp.data.state.cursor !== "0") {
        startCursor = syncResp.data.state.cursor;
        triageSyncFetchedCount = Number(syncResp.data.state.fetched_count || 0);
        setStatus(`📌 检测到上次断点，正从第 ${triageSyncFetchedCount} 条附近继续收集...`, "");
      } else {
        triageSyncFetchedCount = 0;
      }

      let listRes = { ok: false, fetched: 0, cursor: "0", hasMore: false };
      if (IS_DOUYIN && liveCtx.listKind) {
        listRes = await sendHookCmd(
          "FETCH_LIST",
          {
            listKind: liveCtx.listKind,
            collectsId: liveCtx.collectsId,
            secUserId: activePostSecUid || "",
            startCursor,
            maxPages: 800,
          },
          600000
        );
        if (listRes.cursor !== undefined) triageSyncCursor = String(listRes.cursor);
        if (typeof listRes.hasMore !== "undefined") triageSyncHasMore = Boolean(listRes.hasMore);
        if (listRes.expectedTotal > 0) triageSyncTotalHint = listRes.expectedTotal;
      }

      // Ensure any items already captured in this tab (e.g. before rate limit) are always synced to triage workbench
      if (liveCtx.bucket.itemsMap.size > 0 && triageStreamBuffer.length === 0) {
        for (const it of liveCtx.bucket.itemsMap.values()) {
          triageStreamBuffer.push({
            ...it,
            source_kind: liveCtx.listKind || "favorite",
            source_name: (liveCtx.bucket.label || "我的喜欢").replace(/^收藏夹:\s*/, ""),
            collects_id: liveCtx.collectsId || "",
          });
        }
        triageSyncFetchedCount = Math.max(triageSyncFetchedCount, liveCtx.bucket.itemsMap.size);
      }

      // Fallback to DOM visible cards if API yielded zero items
      if (!liveCtx.bucket.itemsMap.size) {
        scanVisibleDomCards(liveCtx.bucket);
        for (const it of liveCtx.bucket.itemsMap.values()) {
          triageStreamBuffer.push({
            ...it,
            source_kind: liveCtx.listKind || "favorite",
            source_name: (liveCtx.bucket.label || "我的喜欢").replace(/^收藏夹:\s*/, ""),
            collects_id: liveCtx.collectsId || "",
          });
        }
        triageSyncFetchedCount = liveCtx.bucket.itemsMap.size;
      }

      await flushTriageStreamNow();
      // Always persist final sync_state cleanly even if last batch flushed slightly early
      if (liveCtx.bucket) {
        await sendMsg({
          type: "SYNC_TRIAGE_ITEMS",
          items: [],
          folders: triageFoldersBuffer,
          pageUrl: location.href,
          sync_state: {
            bucket_key: liveCtx.bucket.key,
            source_name: liveCtx.bucket.label,
            cursor: triageSyncCursor || "0",
            has_more: triageSyncHasMore,
            total_hint: triageSyncTotalHint || liveCtx.expectedTotal || 0,
            fetched_count: liveCtx.bucket.itemsMap.size,
          },
        });
        triageFoldersBuffer = null;
      }

      updateCollectorUI();
      if (listRes.aborted) {
        setStatus(`⏸ 已暂停收集，累计存入整理台 ${liveCtx.bucket.itemsMap.size} 条`, "");
      } else if (listRes.paused) {
        setStatus(`⚠ 抖音暂时限流，进度已保存（可稍后继续断点续存）：${listRes.error}`, "err");
      } else {
        setStatus(`✓ 已存入整理台！当前列表共识别 ${liveCtx.bucket.itemsMap.size} 条，点击绿色按钮即可筛选下载`, "ok");
      }
    } finally {
      triageCollecting = false;
      btn.classList.remove("running");
      btn.textContent = "📥 一键全量收集到整理台";
    }
  }

  // Unified background bridge loop: processes live Douyin detail refreshes + safe cleanup
  async function runBridgeLoop() {
    if (cleanupBusy || document.hidden) {
      clearTimeout(cleanupTimer);
      cleanupTimer = setTimeout(runBridgeLoop, 5000);
      return;
    }
    cleanupBusy = true;
    let nextDelay = 4500;
    try {
      const resp = await sendMsg({ type: "POLL_BRIDGE", pageUrl: location.href });
      if (!resp.ok || !resp.data) return;

      // 1. Serve live logged-in detail requests (unblocks download-disabled / expired Douyin links)
      const detailReqs = resp.data.detail_requests || [];
      if (IS_DOUYIN && detailReqs.length > 0) {
        for (const dr of detailReqs) {
          const liveRes = await sendHookCmd("FETCH_DETAIL_LIVE", { videoId: dr.video_id }, 14000);
          let payload = { video_id: dr.video_id, deleted: Boolean(liveRes.deleted), error: liveRes.error || "" };
          if (liveRes.ok && liveRes.detail) {
            const parsed = extractRichAwemeItem(liveRes.detail);
            if (parsed) payload = { ...payload, ...parsed, deleted: false, error: "" };
          }
          await sendMsg({ type: "SUBMIT_BRIDGE_DETAIL", reqId: dr.req_id, detail: payload });
        }
      }

      // 2. Serve cleanup queue in Douyin tab
      const cleanup = resp.data.cleanup || {};
      const minD = Math.max(1.5, Number(cleanup.delay_min || 3.0)) * 1000;
      const maxD = Math.max(minD + 500, Number(cleanup.delay_max || 5.0) * 1000);
      nextDelay = minD + Math.floor(Math.random() * (maxD - minD));

      if (!IS_DOUYIN) return;
      if (cleanup.paused) {
        refreshCleanupStatusBar();
        return;
      }

      const items = cleanup.items || [];
      if (!items.length) return;
      const job = items[0];

      let actRes;
      if (cleanup.mode === "tab_click") {
        actRes = await sendMsg({
          type: "TAB_CLICK_CLEANUP",
          videoId: job.video_id,
          url: job.url,
          doUncollect: Boolean(job.do_uncollect),
          doUnlike: Boolean(job.do_unlike),
        });
      } else {
        actRes = await sendHookCmd(
          "CLEANUP_ACTION",
          {
            videoId: job.video_id,
            awemeType: job.aweme_type || 0,
            doUncollect: Boolean(job.do_uncollect),
            doUnlike: Boolean(job.do_unlike),
          },
          20000
        );
      }

      if (actRes.paused) {
        await sendMsg({
          type: "REPORT_CLEANUP",
          id: job.id,
          status: "paused",
          did_uncollect: Boolean(actRes.didUncollect),
          did_unlike: Boolean(actRes.didUnlike),
          error: actRes.error || "触发风控/验证码，已暂停自动取消",
        });
        setStatus(`⚠ 自动清理已暂停：${actRes.error || "请检查验证"}（下载不受影响）`, "err");
      } else if (actRes.ok) {
        await sendMsg({
          type: "REPORT_CLEANUP",
          id: job.id,
          status: "done",
          did_uncollect: Boolean(actRes.didUncollect),
          did_unlike: Boolean(actRes.didUnlike),
        });
      } else {
        await sendMsg({
          type: "REPORT_CLEANUP",
          id: job.id,
          status: "failed",
          did_uncollect: Boolean(actRes.didUncollect),
          did_unlike: Boolean(actRes.didUnlike),
          error: actRes.error || "取消操作未成功",
        });
      }
      refreshCleanupStatusBar();
    } finally {
      cleanupBusy = false;
      clearTimeout(cleanupTimer);
      cleanupTimer = setTimeout(runBridgeLoop, IS_DOUYIN ? nextDelay : 12000);
    }
  }

  // ---------- Quark-style Top-Right Video Player Download Button Overlay ----------
  const playerButtonMap = new WeakMap();
  const activePlayerVideos = new Set();

  function ensureQuarkLayer() {
    if (quarkLayerHost) return;
    quarkLayerHost = document.createElement("div");
    quarkLayerHost.id = "udl-quark-layer";
    quarkLayerShadow = quarkLayerHost.attachShadow({ mode: "open" });
    quarkLayerShadow.innerHTML = `
      <style>
        :host {
          all: initial;
          position: fixed;
          inset: 0;
          pointer-events: none;
          z-index: 2147483646;
          font-family: "PingFang SC", "Microsoft YaHei UI", -apple-system, sans-serif;
        }
        .qk-btn {
          position: fixed;
          pointer-events: auto;
          display: inline-flex;
          align-items: center;
          gap: 5px;
          padding: 6px 11px;
          border-radius: 999px;
          border: 1px solid rgba(255,255,255,0.45);
          background: rgba(17, 24, 39, 0.72);
          backdrop-filter: blur(8px);
          -webkit-backdrop-filter: blur(8px);
          color: #fff;
          font-size: 12px;
          font-weight: 700;
          cursor: pointer;
          box-shadow: 0 4px 14px rgba(0, 0, 0, 0.28);
          transition: transform 0.14s, background 0.14s, opacity 0.15s;
          white-space: nowrap;
        }
        .qk-btn:hover {
          background: linear-gradient(135deg, #5b7cfa, #ec4899);
          transform: translateY(-1px) scale(1.03);
        }
        .qk-btn.ok { background: rgba(22, 163, 74, 0.88); }
        .qk-btn.err { background: rgba(225, 29, 72, 0.88); }
      </style>
    `;
    document.documentElement.appendChild(quarkLayerHost);
  }

  function resolvePlayerDownloadTarget(videoEl) {
    const host = location.hostname.toLowerCase();
    if (host.includes("youtube.com") || host.includes("youtu.be") || host.includes("bilibili.com") || host.includes("tiktok.com")) {
      return getActiveVideoUrl();
    }
    if (IS_DOUYIN) {
      return getActiveVideoUrl();
    }
    const directSrc = videoEl.currentSrc || videoEl.src || videoEl.querySelector("source")?.src || "";
    if (directSrc && directSrc.startsWith("http")) {
      return directSrc;
    }
    if (detectedStreams.length > 0) {
      return detectedStreams[0].url;
    }
    return location.href;
  }

  async function handleQuarkButtonClick(videoEl, btn) {
    if (btn.dataset.busy === "1") return;
    btn.dataset.busy = "1";
    btn.textContent = "⏳ 正在解析下载...";
    btn.className = "qk-btn";

    try {
      const targetUrl = resolvePlayerDownloadTarget(videoEl);
      const matchedStream = detectedStreams.find((s) => s.url === targetUrl);
      const r = await sendMsg({
        type: "DOWNLOAD_VIDEO",
        urls: [targetUrl],
        pageUrl: location.href,
        quality: "best",
        title_hint: document.title,
        headers: matchedStream
          ? { Referer: matchedStream.referer || location.href, "User-Agent": matchedStream.userAgent || navigator.userAgent }
          : { Referer: location.href, "User-Agent": navigator.userAgent },
      });
      if (r.ok) {
        btn.textContent = "✅ 已加入最高画质下载";
        btn.className = "qk-btn ok";
      } else {
        btn.textContent = "❌ " + String(r.error || "下载失败").slice(0, 14);
        btn.className = "qk-btn err";
      }
    } finally {
      setTimeout(() => {
        btn.dataset.busy = "0";
        btn.textContent = "⬇ 最高画质下载";
        btn.className = "qk-btn";
      }, 3200);
    }
  }

  function syncQuarkPlayerButtons() {
    const videos = Array.from(document.querySelectorAll("video"));
    const listMode = IS_DOUYIN && isDouyinListPage();
    const keepSet = new Set();

    for (const v of videos) {
      const rect = v.getBoundingClientRect();
      const st = getComputedStyle(v);
      const minW = listMode ? 360 : 220;
      const minH = listMode ? 200 : 130;
      const visible =
        rect.width >= minW &&
        rect.height >= minH &&
        st.display !== "none" &&
        st.visibility !== "hidden" &&
        rect.bottom > 40 &&
        rect.top < window.innerHeight - 40 &&
        rect.right > 40 &&
        rect.left < window.innerWidth - 40;

      if (!visible) continue;
      keepSet.add(v);
      ensureQuarkLayer();
      let btn = playerButtonMap.get(v);
      if (!btn) {
        btn = document.createElement("button");
        btn.className = "qk-btn";
        btn.textContent = "⬇ 最高画质下载";
        btn.title = "东东视频下载工具箱：点击直接以最高清晰度(含声音)下载到本地";
        btn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          ev.preventDefault();
          handleQuarkButtonClick(v, btn);
        });
        quarkLayerShadow.appendChild(btn);
        playerButtonMap.set(v, btn);
        activePlayerVideos.add(v);
      }
      const btnW = btn.offsetWidth || 126;
      const topPos = Math.max(8, Math.round(rect.top + 12));
      const leftPos = Math.max(8, Math.min(window.innerWidth - btnW - 10, Math.round(rect.right - btnW - 12)));
      btn.style.top = `${topPos}px`;
      btn.style.left = `${leftPos}px`;
      btn.style.display = "inline-flex";
    }

    for (const v of Array.from(activePlayerVideos)) {
      if (!keepSet.has(v)) {
        const b = playerButtonMap.get(v);
        if (b) {
          if (!document.contains(v)) {
            b.remove();
            playerButtonMap.delete(v);
            activePlayerVideos.delete(v);
          } else {
            b.style.display = "none";
          }
        }
      }
    }
  }

  async function initCheck() {
    const stResp = await sendMsg({ type: "GET_TAB_STREAMS" });
    if (stResp.ok) detectedStreams = stResp.streams || [];
    if (isKnownVideoSite() || hasVideoElement() || detectedStreams.length > 0) {
      createUI();
      renderStreams();
    }
    syncQuarkPlayerButtons();
    if (IS_DOUYIN || isKnownVideoSite() || hasVideoElement()) {
      sendMsg({ type: "PING_EXTENSION", pageUrl: location.href });
      cleanupTimer = setTimeout(runBridgeLoop, 2200);
    }
    window.addEventListener("scroll", () => syncQuarkPlayerButtons(), { passive: true });
    window.addEventListener("resize", () => syncQuarkPlayerButtons(), { passive: true });
    setInterval(syncQuarkPlayerButtons, 900);
  }

  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    if (msg.type === "GET_ACTIVE_URL") {
      sendResponse({ url: getActiveVideoUrl() });
      return;
    }
    if (msg.type === "STREAMS_UPDATED") {
      sendMsg({ type: "GET_TAB_STREAMS" }).then((r) => {
        if (r.ok) {
          detectedStreams = r.streams || [];
          if (!root && detectedStreams.length > 0) createUI();
          renderStreams();
        }
      });
    }
  });

  let mutationTimer = null;
  const observer = new MutationObserver(() => {
    if (!root && (isKnownVideoSite() || hasVideoElement())) {
      createUI();
    }
    syncQuarkPlayerButtons();
    if (panelOpen && shadow && !mutationTimer) {
      mutationTimer = setTimeout(() => {
        mutationTimer = null;
        if (panelOpen && shadow) updateCollectorUI();
      }, 800);
    }
  });
  observer.observe(document.documentElement, { childList: true, subtree: true });

  initCheck();
})();

