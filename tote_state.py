"""Thread-safe normalized race state and display view-model generation."""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import pickle
import re
import threading
import time
from typing import Any, Callable

from performance import timed

from sdl_protocol import SDLMessage


STATUS_MAP = {
    "O": "OPEN",
    "C": "CLOSED",
    "F": "OFFICIAL",
    "OPEN": "OPEN",
    "CLOSED": "CLOSED",
    "OFFICIAL": "OFFICIAL",
}


# Pool Totals follow the established VGS product order instead of SDL arrival
# order. Multi-race PICK products are intentionally kept after standard pools.
POOL_TOTAL_ORDER = {
    "WIN": 0,
    "PLC": 10,
    "SHW": 11,
    "EX": 20,
    "QU": 21,
    "DBL": 22,
    "DD": 22,  # SDL's code for DBL
    "TRI": 30,
    "SPR": 40,
    "OMN": 50,
    "TRO": 9_000,
    "PK3": 10_003,
    "P03": 10_003,  # SDL's codes for PK3/PK4/PK6
    "PK4": 10_004,
    "P04": 10_004,
    "PK6": 10_006,
    "P06": 10_006,
}


# Every pool code the display understands: those SDL sent on 25-28/9 (WIN,
# PLC, EX, QU, TRI, SPR, OMN, DD, P03, P04), the rest of the SDL 7.4
# specification's list, and REcom's names for the same pools.
KNOWN_POOL_CODES = frozenset({
    "WIN", "PLC", "SHW", "EX", "QU", "TRI", "SPR", "OMN", "TRO",
    "DD", "DBL", "P03", "PK3", "P04", "PK4", "P06", "PK6",
    "JP", "PP", "SC6", "S6S", "6UP", "SV6",
})


def _note_probables_pool(race: dict[str, Any], code: str, status: str, total: Any, posting_price: Any) -> None:
    """Record a pool seen in a probables message (SP, TF, PB).

    Its total never blanks one already known: on 1/10 HK ESI's SP carried
    Win/Place totals of 0 while PT had RM1.9M, which dropped WIN and PLA from
    HK Direct's Pool Totals until the next PT arrived.
    """
    pool = race["pools"].setdefault(code, {})
    pool.update({"pool_code": code, "status": status, "posting_price": posting_price})
    known = pool.get("amount")
    if not (isinstance(known, int) and known > 0 and not (isinstance(total, int) and total > 0)):
        pool["amount"] = total


def _pool_total_order_key(code: str, labels: dict[str, str]) -> tuple[int, str, str]:
    normalized = str(code or "").strip().upper()
    label = str(labels.get(normalized, normalized)).strip().upper()
    rank = POOL_TOTAL_ORDER.get(normalized, 1_000)
    return (rank, label, normalized)


def _now() -> float:
    return time.time()


def _race_template(number: int) -> dict[str, Any]:
    return {
        "number": number,
        "status": "UNKNOWN",
        "betting_closed_date": None,
        "betting_closed_at": None,
        "betting_status_at": None,
        "betting_status_date": None,
        "post_time": None,
        "time": None,
        "meta": {},
        "runners": [],
        "win_odds": {},
        "probables": {},
        "feature_probables": {},
        "matrix_probables": {},
        "pools": {},
        # PT is the consolidated raw pool total. Keep it separate because
        # probable messages can also refresh the general ``pools`` mapping.
        "pt_pools": {},
        "guarantees": {},
        "finish": None,
        "prices": {},
        "updated_at": None,
        "result_received_at": None,
        "result_source": None,
        "official_at": None,
        "substitute_runner": None,
        "scratched_runners": [],
        "no_race": False,
        "console_result": None,
    }


