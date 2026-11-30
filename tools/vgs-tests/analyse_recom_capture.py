r"""Audit a raw *.recom.jsonl capture through the production UDP decoder.

Usage:  ..\..\.venv\Scripts\python.exe analyse_recom_capture.py <capture.recom.jsonl> [gdi] [page_type]
"""

from __future__ import annotations

import base64
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from recom_service import RecomUdpService  # noqa: E402


def main(path: Path, target_gdi: int | None = None, target_type: str = "") -> int:
    receiver = RecomUdpService(allowed_ip="")
    records = 0
    invalid_records = 0
    page_types: Counter[str] = Counter()
    result_features: Counter[str] = Counter()
    venue_page_types: Counter[str] = Counter()
    seen_sequences: dict[int, int] = {}
    target_page = None

    with path.open("r", encoding="utf-8", errors="replace") as source:
        for line in source:
            records += 1
            try:
                record = json.loads(line)
                datagram = base64.b64decode(record["raw_b64"], validate=True)
                gdi = int(record.get("gdi") or 0)
            except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                invalid_records += 1
                continue
            receiver.process_datagram(datagram, str(record.get("sender", "")))
            page = receiver.page(gdi) if gdi else None
            if (
                page
                and (target_gdi is None or gdi == target_gdi)
                and (not target_type or page.get("page_type") == target_type)
            ):
                target_page = page
            if not page or seen_sequences.get(gdi) == page.get("sequence"):
                continue
            seen_sequences[gdi] = page.get("sequence")
            page_types[page.get("page_type", "unknown")] += 1
            page_key = f"GDI {gdi} | {page.get('venue') or '(unknown)'} | {page.get('page_type', 'unknown')}"
            venue_page_types[page_key] += 1
            result = page.get("result_page") or {}
            if result:
                result_features["result_pages"] += 1
                if result.get("more_to_come"):
                    result_features["more_to_come"] += 1
                for price in result.get("prices", []):
                    result_features[f"pool_{price.get('pool_code', 'unknown').lower()}"] += 1

    print(json.dumps({
        "file": str(path),
        "records": records,
        "invalid_records": invalid_records,
        "observed_page_types": dict(page_types),
        "venue_page_types": dict(venue_page_types),
        "result_features": dict(result_features),
        "target_page": {
            key: target_page.get(key)
            for key in ("gdi", "venue", "race_number", "page_type", "pool_code", "text", "fields", "live_page")
        } if target_page else None,
        "receiver": receiver.status(),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(
        Path(sys.argv[1]),
        int(sys.argv[2]) if len(sys.argv) > 2 else None,
        sys.argv[3] if len(sys.argv) > 3 else "",
    ))
