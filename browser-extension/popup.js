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

function setMsg(text, kind = "") {
  const el = document.getElementById("msg");
  el.textContent = text;
  el.className = "msg" + (kind ? " " + kind : "");
}

async function init() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  let tabUrl = tab?.url || "";
  if (tab?.id != null && tabUrl.startsWith("http")) {
    try {
      const res = await chrome.tabs.sendMessage(tab.id, { type: "GET_ACTIVE_URL" });
      if (res?.url) tabUrl = res.url;
    } catch {}
  }
  document.getElementById("page-title").textContent = tab?.title || tabUrl || "当前页面";

  sendMsg({ type: "PING_EXTENSION", pageUrl: tabUrl });
  const srv = await sendMsg({ type: "CHECK_SERVER" });
  const dot = document.getElementById("srv-status");
  if (srv.ok) {
    dot.textContent = "客户端已连接";
    dot.className = "dot ok";
  } else {
    dot.textContent = "客户端未运行";
    dot.className = "dot err";
    setMsg("请先双击桌面上的「东东视频下载工具箱」图标", "err");
  }

  let streams = [];
  if (tab?.id != null) {
    const st = await sendMsg({ type: "GET_TAB_STREAMS", tabId: tab.id });
    if (st.ok) streams = st.streams || [];
  }

  if (streams.length > 0) {
    const card = document.getElementById("streams-card");
    const list = document.getElementById("streams-list");
    card.style.display = "block";
    list.innerHTML = streams
      .slice(0, 6)
      .map(
        (s, idx) => `
        <div class="stream-row">
          <span class="stream-url" title="${String(s.url).replace(/"/g, "&quot;")}">[${s.kind}] ${s.url}</span>
          <button class="mini" data-idx="${idx}">下载</button>
        </div>`
      )
      .join("");
    list.querySelectorAll(".mini").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const item = streams[Number(btn.getAttribute("data-idx"))];
        if (!item) return;
        setMsg("正在提交网页视频流...");
        const r = await sendMsg({
          type: "DOWNLOAD_VIDEO",
          urls: [item.url],
          pageUrl: tabUrl,
          quality: "best",
          title_hint: tab?.title,
          headers: { Referer: item.referer || tabUrl, "User-Agent": item.userAgent || navigator.userAgent },
        });
        setMsg(r.ok ? "✓ 已加入下载队列！" : r.error, r.ok ? "ok" : "err");
      });
    });
  }

  document.getElementById("btn-parse").addEventListener("click", async () => {
    setMsg("正在解析可用清晰度...");
    const r = await sendMsg({
      type: "PARSE_VIDEO",
      url: tabUrl,
      pageUrl: tabUrl,
    });
    if (!r.ok) {
      setMsg(r.error, "err");
      return;
    }
    const sel = document.getElementById("quality");
    const baseOpts = [
      { value: "preset:best", label: "🏆 最高可用画质 (推荐)" },
      { value: "preset:1080", label: "1080P 高清" },
      { value: "preset:720", label: "720P 流畅" },
      { value: "preset:480", label: "480P 省流" },
    ];
    const parsedOpts = (r.data?.formats || []).map((f) => ({
      value: `fmt:${f.format_id}`,
      label: `${f.label}${f.has_audio ? "" : " (自动配音轨)"}`,
    }));
    sel.innerHTML = [...baseOpts, ...parsedOpts]
      .map((o) => `<option value="${o.value}">${o.label}</option>`)
      .join("");
    setMsg(`✓ 已识别 ${parsedOpts.length} 个清晰度选项`, "ok");
  });

  document.getElementById("btn-dl").addEventListener("click", async () => {
    const val = document.getElementById("quality").value;
    let quality = "best";
    let format_id = null;
    if (val.startsWith("preset:")) quality = val.slice(7);
    if (val.startsWith("fmt:")) format_id = val.slice(4);

    setMsg("正在加入下载队列...");
    const r = await sendMsg({
      type: "DOWNLOAD_VIDEO",
      urls: [tabUrl],
      pageUrl: tabUrl,
      quality,
      format_id,
      title_hint: tab?.title,
    });
    setMsg(r.ok ? "✓ 已加入下载队列，可打开工具箱看进度！" : r.error, r.ok ? "ok" : "err");
  });

  document.getElementById("btn-open").addEventListener("click", () => {
    sendMsg({ type: "OPEN_DASHBOARD" });
  });
}

init();
