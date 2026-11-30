// Browser build (GitHub Pages) of the race simulator: connects a page to the
// simulator and display server running in sim-worker.js.
//
//   <script src="sim-client.js" data-target="simulator" data-host="1">
//     The control panel. data-host starts the worker (one tab at a time).
//   <script src="sim-client.js" data-target="display">
//     A TV (tv.html). Its /api/... requests go to the display server.
//
// Requests to /api/... travel over the "tote-sim" BroadcastChannel, so TV
// previews, TV windows and TV tabs opened from the panel all share the one
// simulator.
(() => {
  "use strict";
  const script = document.currentScript;
  const target = script?.dataset.target || "display";
  const isHost = script?.dataset.host === "1";
  const build = script?.dataset.build || "";
  const channel = new BroadcastChannel("tote-sim");
  const waiting = new Map();
  let nextId = 0;
  let status = {ready: false, text: "Connecting to the simulator…", error: null};
  let heardRuntime = false;

  // ----- status overlay --------------------------------------------------
  let overlay = null;
  function showStatus() {
    if (status.ready) { overlay?.remove(); overlay = null; return; }
    if (!document.body) return;
    if (!overlay) {
      overlay = document.createElement("div");
      overlay.setAttribute("role", "status");
      overlay.style.cssText = "position:fixed;inset:0;z-index:99999;display:grid;place-items:center;"
        + "background:rgba(8,12,20,.92);color:#e5e7eb;font:16px/1.5 system-ui,sans-serif;text-align:center;padding:24px";
      document.body.appendChild(overlay);
    }
    const detail = status.error
      ? `<p style="color:#fca5a5;max-width:40em;word-break:break-word">${escapeHtml(status.error)}</p><p><button type="button" onclick="location.reload()">Try again</button></p>`
      : "";
    const hint = !isHost && !heardRuntime
      ? `<p style="opacity:.75">This screen is driven by the race simulator. <a style="color:#7dd3fc" href="index.html" target="_blank">Open the control panel</a> and keep it open.</p>`
      : "";
    overlay.innerHTML = `<div><b style="font-size:20px">Race Simulator</b><p>${escapeHtml(status.text)}</p>${detail}${hint}</div>`;
  }
  const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
  document.addEventListener("DOMContentLoaded", showStatus);

  channel.onmessage = ({data}) => {
    if (!data) return;
    if (data.type === "status") {
      heardRuntime = true;
      status = data;
      showStatus();
    } else if (data.type === "response" && waiting.has(data.id)) {
      const {resolve, timer} = waiting.get(data.id);
      clearTimeout(timer);
      waiting.delete(data.id);
      resolve(new Response(data.body, {status: data.status, headers: {"Content-Type": data.content_type || "text/plain"}}));
    }
  };

  // ----- fetch ------------------------------------------------------------
  const prefix = `${Math.random().toString(36).slice(2)}-`;
  const nativeFetch = window.fetch.bind(window);
  window.fetch = (input, init = {}) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input?.url;
    if (typeof url !== "string" || !url.startsWith("/api/")) return nativeFetch(input, init);
    return new Promise((resolve, reject) => {
      const id = prefix + (nextId++);
      const timer = setTimeout(() => {
        waiting.delete(id);
        reject(new Error(status.ready ? "The simulator did not answer" : status.text));
      }, status.ready ? 10000 : 120000);
      waiting.set(id, {resolve, timer});
      channel.postMessage({
        type: "request", id, target,
        method: (init.method || "GET").toUpperCase(),
        url,
        body: typeof init.body === "string" ? init.body : null,
      });
    });
  };

  // ----- the runtime (control panel tab only) -----------------------------
  function startWorker() {
    window.toteSimWorker = new Worker(`sim-worker.js?v=${encodeURIComponent(build)}`, {type: "module"});
  }
  if (isHost) {
    if (navigator.locks) {
      navigator.locks.request("tote-sim-host", {ifAvailable: true}, lock => {
        if (lock) { startWorker(); return new Promise(() => {}); }
        // Another tab already runs the simulator; this panel drives that
        // one, and takes over (fresh meetings) if that tab is closed.
        status = {...status, text: "Connecting to the simulator running in another tab…"};
        showStatus();
        navigator.locks.request("tote-sim-host", () => {
          status = {ready: false, text: "The other simulator tab closed; restarting here…", error: null};
          showStatus();
          startWorker();
          return new Promise(() => {});
        });
        return null;
      });
    } else {
      startWorker();
    }
  }
  const ping = () => { if (!status.ready) channel.postMessage({type: "ping"}); };
  ping();
  setInterval(ping, 2000);

  // ----- TV windows ---------------------------------------------------------
  let wall = null;
  const LAYOUTS = {public: [3, 1], individual: [3, 2], split: [3, 2]};
  window.TOTE_WEB = {
    tvUrl: (tv, preview = false) => `tv.html?tv=tv${tv}${preview ? "&preview=1" : ""}`,
    allUrl: () => "wall.html?layout=split",
    openWindows(kind) {
      if (kind === "close") {
        if (wall && !wall.closed) wall.close();
        wall = null;
        return "";
      }
      // One window holding the TVs: browsers allow one pop-up per click.
      const [columns, rows] = LAYOUTS[kind] || LAYOUTS.public;
      const width = Math.min(screen.availWidth || 1600, 1600);
      const height = Math.min(screen.availHeight || 900, Math.round(width / columns * 3 / 4 * rows) + 40);
      wall = window.open(`wall.html?layout=${encodeURIComponent(kind)}`, "tote-sim-tvs",
        `popup,width=${width},height=${height}`);
      if (!wall) return "The browser blocked the TV window. Allow pop-ups for this site, or use the TV links.";
      wall.focus();
      return "";
    },
  };
})();
