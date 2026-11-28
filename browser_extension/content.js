// Adds a small "Download with FetchX" button in the top-right corner of a playing video.
(() => {
  if (window.top !== window) return;
  const HOST_ID = "fetchx-overlay-host";
  let host = null;
  let button = null;
  let target = null;
  let hideTimer = 0;
  let enabled = false;

  const send = (msg) =>
    new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(msg, (r) => resolve(chrome.runtime.lastError ? { ok: false, error: "extension unavailable" } : r));
      } catch {
        resolve({ ok: false, error: "extension unavailable" });
      }
    });

  function build() {
    host = document.createElement("div");
    host.id = HOST_ID;
    host.style.cssText = "all:initial;position:fixed;z-index:2147483647;display:none;";
    const root = host.attachShadow({ mode: "closed" });
    root.innerHTML = `
      <style>
        button { font: 12px/1 "Segoe UI", system-ui, sans-serif; color: #fff; background: #202023;
          border: 1px solid #3F3F46; border-radius: 4px; padding: 6px 10px; cursor: pointer; }
        button:hover { background: #2B2B30; border-color: #52525B; }
        button:disabled { opacity: .7; cursor: default; }
      </style>
      <button type="button">Download with FetchX</button>`;
    button = root.querySelector("button");
    button.addEventListener("click", async (e) => {
      e.preventDefault();
      e.stopPropagation();
      button.disabled = true;
      button.textContent = "Sending...";
      const url = target && /^https?:/.test(target.currentSrc || "") ? target.currentSrc : undefined;
      const res = await send({ type: "download-video", url });
      button.textContent = res.ok ? "Added to FetchX" : res.error || "Failed";
      setTimeout(() => {
        button.disabled = false;
        button.textContent = "Download with FetchX";
        hide();
      }, 2200);
    });
    host.addEventListener("mouseenter", () => clearTimeout(hideTimer));
    document.documentElement.appendChild(host);
  }

  function show(video) {
    const r = video.getBoundingClientRect();
    if (r.width < 240 || r.height < 135) return;
    if (!host) build();
    target = video;
    clearTimeout(hideTimer);
    const left = Math.max(0, Math.min(window.innerWidth - 170, r.right - 170 - 8));
    host.style.left = `${left}px`;
    host.style.top = `${Math.max(0, r.top + 8)}px`;
    host.style.display = "block";
  }

  function hide() {
    if (host) host.style.display = "none";
  }

  document.addEventListener(
    "mouseover",
    (e) => {
      if (!enabled) return;
      const v = e.target instanceof Element ? e.target.closest("video") : null;
      if (v) show(v);
    },
    true
  );
  document.addEventListener(
    "mouseout",
    (e) => {
      if (e.target instanceof Element && e.target.closest("video")) {
        clearTimeout(hideTimer);
        hideTimer = setTimeout(hide, 1200);
      }
    },
    true
  );
  window.addEventListener("scroll", hide, { passive: true });

  send({ type: "overlay-enabled" }).then((r) => {
    enabled = Boolean(r && r.ok && r.enabled);
  });
  try {
    chrome.storage.onChanged.addListener(() => send({ type: "overlay-enabled" }).then((r) => (enabled = Boolean(r && r.ok && r.enabled))));
  } catch {
    /* ignore */
  }
})();
