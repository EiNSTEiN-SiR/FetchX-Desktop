// FetchX service worker: hands downloads and streams to the desktop app over 127.0.0.1.
import { DEFAULT_CONFIG, shouldIntercept, streamKind, streamLabel, isHttpUrl } from "./rules.js";

const DEFAULT_PORT = 9632;
const CONFIG_TTL_MS = 30_000;
const MAX_STREAMS_PER_TAB = 20;

// ---------------------------------------------------------------- storage

async function settings() {
  const s = await chrome.storage.local.get({ token: "", port: DEFAULT_PORT, enabled: true, config: DEFAULT_CONFIG, configAt: 0 });
  return s;
}

function base(port) {
  return `http://127.0.0.1:${port || DEFAULT_PORT}`;
}

// ---------------------------------------------------------------- api

export class ApiError extends Error {
  constructor(message, status = 0) {
    super(message);
    this.status = status;
  }
}

async function api(path, { method = "GET", body, auth = true, timeout = 4000 } = {}) {
  const s = await settings();
  const headers = { "Content-Type": "application/json" };
  if (auth) {
    if (!s.token) throw new ApiError("Not paired with FetchX. Open the extension options to pair.", 401);
    headers.Authorization = `Bearer ${s.token}`;
  }
  let res;
  try {
    res = await fetch(base(s.port) + path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(timeout),
    });
  } catch {
    throw new ApiError("FetchX is not running.", 0);
  }
  let data = {};
  try {
    data = await res.json();
  } catch {
    /* non-JSON error body */
  }
  if (!res.ok || data.ok === false) throw new ApiError(data.error || `FetchX returned ${res.status}`, res.status);
  return data;
}

async function loadConfig(force = false) {
  const s = await settings();
  if (!force && Date.now() - s.configAt < CONFIG_TTL_MS) return s.config;
  try {
    const cfg = await api("/config", { timeout: 1500 });
    await chrome.storage.local.set({ config: cfg, configAt: Date.now() });
    return cfg;
  } catch {
    return s.config; // keep last known settings while FetchX is closed
  }
}

// ---------------------------------------------------------------- cookies / referer

async function cookieHeader(url) {
  try {
    const cookies = await chrome.cookies.getAll({ url });
    return cookies.map((c) => `${c.name}=${c.value}`).join("; ");
  } catch {
    return "";
  }
}

async function requestContext(url, referrer) {
  return {
    referer: referrer || undefined,
    cookies: (await cookieHeader(url)) || undefined,
    user_agent: navigator.userAgent,
  };
}

// ---------------------------------------------------------------- downloads

const handled = new Set(); // download ids we are already processing

async function takeOver(item) {
  const url = item.finalUrl || item.url;
  const ctx = await requestContext(url, item.referrer);
  const name = item.filename ? item.filename.split(/[\\/]/).pop() : undefined;
  return api("/add", {
    method: "POST",
    body: { url, filename: name, size: item.fileSize, mime: item.mime, page_url: item.referrer, ...ctx },
    timeout: 8000,
  });
}

chrome.downloads.onDeterminingFilename.addListener((item, suggest) => {
  if (handled.has(item.id)) return false;
  (async () => {
    let release = true;
    try {
      const s = await settings();
      if (!s.enabled || !s.token) return;
      const cfg = await loadConfig();
      if (!shouldIntercept(cfg, item).intercept) return;
      handled.add(item.id);
      const res = await takeOver(item);
      // FetchX owns the download now (or the user cancelled it in the FetchX dialog).
      release = false;
      await chrome.downloads.cancel(item.id).catch(() => {});
      await chrome.downloads.erase({ id: item.id }).catch(() => {});
      handled.delete(item.id);
      if (res.cancelled) return;
    } catch (err) {
      handled.delete(item.id);
      console.warn("FetchX could not take over the download:", err.message);
      // FetchX unavailable: the browser downloads the file itself.
      await setBadge("!", "#B45309", err.message);
    } finally {
      if (release) suggest();
      else suggest({ filename: item.filename || "", conflictAction: "uniquify" });
    }
  })();
  return true; // suggest() is called asynchronously
});

// ---------------------------------------------------------------- streams (HLS / DASH)

const streams = new Map(); // tabId -> [{url, kind, label, referrer}]

