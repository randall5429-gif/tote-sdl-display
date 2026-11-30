"""Offline 11 October HK dashboard. No tote sockets, captures or live HKJC calls."""
from __future__ import annotations

import argparse
from collections import deque
import copy
import importlib
import json
import os
from pathlib import Path
import random
import secrets
import sys
import tempfile
import threading
import time
import webbrowser

TOOL_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = TOOL_ROOT.parents[1]
MEETING_DATE = "2026-10-11"


class Simulation:
    def __init__(self):
        # Set isolation BEFORE importing app; never call app.run(). No producer
        # listener/restore is started. Even settings live in an owned temp folder.
        if "app" in sys.modules:
            raise RuntimeError("Run simulator in its own process, not inside the live server")
        self.runtime = tempfile.TemporaryDirectory(prefix="rstc-hkjc-sim-")
        os.environ.update(TOTE_DATA_DIR=self.runtime.name, TOTE_DISPLAY_SOURCE="upstream",
                          TOTE_HKJC_ENABLED="0", TOTE_DISPLAY_LAUNCHER_ENABLED="0")
        sys.path.insert(0, str(PROJECT_ROOT))
        sys.path.insert(0, str(PROJECT_ROOT / "tools" / "race-simulator"))
        self.engine = importlib.import_module("race_simulator")
        self.server = importlib.import_module("app")
        from flask import abort, g, jsonify, request
        self.fixture = json.loads((TOOL_ROOT / "meeting-20261011.json").read_text(encoding="utf-8"))
        self.cards = {row["number"]: row for row in self.fixture["races"]}
        if set(self.cards) != set(range(1, 12)) or self.fixture["meeting_date"] != MEETING_DATE:
            raise ValueError("Expected the complete 11 October scenario")
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker = None
        self.reset()
        app = self.server.app

        @app.before_request
        def simulator_only():
            # No production control panel, replay, launcher or login actions.
            allowed = request.path in {"/", "/simulator", "/api/simulator", "/api/simulator/action", "/api/hkjc",
                                      "/display/hkjc", "/display/hkjc/local", "/display/hkjc/esi",
                                      "/api/display/hkjc/local", "/api/display/hkjc/esi", "/simulator-check"}
            if not allowed and not request.path.startswith("/static/"):
                abort(404)
            if request.host.split(":", 1)[0] not in {"127.0.0.1", "localhost"}:
                abort(403)
            self.lock.acquire()
            g.simulation_locked = True

        @app.teardown_request
        def release_simulation(_error):
            if getattr(g, "simulation_locked", False):
                self.lock.release()
                g.simulation_locked = False

        @app.get("/simulator")
        def controls():
            return (TOOL_ROOT / "controls.html").read_text(encoding="utf-8").replace("__SIM_TOKEN__", self.token)

        app.view_functions["index"] = controls

        @app.get("/api/simulator")
        def status():
            return jsonify(self.snapshot())

        @app.post("/api/simulator/action")
        def action():
            if not secrets.compare_digest(request.headers.get("X-Simulator-Token", ""), self.token):
                abort(403)
            if request.content_length is None or request.content_length > 4096:
                abort(413)
            body = request.get_json(silent=True)
            if not isinstance(body, dict):
                abort(400)
            try:
                self.action(body)
            except (ValueError, TypeError, KeyError) as exc:
                return jsonify(error=str(exc)), 400
            return jsonify(self.snapshot())

        @app.after_request
        def label_simulation(response):
            response.headers["Cache-Control"] = "no-store"
            if request.path.startswith("/display/hkjc") and response.status_code == 200 and not (
                request.path != "/display/hkjc" and request.args.get("preview") == "1"
            ):
                html = response.get_data(as_text=True)
                banner = ('<div id="simulation-banner" style="height:24px;display:flex;align-items:center;'
                          'justify-content:center;background:#70490a;color:white;font:700 12px Arial;'
                          'position:relative;z-index:999">SIMULATION · 11 OCT 2026 · NOT LIVE</div>')
                style = '<style>.hk-dashboard{height:calc(100dvh - 24px)!important}#display{height:calc(100dvh - 24px)!important}</style>'
                response.set_data(html.replace("</head>", style + "</head>").replace("<body>", "<body>" + banner))
            return response

    def reset(self):
        from recom_service import RecomUdpService
        from tote_state import ToteState
        from hkjc_service import HkjcRunnerService
        with self.lock:
            server = self.server
            server.recom = RecomUdpService(host="127.0.0.1", allowed_ip="", stale_seconds=60)
            # Override just these simulated instances' calendar, not OS/global time.
            server.recom._meeting_day = lambda _stamp: MEETING_DATE
            server.state = ToteState()
            server.state.prune_events = lambda _before: 0
            server.upstream.cache = server.recom
            server.upstream.context_day = MEETING_DATE
            server.upstream.track = "shatin"
            server.upstream.context_revision += 1
            server.hkjc_runners = HkjcRunnerService(enabled=False)
            server._hkjc_races.clear()
            server._frozen_outputs.clear()
            self.paused = {"local": False, "esi": False}
            self.metadata_outage = False
            self.auto = False
            self.auto_step_at = time.monotonic() + 20
            self.last_action = "Loaded offline Sha Tin meeting; no live connections"
            self.meetings = {}
            random.seed(20261011)
            for name, number, venue, sdl_name in (
                ("local", 21, "Hk Local Pool", "RSTC HONG KONG 2023"),
                ("esi", 22, "621Hk Direct", "RSTC HK ESI"),
            ):
                m = self.engine.Meeting(number, 2, venue, len(self.cards[1]["runners"]), sdl_name)
                m.races_total = 11
                m.pools_enabled = {code: code in {"WIN", "PLA", "FCT", "TFC", "TRF", "QAT", "QPS", "TRO"}
                                   for code in self.engine.POOLS}
                m.guarantees = {"TRF": 50_000} if name == "local" else {}
                m.carry_ins = {"QAT": 3034} if name == "local" else {}
                m.post_at = time.time() + 600
                m.place_bets(3 if name == "local" else 40)
                self.meetings[name] = m
            self.refresh_cards()
            self.publish_all()

    def refresh_cards(self):
        service = self.server.hkjc_runners
        cards = copy.deepcopy(self.cards)
        local = self.meetings["local"]
        for row in cards[local.race]["runners"]:
            if row["number"] in local.scratched:
                row["status"] = "SCRATCHED"
        with service.lock:
            service.meetings[(MEETING_DATE, "ST")] = {
                "cards": {number: (card, time.time()) for number, card in cards.items()},
                "next_at": float("inf"), "failures": int(self.metadata_outage),
            }

    def inject(self, meeting, payload, stamp):
        for packet in self.engine.datagrams(meeting.gdi, payload):
            self.server.recom.process_datagram(packet, "127.0.0.1", record_capture=False,
                                               invoke_callback=False, received_at=stamp,
                                               bypass_sender_filter=True)

    def sdl(self, meeting, stamp, source=False):
        from sdl_protocol import build_frame, parse_frame
        betting = meeting.phase == "betting"
        info = f"10112026122000123000{'TURF':<5}{'TEST':<6}{'OPEN' if betting else 'CLOSED':<8}"
        statuses = "".join("F" if race < meeting.race else "C" if race == meeting.race and not betting else "O"
                           for race in range(1, 12))
        pools = [(pool.sdl_code, meeting.pool_totals[code]) for code, pool in self.engine.POOLS.items()
                 if meeting.pools_enabled[code]]
        totals = f"{len(pools):02d}" + "".join(f"{code:<3}{'O' if betting else 'C'}{amount:012d} "
                                                 for code, amount in pools)
        header = {"meet_name": "SHA TIN ( HK)" if source else meeting.sdl_meet_name,
                  "meet_number": "00023" if source else f"{meeting.id:05d}", "race_number": meeting.race}
        frames = [("RI", info), ("BI", f"11{statuses}"), ("PT", totals)]
        if meeting.venue == "621Hk Direct":
            frames += self.engine.sdl_probables(meeting)
        for kind, body in frames:
            frame = build_frame(kind, body, **header)
            self.server.state.apply(parse_frame(frame[1:-1]), received_at=stamp)

    def publish(self, pool, stamp=None):
        m = self.meetings[pool]
        now = time.time()
        stamp = now if stamp is None else stamp
        self.sdl(m, stamp)
        if pool == "esi":
            self.sdl(m, stamp, source=True)
        if m.result:
            for page in self.engine.result_parts(m):
                if m.result.get("no_race"):
                    page = page.replace(b"NO}RACE", b"RACE}ABANDONED")
                self.inject(m, page, stamp)
        else:
            # In-memory decoder injection. No UDP forwarding even to localhost.
            self.inject(m, self.engine.odds_page(m, now), stamp)
            self.inject(m, self.engine.probable_page(m, now, False), stamp)
            self.inject(m, self.engine.probable_page(m, now, True), stamp)
            for code in ("FCT", "TFC", "TRF"):
                if m.feature_entries(code):
                    self.inject(m, self.engine.feature_page(m, now, code), stamp)
            self.inject(m, self.engine.qat_pays_page(m, now), stamp)
            self.inject(m, self.engine.pools_page(m, now), stamp)
        self.server._forget_shared_displays()

    def publish_all(self):
        for pool in self.meetings:
            if not self.paused[pool]:
                self.publish(pool)

    def age_pool(self, pool):
        """Exercise outage immediately, ageing only this venue's last-good data."""
        stamp = time.time() - 180
        key = "hongkong" if pool == "local" else "621hkdirect"
        cache = self.server.recom
        with cache._lock:
            for (_day, venue, _race, _kind), page in cache._display_cache.items():
                if venue == key:
                    page["last_seen_at"] = page["received_at"] = stamp
            for gdi, history in cache._gdi_history.items():
                cache._gdi_history[gdi] = deque((stamp if venue == key else at, venue) for at, venue in history)
            for assignment in cache._assignments.values():
                if assignment.get("venue_key") == key:
                    assignment["last_seen_at"] = stamp
        self.sdl(self.meetings[pool], stamp)
        if pool == "esi":
            self.sdl(self.meetings[pool], stamp, source=True)
        self.server._forget_shared_displays()

    def advance(self, pool):
        m = self.meetings[pool]
        if m.race >= 11:
            raise ValueError("Race 11 is the final race; use Reset to start again")
        m.race += 1
        m.runner_count = len(self.cards[m.race]["runners"])
        m.new_field()
        m.result = None
        m.phase = "betting"
        m.post_at = time.time() + 600
        m.place_bets(3 if pool == "local" else 40)

    def declare(self, pool, abandoned=False):
        m = self.meetings[pool]
        order = m.weighted_finish() if not abandoned else []
        m.result = {"order": order, "no_race": abandoned,
                    "dividends": m.suggested_dividends(order, abandoned),
                    "scratched": sorted(m.scratched), "declared_at": time.time()}
        m.phase = "results"

    def action(self, body):
        with self.lock:
            action = body.get("action")
            if action == "reset":
                self.reset()
                return
            pool = body.get("pool", "local")
            if pool not in {"local", "esi", "both"}:
                raise ValueError("Choose HK Local, HK ESI or both")
            selected = ["local", "esi"] if pool == "both" else [pool]
            if action == "next" and any(self.meetings[p].race >= 11 for p in selected):
                raise ValueError("Race 11 is the final race; use Reset")
            if action in {"bet", "scratch", "guarantee-small", "guarantee-large"} and any(
                self.meetings[p].phase != "betting" for p in selected
            ):
                raise ValueError("Open betting is required for bets, scratches and guarantee tests")
            if action == "scratch":
                for p in selected:
                    m = self.meetings[p]
                    runner = int(body.get("runner", m.runner_count))
                    if not 1 <= runner <= m.runner_count or runner in m.scratched:
                        raise ValueError("Choose an active runner")
                    if len(m.active_runners()) <= 4:
                        raise ValueError("Keep at least four runners for this test")
            if action == "auto":
                self.auto = not self.auto
                self.auto_step_at = time.monotonic() + 20
            elif action == "metadata-outage":
                self.metadata_outage = not self.metadata_outage
            elif action == "pause":
                for p in selected:
                    if not self.paused[p]:
                        self.age_pool(p)
                    self.paused[p] = not self.paused[p]
            elif action in {"next", "bet", "close", "results", "abandon", "scratch", "guarantee-small", "guarantee-large"}:
                for p in selected:
                    m = self.meetings[p]
                    if action == "next":
                        self.advance(p)
                    elif action == "bet":
                        if m.phase != "betting":
                            raise ValueError("Bets only available while betting is open")
                        m.place_bets(30)
                    elif action == "close":
                        m.phase = "running"
                    elif action in {"results", "abandon"}:
                        self.declare(p, action == "abandon")
                    elif action == "scratch":
                        if m.phase != "betting":
                            raise ValueError("Scratch before closing betting or declaring results")
                        runner = int(body.get("runner", m.runner_count))
                        if not 1 <= runner <= m.runner_count or runner in m.scratched:
                            raise ValueError("Choose an active runner")
                        if len(m.active_runners()) <= 4:
                            raise ValueError("Keep at least four runners for this test")
                        m.scratched.add(runner)
                    else:
                        m.guarantees["TRF"] = 50_000
                        m.pool_totals["TRF"] = 1200 if action == "guarantee-small" else 60_000
                        m.units["TRF"].clear()
                        m.units["TRF"][tuple(m.active_runners()[:3])] = m.pool_totals["TRF"] // 200
            else:
                raise ValueError("Unknown simulator action")
            self.refresh_cards()
            self.publish_all()
            self.last_action = f"{action}: {pool}"

    def snapshot(self):
        with self.lock:
            return {"simulation": True, "meeting_date": MEETING_DATE, "venue": "Sha Tin",
                    "notice": self.fixture["notice"], "metadata_outage": self.metadata_outage,
                    "auto": self.auto, "last_action": self.last_action,
                    "racing_race": self.server._hkjc_context()["race_number"],
                    "pools": {p: {"race": m.race, "phase": m.phase, "paused": self.paused[p],
                                  "runners": m.runner_count, "scratched": sorted(m.scratched),
                                  "totals": m.pool_totals, "guarantees": m.guarantees,
                                  "carry_ins": m.carry_ins} for p, m in self.meetings.items()}}

    def start(self):
        def tick():
            while not self.stop.wait(5):
                with self.lock:
                    if self.auto and time.monotonic() >= self.auto_step_at:
                        local = self.meetings["local"]
                        if local.phase == "betting":
                            self.action({"action": "close", "pool": "both"})
                        elif local.phase == "running":
                            self.action({"action": "results", "pool": "both"})
                        elif any(m.race >= 11 for m in self.meetings.values()):
                            self.auto = False
                        else:
                            self.action({"action": "next", "pool": "both"})
                        self.auto_step_at = time.monotonic() + 20
                    self.refresh_cards()
                    self.publish_all()
        self.worker = threading.Thread(target=tick, name="hkjc-simulation", daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(7)
        self.server.shutdown()
        self.runtime.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18030)
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args()
    from waitress import create_server
    simulation = Simulation()
    try:
        http = create_server(simulation.server.app, host="127.0.0.1", port=args.port, threads=4,
                             max_request_body_size=4096)
        simulation.start()
        url = f"http://127.0.0.1:{http.effective_port}"
        print(f"OFFLINE SIMULATION - SHA TIN - 11 OCTOBER 2026\nControls: {url}/\nDashboard: {url}/display/hkjc", flush=True)
        print("No live sockets, HKJC requests, production data or REcom changes. Ctrl+C stops safely.", flush=True)
        if args.open_browser:
            webbrowser.open(url)
            webbrowser.open(url + "/display/hkjc")
        try:
            http.run()
        except KeyboardInterrupt:
            pass
        finally:
            http.close()
    finally:
        simulation.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
