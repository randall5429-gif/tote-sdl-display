"""Run the race simulator and the Tote Display server inside one browser tab.

Loaded by sim-worker.js under Pyodide (CPython compiled to WebAssembly). The
production modules run unchanged; only the transport differs from the
desktop simulator:

* REcom pages go straight to ``recom.process_datagram`` instead of UDP.
* SDL frames go straight to ``feed.process_frame`` instead of TCP.
* TV pages and the simulator panel call the Flask app and the simulator API
  through ``handle()`` instead of HTTP.

Browsers cannot start Python threads, so sim-worker.js drives the loops with
timers: ``broadcast()`` every 0.6 s, ``sdl()`` every 2 s and ``readback()``
every second, as the desktop simulator's threads do.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any
from urllib.parse import urlsplit

# In the browser the project files sit next to this module; a desktop test
# run can point TOTE_SIM_ROOT at the project instead.
ROOT = os.environ.get("TOTE_SIM_ROOT") or os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("TOTE_SIM_DATA") or "/tmp/tote-data"

_app: Any = None
_client: Any = None
_sim: Any = None
_sdl_decoder: Any = None


class _NoSocket:
    """Stands in for the REcom UDP socket, which the browser does not have."""

    def close(self) -> None:
        return None


def start() -> str:
    """Import the display server and simulator; returns a short summary."""
    global _app, _client, _sim, _sdl_decoder
    if _sim is not None:
        return "already running"
    os.environ.update({
        "TOTE_DATA_DIR": DATA,
        "TOTE_DISPLAY_SOURCE": "recom",
        "TOTE_HKJC_ENABLED": "0",  # no live HKJC runner lookups from the browser
        "TOTE_RECOM_ALLOWED_IP": "127.0.0.1",
        "TOTE_SDL_MODE": "listen",
    })
    os.makedirs(DATA, exist_ok=True)
    for path in (ROOT, os.path.join(ROOT, "tools", "race-simulator")):
        if path not in sys.path:
            sys.path.insert(0, path)

    import app as tote_app  # the production display server
    import race_simulator as rs
    from sdl_protocol import FrameDecoder

    recom = tote_app.recom
    recom.restore_today()  # nothing to replay; marks the cache ready
    # Captures would need a writer thread, and a browser session has nothing
    # to keep, so the services run without them.
    recom.capture = None
    # The display reports "connected" while the REcom socket is open; there
    # is no socket here, but pages arrive as if there were.
    recom._socket = _NoSocket()
    feed = tote_app.feed
    feed.connected = True
    feed.peer = "in-browser simulator"

    class BrowserSimulator(rs.Simulator):
        def open_socket(self) -> None:
            return None

        def send_datagram(self, packet: bytes) -> None:
            recom.process_datagram(packet, "127.0.0.1")

        def fetch_display(self, tv: int) -> dict[str, Any]:
            response = _client.get(f"/api/display/tv{tv}?t={time.time()}&preview=1")
            if response.status_code != 200:
                raise RuntimeError(f"HTTP {response.status_code}")
            return response.get_json()

        def state(self) -> dict[str, Any]:
            snapshot = super().state()
            snapshot.update(
                recom_endpoint="display server (in this browser)",
                sdl_endpoint="display server (in this browser)",
                display_port=None,
            )
            return snapshot

        def open_windows(self, layout: str = "public") -> str:
            return "Use the buttons in the panel to open the TV windows."

        def close_windows(self, quiet: bool = False) -> None:
            return None

    _app = tote_app
    _sdl_decoder = FrameDecoder()
    _client = tote_app.app.test_client()
    _sim = BrowserSimulator(("in-browser", 0), "in-browser", ("in-browser", 0))
    _sim.sdl_status.update(connected=True, error=None)
    _sim.note(None, "Simulator and display server running in this browser (Pyodide)")
    return f"Python {sys.version.split()[0]}"


def broadcast() -> None:
    _sim.send_batch(_sim.build_batch(), gap=0)


def sdl() -> None:
    frames = _sim.sdl_batch()
    # As the TCP reader does: strip each frame's STX/ETX before processing.
    for payload in _sdl_decoder.feed(b"".join(frames)):
        try:
            _app.feed.process_frame(payload, peer="127.0.0.1", record_capture=False)
        except Exception as exc:  # as feed_service._read_client: keep the feed alive
            _app.feed.frame_processing_errors += 1
            _app.feed.state.note_error(f"SDL frame processing error: {exc}")
    with _sim.lock:
        _sim.sdl_status["frames"] += len(frames)


def readback() -> None:
    _sim.readback_once()


def _json(value: Any, status: int = 200) -> str:
    return json.dumps({"status": status, "content_type": "application/json", "body": json.dumps(value)})


def handle(target: str, method: str, url: str, body: str | None) -> str:
    """Answer one request from a page; returns a JSON response envelope."""
    parts = urlsplit(url)
    path = parts.path
    if target == "simulator":
        # Mirrors make_handler() in race_simulator.py.
        if method == "GET":
            if path == "/api/state":
                return _json(_sim.state())
            return _json({"error": "not found"}, 404)
        try:
            payload = json.loads(body) if body else {}
            return _json(_sim.handle(path, payload))
        except LookupError:
            return _json({"error": "not found"}, 404)
        except (ValueError, TypeError, KeyError) as exc:
            return _json({"error": str(exc)}, 400)
    query = f"?{parts.query}" if parts.query else ""
    response = _client.open(
        path + query,
        method=method,
        data=body if body else None,
        content_type="application/json" if body else None,
    )
    return json.dumps({
        "status": response.status_code,
        "content_type": response.content_type,
        "body": response.get_data(as_text=True),
    })
