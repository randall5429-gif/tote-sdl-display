"""Offline raw-capture decoder audit. No sockets, application, or file writes."""
import argparse
from datetime import datetime, time as clock_time
import json
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from recom_service import KUALA_LUMPUR_TZ, RecomUdpService
from upstream_service import UpstreamService


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--day", default=datetime.now(KUALA_LUMPUR_TZ).date().isoformat())
    args = parser.parse_args()
    day = datetime.fromisoformat(args.day).date()
    at = datetime.combine(day, clock_time(23, 59), KUALA_LUMPUR_TZ).timestamp()
    cache = RecomUdpService(allowed_ip="")
    service = UpstreamService(cache, directories=[args.directory])
    with patch("time.time", return_value=at):
        restored = service.restore_today(args.day)
        results = []
        live = []
        for (meeting_day, venue, race, kind), page in sorted(cache._display_cache.items()):
            if kind == "results":
                results.append(dict(venue=venue, race=race, finish=page.get("finish"), prices=page.get("prices")))
            else:
                live.append(dict(venue=venue, race=race, kind=kind, entries=len(page.get("entries", [])),
                                 total=page.get("pool_total"), carry=page.get("carry_in")))
        print(json.dumps(dict(restored=restored, diagnostics=service.status(),
                              results=results, live=live, displays=cache.status()["displays"]), indent=2))


if __name__ == "__main__":
    main()
