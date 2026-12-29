(() => {
  if (window.__udlHookInstalled) return;
  window.__udlHookInstalled = true;

  const templates = {};
  const DEFAULT_QUERY = {
    device_platform: "webapp",
    aid: "6383",
    channel: "channel_pc_web",
    pc_client_type: "1",
    version_code: "190500",
    version_name: "19.5.0",
    cookie_enabled: "true",
    platform: "PC",
  };
  let lastCommonParams = { ...DEFAULT_QUERY };
  let lastCsrfToken = "";
  const extraAuthHeaders = {};
  const installedAt = Date.now();

  function parseJsonPreserveBigIds(rawText) {
    if (!rawText || typeof rawText !== "string") return null;
    // Quote 16+ digit integer values so 64-bit collects_id / aweme_id never lose precision in JS
    const safe = rawText.replace(/([:\[,]\s*)(-?\d{16,})(\s*[,\]\}])/g, '$1"$2"$3');
    return JSON.parse(safe);
  }

  function classifyApiUrl(url) {
    if (!url || typeof url !== "string") return null;
    const u = url.toLowerCase();
    if (u.includes("/aweme/v1/web/aweme/favorite")) return "favorite";
    if (u.includes("/aweme/v1/web/collects/video/list") || u.includes("/aweme/v1/web/aweme/listcollection")) {
      return "collects";
    }
    if (u.includes("/aweme/v1/web/collects/list")) return "collects_folders";
    if (u.includes("/aweme/v1/web/aweme/post")) return "post";
    if (u.includes("/aweme/v1/web/history/read") || u.includes("/aweme/v1/web/aweme/history")) return "history";
    if (u.includes("/aweme/v1/web/aweme/detail")) return "detail";
    if (u.includes("/aweme/v1/web/aweme/collect/")) return "action_collect";
    if (u.includes("/aweme/v1/web/commit/item/digg/")) return "action_digg";
    return null;
  }

  function harvestSecurityHeaders(rawHeaders) {
    if (!rawHeaders) return {};
    const safeHeaders = {};
    const entries =
      rawHeaders instanceof Headers
        ? Array.from(rawHeaders.entries())
        : Array.isArray(rawHeaders)
        ? rawHeaders
        : Object.entries(rawHeaders);
    for (const [k, v] of entries) {
      const kl = String(k).toLowerCase();
      const val = String(v || "");
      if (!val) continue;
      if (kl === "x-secsdk-csrf-token") {
        lastCsrfToken = val;
        safeHeaders[kl] = val;
      } else if (kl === "uifid" || kl === "accept" || kl === "content-type") {
        safeHeaders[kl] = val;
      } else if (kl.startsWith("bd-ticket-guard-")) {
        extraAuthHeaders[kl] = val;
        safeHeaders[kl] = val;
      }
    }
    return safeHeaders;
  }

  function saveTemplate(kind, reqUrl, rawHeaders) {
    try {
      const u = new URL(reqUrl, location.origin);
      const safeHeaders = harvestSecurityHeaders(rawHeaders);
      if (kind) {
        templates[kind] = {
          origin: u.origin,
          pathname: u.pathname,
          params: Object.fromEntries(u.searchParams.entries()),
          headers: safeHeaders,
          rawUrl: u.toString(),
        };
      }
      for (const k of [
        "device_platform",
        "aid",
        "channel",
        "pc_client_type",
        "version_code",
        "version_name",
        "cookie_enabled",
        "platform",
        "webid",
        "msToken",
        "uifid",
        "fp",
      ]) {
        if (u.searchParams.has(k)) {
          lastCommonParams[k] = u.searchParams.get(k);
        }
      }
    } catch {}
  }

  function emit(kind, reqUrl, data, extra = {}) {
    try {
      if (!data || typeof data !== "object") return;
      window.postMessage(
        {
          __udl_hook: true,
          kind,
          reqUrl: String(reqUrl || ""),
          data,
          ...extra,
        },
        "*"
      );
    } catch {}
  }

  function replyCmd(reqId, payload) {
    window.postMessage({ __udl_cmd_res: true, reqId, ...payload }, "*");
  }

  function buildUrl(kind, defaultPath, overrides = {}, dropSigned = true) {
    const tpl = templates[kind];
    const base = tpl ? `${tpl.origin}${tpl.pathname}` : `${location.origin}${defaultPath}`;
    const params = new URLSearchParams(tpl ? { ...lastCommonParams, ...tpl.params } : { ...lastCommonParams });
    if (dropSigned) {
      params.delete("a_bogus");
      params.delete("X-Bogus");
      params.delete("_signature");
    }
    for (const [k, v] of Object.entries(overrides)) {
      if (v === null || typeof v === "undefined" || v === "") {
        params.delete(k);
      } else {
        params.set(k, String(v));
      }
    }
    return `${base}?${params.toString()}`;
  }

  function isRiskOrCaptcha(status, json, text) {
    if (status === 403 || status === 429) return "HTTP " + status + " 风控/限流";
    if (json && typeof json === "object") {
      const sc = Number(json.status_code);
      if ([8, 2154, 10000, 3002060, 2096].includes(sc)) {
        if (sc === 8) {
          return `抖音登录态失效或令牌过期 (code=8 ${json.status_msg || "用户未登录"})`.trim();
        }
        return `抖音风控或登录状态异常 (code=${sc} ${json.status_msg || ""})`.trim();
      }
      if (json.verify_data || json.vc_type) {
        return "触发抖音安全验证";
      }
      return "";
    }
    const t = String(text || "").toLowerCase();
    if (t.includes("captcha") || t.includes("verify_check") || t.includes("baxia") || t.includes("<html")) {
      return "触发抖音验证码或网页校验";
    }
    return "";
  }

  function xhrJson(url, options = {}) {
    return new Promise((resolve) => {
      try {
        const xhr = new XMLHttpRequest();
        xhr.__udlSkipEmit = true;
        xhr.open(options.method || "GET", url, true);
        xhr.withCredentials = true;
        const hdrs = options.headers || {};
        for (const [k, v] of Object.entries(hdrs)) {
          if (v) {
            try {
              xhr.setRequestHeader(k, String(v));
            } catch {}
          }
        }
        xhr.onreadystatechange = function () {
          if (xhr.readyState !== 4) return;
          try {
            const csrf = xhr.getResponseHeader && xhr.getResponseHeader("x-secsdk-csrf-token");
            if (csrf) lastCsrfToken = csrf;
          } catch {}
          const rawText = xhr.responseText || "";
          let json = null;
          try {
            json = parseJsonPreserveBigIds(rawText);
          } catch {}
          resolve({ status: xhr.status, ok: xhr.status >= 200 && xhr.status < 300, json, rawText });
        };
        xhr.onerror = () => resolve({ status: 0, ok: false, json: null, rawText: "" });
        xhr.send(options.body || null);
      } catch {
        resolve({ status: 0, ok: false, json: null, rawText: "" });
      }
    });
  }

  async function ensureCsrfToken(endpointUrl, forceRefresh = false) {
    if (forceRefresh) lastCsrfToken = "";
    if (lastCsrfToken) return lastCsrfToken;
    try {
      const fetchFn = window.fetch !== wrappedFetch ? window.fetch : origFetch;
      const resp = await fetchFn.call(window, endpointUrl, {
        method: "HEAD",
        credentials: "include",
        headers: { "x-secsdk-csrf-request": "1" },
      });
      const tok = resp.headers && resp.headers.get && resp.headers.get("x-secsdk-csrf-token");
      if (tok) lastCsrfToken = tok;
    } catch {}
    return lastCsrfToken;
  }

  async function signedRequestJson(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const hdrs = { ...(options.headers || {}) };
    if (method === "POST") {
      Object.assign(hdrs, extraAuthHeaders, options.headers || {});
      if (!hdrs["x-secsdk-csrf-token"]) {
        const tok = await ensureCsrfToken(url);
        if (tok) hdrs["x-secsdk-csrf-token"] = tok;
      }
    }

    const reqOpts = { ...options, headers: hdrs, credentials: "include" };

    if (typeof window.fetch === "function" && window.fetch !== wrappedFetch) {
      const resp = await window.fetch(url, reqOpts);
      try {
        const csrf = resp.headers && resp.headers.get && resp.headers.get("x-secsdk-csrf-token");
        if (csrf) lastCsrfToken = csrf;
      } catch {}
      const rawText = await resp.text();
      let json = null;
      try {
        json = parseJsonPreserveBigIds(rawText);
      } catch {}
      if (resp.status !== 403) {
        return { status: resp.status, ok: resp.ok, json, rawText };
      }
      if (typeof XMLHttpRequest !== "undefined" && XMLHttpRequest.prototype.send !== wrappedXhrSend) {
        return xhrJson(url, reqOpts);
      }
      return { status: resp.status, ok: resp.ok, json, rawText };
    }

    if (typeof XMLHttpRequest !== "undefined" && XMLHttpRequest.prototype.send !== wrappedXhrSend) {
      return xhrJson(url, reqOpts);
    }

    const resp = await origFetch.call(window, url, reqOpts);
    const rawText = await resp.text();
    let json = null;
    try {
      json = parseJsonPreserveBigIds(rawText);
    } catch {}
    return { status: resp.status, ok: resp.ok, json, rawText };
  }

  async function handleRefreshFolders(reqId) {
    const allFolders = [];
    let cursor = 0;
    for (let page = 0; page < 15; page++) {
      const url = buildUrl("collects_folders", "/aweme/v1/web/collects/list/", { cursor, count: 50 });
      const res = await signedRequestJson(url);
      const risk = isRiskOrCaptcha(res.status, res.json, res.rawText);
      if (risk || !res.json) {
        replyCmd(reqId, { ok: false, paused: Boolean(risk), error: risk || "收藏夹列表接口返回异常" });
        return;
      }
      const list = res.json.collects_list || [];
      allFolders.push(...list);
      emit("collects_folders", url, res.json, { source: "refresh" });
      if (!res.json.has_more || list.length === 0) break;
      cursor = res.json.cursor ?? cursor + list.length;
    }
    replyCmd(reqId, { ok: true, count: allFolders.length });
  }

  async function handleFetchList(reqId, payload) {
    const { listKind, collectsId, secUserId, maxPages = 40, startCursor = 0 } = payload || {};
    let defaultPath = "/aweme/v1/web/collects/video/list/";
    let baseOverrides = { count: 20 };
    if (listKind === "favorite") {
      defaultPath = "/aweme/v1/web/aweme/favorite/";
      if (secUserId) baseOverrides.sec_user_id = secUserId;
    } else if (listKind === "post") {
      defaultPath = "/aweme/v1/web/aweme/post/";
      if (secUserId) baseOverrides.sec_user_id = secUserId;
    } else if (listKind === "history") {
      defaultPath = "/aweme/v1/web/history/read/";
    } else {
      if (!collectsId || collectsId === "all") {
        defaultPath = "/aweme/v1/web/aweme/listcollection/";
      } else {
        baseOverrides.collects_id = String(collectsId);
      }
    }

    let cursor = startCursor !== "" && startCursor !== null && typeof startCursor !== "undefined" ? startCursor : 0;
    let totalFetched = 0;
    let lastHasMore = false;
    let expectedTotal = 0;
    const cap = Math.max(1, Math.min(Number(maxPages || 40), 900));

    for (let page = 0; page < cap; page++) {
      if (window.__udlAbortCollect) {
        replyCmd(reqId, {
          ok: true,
          aborted: true,
          fetched: totalFetched,
          expectedTotal,
          hasMore: lastHasMore,
          cursor: String(cursor),
        });
        window.__udlAbortCollect = false;
        return;
      }

      const overrides = { ...baseOverrides };
      if (listKind === "post" || listKind === "favorite") {
        overrides.max_cursor = cursor;
      } else {
        overrides.cursor = cursor;
      }
      const url = buildUrl(listKind, defaultPath, overrides);
      const res = await signedRequestJson(url);
      const risk = isRiskOrCaptcha(res.status, res.json, res.rawText);
      if (risk || !res.json) {
        replyCmd(reqId, {
          ok: false,
          paused: Boolean(risk),
          error: risk || "接口未返回有效列表数据",
          fetched: totalFetched,
          cursor: String(cursor),
          hasMore: true,
        });
        return;
      }
      const rawList =
        res.json.aweme_list ||
        res.json.collects_video_list ||
        res.json.aweme_infos ||
        res.json.list ||
        [];
      if (page === 0 && typeof res.json.status_code !== "undefined" && Number(res.json.status_code) !== 0) {
        replyCmd(reqId, {
          ok: false,
          error: `抖音接口拒绝 (code=${res.json.status_code} ${res.json.status_msg || ""})`.trim(),
          fetched: totalFetched,
          cursor: String(cursor),
        });
        return;
      }

      totalFetched += rawList.length;
      if (typeof res.json.total === "number" && res.json.total > 0) {
        expectedTotal = res.json.total;
      }
      lastHasMore = res.json.has_more === 1 || res.json.has_more === true;
      const nextCursor =
        listKind === "post" || listKind === "favorite"
          ? res.json.max_cursor
          : res.json.cursor;

      emit(listKind, url, res.json, {
        source: "refresh",
        reqCollectsId: collectsId ? String(collectsId) : "",
        nextCursor: nextCursor !== undefined ? String(nextCursor) : String(cursor),
        pageHasMore: lastHasMore,
      });

      if (!lastHasMore || rawList.length === 0 || typeof nextCursor === "undefined" || String(nextCursor) === String(cursor)) {
        cursor = nextCursor !== undefined ? nextCursor : cursor;
        break;
      }
      cursor = nextCursor;
      const pauseMs = page > 60 ? 450 : 320;
      await new Promise((r) => setTimeout(r, pauseMs));
    }

    replyCmd(reqId, {
      ok: true,
      fetched: totalFetched,
      expectedTotal,
      hasMore: lastHasMore,
      cursor: String(cursor),
    });
  }

  async function handleFetchDetailLive(reqId, payload) {
    const videoId = String((payload && payload.videoId) || "").trim();
    if (!videoId) {
      replyCmd(reqId, { ok: false, error: "缺少作品 ID" });
      return;
    }
    const url = buildUrl("detail", "/aweme/v1/web/aweme/detail/", { aweme_id: videoId });
    const res = await signedRequestJson(url);
    const risk = isRiskOrCaptcha(res.status, res.json, res.rawText);
    if (risk) {
      replyCmd(reqId, { ok: false, paused: true, error: risk });
      return;
    }
    if (!res.json || typeof res.json !== "object") {
      replyCmd(reqId, { ok: false, error: "无法获取详情接口数据" });
      return;
    }
    if (res.json.filter_detail && res.json.filter_detail.filter_reason) {
      replyCmd(reqId, { ok: false, deleted: true, error: `原作品已失效或设为私密（${res.json.filter_detail.filter_reason}）` });
      return;
    }
    if (!res.json.aweme_detail) {
      const sc = Number(res.json.status_code);
      if ([2, 10200, 2053].includes(sc) || (sc !== 8 && res.json.status_msg)) {
        replyCmd(reqId, { ok: false, deleted: true, error: `原作品已删除或设为私密 (code=${sc} ${res.json.status_msg || ""})`.trim() });
      } else {
        replyCmd(reqId, { ok: false, error: sc === 8 ? "抖音登录态暂未就绪 (code=8)" : "作品详情为空" });
      }
      return;
    }
    replyCmd(reqId, { ok: true, detail: res.json.aweme_detail });
  }

  async function waitForPageWarmup() {
    const hasAuthHint = () =>
      Boolean(lastCsrfToken || lastCommonParams.msToken || lastCommonParams.uifid || Object.keys(extraAuthHeaders).length);
    const maxWaitEnd = installedAt + 3500;
    while (!hasAuthHint() && Date.now() < maxWaitEnd) {
      await new Promise((r) => setTimeout(r, 350));
    }
  }

  async function postCleanupWithRetry(url, body, tplHeaders) {
    const makeOpts = (overrideHdrs = {}) => ({
      method: "POST",
      headers: {
        "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
        accept: "application/json, text/plain, */*",
        ...tplHeaders,
        ...overrideHdrs,
      },
      body,
    });

    let res = await signedRequestJson(url, makeOpts());
    const sc = res && res.json ? Number(res.json.status_code) : NaN;
    if (res && (res.status === 403 || sc === 8)) {
      await new Promise((r) => setTimeout(r, 700));
      const freshTok = await ensureCsrfToken(url, true);
      await new Promise((r) => setTimeout(r, 350));
      const retryHdrs = freshTok ? { "x-secsdk-csrf-token": freshTok } : {};
      res = await signedRequestJson(url, makeOpts(retryHdrs));
    }
    return res;
  }

  async function handleCleanupAction(reqId, payload) {
    const { videoId, awemeType = 0, doUncollect, doUnlike } = payload || {};
    if (!videoId) {
      replyCmd(reqId, { ok: false, error: "缺少作品 ID" });
      return;
    }

    await waitForPageWarmup();

    let didUncollect = false;
    let didUnlike = false;
    const errors = [];

    if (doUncollect) {
      const url = buildUrl("action_collect", "/aweme/v1/web/aweme/collect/", {});
      const tplHeaders = (templates.action_collect && templates.action_collect.headers) || {};
      const body = new URLSearchParams({
        aweme_id: String(videoId),
        aweme_type: String(awemeType || 0),
        action: "0",
      }).toString();
      const res = await postCleanupWithRetry(url, body, tplHeaders);
      const risk = isRiskOrCaptcha(res.status, res.json, res.rawText);
      if (risk) {
        replyCmd(reqId, { ok: false, paused: true, didUncollect, didUnlike, error: risk });
        return;
      }
      if (res.ok && res.json && Number(res.json.status_code) === 0) {
        didUncollect = true;
      } else {
        errors.push(`取消收藏失败(${res.status}${res.json ? " code=" + res.json.status_code : ""})`);
      }
    }

    if (doUnlike) {
      if (doUncollect) {
        await new Promise((r) => setTimeout(r, 650 + Math.floor(Math.random() * 550)));
      }
      const url = buildUrl("action_digg", "/aweme/v1/web/commit/item/digg/", {});
      const tplHeaders = (templates.action_digg && templates.action_digg.headers) || {};
      const body = new URLSearchParams({
        aweme_id: String(videoId),
        item_type: "0",
        type: "0",
      }).toString();
      const res = await postCleanupWithRetry(url, body, tplHeaders);
      const risk = isRiskOrCaptcha(res.status, res.json, res.rawText);
      if (risk) {
        replyCmd(reqId, { ok: false, paused: true, didUncollect, didUnlike, error: risk });
        return;
      }
      if (res.ok && res.json && Number(res.json.status_code) === 0) {
        didUnlike = true;
      } else {
        errors.push(`取消点赞失败(${res.status}${res.json ? " code=" + res.json.status_code : ""})`);
      }
    }

    const fullyOk = (!doUncollect || didUncollect) && (!doUnlike || didUnlike);
    replyCmd(reqId, {
      ok: fullyOk,
      didUncollect,
      didUnlike,
      error: errors.join("；"),
    });
  }

  window.addEventListener("message", (ev) => {
    if (ev.source !== window || !ev.data || !ev.data.__udl_cmd) return;
    const { cmd, reqId, payload } = ev.data;
    if (cmd === "ABORT_COLLECT") {
      window.__udlAbortCollect = true;
      replyCmd(reqId, { ok: true });
    } else if (cmd === "REFRESH_FOLDERS") {
      handleRefreshFolders(reqId).catch((e) => replyCmd(reqId, { ok: false, error: e.message || "刷新收藏夹失败" }));
    } else if (cmd === "FETCH_LIST") {
      window.__udlAbortCollect = false;
      handleFetchList(reqId, payload).catch((e) => replyCmd(reqId, { ok: false, error: e.message || "拉取列表失败" }));
    } else if (cmd === "FETCH_DETAIL_LIVE") {
      handleFetchDetailLive(reqId, payload).catch((e) => replyCmd(reqId, { ok: false, error: e.message || "读取作品详情失败" }));
    } else if (cmd === "CLEANUP_ACTION") {
      handleCleanupAction(reqId, payload).catch((e) => replyCmd(reqId, { ok: false, error: e.message || "取消操作失败" }));
    }
  });

  // Hook window.fetch
  const origFetch = window.fetch;
  let wrappedFetch = null;
  if (typeof origFetch === "function") {
    wrappedFetch = async function (...args) {
      const reqUrl = typeof args[0] === "string" ? args[0] : args[0]?.url || "";
      const init = args[1] || {};
      const kind = classifyApiUrl(reqUrl);
      if (kind || reqUrl.includes("/aweme/")) {
        saveTemplate(kind, reqUrl, init.headers || args[0]?.headers);
      }
      const resp = await origFetch.apply(this, args);
      try {
        const csrf = resp?.headers?.get?.("x-secsdk-csrf-token");
        if (csrf) lastCsrfToken = csrf;
        if (kind && !kind.startsWith("action_") && resp && resp.ok) {
          resp
            .clone()
            .text()
            .then((txt) => {
              const json = parseJsonPreserveBigIds(txt);
              if (json) emit(kind, reqUrl, json);
            })
            .catch(() => {});
        }
      } catch {}
      return resp;
    };
    window.fetch = wrappedFetch;
  }

  // Hook XMLHttpRequest
  const origOpen = XMLHttpRequest.prototype.open;
  const origSetHeader = XMLHttpRequest.prototype.setRequestHeader;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__udlUrl = url;
    this.__udlHeaders = {};
    return origOpen.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.setRequestHeader = function (name, value) {
    if (this.__udlHeaders && name) {
      this.__udlHeaders[name] = value;
      harvestSecurityHeaders({ [name]: value });
    }
    return origSetHeader.call(this, name, value);
  };
  const wrappedXhrSend = function (...args) {
    const kind = classifyApiUrl(this.__udlUrl);
    if (kind || (this.__udlUrl && String(this.__udlUrl).includes("/aweme/"))) {
      saveTemplate(kind, this.__udlUrl, this.__udlHeaders);
    }
    this.addEventListener("load", function () {
      try {
        const csrf = this.getResponseHeader && this.getResponseHeader("x-secsdk-csrf-token");
        if (csrf) lastCsrfToken = csrf;
        if (!this.__udlSkipEmit && kind && !kind.startsWith("action_") && this.status >= 200 && this.status < 300 && this.responseText) {
          const json = parseJsonPreserveBigIds(this.responseText);
          if (json) emit(kind, this.__udlUrl, json);
        }
      } catch {}
    });
    return origSend.apply(this, args);
  };
  XMLHttpRequest.prototype.send = wrappedXhrSend;
})();
