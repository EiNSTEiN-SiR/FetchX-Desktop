// Pure decision logic, kept free of chrome.* so it can be unit-tested with Node.

export const DEFAULT_CONFIG = {
  intercept: true,
  min_size: 0,
  exclude_domains: [],
  extensions: [],
  video_overlay: true,
};

export function hostOf(url) {
  try {
    return new URL(url).hostname.toLowerCase();
  } catch {
    return "";
  }
}

/** True when `host` equals a pattern or is a subdomain of it ("example.com" matches "cdn.example.com"). */
export function hostMatches(host, patterns) {
  return (patterns || []).some((raw) => {
    const p = String(raw).trim().toLowerCase().replace(/^\*?\./, "");
    return p && (host === p || host.endsWith("." + p));
  });
}

export function extensionOf(name) {
  const m = /\.([A-Za-z0-9]{1,8})$/.exec(String(name || "").split(/[?#]/)[0]);
  return m ? m[1].toLowerCase() : "";
}

export function isHttpUrl(url) {
  try {
    const u = new URL(url);
    return u.protocol === "http:" || u.protocol === "https:";
  } catch {
    return false;
  }
}

/**
 * Decide whether FetchX should take over a browser download.
 * item: {url, finalUrl, filename, fileSize, mime}. Returns {intercept, reason}.
 */
export function shouldIntercept(cfg, item) {
  cfg = { ...DEFAULT_CONFIG, ...(cfg || {}) };
  if (!cfg.intercept) return { intercept: false, reason: "disabled" };
  const url = item.finalUrl || item.url;
  if (!isHttpUrl(url)) return { intercept: false, reason: "not an http(s) download" };
  if (hostMatches(hostOf(url), cfg.exclude_domains)) return { intercept: false, reason: "excluded domain" };
  const size = Number(item.fileSize);
  if (cfg.min_size > 0 && size > 0 && size < cfg.min_size) return { intercept: false, reason: "below minimum size" };
  const exts = (cfg.extensions || []).map((e) => String(e).toLowerCase().replace(/^\./, ""));
  if (exts.length) {
    const ext = extensionOf(item.filename) || extensionOf(url);
    if (!exts.includes(ext)) return { intercept: false, reason: "extension not selected" };
  }
  return { intercept: true, reason: "" };
}

const STREAM_RE = /\.(m3u8|mpd)(?:$|[?#])/i;

/** "hls" / "dash" for manifest URLs, else "". */
export function streamKind(url) {
  const m = STREAM_RE.exec(String(url || ""));
  if (!m) return "";
  return m[1].toLowerCase() === "m3u8" ? "hls" : "dash";
}

/** Short label for a detected stream list entry. */
export function streamLabel(url) {
  try {
    const u = new URL(url);
    const leaf = u.pathname.split("/").filter(Boolean).pop() || u.hostname;
    return `${leaf} (${u.hostname})`;
  } catch {
    return String(url);
  }
}
