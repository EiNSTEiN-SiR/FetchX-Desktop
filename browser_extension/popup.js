const $ = (id) => document.getElementById(id);
const send = (msg) => chrome.runtime.sendMessage(msg);

function say(text, cls = "muted") {
  $("msg").textContent = text;
  $("msg").className = cls;
}

async function init() {
  const { enabled = true, token = "" } = await chrome.storage.local.get(["enabled", "token"]);
  $("enabled").checked = enabled;
  $("enabled").addEventListener("change", (e) => chrome.storage.local.set({ enabled: e.target.checked }));
  $("options").addEventListener("click", () => chrome.runtime.openOptionsPage());

  const ping = await send({ type: "ping" });
  if (!ping.ok) {
    $("state").textContent = "FetchX is not running.";
    $("state").className = "err";
  } else if (!token) {
    $("state").textContent = "Not paired. Open Options to pair.";
    $("state").className = "err";
  } else {
    const st = await send({ type: "status" });
    if (st.ok) {
      $("state").textContent = `Connected. ${st.active} active, ${st.queued} queued.`;
      $("state").className = "ok";
      $("page").disabled = false;
    } else {
      $("state").textContent = st.status === 401 ? "Token rejected. Pair again in Options." : st.error;
      $("state").className = "err";
    }
  }

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab) return;
  $("page").addEventListener("click", async () => {
    $("page").disabled = true;
    say("Reading video info...");
    const r = await send({ type: "download-video", url: tab.url });
    say(r.ok ? "Added to FetchX." : r.error, r.ok ? "ok" : "err");
    $("page").disabled = false;
  });

  const res = await send({ type: "streams", tabId: tab.id });
  const list = res.streams || [];
  if (list.length) {
    $("streams").textContent = "";
    $("streams").className = "";
    for (const s of list) {
      const row = document.createElement("div");
      row.className = "stream";
      const tag = document.createElement("span");
      tag.className = "tag";
      tag.style.flex = "none";
      tag.textContent = s.kind.toUpperCase();
      const label = document.createElement("span");
      label.textContent = s.label;
      label.title = s.url;
      const btn = document.createElement("button");
      btn.textContent = "Download";
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        const r = await send({ type: "download-url", url: s.url, referrer: tab.url });
        say(r.ok ? "Added to FetchX." : r.error, r.ok ? "ok" : "err");
        btn.disabled = false;
      });
      row.append(tag, label, btn);
      $("streams").append(row);
    }
  }
}
init();
