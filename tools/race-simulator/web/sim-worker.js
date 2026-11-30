// Hosts the race simulator and the Tote Display server (Python, via Pyodide)
// for the browser build. Pages talk to it over the "tote-sim" BroadcastChannel:
// the panel tab that starts this worker, its TV previews, and TV windows or
// tabs opened from it. See sim-client.js for the other end.
// A module worker: Pyodide 314+ does not run in classic workers.

const PYODIDE_VERSION = "314.0.8";
const PYODIDE_URL = `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`;
const PYTHON_PACKAGES = ["flask>=3.1,<4"];
const ROOT = "/home/pyodide/tote";

const channel = new BroadcastChannel("tote-sim");
let status = {ready: false, text: "Starting…", error: null};
let bridge = null;
const pending = [];
// Set by the build (sim-worker.js?v=<build>) so a new deploy fetches new code.
const BUILD = new URLSearchParams(self.location.search).get("v") || String(Date.now());

function setStatus(update) {
  status = {...status, ...update};
  channel.postMessage({type: "status", ...status});
}

function answer(request) {
  let reply;
  try {
    const raw = bridge.handle(request.target, request.method || "GET", request.url, request.body ?? null);
    reply = JSON.parse(raw);
  } catch (error) {
    reply = {status: 500, content_type: "application/json", body: JSON.stringify({error: String(error)})};
  }
  channel.postMessage({type: "response", id: request.id, ...reply});
}

channel.onmessage = ({data}) => {
  if (!data) return;
  if (data.type === "ping") {
    channel.postMessage({type: "status", ...status});
  } else if (data.type === "request") {
    if (status.ready) answer(data);
    else pending.push(data);
  }
};

function every(ms, task, name) {
  setInterval(() => {
    try { task(); } catch (error) { console.error(`${name} failed`, error); }
  }, ms);
}

async function importPyodide() {
  const url = `${PYODIDE_URL}pyodide.mjs`;
  try {
    return await import(url);
  } catch (error) {
    // Some embedded browsers refuse cross-origin script imports in a
    // worker but allow fetch; load the same file from a blob instead.
    const response = await fetch(url);
    if (!response.ok) throw error;
    return import(URL.createObjectURL(new Blob([await response.text()], {type: "text/javascript"})));
  }
}

async function boot() {
  try {
    setStatus({text: "Loading Python runtime (first visit downloads about 10 MB)…"});
    const {loadPyodide} = await importPyodide();
    const pyodide = await loadPyodide({indexURL: PYODIDE_URL});

    setStatus({text: "Installing Flask…"});
    await pyodide.loadPackage("micropip");
    const micropip = pyodide.pyimport("micropip");
    await micropip.install(PYTHON_PACKAGES);

    setStatus({text: "Loading the Tote Display server and simulator…"});
    const response = await fetch(`python.zip?v=${BUILD}`, {cache: "no-cache"});
    if (!response.ok) throw new Error(`python.zip: HTTP ${response.status}`);
    pyodide.FS.mkdirTree(ROOT);
    pyodide.unpackArchive(await response.arrayBuffer(), "zip", {extractDir: ROOT});
    pyodide.runPython(`import sys; sys.path.insert(0, ${JSON.stringify(ROOT)})`);
    bridge = pyodide.pyimport("sim_bridge");
    const version = bridge.start();

    // The desktop simulator's three threads, as timers.
    every(600, () => bridge.broadcast(), "REcom broadcast");
    every(2000, () => bridge.sdl(), "SDL feed");
    every(1000, () => bridge.readback(), "display readback");
    bridge.broadcast();
    bridge.sdl();

    setStatus({ready: true, text: `Running (${version})`});
    pending.splice(0).forEach(answer);
  } catch (error) {
    console.error(error);
    setStatus({ready: false, error: String(error && error.message || error), text: "The simulator could not start."});
  }
}

boot();
