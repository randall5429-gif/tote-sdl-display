"""Persistent REcom result history and end-of-meeting display sequencing."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any


TERMINAL_RACE_STATES = {"OFFICIAL", "NO_RACE"}


def normal_venue(value: str) -> str:
    value = re.sub(r"\([^)]*\)", " ", str(value)).lower()
    return re.sub(r"[^a-z0-9]", "", value)


def completed_races(event: dict[str, Any] | None) -> list[int]:
    if not event:
        return []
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
        or races[str(number)].get("status") not in TERMINAL_RACE_STATES
        for number in numbers
    ):
        return []
    return numbers


class RecomResultArchive:
    """Accumulate all result continuations and retain them across restarts."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._data = self._load()

    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                supplied = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(supplied, dict) and isinstance(supplied.get("meetings"), dict):
                    return supplied
            except (OSError, json.JSONDecodeError):
                pass
        return {"version": 1, "meetings": {}}

    @staticmethod
    def capture_day(received_at: float | None) -> str:
        return datetime.fromtimestamp(float(received_at or datetime.now().timestamp())).astimezone().date().isoformat()

    @staticmethod
    def meeting_key(venue: str, performance_date: str | None) -> str:
        return f"{performance_date or ''}|{normal_venue(venue)}"

    @staticmethod
    def _price_key(price: dict[str, Any]) -> tuple[str, str, str]:
        combination = re.sub(r"\s+", "", str(price.get("combination", "")))
        if price.get("combination_incomplete") or "[]" in combination or "?" in combination:
            combination = "/".join(
                part for part in combination.replace("-", "/").split("/")
                if part not in {"", "[]", "?"}
            )
        return (
            str(price.get("pool_code", "")).upper(),
            combination,
            str(price.get("status", "OFFICIAL")).upper(),
        )

    @classmethod
    def _merge_page(cls, previous: dict[str, Any] | None, incoming: dict[str, Any]) -> dict[str, Any]:
        if previous:
            before = previous.get("finish", {}).get("positions", [])
            after = incoming.get("finish", {}).get("positions", [])
            changed_finish = bool(before and after and before != after)
            changed_terminal = bool(previous.get("no_race")) != bool(incoming.get("no_race")) and bool(after or incoming.get("no_race"))
            if changed_finish or changed_terminal:
                previous = None  # an amended declaration must not inherit stale payouts
        merged = copy.deepcopy(previous or incoming)
        incoming = copy.deepcopy(incoming)
        if incoming.get("finish", {}).get("positions"):
            merged["finish"] = incoming["finish"]
        prices: dict[tuple[str, str, str], dict[str, Any]] = {}
        for price in (previous or {}).get("prices", []):
            prices[cls._price_key(price)] = copy.deepcopy(price)
        for price in incoming.get("prices", []):
            prices[cls._price_key(price)] = copy.deepcopy(price)
        merged["prices"] = list(prices.values())
        for note in ("scratched_runners", "refunded_runners"):
            merged[note] = list(dict.fromkeys([*(previous or {}).get(note, []), *incoming.get(note, [])]))
        for flag in ("no_race", "abandoned"):
            merged[flag] = bool((previous or {}).get(flag) or incoming.get(flag))
        for key in ("type", "title", "race_number", "event"):
            if key in incoming:
                merged[key] = incoming[key]
        if merged["no_race"]:
            merged["title"] = "Race Abandoned" if merged["abandoned"] else "No Race"
        if incoming.get("substitute_runner"):
            merged["substitute_runner"] = incoming["substitute_runner"]
        complete = bool((previous or {}).get("archive_complete")) or not bool(incoming.get("more_to_come"))
        merged["archive_complete"] = complete
        merged["more_to_come"] = not complete
        merged["page"] = 1
        merged["page_count"] = 1 if complete else 2
        return merged

    def observe(self, control: dict[str, Any]) -> None:
        if control.get("page_type") != "results" or not control.get("result_page"):
            return
        venue = str(control.get("venue") or "").strip()
        race_number = control.get("race_number")
        try:
            race_number = int(race_number)
        except (TypeError, ValueError):
            return
        if not venue or race_number < 1:
            return
        day = self.capture_day(control.get("received_at"))
        key = self.meeting_key(venue, day)
        with self._lock:
            meeting = self._data["meetings"].setdefault(key, {
                "venue": venue,
                "performance_date": day,
                "updated_at": control.get("received_at"),
                "races": {},
            })
            race_key = str(race_number)
            previous = meeting["races"].get(race_key)
            meeting["races"][race_key] = self._merge_page(previous, control["result_page"])
            meeting["updated_at"] = control.get("received_at")
            self._prune_locked(day)
            self._save_locked()

    def _prune_locked(self, current_day: str) -> None:
        # Result history is operational rollback data, not a permanent archive.
        days = sorted({str(item.get("performance_date", "")) for item in self._data["meetings"].values()})
        keep = set(days[-7:]) | {current_day}
        self._data["meetings"] = {
            key: value
            for key, value in self._data["meetings"].items()
            if str(value.get("performance_date", "")) in keep
        }

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(temporary, self.path)

    def _meeting_locked(self, venue: str, performance_date: str | None) -> dict[str, Any] | None:
        exact = self._data["meetings"].get(self.meeting_key(venue, performance_date))
        if exact:
            return exact
        wanted = normal_venue(venue)
        matches = [
            meeting for meeting in self._data["meetings"].values()
            if normal_venue(meeting.get("venue", "")) == wanted
        ]
        return max(matches, key=lambda item: str(item.get("performance_date", "")), default=None)

    def result(self, venue: str, race_number: int, performance_date: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            meeting = self._meeting_locked(venue, performance_date)
            page = (meeting or {}).get("races", {}).get(str(race_number))
            if not page or not page.get("archive_complete"):
                return None
            return copy.deepcopy(page)

    def available_races(self, venue: str, performance_date: str | None = None) -> list[int]:
        with self._lock:
            meeting = self._meeting_locked(venue, performance_date)
            return sorted(
                int(number)
                for number, page in (meeting or {}).get("races", {}).items()
                if page.get("archive_complete")
            )

    def stakes(self, venue: str) -> dict[str, int]:
        """Latest stake per pool on this venue's official results.

        REcom prints stakes only beside result dividends, so the most recent
        results (today's, else the venue's last meeting) supply the stake for
        the exotic probable pages, including race 1 of a new day.
        """
        wanted = normal_venue(venue)
        found: dict[str, int] = {}
        with self._lock:
            meetings = sorted(
                (meeting for meeting in self._data["meetings"].values()
                 if normal_venue(meeting.get("venue", "")) == wanted),
                key=lambda meeting: str(meeting.get("performance_date", "")),
            )
            for meeting in meetings:
                races = meeting.get("races", {})
                for number in sorted(races, key=lambda value: int(value) if str(value).isdigit() else 0):
                    for price in races[number].get("prices", []):
                        stake = price.get("stake")
                        if isinstance(stake, int) and stake > 0:
                            found[str(price.get("pool_code", "")).upper()] = stake
        return found

    def status(self) -> dict[str, Any]:
        with self._lock:
            meetings = []
            for meeting in self._data["meetings"].values():
                complete = sum(1 for page in meeting.get("races", {}).values() if page.get("archive_complete"))
                meetings.append({
                    "venue": meeting.get("venue"),
                    "performance_date": meeting.get("performance_date"),
                    "complete_races": complete,
                    "stored_races": len(meeting.get("races", {})),
                })
            return {"path": str(self.path), "meetings": meetings}


class EndOfMeetingSequencer:
    """Replace a finished venue's normal slots with its archived results.

    The final race remains on screen for three complete appearances of that
    venue. From the fourth appearance onward, each incoming REcom page slot
    advances to the next archived race result. Other venues remain untouched.
    """

    def __init__(self, hold_venue_cycles: int = 3) -> None:
        self.hold_venue_cycles = max(0, int(hold_venue_cycles))
        self._channels: dict[str, dict[str, Any]] = {}
        self._states: dict[tuple[str, str], dict[str, Any]] = {}

    def clear(self) -> None:
        self._channels.clear()
        self._states.clear()

    def _finish_active_block(self, channel_id: str) -> None:
        channel = self._channels.get(channel_id, {})
        key = channel.get("active_key")
        if not key:
            return
        state = self._states.get((channel_id, key))
        if state and state.get("block_active"):
            if not state.get("block_counted"):
                state["completed_blocks"] += 1
            state["block_active"] = False

    def select(
        self,
        channel_id: str,
        control: dict[str, Any],
        event: dict[str, Any] | None,
        archive: RecomResultArchive,
    ) -> tuple[dict[str, Any] | None, str]:
        venue = str(control.get("venue") or "")
        performance_date = str((event or {}).get("performance_date") or archive.capture_day(control.get("received_at")))
        meeting_key = archive.meeting_key(venue, performance_date)
        channel = self._channels.setdefault(channel_id, {"active_key": None})
        previous_key = channel.get("active_key")
        if previous_key and previous_key != meeting_key:
            self._finish_active_block(channel_id)
        channel["active_key"] = meeting_key

        races = completed_races(event)
        if not races:
            self._states.pop((channel_id, meeting_key), None)
            return None, "live"
        final_race = races[-1]
        final_page = archive.result(venue, final_race, performance_date)
        if not final_page:
            return None, "awaiting-final-result"

        state_key = (channel_id, meeting_key)
        created = state_key not in self._states
        state = self._states.setdefault(state_key, {
            "completed_blocks": 0,
            "block_active": False,
            "block_counted": False,
            "last_sequence": None,
            "last_page_type": None,
            "cursor": 0,
            "selected_race": final_race,
            "selected_mode": "final-result-hold",
        })
        sequence = control.get("sequence")
        if state.get("last_sequence") == sequence:
            selected = archive.result(venue, int(state["selected_race"]), performance_date)
            return selected or final_page, str(state.get("selected_mode") or "final-result-hold")

        page_type = str(control.get("page_type") or "")
        if not state["block_active"]:
            state["block_active"] = True
            state["block_counted"] = bool(created and page_type == "results")
        elif state.get("block_counted") and page_type != "results":
            # With a single venue there is no switch-away event. The page
            # following Results is the first slot of its next venue cycle.
            state["block_counted"] = False

        state["last_sequence"] = sequence
        state["last_page_type"] = page_type
        if state["completed_blocks"] < self.hold_venue_cycles:
            state["selected_race"] = final_race
            selected_page = final_page
            mode = "final-result-hold"
        else:
            available = [number for number in races if archive.result(venue, number, performance_date)]
            if not available:
                state["selected_race"] = final_race
                selected_page = final_page
                mode = "final-result-hold"
            else:
                index = int(state.get("cursor", 0)) % len(available)
                selected_race = available[index]
                state["cursor"] = (index + 1) % len(available)
                state["selected_race"] = selected_race
                selected_page = archive.result(venue, selected_race, performance_date) or final_page
                mode = "result-history"

        state["selected_mode"] = mode
        if page_type == "results" and not state.get("block_counted"):
            # Count only after choosing this slot, so the Results page that
            # closes the third hold cycle still shows the final race. If the
            # sequencer first discovers a finished meeting on Results, that
            # lone tail page is marked counted above but is not treated as a
            # complete hold cycle.
            state["completed_blocks"] += 1
            state["block_counted"] = True
        return selected_page, mode

    def status(self) -> dict[str, Any]:
        return {
            f"{channel}:{meeting}": copy.deepcopy(state)
            for (channel, meeting), state in self._states.items()
        }
