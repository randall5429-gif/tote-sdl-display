"""Legacy LOG WATCH parser retained only as a result-decoder regression fixture.

The running application does not import or start this service; REcom UDP is the
official-result source. Keeping the parser tests provides a checklist of result
conditions that the REcom decoder must preserve.
"""

from __future__ import annotations

import copy
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
TIMED_LINE_RE = re.compile(r"^\s*(\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)\s+\S+\s+\S+\s*:\s?(.*)$")
DATE_BANNER_RE = re.compile(r"\b(\d{1,2})-([A-Z]{3})-(\d{4})\b", re.I)
OFFICIAL_RE = re.compile(
    r"RACE\s+(\d+)\s+AT\s+(\d+)\s*:\s*(.*?)\s+PERFORMANCE\s+(\d+)\s*--\s*OFFICIAL(?:\s+RESULTS)?",
    re.I,
)
UNOFFICIAL_RE = re.compile(r"--\s*UNOFFICIAL", re.I)
MONEY_RE = re.compile(r"(?<!\d)(\d[\d,]*\.\d{2})(?!\d)")

POOL_CODES = {
    "EXACTA": "EX",
    "EXA": "EX",
    "TFC": "EX",
    "QUINIELA": "QU",
    "QNL": "QU",
    "FCT": "QU",
    "TRIFECTA": "TRI",
    "TRF": "TRI",
    "SUPER-FECTA": "SPR",
    "SUPERFECTA": "SPR",
    "SFC": "SPR",
    "QAT": "SPR",
    "OMNI": "OMN",
    "OMN": "OMN",
    "QPS": "OMN",
    "DOUBLE": "DBL",
    "DBL": "DBL",
    "WIN": "WIN",
    "PLACE": "PLC",
    "PLA": "PLC",
    "PLC": "PLC",
    "SHOW": "SHW",
    "SHW": "SHW",
}


def _clean_line(line: str) -> str:
    line = ANSI_RE.sub("", line.replace("\x00", ""))
    return "".join(character for character in line if character in "\t\r\n" or ord(character) >= 32)


