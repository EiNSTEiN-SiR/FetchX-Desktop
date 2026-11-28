const $ = (id) => document.getElementById(id);
const send = (msg) => chrome.runtime.sendMessage(msg);

function say(text, cls = "muted") {
  $("msg").textContent = text;
  $("msg").className = cls;
}

async function refresh() {
  const { port = 9632, enabled = true, token = "" } = await chrome.storage.local.get(["port", "enabled", "token"]);
  $("port").value = port;
  $("enabled").checked = enabled;
  const ping = await send({ type: "ping" });
  if (!ping.ok) {
    $("state").textContent = "FetchX is not running (or the port is wrong).";
    $("state").className = "err";
    return;
  }
  if (!token) {
    $("state").textContent = `FetchX ${ping.version} found. Not paired yet.`;
    $("state").className = "muted";
    return;
  }
  const st = await send({ type: "status" });
  $("state").textContent = st.ok ? `Connected to FetchX ${ping.version}.` : st.status === 401 ? "Token rejected. Pair again." : st.error;
  $("state").className = st.ok ? "ok" : "err";
}

async function pair(token) {
  say("Pairing...");
  const r = await send({ type: "pair", token });
  say(r.ok ? "Paired." : r.error, r.ok ? "ok" : "err");
  if (r.ok) $("token").value = "";
  refresh();
}

$("pair").addEventListener("click", () => pair());
$("save").addEventListener("click", () => $("token").value.trim() && pair($("token").value.trim()));
$("apply").addEventListener("click", async () => {
  const port = Number($("port").value);
  if (!Number.isInteger(port) || port < 1 || port > 65535) return say("Enter a port between 1 and 65535.", "err");
  await chrome.storage.local.set({ port, enabled: $("enabled").checked, configAt: 0 });
  say("Saved.", "ok");
  refresh();
});
refresh();
