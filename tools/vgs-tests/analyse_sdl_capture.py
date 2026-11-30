"""Summarise the latest pool values in an SDL JSONL capture."""

from __future__ import annotations

import argparse
import base64
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sdl_protocol import parse_frame  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("capture", type=Path)
    parser.add_argument("--venue", action="append", default=[])
    args = parser.parse_args()
    wanted = {value.upper() for value in args.venue}
    latest: dict[tuple[str, int, str], tuple[str, dict]] = {}
    counts: defaultdict[tuple[str, int, str], int] = defaultdict(int)
    errors = 0

    with args.capture.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                record = json.loads(line)
                if not record.get("valid"):
                    continue
                raw = base64.b64decode(record["raw_b64"], validate=True)
                message = parse_frame(raw[1:-1])
                header = message.header
                key = (header.meet_name.strip(), header.race_number, header.message_type)
                counts[key] += 1
                latest[key] = (record["received_at"], message.data)
            except Exception:
                errors += 1

    for key in sorted(latest):
        venue, _race, message_type = key
        if wanted and venue.upper() not in wanted:
            continue
        if message_type not in {"BI", "SP", "TF", "PB", "PT"}:
            continue
        received_at, data = latest[key]
        if message_type == "SP":
            values = {
                code: {
                    "total": pool.get("pool_total"),
                    "entries": [
                        {
                            "runner": item.get("runner"),
                            "probable": item.get("probable"),
                            "low": item.get("low"),
                            "high": item.get("high"),
                        }
                        for item in pool.get("entries", [])
                    ],
                }
                for code, pool in data.get("pools", {}).items()
            }
        elif message_type == "PT":
            values = {
                pool.get("pool_code"): pool.get("amount")
                for pool in data.get("pools", [])
            }
        else:
            values = {
                "pool": data.get("pool_code"),
                "total": data.get("pool_total"),
                "statuses": data.get("statuses"),
            }
        print(key, "frames=", counts[key], received_at, values)
    print("parse_errors=", errors)


if __name__ == "__main__":
    main()
