r"""Offline decoder check for a REcom log (development fixture only).

Usage:  ..\..\.venv\Scripts\python.exe analyse_recom_log.py <recom.log>
"""

from __future__ import annotations

import json
import re
import struct
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from recom_service import RecomUdpService  # noqa: E402


VIDEO = re.compile(r"VIDEO Msg, TPA:\d+\.\d+\.(\d+) len:\s*(\d+), msn ([A-F])")
HEXROW = re.compile(r"P7\d{2} [0-9A-F]{4} ((?:[0-9A-F]{2} ){1,16})")


def main(path: Path) -> int:
    receiver = RecomUdpService(allowed_ip="")
    page_types = Counter()
    result_features = Counter()
    seen_sequences = {}
    samples = {}
    current: dict[str, object] | None = None
    with path.open("r", encoding="latin-1", errors="ignore") as source:
        for line in source:
            video = VIDEO.search(line)
            if video:
                if current:
                    payload = bytes(current["bytes"])
                    frame = struct.pack(">II", current["gdi"], len(payload)) + payload
                    receiver.process_datagram(frame, "fixture")
                    page = receiver.page(current["gdi"])
                    if page and seen_sequences.get(current["gdi"]) != page.get("sequence"):
                        seen_sequences[current["gdi"]] = page.get("sequence")
                        page_types[page["page_type"]] += 1
                        result = page.get("result_page") or {}
                        if result:
                            result_features["result_pages"] += 1
                            for key in ("substitute_runner", "scratched_runners", "no_race", "more_to_come"):
                                if result.get(key):
                                    result_features[key] += 1
                            for price in result.get("prices", []):
                                result_features[f"status_{price.get('status', 'UNKNOWN').lower()}"] += 1
                        score = len(page.get("carry_ins", {})) + 10 * sum(bool(value) for value in page.get("carry_ins", {}).values())
                        if page.get("result_page"):
                            score += len(page["result_page"].get("prices", [])) + len(page["result_page"].get("finish", {}).get("positions", []))
                        if score > samples.get(page["page_type"], (-1, None))[0]:
                            samples[page["page_type"]] = (score, page)
                current = {"gdi": int(video.group(1)), "length": int(video.group(2)), "bytes": bytearray()}
                continue
            if current and (row := HEXROW.search(line)):
                current["bytes"].extend(int(value, 16) for value in row.group(1).split())
    status = receiver.status()
    print(json.dumps({"file": str(path), "observed_page_types": page_types, "result_features": result_features, "receiver": status}, indent=2, default=dict))
    for page_type in ("pools", "results", "unknown"):
        if page_type in samples:
            page = samples[page_type][1]
            print(json.dumps({"representative": page_type, "venue": page.get("venue"), "race_number": page.get("race_number"), "carry_ins": page.get("carry_ins"), "result_page": page.get("result_page"), "fields": page.get("fields")}, indent=2))
    for gdi in (1, 2, 3):
        page = receiver.page(gdi)
        if page:
            print(json.dumps({key: page.get(key) for key in ("gdi", "sequence", "venue", "race_number", "page_type", "pool_code", "carry_ins", "result_page")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