def _cents(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(round(float(value.replace(",", "")) * 100))
    except ValueError:
        return None


def _pool_code(value: str) -> str:
    name = re.sub(r"\s+", "-", value.strip().upper())
    if name in POOL_CODES:
        return POOL_CODES[name]
    pick = re.fullmatch(r"PICK-?(\d+)", name)
    if pick:
        return f"PK{pick.group(1)}"
    return re.sub(r"[^A-Z0-9]", "", name)[:8]


def _runner(value: str) -> str:
    value = value.strip()
    return str(int(value)) if value.isdigit() else value


class LogWatchParser:
    """Incremental parser. Results are emitted only when a complete block closes."""

    def __init__(self, on_result: Callable[[dict[str, Any]], None]) -> None:
        self.on_result = on_result
        self.current_date: str | None = None
        self.active: dict[str, Any] | None = None
        self.last_block_activity = 0.0
        self._win_column: int | None = None
        self._place_column: int | None = None
        self._value_split: int | None = None
        self.errors = 0

    def reset(self) -> None:
        self.active = None
        self._win_column = None
        self._place_column = None
        self._value_split = None

    def feed_text(self, text: str) -> None:
        for line in text.splitlines():
            self.feed_line(line)
        self.flush(force=True)

    def feed_line(self, raw_line: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        line = _clean_line(raw_line).rstrip("\r\n")
        banner = DATE_BANNER_RE.search(line)
        if banner:
            month = datetime.strptime(banner.group(2)[:3].title(), "%b").month
            self.current_date = f"{int(banner.group(3)):04d}-{month:02d}-{int(banner.group(1)):02d}"
            return

        match = TIMED_LINE_RE.match(line)
        if not match:
            return
        clock, payload = match.groups()
        if UNOFFICIAL_RE.search(payload):
            if self.active:
                self._finalize()
            return
        official = OFFICIAL_RE.search(payload)
        if official:
            if self.active:
                self._finalize()
            race, meet, venue, performance = official.groups()
            self.active = {
                "log_date": self.current_date,
                "meet_number": int(meet),
                "venue": re.sub(r"\s+", " ", venue).strip(),
                "performance_number": int(performance),
                "race_number": int(race),
                "official_clock": clock,
                "official_at": self._timestamp(clock),
                "finish": {"positions": []},
                "prices": {},
                "substitute_runner": None,
                "scratched_runners": [],
                "no_race": False,
                "result_source": "LOG_WATCH",
            }
            self._win_column = None
            self._place_column = None
            self._value_split = None
            self.last_block_activity = now
            return
        if not self.active:
            return
        if self._consume_result_line(payload):
            self.last_block_activity = now
        elif payload.strip() not in {"", "--", "RESULTS --"}:
            self._finalize()

    def flush_idle(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self.active and now - self.last_block_activity >= 0.5:
            self._finalize()

    def flush(self, force: bool = False) -> None:
        if self.active and force:
            self._finalize()

    def _timestamp(self, clock: str) -> float:
        if not self.current_date:
            return time.time()
        try:
            moment = datetime.strptime(f"{self.current_date} {clock}", "%Y-%m-%d %H:%M:%S.%f")
        except ValueError:
            moment = datetime.strptime(f"{self.current_date} {clock.split('.')[0]}", "%Y-%m-%d %H:%M:%S")
        return moment.astimezone().timestamp()

    def _consume_result_line(self, payload: str) -> bool:
        assert self.active is not None
        text = payload.strip()
        # Some venue terminals wrap the ``--`` after OFFICIAL RESULTS across
        # two records, leaving the next timed payload as a single dash.
        if not text or text in {"-", "--", "RESULTS --"}:
            return True
        finish = re.match(r"FINISHERS\s*:\s*(.*)", text, re.I)
        if finish:
            positions = []
            for index, item in enumerate(filter(None, (part.strip() for part in finish.group(1).split(","))), 1):
                tied = [_runner(value) for value in re.split(r"\s*(?:=|\+)\s*", item) if value.strip()]
                positions.append(
                    {"position": index, "runners": [{"runner": value, "entry": ""} for value in tied]}
                )
            self.active["finish"] = {"positions": positions}
            return True
        substitute = re.match(r"SUBSTITUTE\s*:\s*(\S+)", text, re.I)
        if substitute:
            self.active["substitute_runner"] = _runner(substitute.group(1))
            return True
        scratches = re.match(r"SCRATCHED\s+RUNNERS?\s*-\s*(.*)", text, re.I)
        if scratches:
            self.active["scratched_runners"] = [_runner(value) for value in re.findall(r"\d+[A-Za-z]?", scratches.group(1))]
            return True
        if re.search(r"\bNO\s+RACE\b", text, re.I):
            self.active["no_race"] = True
            return True

        heading = re.match(r"RM(\d+(?:\.\d+)?)\s+RESULTS\b", text, re.I)
        if heading:
            stake = _cents(heading.group(1) + ".00")
            upper = payload.upper()
            self._win_column = upper.find("WIN")
            place_matches = [upper.find(label) for label in ("PLACE", "PLA", "PLC") if upper.find(label) >= 0]
            self._place_column = min(place_matches) if place_matches else None
            self._value_split = (
                (self._win_column + self._place_column) // 2
                if self._win_column >= 0 and self._place_column is not None
                else None
            )
            self.active["win_place_stake"] = stake
            return True
        if self._win_column is not None and self._win_column >= 0 and re.match(r"^\s*\d+[A-Za-z]?\b", payload):
            runner_match = re.match(r"^\s*(\d+[A-Za-z]?)\b", payload)
            if runner_match:
                runner = _runner(runner_match.group(1))
                place_start = self._value_split or len(payload)
                win_text = payload[runner_match.end() : place_start]
                place_text = payload[place_start:] if self._place_column is not None else ""
                self._add_single_price("WIN", runner, win_text)
                self._add_single_price("PLC", runner, place_text)
                return True

        carry = re.match(
            r"([A-Z0-9-]+)\s+Carry\s+Add:\s*([\d,]+\.\d{2})\s+Carry\s+Out:\s*([\d,]+\.\d{2})",
            text,
            re.I,
        )
        if carry:
            code = _pool_code(carry.group(1))
            pool = self._price_pool(code, None)
            pool["carry_add"] = _cents(carry.group(2))
            pool["carryout"] = _cents(carry.group(3))
            return True

        priced = re.match(r"RM(\d+(?:\.\d+)?)\s+([A-Z][A-Z0-9-]*(?:\s+[A-Z][A-Z0-9-]*)?)\s+(.*)$", text, re.I)
        if priced:
            stake_text, pool_name, remainder = priced.groups()
            pool_name = re.sub(r"\s+", " ", pool_name.strip())
            # A greedy two-word pool must only survive for known names such as SUPER-FECTA.
            first_name = pool_name.split()[0]
            code = _pool_code(pool_name)
            if not code or (code not in set(POOL_CODES.values()) and not code.startswith("PK")):
                code = _pool_code(first_name)
                remainder = text[priced.start(2) + len(first_name) :].strip()
            stake = _cents(stake_text + ".00")
            pool = self._price_pool(code, stake)
            if re.search(r"\bREFUNDED\b", remainder, re.I):
                pool["prices"].append({"results": [], "amount": None, "status": "REFUNDED"})
                return True
            amount_match = list(MONEY_RE.finditer(remainder))
            if amount_match:
                amount = _cents(amount_match[-1].group(1))
                combo_text = remainder[: amount_match[-1].start()].strip()
                runners = [_runner(value) for value in re.findall(r"\d+[A-Za-z]?", combo_text)]
                results = [[value] for value in runners]
                pool["prices"].append({"results": results, "amount": amount, "status": "OFFICIAL"})
                return True

        no_price = re.match(r"([A-Z][A-Z0-9-]*)\s+NO\s+PRICE\b", text, re.I)
        if no_price:
            pool = self._price_pool(_pool_code(no_price.group(1)), None)
            pool["prices"].append({"results": [], "amount": None, "status": "NO_PRICE"})
            return True
        return False

    def _price_pool(self, code: str, posting_price: int | None) -> dict[str, Any]:
        assert self.active is not None
        pool = self.active["prices"].setdefault(
            code, {"pool_code": code, "posting_price": posting_price, "prices": []}
        )
        if posting_price is not None:
            pool["posting_price"] = posting_price
        return pool

    def _add_single_price(self, code: str, runner: str, cell: str) -> None:
        stake = self.active.get("win_place_stake") if self.active else None
        if "NO PRICE" in cell.upper():
            self._price_pool(code, stake)["prices"].append(
                {"results": [[runner]], "amount": None, "status": "NO_PRICE"}
            )
            return
        amount = MONEY_RE.search(cell)
        if amount:
            self._price_pool(code, stake)["prices"].append(
                {
                    "results": [[runner]],
                    "amount": _cents(amount.group(1)),
                    "status": "OFFICIAL",
                }
            )

    def _finalize(self) -> None:
        result = self.active
        self.reset()
        if not result:
            return
        result.pop("win_place_stake", None)
        has_finish = bool(result.get("finish", {}).get("positions"))
        if not result.get("no_race") and not has_finish:
            self.errors += 1
            return
        self._complete_superfecta_from_finish(result)
        self.on_result(copy.deepcopy(result))

    @staticmethod
    def _complete_superfecta_from_finish(result: dict[str, Any]) -> None:
        """Repair a truncated QAT/Super-Fecta combination from the official finish.

        LOG WATCH sometimes prints trailing QAT selections as ``[]``.  The
        generic price parser discards those placeholders, leaving two or three
        selections.  Only complete an incomplete official combination when all
        supplied legs exactly match the unambiguous finishing-order prefix.
        """
        positions = result.get("finish", {}).get("positions", [])
        if len(positions) < 4:
            return
        first_four: list[str] = []
        for position in positions[:4]:
            runners = position.get("runners", [])
            if len(runners) != 1 or not runners[0].get("runner"):
                return
            first_four.append(str(runners[0]["runner"]))

        pool = result.get("prices", {}).get("SPR", {})
        for price in pool.get("prices", []):
            legs = price.get("results", [])
            if price.get("status") != "OFFICIAL" or not 1 <= len(legs) < 4:
                continue
            if any(len(leg) != 1 for leg in legs):
                continue
            supplied = [str(leg[0]) for leg in legs]
            if supplied == first_four[: len(supplied)]:
                price["results"] = [[runner] for runner in first_four]


class LogWatchService:
    """Non-locking 250 ms follower for the newest PuTTY A-tote log."""

    def __init__(self, state: Any, enabled: bool = True, directory: str = "") -> None:
        self.state = state
        self._lock = threading.RLock()
        self._enabled = bool(enabled)
        self._directory = directory or r"%USERPROFILE%\Documents\ToteLog"
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._path: Path | None = None
        self._file_identity: tuple[int, int] | None = None
        self._offset = 0
        self._partial = b""
        self._status: dict[str, Any] = {
            "started_at": None,
            "filename": None,
            "readable": False,
            "error": None,
            "last_file_activity": None,
            "last_parsed_result": None,
            "parsed_results": 0,
            "parse_errors": 0,
            "read_errors": 0,
        }
        self.parser = LogWatchParser(self._on_result)

    @staticmethod
    def expanded_directory(directory: str) -> Path:
        return Path(os.path.expanduser(os.path.expandvars(directory))).resolve()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._status["started_at"] = time.time()
        self._thread = threading.Thread(target=self._run, name="log-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        self.parser.flush(force=True)

    def configure(self, enabled: bool, directory: str) -> None:
        with self._lock:
            changed = self._directory != directory or self._enabled != bool(enabled)
            self._enabled = bool(enabled)
            self._directory = directory
            if changed:
                self._path = None
                self._file_identity = None
                self._offset = 0
                self._partial = b""
                self.parser.reset()
                self._status.update({"filename": None, "readable": False, "error": None})

    def status(self) -> dict[str, Any]:
        with self._lock:
            value = copy.deepcopy(self._status)
            value.update(
                {
                    "enabled": self._enabled,
                    "directory": self._directory,
                    "expanded_directory": str(self.expanded_directory(self._directory)),
                    "byte_offset": self._offset,
                }
            )
        value.update(self.state.logwatch_diagnostics())
        return value

    def _run(self) -> None:
        while not self._stop.wait(0.25):
            try:
                self._poll()
                self.parser.flush_idle()
                with self._lock:
                    self._status["parse_errors"] = self.parser.errors
            except Exception as exc:  # a bad console file must never affect SDL reception
                message = f"{type(exc).__name__}: {exc}"
                with self._lock:
                    if self._status.get("error") != message:
                        self._status["read_errors"] += 1
                    self._status["readable"] = False
                    self._status["error"] = message

    def _newest_file(self, directory: Path) -> Path | None:
        files = list(directory.glob("A-tote-*.log"))
        return max(files, key=lambda item: item.stat().st_mtime_ns) if files else None

    def _poll(self) -> None:
        with self._lock:
            enabled, directory_text = self._enabled, self._directory
        if not enabled:
            with self._lock:
                self._status.update({"readable": False, "error": None, "filename": None})
            return
        directory = self.expanded_directory(directory_text)
        if not directory.is_dir():
            raise FileNotFoundError(f"LOG WATCH folder not found: {directory}")
        newest = self._newest_file(directory)
        if newest is None:
            with self._lock:
                self._status.update({"readable": True, "error": None, "filename": None})
            return
        file_stat = newest.stat()
        size = file_stat.st_size
        identity = (file_stat.st_dev, file_stat.st_ino)
        if newest != self._path or identity != self._file_identity or size < self._offset:
            self.parser.flush(force=True)
            self.parser.reset()
            self._path = newest
            self._file_identity = identity
            self.parser.current_date = None
            filename_date = re.search(r"A-tote-(\d{4})(\d{2})(\d{2})\.log$", newest.name, re.I)
            if filename_date:
                self.parser.current_date = "-".join(filename_date.groups())
            self._offset = 0
            self._partial = b""
        if size > self._offset:
            with newest.open("rb") as handle:
                handle.seek(self._offset)
                chunk = handle.read(size - self._offset)
            self._offset += len(chunk)
            combined = self._partial + chunk
            lines = combined.splitlines(keepends=True)
            self._partial = b""
            if lines and not lines[-1].endswith((b"\n", b"\r")):
                self._partial = lines.pop()
            for raw in lines:
                self.parser.feed_line(raw.decode("cp1252", errors="replace"))
            with self._lock:
                self._status["last_file_activity"] = time.time()
        with self._lock:
            self._status.update({"filename": newest.name, "readable": True, "error": None})

    def _on_result(self, result: dict[str, Any]) -> None:
        outcome = self.state.apply_logwatch_result(result)
        with self._lock:
            self._status["parsed_results"] += 1
            self._status["last_parsed_result"] = {
                "date": result.get("log_date"),
                "venue": result.get("venue"),
                "meet_number": result.get("meet_number"),
                "performance_number": result.get("performance_number"),
                "race_number": result.get("race_number"),
                "official_at": result.get("official_at"),
                "outcome": outcome,
            }
