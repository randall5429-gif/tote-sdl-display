"""Unofficial HKJC runner metadata; never odds, pools, dividends or tote writes.

One bounded background lookup per meeting, shared across all TV browsers.
"""
from __future__ import annotations

import copy
from datetime import date
import json
import threading
import time
from urllib.request import Request, urlopen


RUNNER_QUERY = """query RstcRunnerCard($date: String, $venueCode: String) {
  raceMeetings(date: $date, venueCode: $venueCode) {
    date venueCode races {
      no raceName_en raceName_ch postTime distance raceClass_en go_en
      raceCourse { description_en }
      runners {
        no standbyNo name_en name_ch status barrierDrawNumber handicapWeight
        jockey { name_en } trainer { name_en }
      }
    }
  }
}"""


def fetch_meeting(day, venue):
    body = json.dumps({"query": RUNNER_QUERY, "variables": {"date": day, "venueCode": venue}}).encode()
    request = Request("https://info.cld.hkjc.com/graphql/base/", data=body, headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "User-Agent": "RSTC-Runner-Display/1.0",
    })
    with urlopen(request, timeout=8) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("Runner response exceeded size limit")
    return json.loads(raw)


def text(value):
    return str(value or "").strip()[:160]


def integer(value, low=1, high=40):
    if isinstance(value, bool):
        return None
    try:
        number = int(str(value))
        return number if low <= number <= high else None
    except (ValueError, TypeError):
        return None


def decode_meeting(payload, day, venue):
    """Validate race cards independently; bad/empty refreshes retain good cards."""
    if not isinstance(payload, dict) or payload.get("errors"):
        raise ValueError("HKJC returned an invalid response")
    meetings = (payload.get("data") or {}).get("raceMeetings")
    if not isinstance(meetings, list):
        raise ValueError("Missing race meetings")
    matches = [m for m in meetings if isinstance(m, dict)
               and str(m.get("date") or "")[:10] == day and m.get("venueCode") == venue]
    if len(matches) != 1 or not isinstance(matches[0].get("races"), list):
        raise ValueError("No unique matching meeting")
    decoded, duplicates = {}, set()
    for race in matches[0]["races"]:
        if not isinstance(race, dict):
            continue
        number, runners = integer(race.get("no"), high=20), race.get("runners")
        if number is None or not isinstance(runners, list) or not 1 <= len(runners) <= 40:
            continue
        if number in decoded:
            duplicates.add(number)
        entries, seen = [], set()
        for runner in runners:
            if not isinstance(runner, dict):
                break
            runner_number = integer(runner.get("no"))
            name = text(runner.get("name_en")) or text(runner.get("name_ch"))
            if runner_number is None or runner_number in seen or not name:
                break
            seen.add(runner_number)
            jockey, trainer = runner.get("jockey"), runner.get("trainer")
            entries.append({
                "number": runner_number, "name": name, "name_ch": text(runner.get("name_ch")),
                "jockey": text(jockey.get("name_en")) if isinstance(jockey, dict) else "",
                "trainer": text(trainer.get("name_en")) if isinstance(trainer, dict) else "",
                "draw": integer(runner.get("barrierDrawNumber")), "weight": text(runner.get("handicapWeight")),
                "status": text(runner.get("status")), "reserve": bool(integer(runner.get("standbyNo"))),
            })
        else:
            course = race.get("raceCourse")
            decoded[number] = {
                "number": number, "name": text(race.get("raceName_en")), "name_ch": text(race.get("raceName_ch")),
                "post_time": text(race.get("postTime")), "distance": text(race.get("distance")),
                "class": text(race.get("raceClass_en")), "going": text(race.get("go_en")),
                "course": text(course.get("description_en")) if isinstance(course, dict) else "",
                "runners": sorted(entries, key=lambda entry: entry["number"]),
            }
    for number in duplicates:
        decoded.pop(number, None)
    if not decoded:
        raise ValueError("No complete runner cards")
    return decoded


class HkjcRunnerService:
    def __init__(self, fetcher=fetch_meeting, enabled=True, refresh_seconds=60):
        self.fetcher, self.enabled = fetcher, enabled
        self.refresh_seconds = max(60, refresh_seconds)
        self.lock, self.meetings, self.busy = threading.RLock(), {}, False

    def snapshot(self, day, venue, race):
        try:
            valid_day = date.fromisoformat(day).isoformat() == day
        except (TypeError, ValueError):
            valid_day = False
        if not valid_day or venue not in {"HV", "ST"} or integer(race, high=20) is None:
            return {"state": "waiting", "race": None, "updated_at": None,
                    "message": "Waiting for HK Local race and track information"}
        now = time.time()
        with self.lock:
            self.meetings = {key: value for key, value in self.meetings.items() if key[0] == day}
            key = (day, venue)
            meeting = self.meetings.setdefault(key, {"cards": {}, "next_at": 0, "failures": 0})
            if self.enabled and not self.busy and now >= meeting["next_at"]:
                self.busy, meeting["next_at"] = True, now + self.refresh_seconds
                threading.Thread(target=self._refresh, args=(key,), name="hkjc-runners", daemon=True).start()
            cached = meeting["cards"].get(int(race))
            stamp = cached[1] if cached else None
            stale = bool(stamp and (now - stamp > 120 or meeting["failures"]))
            state = "stale" if stale else "ready" if cached else "disabled" if not self.enabled else "unavailable" if meeting["failures"] else "loading"
            return {"state": state, "race": copy.deepcopy(cached[0]) if cached else None,
                    "updated_at": stamp, "source": "HKJC runner information", "message": {
                        "stale": "Showing last good HKJC runner information", "ready": "Race selected by HK Local",
                        "loading": "Loading runner information for this race",
                        "unavailable": "Runner information unavailable · Retrying automatically",
                        "disabled": "HKJC runner lookup is disabled",
                    }[state]}

    def _refresh(self, key):
        try:
            cards = decode_meeting(self.fetcher(*key), *key)
            with self.lock:
                if key in self.meetings:
                    meeting = self.meetings[key]
                    meeting["cards"].update({number: (card, time.time()) for number, card in cards.items()})
                    meeting["failures"], meeting["next_at"] = 0, time.time() + self.refresh_seconds
        except Exception:
            with self.lock:
                if key in self.meetings:
                    meeting = self.meetings[key]
                    meeting["failures"] += 1
                    meeting["next_at"] = time.time() + min(600, 60 * 2 ** min(meeting["failures"] - 1, 4))
        finally:
            with self.lock:
                self.busy = False
