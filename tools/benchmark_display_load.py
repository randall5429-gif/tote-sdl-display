"""Isolated synthetic HTTP/SDL load check; never connects to live feed ports.

Creates temporary settings/captures and an ephemeral loopback HTTP server.
Compares full-copy/synchronous capture with the optimized production paths.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import pickle
import struct
import sys
import tempfile
import threading
import time
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def seed(server):
    from sdl_protocol import build_frame, parse_frame
    from tote_state import _race_template
    today = datetime.now().astimezone().date().isoformat()
    names = ("SELANGOR", "TOOWOOMBA", "BELMONT", *(f"UNASSIGNED {i}" for i in range(9)))
    for index, name in enumerate(names, 1):
        message = parse_frame(build_frame("BI", "01O", meet_name=name, meet_number=f"{index:05d}")[1:-1])
        server.state.apply(message)
        event = server.state.events[message.header.event_id]
        event.update(track_name=name, performance_date=today, race_count=8)
        for number in range(1, 9):
            race = _race_template(number)
            race.update(status="OPEN", post_time="15:00:00")
            race["runners"] = [{"number": str(runner), "name": f"Runner {runner}"} for runner in range(1, 17)]
            race["pt_pools"] = {
                code: {"pool_code": code, "amount": number * 1000, "received_at": time.time()}
                for code in ("WIN", "PLC", "EX", "TRI", "SPR", "OMN", "TRO", "P03")
            }
            race["pools"] = dict(race["pt_pools"])
            race["probables"] = {"WIN": {"entries": [{"runner": str(runner), "probable": runner * 500}
                                                       for runner in range(1, 17)]}}
            race["feature_probables"] = {code: {"entries": [
                {"runners": [str(i % 16 + 1), str((i + 1) % 16 + 1), str((i + 2) % 16 + 1)], "amount": i * 100}
                for i in range(300)]} for code in ("EX", "TRI", "TRO")}
            event["races"][str(number)] = race
    for gdi, name in enumerate(names[:3], 1):
        fields = ((350, 38, name), (1350, 65, "Race"), (1687, 65, "1"),
                  (960, 120, "Win}Probable"), (260, 160, "1"), (520, 160, "22"))
        payload = bytearray(b"header")
        for x, y, value in fields:
            payload.extend(b"\x0e" + f"4{x:04d}{y:03d}{value}".encode("latin-1"))
        for index in range(0, len(payload), 241):
            body = bytes((ord("A") + index // 241,)) + payload[index:index + 241]
            server.recom.process_datagram(struct.pack(">II", gdi, len(body)) + body,
                                          "fixture", record_capture=False)


class QueueWarnings(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.count = 0
    def emit(self, record):
        if "Task queue depth" in record.getMessage():
            self.count += 1


def run_mode(server, folder, mode, seconds, screens, feed_rate):
    from feed_service import CaptureWriter, FeedService
    from performance import metrics
    from recom_service import RecomUdpService
    from sdl_protocol import build_frame
    from tote_state import ToteState
    from waitress import create_server

    server.state = ToteState()
    server.recom = RecomUdpService(allowed_ip="")
    server.capture = CaptureWriter(folder / mode, buffered=mode == "optimized")
    server.feed = FeedService(server.state, server.capture)
    server._forget_shared_displays()
    seed(server)
    optimized_snapshot = server._display_state_snapshot
    if mode == "baseline":
        server._display_state_snapshot = lambda _: server._state_snapshot()
    # Confirm both paths produce the same values before stressing them.
    baseline = server._venue_view(server.recom.display_snapshot(1), server.state.snapshot(),
                                  server.settings.snapshot(), set(), 1, time.time(), "#38bdf8")["pages"]
    compact = server._venue_view(server.recom.display_snapshot(1), optimized_snapshot([server.recom.display_snapshot(1)]),
                                 server.settings.snapshot(), set(), 1, time.time(), "#38bdf8")["pages"]
    if baseline != compact:
        raise AssertionError("Selective and full-copy display values differ")
    full_bytes = len(pickle.dumps(server.state.snapshot()))
    selective_bytes = len(pickle.dumps(optimized_snapshot([server.recom.display_snapshot(1)])))
    metrics.reset()
    warnings = QueueWarnings()
    queue_logger = logging.getLogger("waitress.queue")
    queue_logger.addHandler(warnings)
    web = create_server(server.app, host="127.0.0.1", port=0, threads=12)
    http_thread = threading.Thread(target=web.run, daemon=True)
    stop = threading.Event()
    errors = []
    latencies = []
    start = time.perf_counter()
    deadline = start + seconds

    def receive_feed():
        number = 0
        next_at = time.perf_counter()
        while not stop.is_set() and time.perf_counter() < deadline:
            number += 1
            frame = build_frame("PT", f"01WINO{number * 100:012d} ", meet_name="SELANGOR", meet_number="00001")
            try:
                server.feed.process_frame(frame[1:-1], "synthetic")
            except Exception as exc:
                errors.append(str(exc))
                return
            next_at += 1 / feed_rate
            stop.wait(max(0, next_at - time.perf_counter()))

    def screen(index):
        channel = ("tv1", "tv2", "tv3", "tv7", "tv8", "tv9")[index % 6]
        # Start together to model the periodic burst when displays reload.
        next_at = start
        while not stop.is_set() and time.perf_counter() < deadline:
            began = time.perf_counter()
            try:
                with urlopen(f"http://127.0.0.1:{web.effective_port}/api/display/{channel}", timeout=5) as response:
                    data = json.load(response)
                    if not data.get("pages"):
                        raise AssertionError(f"{channel} has no cached pages")
                latencies.append((time.perf_counter() - began) * 1000)
            except Exception as exc:
                errors.append(str(exc))
            next_at += 1
            stop.wait(max(0, next_at - time.perf_counter()))

    receiver = threading.Thread(target=receive_feed, daemon=True)
    try:
        http_thread.start()
        receiver.start()
        with ThreadPoolExecutor(max_workers=screens) as pool:
            list(pool.map(screen, range(screens)))
    finally:
        stop.set()
        receiver.join(5)
        web.close()
        web.task_dispatcher.shutdown(timeout=5)
        http_thread.join(5)
        server._display_state_snapshot = optimized_snapshot
        queue_logger.removeHandler(warnings)
        drained = server.capture.close()
    ordered = sorted(latencies)
    return {
        "mode": mode, "synthetic": True, "seconds": seconds, "screens": screens,
        "requests": len(ordered), "errors": errors, "queue_warnings": warnings.count,
        "http_average_ms": round(sum(ordered) / len(ordered), 3) if ordered else None,
        "http_p95_ms": round(ordered[min(len(ordered) - 1, int(len(ordered) * .95))], 3) if ordered else None,
        "full_snapshot_bytes": full_bytes, "selective_snapshot_bytes": selective_bytes,
        "display_values_preserved": True, "capture_drained": drained,
        "capture": server.capture.status(), "valid_frames": server.feed.valid_frames,
        "timings": metrics.snapshot(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=20)
    parser.add_argument("--screens", type=int, default=20)
    parser.add_argument("--feed-rate", type=int, default=100)
    args = parser.parse_args()
    if not 2 <= args.seconds <= 300 or not 1 <= args.screens <= 64 or not 1 <= args.feed_rate <= 1000:
        parser.error("seconds: 2-300; screens: 1-64; feed-rate: 1-1000")
    with tempfile.TemporaryDirectory(prefix="tote-performance-") as temporary:
        folder = Path(temporary)
        os.environ["TOTE_DATA_DIR"] = str(folder / "data")
        import app as server
        results = [run_mode(server, folder, mode, args.seconds, args.screens, args.feed_rate)
                   for mode in ("baseline", "optimized")]
        server.shutdown()
        print(json.dumps(results, indent=2))
        if any(result["errors"] or not result["capture_drained"] for result in results):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
