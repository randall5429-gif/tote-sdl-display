"""Replay SDL captures in memory and measure the current capture policy.

No sockets are opened and no capture records are written or deleted.
Usage: python tools/audit_sdl_capture.py <capture directory> --date YYYY-MM-DD
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import feed_service
from feed_service import CaptureWriter, FeedService
from tote_state import ToteState


class MemorySegment:
    def __init__(self, replay_state):
        self.replay_state = replay_state

    def open(self, _mode):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def write(self, encoded):
        record = json.loads(encoded)
        if record["valid"]:
            raw = base64.b64decode(record["raw_b64"])
            self.replay_state.apply(feed_service.parse_frame(raw[1:-1]))


class AuditCapture(CaptureWriter):
    def __init__(self):
        super().__init__(Path("."), daily_max_mb=1_000_000)
        self.replay_state = ToteState()
        self.segment = MemorySegment(self.replay_state)
        self.kept_by_type = Counter()

    def _sync_day_locked(self, now):
        day = now.strftime("%Y-%m-%d")
        if day != self._active_day:
            self._active_day = day
            self._last_digest.clear()
            self._daily_bytes = 0

    def _segment_locked(self, _now):
        return self.segment

    def write(self, raw_frame, *args, **kwargs):
        outcome = super().write(raw_frame, *args, **kwargs)
        if outcome == "written":
            self.kept_by_type[raw_frame[9:11].decode("ascii", errors="replace")] += 1
        return outcome


class CaptureClock:
    current = datetime.now().astimezone()

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current


def capture_order(path):
    match = re.search(r"-(\d+)\.sdl\.jsonl$", path.name)
    return int(match.group(1)) if match else 1


def pool_and_card_values(events):
    # Arrival times/feed clocks are intentionally sampled, whereas tote
    # values, card identities, selections and result content must survive.
    def content(value):
        if isinstance(value, dict):
            return {key: content(item) for key, item in value.items() if not key.endswith("_at")}
        if isinstance(value, list):
            return [content(item) for item in value]
        return value

    fields = ("runners", "offered_pools", "multi_pools", "pt_pools", "probables",
              "feature_probables", "matrix_probables", "guarantees", "finish", "prices")
    return {
        event_id: {
            "track_name": event["track_name"],
            "performance_date": event["performance_date"],
            "carryovers": content(event["carryovers"]),
            "races": {number: {key: content(race.get(key)) for key in fields}
                      for number, race in event["races"].items()},
        }
        for event_id, event in events.items()
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--date", required=True)
    args = parser.parse_args()
    datetime.strptime(args.date, "%Y-%m-%d")
    files = sorted(args.directory.glob(f"{args.date}*.sdl.jsonl"), key=capture_order)
    if not files:
        parser.error("no SDL capture files match this date")
    writer = AuditCapture()
    state = ToteState()
    service = FeedService(state, writer)
    records = invalid_records = recovered = original_bytes = 0
    error_counts = Counter()
    real_datetime = feed_service.datetime
    real_monotonic = feed_service.time.monotonic
    started = time.perf_counter()
    try:
        feed_service.datetime = CaptureClock
        feed_service.time.monotonic = lambda: CaptureClock.current.timestamp()
        for path in files:
            with path.open("rb") as handle:
                for line in handle:
                    original_bytes += len(line)
                    records += 1
                    try:
                        record = json.loads(line)
                        CaptureClock.current = datetime.fromisoformat(record["received_at"])
                        raw = base64.b64decode(record["raw_b64"], validate=True)
                        if raw[:1] != b"\x02" or raw[-1:] != b"\x03":
                            raise ValueError("missing frame delimiters")
                    except (KeyError, ValueError, TypeError) as exc:
                        invalid_records += 1
                        error_counts[str(exc).split(":", 1)[0]] += 1
                        continue
                    valid = service.process_frame(raw[1:-1], record.get("peer", "audit"))
                    if valid and not record.get("valid"):
                        recovered += 1
                    elif not valid:
                        try:
                            feed_service.parse_frame(raw[1:-1])
                        except ValueError as exc:
                            error_counts[str(exc).split(":", 1)[0]] += 1
    finally:
        feed_service.datetime = real_datetime
        feed_service.time.monotonic = real_monotonic
    values_preserved = pool_and_card_values(state.events) == pool_and_card_values(writer.replay_state.events)
    print(json.dumps({
        "files": len(files),
        "input_records": records,
        "decoded_records": service.valid_frames,
        "recovered_previously_rejected": recovered,
        "remaining_rejections": service.received_frames - service.valid_frames,
        "invalid_capture_records": invalid_records,
        "remaining_errors": dict(error_counts),
        "original_bytes": original_bytes,
        "estimated_capture_bytes": writer.written_bytes,
        "estimated_reduction_percent": round(100 * (1 - writer.written_bytes / original_bytes), 2),
        "kept_records": writer.written_records,
        "skipped_duplicates": writer.skipped_duplicates,
        "kept_records_by_type": dict(writer.kept_by_type),
        "pool_card_and_result_values_preserved": values_preserved,
        "elapsed_seconds": round(time.perf_counter() - started, 2),
    }, indent=2))
    if not values_preserved:
        raise SystemExit("Capture replay changed pool/card/result values")


if __name__ == "__main__":
    main()