chrome.webRequest.onBeforeRequest.addListener(
  (d) => {
    if (d.tabId < 0) return;
    const kind = streamKind(d.url);
    if (!kind) return;
    const list = streams.get(d.tabId) || [];
    if (list.some((s) => s.url === d.url)) return;
    list.push({ url: d.url, kind, label: streamLabel(d.url), referrer: d.initiator || "" });
    if (list.length > MAX_STREAMS_PER_TAB) list.shift();
    streams.set(d.tabId, list);
    chrome.action.setBadgeBackgroundColor({ tabId: d.tabId, color: "#1F6FB5" });
    chrome.action.setBadgeText({ tabId: d.tabId, text: String(list.length) });
  },
  { urls: ["http://*/*", "https://*/*"], types: ["xmlhttprequest", "media", "other"] }
);

chrome.tabs.onRemoved.addListener((id) => streams.delete(id));
chrome.tabs.onUpdated.addListener((id, change) => {
  if (change.url) streams.delete(id); // navigated away
});

// ---------------------------------------------------------------- actions

async function setBadge(text, color, title) {
  await chrome.action.setBadgeText({ text });
  if (text) await chrome.action.setBadgeBackgroundColor({ color });
  if (title) await chrome.action.setTitle({ title: `FetchX: ${title}` });
  if (text) setTimeout(() => chrome.action.setBadgeText({ text: "" }), 6000);
}

async function notify(title, message) {
  try {
    await chrome.notifications.create({ type: "basic", iconUrl: "icons/128.png", title, message });
  } catch {
    /* notifications are best effort */
  }
}

async function sendLink(url, referrer) {
  const ctx = await requestContext(url, referrer);
  return api("/add", { method: "POST", body: { url, page_url: referrer, ...ctx }, timeout: 8000 });
}

async function sendVideo(url, referrer, title) {
  const ctx = await requestContext(url, referrer);
  return api("/video/add", { method: "POST", body: { url, title, ...ctx }, timeout: 60_000 });
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({ id: "fetchx-link", title: "Download link with FetchX", contexts: ["link"] });
  chrome.contextMenus.create({ id: "fetchx-media", title: "Download media with FetchX", contexts: ["video", "audio", "image"] });
  chrome.contextMenus.create({ id: "fetchx-page", title: "Download video on this page with FetchX", contexts: ["page"] });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  try {
    if (info.menuItemId === "fetchx-link" && info.linkUrl) await sendLink(info.linkUrl, info.pageUrl);
    else if (info.menuItemId === "fetchx-media" && info.srcUrl && isHttpUrl(info.srcUrl)) await sendLink(info.srcUrl, info.pageUrl);
    else if (info.menuItemId === "fetchx-page" && tab?.url) await sendVideo(tab.url, tab.url, tab.title);
    else return;
    await notify("FetchX", "Added to FetchX");
  } catch (err) {
    await notify("FetchX", err.message);
  }
});

// Messages from content script, popup and options page.
chrome.runtime.onMessage.addListener((msg, sender, respond) => {
  (async () => {
    try {
      switch (msg?.type) {
        case "ping":
          respond({ ok: true, ...(await api("/ping", { auth: false, timeout: 1500 })) });
          return;
        case "pair": {
          if (msg.token) {
            await chrome.storage.local.set({ token: String(msg.token).trim() });
          } else {
            const res = await api("/pair", { method: "POST", auth: false });
            await chrome.storage.local.set({ token: res.token });
          }
          await api("/status"); // verify
          await loadConfig(true);
          respond({ ok: true });
          return;
        }
        case "status":
          respond({ ok: true, ...(await api("/status", { timeout: 1500 })) });
          return;
        case "streams":
          respond({ ok: true, streams: streams.get(msg.tabId) || [] });
          return;
        case "overlay-enabled": {
          const s = await settings();
          const cfg = await loadConfig();
          respond({ ok: true, enabled: Boolean(s.enabled && s.token && cfg.video_overlay) });
          return;
        }
        case "download-video": {
          const tabId = sender.tab?.id;
          const detected = tabId !== undefined ? streams.get(tabId) || [] : [];
          const url = msg.url && isHttpUrl(msg.url) ? msg.url : detected[0]?.url || sender.tab?.url;
          await sendVideo(url, sender.tab?.url, sender.tab?.title);
          respond({ ok: true });
          return;
        }
        case "download-url":
          await sendLink(msg.url, msg.referrer);
          respond({ ok: true });
          return;
        case "refresh-config":
          await loadConfig(true);
          respond({ ok: true });
          return;
        default:
          respond({ ok: false, error: "unknown message" });
      }
    } catch (err) {
      respond({ ok: false, error: err.message, status: err.status });
    }
  })();
  return true;
});