class ToteState:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.events: dict[str, dict[str, Any]] = {}
        self.revision = 0
        self.last_valid_at: float | None = None
        self.message_counts: dict[str, int] = {}
        self.unknown_message_counts: dict[str, int] = {}
        self.unknown_pool_counts: dict[str, int] = {}
        self.parse_errors = 0
        self.checksum_errors = 0
        self.pool_total_revision = 0
        self.betting_status_revision = 0
        self._prune_before_date: str | None = None
        self._expired_event_ids: set[str] = set()
        self._pending_logwatch: list[dict[str, Any]] = []
        self._logwatch_fingerprints: set[str] = set()
        self._result_diagnostics = {
            "matched_results": 0,
            "unmatched_results": 0,
            "ambiguous_results": 0,
            "duplicate_results": 0,
            "pending_results": 0,
        }

    def note_error(self, message: str) -> None:
        with self._lock:
            self.parse_errors += 1
            if "checksum" in message.lower():
                self.checksum_errors += 1

    def apply(self, message: SDLMessage, received_at: float | None = None) -> None:
        at = received_at or _now()
        h, d = message.header, message.data
        with self._lock:
            message_date = None
            if d.get("supported", False):
                if h.message_type == "RI":
                    message_date = d.get("date")
                elif h.message_type == "CI":
                    message_date = d.get("performance_date")
            if self._prune_before_date:
                if message_date and message_date >= self._prune_before_date:
                    self._expired_event_ids.discard(h.event_id)
                elif h.event_id in self._expired_event_ids or (
                    message_date and message_date < self._prune_before_date
                ):
                    self.events.pop(h.event_id, None)
                    self._expired_event_ids.add(h.event_id)
                    self.message_counts[h.message_type] = self.message_counts.get(h.message_type, 0) + 1
                    self.last_valid_at = at
                    return
            event = self.events.setdefault(
                h.event_id,
                {
                    "id": h.event_id,
                    "source_id": h.source_id,
                    "session_number": h.session_number,
                    "meet_name": h.meet_name,
                    "meet_number": h.meet_number,
                    "tra_meet_id": h.tra_meet_id,
                    "performance_number": h.performance_number,
                    "performance_type": h.performance_type,
                    "track_name": h.meet_name,
                    "performance_date": None,
                    "currency": "RM",
                    "race_count": 0,
                    "races": {},
                    "carryovers": [],
                    "board_info_at": None,
                    "updated_at": at,
                },
            )
            event.update(
                {
                    "meet_name": h.meet_name or event["meet_name"],
                    "performance_type": h.performance_type,
                    "updated_at": at,
                }
            )
            race = event["races"].setdefault(str(h.race_number), _race_template(h.race_number))
            race["updated_at"] = at
            message_type = h.message_type
            self.message_counts[message_type] = self.message_counts.get(message_type, 0) + 1
            if not d.get("supported", False):
                self.unknown_message_counts[message_type] = self.unknown_message_counts.get(message_type, 0) + 1
            else:
                self._apply_supported(event, race, h.race_number, message_type, d, at)
            self.last_valid_at = at
            self.revision += 1
            self._retry_logwatch_results()

    def prune_events(self, before_date: str) -> int:
        """Remove prior-day meetings and prevent their repeating feed cycle from re-adding them."""
        with self._lock:
            self._prune_before_date = before_date
            expired = {
                event_id
                for event_id, event in self.events.items()
                if event.get("performance_date")
                and str(event["performance_date"]) < before_date
            }
            for event_id in expired:
                self.events.pop(event_id, None)
            self._expired_event_ids.update(expired)
            self._pending_logwatch = [
                item
                for item in self._pending_logwatch
                if not item.get("result", {}).get("log_date")
                or str(item["result"]["log_date"]) >= before_date
            ]
            self._result_diagnostics["pending_results"] = len(self._pending_logwatch)
            if expired:
                self.revision += 1
            return len(expired)

    def _update_betting_status(
        self, event: dict[str, Any], race: dict[str, Any], status: str, at: float,
        status_clock: str | None = None,
    ) -> None:
        """Hold closure until this race explicitly reopens, or the day changes.

        CLOSED can also mean not opened yet. A newer OPEN must therefore clear
        it; an older replayed RI/BI must not undo a subsequent close or reopen.
        """
        day = event.get("performance_date")
        previous_at = race.get("betting_status_at")
        previous_day = race.get("betting_status_date")
        if previous_at is not None and previous_day in {None, day} and at < previous_at:
            return
        previous_clock = race.get("betting_ri_clock")
        if status_clock and previous_clock and previous_clock[:10] == day and status_clock < previous_clock:
            return  # An old RI can be re-delivered with a newer receive time.
        race.update(status=status, betting_status_at=at, betting_status_date=day)
        if status_clock:
            race["betting_ri_clock"] = status_clock
        if status == "OPEN":
            changed = race.get("betting_closed_date") is not None or "betting_closed_pending" in race
            race.pop("betting_closed_pending", None)
            race["betting_closed_date"] = race["betting_closed_at"] = None
            if changed:
                self.betting_status_revision += 1
        elif status == "CLOSED":
            if not day:
                race["betting_closed_pending"] = at  # BI can precede the first dated RI.
            elif race.get("betting_closed_date") != day:
                race["betting_closed_date"] = day
                race["betting_closed_at"] = at
                self.betting_status_revision += 1

    def _apply_supported(
        self,
        event: dict[str, Any],
        race: dict[str, Any],
        race_number: int,
        message_type: str,
        data: dict[str, Any],
        at: float,
    ) -> None:
        if message_type == "RI":
            event["performance_date"] = data["date"]
            for pending in event["races"].values():
                if (closed_at := pending.pop("betting_closed_pending", None)) is not None:
                    pending["betting_closed_date"] = data["date"]
                    pending["betting_closed_at"] = closed_at
                    pending["betting_status_date"] = data["date"]
                    self.betting_status_revision += 1
            race.update(
                {
                    "time": data["time"],
                    "post_time": data["post_time"],
                }
            )
            race["meta"].update(
                {"track_type": data["track_type"], "condition": data["condition"]}
            )
            self._update_betting_status(
                event, race, STATUS_MAP.get(data["race_status"], data["race_status"] or "UNKNOWN"), at,
                f"{data['date']}T{data['time']}" if data.get("time") else None,
            )
        elif message_type == "BI":
            event["board_info_at"] = at
            event["race_count"] = data["race_count"]
            for index, status in enumerate(data["statuses"], start=1):
                target = event["races"].setdefault(str(index), _race_template(index))
                target["updated_at"] = at
                self._update_betting_status(event, target, STATUS_MAP.get(status, status), at)
        elif message_type == "CI":
            event.update(
                {
                    "track_name": data["track_name"] or event["meet_name"],
                    "performance_date": data["performance_date"],
                    "race_count": data["race_count"],
                }
            )
            card_race = data["race"]
            target_number = card_race["race_number"]
            target = event["races"].setdefault(str(target_number), _race_template(target_number))
            target["meta"] = {
                key: value
                for key, value in card_race.items()
                if key not in {"race_number", "runners", "single_pools", "multi_pools"}
            }
            target["runners"] = card_race["runners"]
            target["offered_pools"] = card_race["single_pools"]
            target["multi_pools"] = card_race["multi_pools"]
            target["updated_at"] = at
        elif message_type == "WO":
            race["time"] = data["time"]
            race["post_time"] = data["post_time"]
            race["win_odds"] = {entry["runner"]: entry["odds"] for entry in data["entries"]}
        elif message_type == "SP":
            race["probables"] = data["pools"]
            for code, pool in data["pools"].items():
                _note_probables_pool(race, code, pool["status"], pool["pool_total"], pool["posting_price"])
        elif message_type == "TF":
            code = data["pool_code"]
            race["feature_probables"][code] = data
            _note_probables_pool(race, code, data["status"], data["pool_total"], data["posting_price"])
        elif message_type == "PB":
            code = data["pool_code"]
            race["matrix_probables"][code] = data
            _note_probables_pool(race, code, data["status"], data["pool_total"], data["posting_price"])
        elif message_type == "PT":
            for pool in data["pools"]:
                code = pool["pool_code"]
                race["pools"][code] = pool
                race["pt_pools"][code] = {**pool, "received_at": at}
            self.pool_total_revision += 1
        elif message_type == "PG":
            event["race_count"] = max(event["race_count"], data["race_count"])
            for pool in data["pools"]:
                target_no = pool["race_number"]
                target = event["races"].setdefault(str(target_no), _race_template(target_no))
                target["guarantees"][pool["pool_code"]] = pool
                target["updated_at"] = at
        elif message_type == "CO":
            event["carryovers"] = data["entries"]
        elif message_type == "CC":
            if data.get("no_changes"):
                for target in event["races"].values():
                    target["scratched_runners"] = []
                    target["scratch_source"] = "SDL_CC"
                    target["updated_at"] = at
            for change in data["races"]:
                target_number = change["race_number"]
                target = event["races"].setdefault(str(target_number), _race_template(target_number))
                target["scratched_runners"] = [
                    _runner_label(value) for value in change.get("scratched_runners", [])
                ]
                target["scratch_source"] = "SDL_CC"
                target["updated_at"] = at
        elif message_type == "FN":
            race["finish"] = data
            if race.get("result_source") != "SDL_PY":
                race["result_source"] = race.get("result_source") or "SDL"
        elif message_type == "RS":
            race["prices"][data["pool_code"]] = data
            if any(price["status"].isupper() for price in data["prices"]):
                race["result_received_at"] = at
            if race.get("result_source") != "SDL_PY":
                race["result_source"] = race.get("result_source") or "SDL"
        elif message_type == "PY":
            race["finish"] = data["finish"]
            for result in data["results"]:
                race["prices"][result["pool_code"]] = result
            race["result_received_at"] = at
            race["official_at"] = at
            race["result_source"] = "SDL_PY"
            race["no_race"] = False
            race["status"] = "OFFICIAL"
        elif message_type == "CU":
            # Codes are diagnostic in SDL; retain the configured RM label unless a useful code exists.
            event["currency_info"] = data

        self._note_unknown_pools(message_type, data)

    @staticmethod
    def _numeric(value: Any) -> int | None:
        text = str(value or "").strip()
        return int(text) if text.isdigit() else None

    @staticmethod
    def _venue_key(value: Any) -> str:
        text = str(value or "").upper()
        text = re.sub(r"\([^)]*\)", " ", text)
        text = re.sub(r"\b(?:RSTC|ROYAL\s+SABAH\s+TURF\s+CLUB|TC)\b", " ", text)
        text = re.sub(r"\b20\d{2}\b", " ", text)
        return re.sub(r"[^A-Z0-9]+", "", text)

    @staticmethod
    def _result_fingerprint(result: dict[str, Any]) -> str:
        canonical = copy.deepcopy(result)
        # A console may print the same official prices again later. Its print time
        # is not a correction; only changed result content should be reapplied.
        canonical.pop("official_at", None)
        canonical.pop("official_clock", None)
        serialized = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def apply_logwatch_result(self, result: dict[str, Any]) -> str:
        """Match and atomically apply a parsed console result, or retain it for retry."""
        with self._lock:
            result = copy.deepcopy(result)
            fingerprint = self._result_fingerprint(result)
            if fingerprint in self._logwatch_fingerprints or any(
                item["fingerprint"] == fingerprint for item in self._pending_logwatch
            ):
                self._result_diagnostics["duplicate_results"] += 1
                return "duplicate"
            outcome = self._match_and_apply_logwatch(result, fingerprint)
            if outcome in {"unmatched", "ambiguous"}:
                self._pending_logwatch.append(
                    {"result": result, "fingerprint": fingerprint, "reason": outcome}
                )
                key = "ambiguous_results" if outcome == "ambiguous" else "unmatched_results"
                self._result_diagnostics[key] += 1
                self._result_diagnostics["pending_results"] = len(self._pending_logwatch)
            return outcome

    def _candidate_events(self, result: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
        date = result.get("log_date")

        def date_ok(event: dict[str, Any]) -> bool:
            return not date or event.get("performance_date") == date

        meet = self._numeric(result.get("meet_number"))
        performance = self._numeric(result.get("performance_number"))
        exact = [
            event
            for event in self.events.values()
            if self._numeric(event.get("meet_number")) == meet
            and self._numeric(event.get("performance_number")) == performance
            and date_ok(event)
        ]
        if exact:
            return exact, "meet_performance"
        venue = self._venue_key(result.get("venue"))
        fallback = [
            event
            for event in self.events.values()
            if venue
            and venue in {self._venue_key(event.get("meet_name")), self._venue_key(event.get("track_name"))}
            and self._numeric(event.get("performance_number")) == performance
            and date_ok(event)
        ]
        return fallback, "venue_performance"

    def _match_and_apply_logwatch(
        self, result: dict[str, Any], fingerprint: str, count_match: bool = True
    ) -> str:
        candidates, method = self._candidate_events(result)
        if not candidates:
            return "unmatched"
        if len(candidates) != 1:
            return "ambiguous"
        event = candidates[0]
        race_number = int(result["race_number"])
        race = event["races"].setdefault(str(race_number), _race_template(race_number))
        if race.get("result_source") == "SDL_PY":
            race["console_result"] = {
                "source": "LOG_WATCH",
                "match_method": method,
                "log_date": result.get("log_date"),
                "venue": result.get("venue"),
                "official_at": result.get("official_at"),
                "ignored_for_display": True,
            }
        else:
            if result.get("finish", {}).get("positions"):
                race["finish"] = copy.deepcopy(result["finish"])
            for code, price in result.get("prices", {}).items():
                race["prices"][code] = copy.deepcopy(price)
            race.update(
                {
                    "status": "NO_RACE" if result.get("no_race") else "OFFICIAL",
                    "no_race": bool(result.get("no_race")),
                    "result_source": "LOG_WATCH",
                    "official_at": result.get("official_at"),
                    "result_received_at": result.get("official_at") or _now(),
                    "substitute_runner": result.get("substitute_runner"),
                    "scratched_runners": copy.deepcopy(result.get("scratched_runners", [])),
                    "updated_at": _now(),
                    "console_result": {
                        "source": "LOG_WATCH",
                        "match_method": method,
                        "log_date": result.get("log_date"),
                        "venue": result.get("venue"),
                        "meet_number": result.get("meet_number"),
                        "performance_number": result.get("performance_number"),
                        "official_clock": result.get("official_clock"),
                    },
                }
            )
        event["race_count"] = max(int(event.get("race_count") or 0), race_number)
        self._logwatch_fingerprints.add(fingerprint)
        if count_match:
            self._result_diagnostics["matched_results"] += 1
        self.revision += 1
        return "matched"

    def _retry_logwatch_results(self) -> None:
        if not self._pending_logwatch:
            return
        remaining = []
        for item in self._pending_logwatch:
            outcome = self._match_and_apply_logwatch(item["result"], item["fingerprint"])
            if outcome not in {"matched", "duplicate"}:
                item["reason"] = outcome
                remaining.append(item)
        self._pending_logwatch = remaining
        self._result_diagnostics["pending_results"] = len(remaining)

    def logwatch_diagnostics(self) -> dict[str, Any]:
        with self._lock:
            reasons = {"unmatched": 0, "ambiguous": 0}
            for item in self._pending_logwatch:
                reasons[item.get("reason", "unmatched")] = reasons.get(item.get("reason", "unmatched"), 0) + 1
            return {**self._result_diagnostics, "pending_by_reason": reasons}

    def _note_unknown_pools(self, message_type: str, data: dict[str, Any]) -> None:
        known = KNOWN_POOL_CODES
        codes: list[str] = []
        if "pool_code" in data:
            codes.append(str(data["pool_code"]))
        for value in data.get("pools", {}).values() if isinstance(data.get("pools"), dict) else data.get("pools", []):
            if isinstance(value, dict) and value.get("pool_code"):
                codes.append(str(value["pool_code"]))
        for code in codes:
            if code and code not in known:
                self.unknown_pool_counts[code] = self.unknown_pool_counts.get(code, 0) + 1

    def _diagnostics_locked(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "last_valid_at": self.last_valid_at,
            "message_counts": dict(self.message_counts),
            "unknown_message_counts": dict(self.unknown_message_counts),
            "unknown_pool_counts": dict(self.unknown_pool_counts),
            "parse_errors": self.parse_errors,
            "checksum_errors": self.checksum_errors,
            "pool_total_revision": self.pool_total_revision,
            "expired_event_count": len(self._expired_event_ids),
            "logwatch_results": self.logwatch_diagnostics(),
        }

    @timed("state.diagnostics")
    def diagnostics_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._diagnostics_locked()

    def _index_locked(self) -> dict[str, Any]:
        # Preserve all meeting identities for the existing ambiguity checks,
        # but never copy runners, grids, dividends or probable entries here.
        return {
            event_id: {
                **{key: value for key, value in event.items() if key != "races"},
                "races": {
                    number: {
                        **{key: race.get(key) for key in ("status", "post_time", "result_received_at", "betting_closed_date", "betting_closed_at")},
                        "pools": dict.fromkeys(race.get("pools", {})),
                        "guarantees": dict.fromkeys(race.get("guarantees", {})),
                    } for number, race in event.get("races", {}).items()
                },
            } for event_id, event in self.events.items()
        }

    @timed("state.index")
    def event_index(self) -> dict[str, Any]:
        with self._lock:
            encoded = pickle.dumps(self._index_locked(), pickle.HIGHEST_PROTOCOL)
        return {"events": pickle.loads(encoded)}

    @timed("state.display")
    def display_snapshot(self, select: Callable[[dict[str, Any]], dict[str, set[int]]]) -> dict[str, Any]:
        """Atomic selective copy: chosen meetings' PTs and needed full races.

        The selector sees only a small index while the state lock is held.
        An empty race set requests PTs only; unmatched meeting identities
        remain in the index so dropping data cannot resolve an ambiguity.
        """
        with self._lock:
            index = self._index_locked()
            selected = select(index)
            for event_id, full_races in selected.items():
                event = self.events.get(event_id)
                if event is None:
                    continue
                for number, race in event.get("races", {}).items():
                    if int(number) in full_races:
                        index[event_id]["races"][number] = race
                    else:
                        index[event_id]["races"][number]["pt_pools"] = race.get("pt_pools", {})
            encoded = pickle.dumps(index, pickle.HIGHEST_PROTOCOL)
            revision = self.pool_total_revision
            betting_revision = self.betting_status_revision
            state_revision = self.revision
        return {"events": pickle.loads(encoded), "pool_total_revision": revision,
                "betting_status_revision": betting_revision, "revision": state_revision}

    @timed("state.full")
    def snapshot(self) -> dict[str, Any]:
        # Every display poll (each TV once a second) takes a private copy of all
        # meetings. copy.deepcopy held this lock ~17 ms per poll, so on 1/10 the
        # SDL reader, which needs it for every message, fell behind; Tcp2Tcp
        # hit WSAEWOULDBLOCK and dropped the connection every minute from
        # 12:51, losing data. Pickling under the lock is ~5x faster, and the
        # copy is rebuilt outside it.
        with self._lock:
            events = pickle.dumps(self.events, pickle.HIGHEST_PROTOCOL)
            snapshot = self._diagnostics_locked()
        snapshot["events"] = pickle.loads(events)
        return snapshot


def select_current_race(event: dict[str, Any], override: int | None = None) -> int | None:
    races = event.get("races", {})
    if override is not None and str(override) in races:
        return override
    numbered = sorted((int(key), value) for key, value in races.items())
    pending = [number for number, race in numbered if race.get("status") not in {"OFFICIAL", "NO_RACE"}]
    if pending:
        return min(pending)
    if numbered:
        return max(number for number, _ in numbered)
    return None


def completed_meeting_races(event: dict[str, Any]) -> list[int]:
    """Return the complete scheduled race sequence once the meeting is over."""
    try:
        race_count = int(event.get("race_count") or 0)
    except (TypeError, ValueError):
        return []
    if race_count < 1:
        return []
    races = event.get("races", {})
    numbers = list(range(1, race_count + 1))
    if any(
        str(number) not in races
        or races[str(number)].get("status") not in {"OFFICIAL", "NO_RACE"}
        for number in numbers
    ):
        return []
    return numbers


def latest_result_race(event: dict[str, Any]) -> tuple[int | None, float | None]:
    candidates = []
    for key, race in event.get("races", {}).items():
        if race.get("result_received_at"):
            candidates.append((race["result_received_at"], int(key)))
    if not candidates:
        return None, None
    received_at, number = max(candidates)
    return number, received_at or None


def _chunks(items: list[Any], size: int) -> list[list[Any]]:
    return [items[index : index + size] for index in range(0, len(items), size)]


def _runner_label(value: Any) -> str:
    text = str(value or "").strip()
    return str(int(text)) if text.isdigit() else text


def _result_runner_label(value: Any) -> str:
    """Accept native SDL result strings and early LOG WATCH object values."""
    if isinstance(value, dict):
        runner = _runner_label(value.get("runner"))
        return runner + str(value.get("entry") or "").strip()
    return _runner_label(value)


def _pick_runner_sort_key(value: str) -> tuple[int, int, str]:
    """Sort plain runner numbers naturally, followed by any unusual labels."""
    if value.isdigit():
        return (0, int(value), "")
    match = re.fullmatch(r"(\d+)(.*)", value)
    if match:
        return (1, int(match.group(1)), match.group(2))
    return (2, 0, value)


def _compact_pick_leg(values: list[str]) -> str:
    """Format the alternatives in one Pick leg without an excessively long list."""
    ordered = sorted(set(values), key=_pick_runner_sort_key)
    numeric = [int(value) for value in ordered if value.isdigit()]
    non_numeric = [value for value in ordered if not value.isdigit()]
    compact: list[str] = []
    index = 0
    while index < len(numeric):
        end = index
        while end + 1 < len(numeric) and numeric[end + 1] == numeric[end] + 1:
            end += 1
        if end - index >= 2:
            compact.append(f"{numeric[index]}-{numeric[end]}")
        else:
            compact.extend(str(value) for value in numeric[index : end + 1])
        index = end + 1
    compact.extend(non_numeric)
    return ",".join(compact)


def collapse_pick_prices(
    code: str,
    prices: list[dict[str, Any]],
    allow_partial_groups: bool = False,
) -> list[dict[str, Any]]:
    """Collapse complete Pick Cartesian sets sharing one dividend.

    Some SDL providers publish one identical dividend for every combination
    represented by a winning Pick selection.  Retain distinct/incomplete
    records, but represent a complete set as one row in the television model.
    """
    if not re.fullmatch(r"PK\d+", code.upper()) or len(prices) < 2:
        return prices

    grouped: dict[tuple[Any, Any, int], list[tuple[int, dict[str, Any], tuple[str, ...]]]] = {}
    ineligible: set[int] = set()
    for index, price in enumerate(prices):
        positions = price.get("results", [])
        if not positions:
            # REcom result pages provide a display combination rather than
            # SDL's nested result positions. The decoder normalises its leg
            # separators to slashes, so simple rows can use the same safe
            # Cartesian-set collapse as native SDL prices.
            legs = [part.strip() for part in str(price.get("combination", "")).split("/")]
            if len(legs) >= 2 and all(leg and "," not in leg for leg in legs):
                positions = [[leg] for leg in legs]
        if len(positions) < 2 or any(len(position) != 1 for position in positions):
            ineligible.add(index)
            continue
        combination = tuple(_result_runner_label(position[0]) for position in positions)
        if any(not runner for runner in combination):
            ineligible.add(index)
            continue
        key = (price.get("amount"), price.get("status"), len(combination))
        grouped.setdefault(key, []).append((index, price, combination))

    collapsed_by_first: dict[int, dict[str, Any]] = {}
    consumed: set[int] = set()
    for group in grouped.values():
        if len(group) < 2:
            continue
        combinations = {item[2] for item in group}
        if len(combinations) != len(group):
            # Exact duplicate records are safer to display than to reinterpret.
            continue
        leg_values = [sorted({combo[leg] for combo in combinations}, key=_pick_runner_sort_key)
                      for leg in range(len(group[0][2]))]
        expected = set(itertools.product(*leg_values))
        if combinations != expected:
            continue
        first_index, first_price, _ = group[0]
        collapsed = copy.deepcopy(first_price)
        collapsed["results"] = [[runner for runner in leg] for leg in leg_values]
        collapsed["combination"] = "/".join(_compact_pick_leg(leg) for leg in leg_values)
        collapsed["collapsed_count"] = len(combinations)
        collapsed_by_first[first_index] = collapsed
        consumed.update(item[0] for item in group)

    if allow_partial_groups:
        # A REcom continuation can show one fixed-prefix subset beside an
        # unrelated winning combination with the same dividend, for example
        # 9/3/17 plus 9/5/{3,4,5,7}. Collapse the latter subgroup without
        # incorrectly folding the unrelated row into it. Native SDL keeps the
        # stricter complete-Cartesian rule above.
        candidates: list[tuple[int, int, list[tuple[int, dict[str, Any], tuple[str, ...]]]]] = []
        for group in grouped.values():
            remaining = [item for item in group if item[0] not in consumed]
            if len(remaining) < 2:
                continue
            leg_count = len(remaining[0][2])
            for varying_leg in range(leg_count):
                buckets: dict[tuple[str, ...], list[tuple[int, dict[str, Any], tuple[str, ...]]]] = {}
                for item in remaining:
                    fixed = item[2][:varying_leg] + item[2][varying_leg + 1:]
                    buckets.setdefault(fixed, []).append(item)
                for bucket in buckets.values():
                    values = {item[2][varying_leg] for item in bucket}
                    if len(bucket) >= 2 and len(values) == len(bucket):
                        # Prefer the largest subgroup and, for a tie, the
                        # right-most varying Pick leg used by REcom pages.
                        candidates.append((len(bucket), varying_leg, bucket))
        candidates.sort(key=lambda item: (-item[0], -item[1], min(row[0] for row in item[2])))
        for _size, varying_leg, bucket in candidates:
            if any(item[0] in consumed for item in bucket):
                continue
            first_index, first_price, first_combination = min(bucket, key=lambda item: item[0])
            leg_values = [[value] for value in first_combination]
            leg_values[varying_leg] = sorted(
                {item[2][varying_leg] for item in bucket},
                key=_pick_runner_sort_key,
            )
            collapsed = copy.deepcopy(first_price)
            collapsed["results"] = [[runner for runner in leg] for leg in leg_values]
            collapsed["combination"] = "/".join(_compact_pick_leg(leg) for leg in leg_values)
            collapsed["collapsed_count"] = len(bucket)
            collapsed_by_first[first_index] = collapsed
            consumed.update(item[0] for item in bucket)

    output: list[dict[str, Any]] = []
    for index, price in enumerate(prices):
        if index in collapsed_by_first:
            output.append(collapsed_by_first[index])
        elif index not in consumed or index in ineligible:
            output.append(price)
    return output


PICK_ROWS_PER_POOL = 3
PICK_COMBINATION_CHARS = 30


def limit_pick_result_rows(prices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep a Pick pool from flooding the dividend page.

    Scratchings multiply Pick winners (Toowoomba race 6, 26/9: 60 Pick 3
    rows). After collapsing, a pool still holding more than
    PICK_ROWS_PER_POOL rows shows one row per distinct dividend, with its
    count of winning combinations in place of the selections. So does any
    collapsed selection too long to read. Every dividend REcom sent is kept.
    """
    by_code: dict[str, list[dict[str, Any]]] = {}
    for price in prices:
        code = str(price.get("pool_code", "")).upper()
        if re.fullmatch(r"PK\d+", code):
            by_code.setdefault(code, []).append(price)

    def count(row: dict[str, Any]) -> int:
        return max(1, int(row.get("collapsed_count") or 1))

    replaced: dict[str, list[dict[str, Any]]] = {}
    for code, rows in by_code.items():
        rows = [copy.deepcopy(row) for row in rows]
        for row in rows:
            if count(row) > 1 and len(str(row.get("combination", ""))) > PICK_COMBINATION_CHARS:
                row["combination"] = ""
        if len(rows) > PICK_ROWS_PER_POOL:
            groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
            for row in rows:
                groups.setdefault((row.get("amount"), row.get("status"), row.get("carryout")), []).append(row)
            rows = []
            for group in groups.values():
                if len(group) == 1:
                    rows.append(group[0])
                    continue
                merged = copy.deepcopy(group[0])
                merged["combination"] = ""
                merged.pop("results", None)
                merged["collapsed_count"] = sum(count(row) for row in group)
                rows.append(merged)
        replaced[code] = rows

    output: list[dict[str, Any]] = []
    emitted: set[str] = set()
    for price in prices:
        code = str(price.get("pool_code", "")).upper()
        if code in replaced:
            if code not in emitted:
                output.extend(replaced[code])
                emitted.add(code)
        else:
            output.append(price)
    return output


def collapse_pick_result_rows(prices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse each REcom/television Pick pool without reordering other pools."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for price in prices:
        code = str(price.get("pool_code", "")).upper()
        if re.fullmatch(r"PK\d+", code):
            grouped.setdefault(code, []).append(price)

    emitted: set[str] = set()
    output: list[dict[str, Any]] = []
    for price in prices:
        code = str(price.get("pool_code", "")).upper()
        if code in grouped:
            if code not in emitted:
                output.extend(collapse_pick_prices(code, grouped[code], allow_partial_groups=True))
                emitted.add(code)
        else:
            output.append(price)
    return output


def _matrix_entries(matrix: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    rows = matrix.get("rows", [])
    runner_order = [row.get("runner", str(index + 1)) for index, row in enumerate(rows)]
    square = bool(rows) and all(len(row.get("values", [])) == len(rows) for row in rows)
    triangular = bool(rows) and all(
        len(row.get("values", [])) == len(rows) - index
        for index, row in enumerate(rows)
    )
    triangular_runners = list(runner_order)
    if triangular and runner_order and all(str(runner).isdigit() for runner in runner_order):
        triangular_runners.append(str(max(int(runner) for runner in runner_order) + 1))

    for row_index, row in enumerate(rows):
        first = row.get("runner", "")
        values = row.get("values", [])
        if square:
            # Ordered/full matrices include the diagonal, so a value's index
            # maps directly to the runner at that column.
            column_runners = runner_order
        elif triangular and len(triangular_runners) == len(rows) + 1:
            # Unordered pools such as Selangor OMN/QPS omit the diagonal and
            # all earlier runners from each successive row.
            column_runners = triangular_runners[row_index + 1:]
        else:
            column_runners = [runner for runner in runner_order if runner != first]
        for index, amount in enumerate(values):
            if isinstance(amount, dict):
                # OMN/QPS ("O" format) quotes a pair three ways: finishing
                # 1-2, 1-3 or 2-3. Show the lowest, like the Place low.
                quoted = [value for value in amount.values() if isinstance(value, int) and value > 0]
                amount = min(quoted) if quoted else None
            if isinstance(amount, int) and amount > 0 and index < len(column_runners):
                result.append({"runners": [first, column_runners[index]], "amount": amount})
    return sorted(result, key=lambda item: item["amount"])[:16]


def _price_rows(race: dict[str, Any], labels: dict[str, str]) -> list[dict[str, Any]]:
    rows = []
    for code, result in race.get("prices", {}).items():
        prices = result.get("prices", [])
        if not prices and (result.get("carryout") is not None or result.get("carry_add") is not None):
            prices = [{"results": [], "amount": None, "status": "CARRYOVER"}]
        for price in collapse_pick_prices(code, prices):
            combo = price.get("combination") or "/".join(
                ",".join(_result_runner_label(runner) for runner in position if runner)
                for position in price.get("results", [])
            )
            rows.append(
                {
                    "pool_code": code,
                    "pool_label": labels.get(code, code),
                    "combination": combo,
                    "amount": price.get("amount"),
                    "posting_price": result.get("posting_price"),
                    "status": price.get("status"),
                    "carryout": result.get("carryout"),
                    "carry_add": result.get("carry_add"),
                    "collapsed_count": price.get("collapsed_count"),
                }
            )
    return rows


def build_pages(
    event: dict[str, Any],
    current_number: int | None,
    labels: dict[str, str],
    result_numbers: list[int] | None = None,
) -> tuple[list[dict[str, Any]], int | None, float | None]:
    pages: list[dict[str, Any]] = []
    if current_number is not None:
        race = event["races"].get(str(current_number), {})
        for code, kind, title in (("WIN", "win", "Win Probable"), ("PLC", "place", "Place Probable")):
            pool = race.get("probables", {}).get(code)
            scratched = {_runner_label(value) for value in race.get("scratched_runners", [])}
            if kind == "win":
                valid_entries = [
                    {
                        **entry,
                        "runner": _runner_label(entry.get("runner")),
                        "probable": (
                            entry.get("probable")
                            if isinstance(entry.get("probable"), int) and entry["probable"] > 0
                            else None
                        ),
                    }
                    for entry in (pool.get("entries", []) if pool else [])
                    if _runner_label(entry.get("runner"))
                ]
                favourite = min(
                    (
                        entry["probable"]
                        for entry in valid_entries
                        if entry["probable"] is not None and entry["runner"] not in scratched
                    ),
                    default=None,
                )
                for entry in valid_entries:
                    entry["is_scratched"] = entry["runner"] in scratched
                    entry["is_favourite"] = (
                        not entry["is_scratched"]
                        and favourite is not None
                        and entry["probable"] == favourite
                    )
                valid_entries.sort(
                    key=lambda entry: (
                        int(entry["runner"]) if str(entry["runner"]).isdigit() else 9999,
                        str(entry["runner"]),
                    )
                )
            else:
                valid_entries = []
                for entry in (pool.get("entries", []) if pool else []):
                    runner = _runner_label(entry.get("runner"))
                    if not runner:
                        continue
                    bounds = [entry.get("low"), entry.get("high")]
                    quoted = [value for value in bounds if isinstance(value, int) and value > 0]
                    valid_entries.append(
                        {
                            **entry,
                            "runner": runner,
                            "low": min(quoted) if quoted else None,
                            "high": max(quoted) if quoted else None,
                        }
                    )
                favourite = min(
                    (
                        (entry["low"], entry["high"])
                        for entry in valid_entries
                        if entry["low"] is not None
                        and entry["high"] is not None
                        and entry["runner"] not in scratched
                    ),
                    default=None,
                )
                for entry in valid_entries:
                    entry["is_scratched"] = entry["runner"] in scratched
                    entry["is_favourite"] = (
                        not entry["is_scratched"]
                        and favourite is not None
                        and (entry["low"], entry["high"]) == favourite
                    )
                valid_entries.sort(
                    key=lambda entry: (
                        int(entry["runner"]) if str(entry["runner"]).isdigit() else 9999,
                        str(entry["runner"]),
                    )
                )
            if valid_entries:
                # WIN/PLACE can use three columns on the television, allowing
                # a full field of up to 24 runners to remain on one screen.
                for index, chunk in enumerate(_chunks(valid_entries, 24), start=1):
                    pages.append(
                        {
                            "id": f"{kind}:{index}",
                            "type": kind,
                            "title": title,
                            "race_number": current_number,
                            "posting_price": pool.get("posting_price"),
                            "pool_total": pool.get("pool_total"),
                            "entries": chunk,
                        }
                    )
        feature_codes = set(race.get("feature_probables", {})) | set(race.get("matrix_probables", {}))
        for code in sorted(feature_codes):
            feature = race.get("feature_probables", {}).get(code)
            entries = feature.get("entries", []) if feature else _matrix_entries(race["matrix_probables"][code])
            entries = [
                {
                    **entry,
                    "runners": [_runner_label(runner) for runner in entry.get("runners", [])],
                }
                for entry in entries
                if isinstance(entry.get("amount"), int) and entry["amount"] > 0
            ]
            if not entries:
                continue
            legs = feature.get("legs", 2) if feature else 2
            total = feature.get("pool_total") if feature else race["matrix_probables"][code].get("pool_total")
            posting = feature.get("posting_price") if feature else race["matrix_probables"][code].get("posting_price")
            for index, chunk in enumerate(_chunks(entries, 16), start=1):
                pages.append(
                    {
                        "id": f"feature:{code}:{index}",
                        "type": "feature",
                        "title": f"{labels.get(code, code)} Lowest Probables",
                        "pool_code": code,
                        "race_number": current_number,
                        "legs": legs,
                        "posting_price": posting,
                        "pool_total": total,
                        "entries": chunk,
                    }
                )
        pool_map = race.get("pools", {})
        guarantee_map = race.get("guarantees", {})
        pool_codes = list(pool_map)
        pool_codes.extend(code for code in guarantee_map if code not in pool_map)
        pool_codes.sort(key=lambda code: _pool_total_order_key(code, labels))
        if pool_codes:
            pages.append(
                {
                    "id": "pools",
                    "type": "pools",
                    "title": "Pool Totals",
                    "race_number": current_number,
                    "entries": [
                        {
                            **pool_map.get(code, {"pool_code": code}),
                            "amount": pool_map.get(code, {}).get("amount", guarantee_map.get(code, {}).get("sales")),
                            "pool_label": labels.get(code, code),
                            "carry_in": guarantee_map.get(code, {}).get("carry_in", 0),
                        }
                        for code in pool_codes
                        if pool_map.get(code, {}).get("amount", guarantee_map.get(code, {}).get("sales")) is not None
                    ],
                }
            )

    latest_number, result_received_at = latest_result_race(event)
    requested_results = [latest_number] if result_numbers is None else result_numbers
    requested_results = list(dict.fromkeys(
        int(number)
        for number in requested_results
        if number is not None and str(number) in event.get("races", {})
    ))
    for result_number in requested_results:
        result_race = event["races"][str(result_number)]
        finish = copy.deepcopy(result_race.get("finish"))
        if finish:
            for position in finish.get("positions", []):
                for runner in position.get("runners", []):
                    runner["runner"] = _runner_label(runner.get("runner"))
        prices = _price_rows(result_race, labels)
        # Official results remain a single television screen. The client uses
        # a denser row treatment when a race has many dividend lines.
        chunks = [prices]
        for index, chunk in enumerate(chunks, start=1):
            pages.append(
                {
                    "id": f"results:{result_number}:{index}",
                    "type": "results",
                    "title": "No Race" if result_race.get("no_race") else "Official Results",
                    "race_number": result_number,
                    "finish": finish,
                    "prices": chunk,
                    "page": index,
                    "page_count": len(chunks),
                    "no_race": bool(result_race.get("no_race")),
                    "result_source": result_race.get("result_source"),
                    "official_at": result_race.get("official_at"),
                    "substitute_runner": _runner_label(result_race.get("substitute_runner")),
                    "scratched_runners": [
                        _runner_label(value) for value in result_race.get("scratched_runners", [])
                    ],
                }
            )
    return pages, latest_number, result_received_at


def sanitize_channel_id(value: str) -> str:
    value = re.sub(r"[^a-z0-9-]+", "-", value.strip().lower()).strip("-")
    return value[:40]
