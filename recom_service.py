"""Receive and decode REcom's UDP VGS output.

REcom sends one logical display page as consecutive A-F UDP segments.  The
service only publishes an atomically completed page; malformed or incomplete
sequences leave the previous good page untouched.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import socket
import struct
import threading
import time
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from capture_buffer import CaptureBuffer
from performance import timed


MAX_SEGMENT_LENGTH = 242
# Full rounds of a race's other pages after which a page type REcom no longer
# sends is left out of that TV's rotation (it stays cached).
STOPPED_PAGE_CYCLES = 10
# A GDI is mixing venues when it switched back and forth (venue A, B, then A
# again) within the window: at least 180 s, or MIX_GAP_MULTIPLE times the
# usual gap between a venue's turns if the console cycles more slowly (27/9
# GDI 2: a switch every ~8-40 s). History is kept long enough for slow cycles.
MIX_WINDOW_SECONDS = 180
MIX_GAP_MULTIPLE = 3
MIX_MIN_SWITCHES = 2
MIX_HISTORY_SECONDS = 1_800
# A venue newly sent on a GDI must persist this long (without the previous
# venue returning) before the TV treats it as a venue change. Longer than the
# console's longest turn in a mix (27/9: up to ~30 s of Hk Local Pool).
NEW_VENUE_CONFIRM_SECONDS = 60
# A venue the console always mixes beside another: whenever a GDI shows the
# first, its mixed-venue TV shows the second (key, REcom name), even before
# REcom sends it. 27/9: HK Direct beside Hk Local Pool; REcom sends HK Direct
# only once it has results, the rest comes from SDL.
PAIRED_VENUES = {"hongkong": ("621hkdirect", "621Hk Direct")}
# A new official result overrides the cycle at least this long per result
# page (and longer while the next race has no probables yet).
RESULT_OVERRIDE_SECONDS = 20
# The TV shows a result on two pages when it has both these main exotics
# (EXA/TFC, FCT, TRF, QAT) and other dividends (QPS, TRIO, DBL, Picks ...).
RESULT_PRIMARY_POOLS = frozenset({"EX", "QU", "TRI", "SPR"})


def result_page_count(result: dict[str, Any] | None) -> int:
    """How many pages the TV splits an official result into (1 or 2)."""
    codes = {
        canonical_pool_code(price.get("pool_code"))
        for price in (result or {}).get("prices", [])
    }
    primary = codes & RESULT_PRIMARY_POOLS
    secondary = codes - RESULT_PRIMARY_POOLS - {"WIN", "PLC"}
    return 2 if primary and secondary else 1


def result_override_seconds(result: dict[str, Any] | None) -> float:
    """A new result's override: RESULT_OVERRIDE_SECONDS for each of its
    pages, so a two-page result stays on long enough to show both twice."""
    return RESULT_OVERRIDE_SECONDS * result_page_count(result)
VALID_GDIS = {1, 2, 3}
# Consecutive segment letters. Most pages fit in A-F, but long pages such as a
# 16-combination TRF use a seventh segment G (290 pages on 27/9).
SEGMENT_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
KUALA_LUMPUR_TZ = timezone(timedelta(hours=8), name="Asia/Kuala_Lumpur")

# Display order is intentionally independent of the order in which REcom
# happens to transmit pages. WIN and PLC are handled separately, followed by
# the exotic products below and finally the pool-total page.
FEATURE_POOL_ORDER = {
    "EX": 20,
    "QU": 21,
    "DBL": 22,
    "TRI": 30,
    "SPR": 40,
    "OMN": 50,
    "TRO": 9_000,
    "PK3": 10_003,
    "PK4": 10_004,
    "PK6": 10_006,
}


def normalize_venue_key(value: Any) -> str:
    """Return the stable venue key used by the display cache."""
    value = re.sub(r"\([^)]*\)", " ", str(value or "")).lower()
    compact = re.sub(r"[^a-z0-9]", "", value)
    aliases = {
        "ipoh": "perak",
        "perak": "perak",
        "hklocalpool": "hongkong",
        "hongkonglocalpool": "hongkong",
        "hk": "hongkong",
    }
    return aliases.get(compact, compact)


class RecomCaptureWriter:
    """Bounded raw UDP capture for offline REcom page diagnosis."""

    def __init__(
        self,
        directory: Path,
        retention_days: int = 3,
        max_mb: int = 50,
        daily_max_mb: int = 250,
        *,
        buffered: bool = False,
    ) -> None:
        self.directory = directory
        self.retention_days = max(1, int(retention_days))
        self.max_bytes = max(1, int(max_mb)) * 1024 * 1024
        self.daily_max_bytes = max(1, int(daily_max_mb)) * 1024 * 1024
        self._lock = threading.Lock()
        self._active_day = ""
        self._daily_bytes = 0
        self.written_datagrams = 0
        self.written_bytes = 0
        self.skipped_daily_limit = 0
        self.write_errors = 0
        self._buffer = CaptureBuffer("recom") if buffered else None
        self._segment: Path | None = None
        self._segment_stem = ""
        self._segment_bytes = 0

    @timed("capture.submit.recom")
    def write(self, datagram: bytes, sender_ip: str = "") -> str:
        now = datetime.now(KUALA_LUMPUR_TZ)
        gdi = None
        declared_length = None
        segment = ""
        if len(datagram) >= 8:
            gdi, declared_length = struct.unpack(">II", datagram[:8])
        if len(datagram) >= 9:
            value = chr(datagram[8])
            segment = value if value in SEGMENT_LETTERS else ""
        record = {
            "received_at": now.isoformat(timespec="milliseconds"),
            "sender": sender_ip,
            "gdi": gdi,
            "declared_length": declared_length,
            "segment": segment,
            "raw_b64": base64.b64encode(datagram).decode("ascii"),
        }
        encoded = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
        with self._lock:
            try:
                self._sync_day_locked(now)
                if self._daily_bytes + len(encoded) > self.daily_max_bytes:
                    self.skipped_daily_limit += 1
                    return "daily_limit"
                path = self._segment_locked(now)
                if self._buffer:
                    self._buffer.enqueue(path, encoded)
                else:
                    try:
                        with path.open("ab") as handle:
                            handle.write(encoded)
                    except FileNotFoundError:
                        self.directory.mkdir(parents=True, exist_ok=True)
                        with path.open("ab") as handle:
                            handle.write(encoded)
                self._segment_bytes += len(encoded)
                self._daily_bytes += len(encoded)
                self.written_datagrams += 1
                self.written_bytes += len(encoded)
                return "written"
            except OSError:
                self.write_errors += 1
                return "error"

    def _segment_locked(self, now: datetime) -> Path:
        stem = now.strftime("%Y-%m-%d")
        if self._segment is not None and self._segment_stem == stem and self._segment_bytes >= self.max_bytes:
            name = self._segment.name.removesuffix(".recom.jsonl")
            index = int(name[len(stem) + 1:]) + 1 if name != stem else 2
            self._segment = self.directory / f"{stem}-{index}.recom.jsonl"
            self._segment_bytes = self._segment.stat().st_size if self._segment.exists() else 0
        if self._segment is None or self._segment_stem != stem or self._segment_bytes >= self.max_bytes:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._segment = self._current_path(now)
            self._segment_stem = stem
            self._segment_bytes = self._segment.stat().st_size if self._segment.exists() else 0
        return self._segment

    def flush(self, timeout: float = 10) -> bool:
        return self._buffer.flush(timeout) if self._buffer else True

    def close(self, timeout: float = 10) -> bool:
        return self._buffer.close(timeout) if self._buffer else True

    def _sync_day_locked(self, now: datetime) -> None:
        stem = now.strftime("%Y-%m-%d")
        if stem == self._active_day:
            return
        self._active_day = stem
        self._daily_bytes = sum(
            path.stat().st_size for path in self.directory.glob(f"{stem}*.recom.jsonl") if path.is_file()
        )
        self._cleanup_locked(now)

    def _current_path(self, now: datetime) -> Path:
        stem = now.strftime("%Y-%m-%d")
        base = self.directory / f"{stem}.recom.jsonl"
        if not base.exists() or base.stat().st_size < self.max_bytes:
            return base
        index = 2
        while True:
            candidate = self.directory / f"{stem}-{index}.recom.jsonl"
            if not candidate.exists() or candidate.stat().st_size < self.max_bytes:
                return candidate
            index += 1

    def cleanup(self) -> None:
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            now = datetime.now(KUALA_LUMPUR_TZ)
            self._sync_day_locked(now)
            self._cleanup_locked(now)

    def _cleanup_locked(self, now: datetime) -> None:
        cutoff = now - timedelta(days=self.retention_days)
        for path in self.directory.glob("*.recom.jsonl"):
            try:
                if datetime.fromtimestamp(path.stat().st_mtime).astimezone() < cutoff:
                    path.unlink()
            except OSError:
                continue

    def status(self) -> dict[str, Any]:
        return {
            "directory": str(self.directory),
            "pattern": "*.recom.jsonl",
            "retention_days": self.retention_days,
            "segment_max_bytes": self.max_bytes,
            "daily_max_bytes": self.daily_max_bytes,
            "today_bytes": self._daily_bytes if self._active_day == datetime.now(KUALA_LUMPUR_TZ).strftime("%Y-%m-%d") else 0,
            "written_datagrams": self.written_datagrams,
            "written_bytes": self.written_bytes,
            "skipped_daily_limit": self.skipped_daily_limit,
            "write_errors": self.write_errors,
            "buffer": self._buffer.status() if self._buffer else {"enabled": False},
        }

POOL_ALIASES = {
    "WIN": "WIN",
    "PLA": "PLC",
    "PLACE": "PLC",
    "EXA": "EX",
    "EXACTA": "EX",
    "FCT": "QU",
    "TFC": "EX",
    "QNL": "QU",
    "QUINELLA": "QU",
    "TRF": "TRI",
    "TRI": "TRI",
    "TRIFECTA": "TRI",
    "QAT": "SPR",
    "SFC": "SPR",
    "FIRST4": "SPR",
    "FIRSTFOUR": "SPR",
    "QPS": "OMN",
    "QUINELLAPLACE": "OMN",
    "TRIO": "TRO",
    "DOUBLE": "DBL",
    "DBL": "DBL",
    "PICK3": "PK3",
    "PICK4": "PK4",
    "PICK6": "PK6",
    # Names from the old tote window's LOG WATCH and the SDL specification
    # that REcom has not drawn yet (captures 26-27/9).
    "PLC": "PLC",
    "SHOW": "SHW",
    "SHW": "SHW",
    "QUINIELA": "QU",
    "SUPERFECTA": "SPR",
    "OMNI": "OMN",
    "DAILYDOUBLE": "DBL",
    "DD": "DBL",
}

# SDL's own codes for pools REcom names differently. On 26/9 Belmont and
# Toowoomba sent Daily Double as SDL "DD" and REcom "DOUBLE"/"Dbl", and Pick 3/4
# as SDL "P03"/"P04" and REcom "PICK-3"/"PICK-4". The display matches both
# under REcom's code. P06 follows P03/P04 but has not been seen yet.
SDL_POOL_ALIASES = {"DD": "DBL", "P03": "PK3", "P04": "PK4", "P06": "PK6"}


def canonical_pool_code(value: Any) -> str:
    """One code per pool whether SDL or REcom named it."""
    code = str(value or "").strip().upper()
    return SDL_POOL_ALIASES.get(code, code)


def pick_legs(code: Any) -> int | None:
    """Races a Pick pool covers (PK3 = 3), or None for other pools."""
    match = re.fullmatch(r"PK(\d+)", canonical_pool_code(code))
    return int(match.group(1)) if match and int(match.group(1)) >= 2 else None


def _clean_text(value: str) -> str:
    value = value.replace("}", " ").replace("\x00", " ")
    return re.sub(r"\s+", " ", value).strip()


def _pool_code(value: str) -> str:
    compact = re.sub(r"[^A-Z0-9]", "", value.upper())
    return POOL_ALIASES.get(compact, compact[:8])


def _money_cents(value: str) -> int | None:
    cleaned = value.replace("$", "").replace("RM", "").replace(",", "").strip()
    match = re.search(r"-?\d+(?:\.\d{1,2})?", cleaned)
    if not match:
        return None
    try:
        return int(round(float(match.group(0)) * 100))
    except ValueError:
        return None


def _last_money_cents(value: str) -> int | None:
    """Decode the final amount in a field that may start with a tote code."""
    matches = re.findall(r"-?\d[\d,]*\.\d{1,2}", value.replace("$", "").replace("RM", ""))
    return _money_cents(matches[-1]) if matches else None


def _pick_combination(parts: list[str]) -> str:
    value = "".join(parts).replace('"', "").replace("'", "")
    value = value.replace("[", "(").replace("]", ")")
    value = re.sub(r"\s+", "", value).strip("-/")
    return value.replace("-", "/")


def _result_status(value: str) -> str:
    upper = value.upper()
    if "REFUND" in upper:
        return "REFUNDED"
    if "NO PRICE" in upper or "NOPRICE" in re.sub(r"\s+", "", upper):
        return "NO_PRICE"
    if "CARRY" in upper:
        return "CARRYOVER"
    return "OFFICIAL"


def extract_positioned_text(payload: bytes) -> list[dict[str, Any]]:
    """Extract positioned visible strings from the VGS drawing command stream.

    Commands beginning with 4 carry a four-digit X and three-digit Y coordinate.
    Colour/font commands occur between a coordinate and its visible text, so
    the last coordinate remains active until another coordinate command.
    """
    fields: list[dict[str, Any]] = []
    x: int | None = None
    y: int | None = None
    for raw in payload.split(b"\x0e")[1:]:
        token = raw
        # REcom terminates a completed VGS page with BEL + "1".  The marker
        # can share a token with a final style command (for example
        # ``80\x071``), so allowing it through would inherit the previous
        # coordinate and create a bogus visible value on the last row.
        if b"\x07" in token:
            token = token.split(b"\x07", 1)[0]
        # Font selection: FF+S, for example 09+0 or 10+1.
        while token.startswith(b"\x0c") and len(token) >= 5:
            token = token[5:]
        token = token.lstrip(b"\x00\x01\x02\x07\x08\x09\x0a\x0b\x0c\x0d")
        text = token.decode("latin-1", errors="ignore")
        coordinate = re.match(r"^4(\d{4})(\d{3})(.*)$", text, re.S)
        has_coordinate = bool(coordinate)
        if coordinate:
            x = int(coordinate.group(1))
            y = int(coordinate.group(2))
            text = coordinate.group(3)
        # Style-only prefixes used by the supplied VGS build.
        # Each 0x0e-delimited token carries at most one style command. Do not
        # repeatedly strip prefixes: a visible amount such as 30.00 may follow
        # an 81 style code in the same token.
        # REcom prefixes highlighted/favourite text with 6F1 (sometimes
        # followed by a space), for example ``6F15`` for runner 5 and
        # ``6F1 19`` for its probable. Numeric palette commands use 65x-69x.
        highlighted = bool(re.match(r"^6F1\s*", text, re.I))
        style = re.match(r"^(?:6F\d\s*|6[5-9]\d|30|31|80|81)(.*)$", text, re.I | re.S)
        # Footer totals are drawn inside the coordinate token itself, for
        # example ``41400480316.00}$``. No style command precedes such an
        # amount, so RM316.00 must not lose its leading "31".
        inline_money = has_coordinate and re.fullmatch(r"-?\d[\d,]*\.\d{2}\}*\$?", text)
        if style and not inline_money:
            remainder = style.group(1)
            # A bare value such as 30.00 or 81.00 is visually indistinguishable
            # from a style prefix followed by ".00". In that case it is money,
            # not a formatting command, and must remain intact.
            if remainder and not remainder.startswith((".", ",")):
                text = remainder
            elif not remainder and not has_coordinate:
                text = ""
        # A font command can be embedded after a coordinate.
        text = re.sub(r"\x0c(?:08|09|10)\+[0-9]", "", text)
        visible = _clean_text("".join(ch for ch in text if ch == "\t" or ord(ch) >= 32))
        compact = re.sub(r"\s+", "", visible)
        if len(compact) > 24 and re.fullmatch(r"[0-9A-F]+", compact):
            continue
        if visible and x is not None and y is not None:
            fields.append({"x": x, "y": y, "text": visible, "is_highlight": highlighted})
    return fields


def _field_text(fields: list[dict[str, Any]], *, y_min: int, y_max: int, x_min: int = 0, x_max: int = 9999) -> list[dict[str, Any]]:
    return [
        field for field in fields
        if y_min <= int(field["y"]) <= y_max and x_min <= int(field["x"]) <= x_max
    ]


def _decode_header(fields: list[dict[str, Any]]) -> tuple[str, int | None]:
    venue = ""
    candidates = sorted(
        _field_text(fields, y_min=25, y_max=75, x_min=200, x_max=900),
        key=lambda field: (0 if int(field["y"]) <= 55 else 1, int(field["y"])),
    )
    for field in candidates:
        text = re.sub(r"\([^)]*\)", " ", field["text"])
        text = _clean_text(text)
        if re.search(r"[A-Za-z]", text) and not re.search(r"\b(?:Race|Official|Results)\b", text, re.I):
            venue = text
            break
    race = None
    for index, label in enumerate(fields):
        if not re.search(r"\bRace\b", label["text"], re.I):
            continue
        # Some result templates move to a new coordinate for the race number;
        # others draw it at the same coordinate immediately after "Race".
        same_row = [
            field for field in fields[index + 1:index + 8]
            if abs(int(field["y"]) - int(label["y"])) <= 4
            and int(field["x"]) >= int(label["x"])
            and re.fullmatch(r"\d{1,2}", field["text"])
        ]
        if same_row:
            race = int(same_row[0]["text"])
            break
    return venue, race


def _decode_carry_ins(fields: list[dict[str, Any]]) -> dict[str, int]:
    carries: dict[str, int] = {}
    rows: dict[int, list[dict[str, Any]]] = {}
    for field in fields:
        if 140 <= int(field["y"]) <= 450:
            rows.setdefault(int(field["y"]), []).append(field)
    for row in rows.values():
        labels = [item for item in row if int(item["x"]) < 700 and re.search(r"[A-Za-z]", item["text"])]
        values = [item for item in row if int(item["x"]) >= 1500]
        if not labels or not values:
            continue
        code = _pool_code(labels[0]["text"])
        amount = _money_cents(values[-1]["text"])
        if code and code != "TOTAL" and amount is not None:
            carries[code] = amount
    return carries


def _decode_pool_totals(fields: list[dict[str, Any]]) -> dict[str, int]:
    totals: dict[str, int] = {}
    rows: dict[int, list[dict[str, Any]]] = {}
    for field in fields:
        if 140 <= int(field["y"]) <= 450:
            rows.setdefault(int(field["y"]), []).append(field)
    for row in rows.values():
        labels = [item for item in row if int(item["x"]) < 700 and re.search(r"[A-Za-z]", item["text"])]
        values = [item for item in row if 700 <= int(item["x"]) < 1500]
        if not labels or not values:
            continue
        code = _pool_code(labels[0]["text"])
        amount = _money_cents(values[-1]["text"])
        if code and code != "TOTAL" and amount is not None:
            totals[code] = amount
    return totals


def _footer_amount(fields: list[dict[str, Any]], label_pattern: str) -> int | None:
    labels = [
        field for field in fields
        if int(field["y"]) >= 410 and re.search(label_pattern, str(field["text"]), re.IGNORECASE)
    ]
    for label in labels:
        values = sorted(
            (
                field for field in fields
                if int(field["y"]) == int(label["y"])
                and int(field["x"]) > int(label["x"])
                and ("$" in str(field["text"]) or "RM" in str(field["text"]).upper())
            ),
            key=lambda field: int(field["x"]),
        )
        if values:
            return _money_cents(values[0]["text"])
    return None


def _page_total(fields: list[dict[str, Any]]) -> int | None:
    return _footer_amount(fields, r"\btotal\b")


def _page_carry_in(fields: list[dict[str, Any]]) -> int | None:
    return _footer_amount(fields, r"carry\s*-?\s*in")


def _posting_price(fields: list[dict[str, Any]]) -> int | None:
    candidates = [
        field for field in fields
        if 90 <= int(field["y"]) <= 140 and "probable" in field["text"].lower()
    ]
    return _money_cents(candidates[-1]["text"]) if candidates else None


def _decode_probable_values(fields: list[dict[str, Any]], page_type: str) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    rows: dict[int, list[dict[str, Any]]] = {}
    for field in fields:
        if 145 <= int(field["y"]) <= 405:
            rows.setdefault(int(field["y"]), []).append(field)
    for row in rows.values():
        for start, end in ((0, 600), (600, 1150), (1150, 1900)):
            values = sorted(
                (item for item in row if start <= int(item["x"]) < end),
                key=lambda item: int(item["x"]),
            )
            if len(values) < 2 or not re.fullmatch(r"\d{1,2}[A-Za-z]?", values[0]["text"]):
                continue
            runner = values[0]["text"]
            amount = _money_cents(values[1]["text"])
            amount = amount if amount is not None and amount >= 0 else None
            highlighted = any(bool(item.get("is_highlight")) for item in values[:2])
            if page_type == "win":
                entry = {"runner": runner, "probable": amount}
            else:
                entry = {"runner": runner, "low": amount, "high": amount}
            if highlighted:
                entry["is_favourite"] = True
            entries.append(entry)
    entries.sort(key=lambda entry: (
        int(re.match(r"\d+", str(entry["runner"])).group(0))
        if re.match(r"\d+", str(entry["runner"])) else 9999,
        str(entry["runner"]),
    ))
    code = "WIN" if page_type == "win" else "PLC"
    return {
        "type": page_type,
        "pool_code": code,
        "title": "Win Probable" if page_type == "win" else "Place Probable",
        "posting_price": _posting_price(fields),
        "pool_total": _page_total(fields),
        "carry_in": _page_carry_in(fields),
        "entries": entries,
    }


def _decode_feature_values(fields: list[dict[str, Any]], pool_code: str) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    rows: dict[int, list[dict[str, Any]]] = {}
    for field in fields:
        if 140 <= int(field["y"]) <= 460:
            rows.setdefault(int(field["y"]), []).append(field)
    for start, end in ((0, 1050), (1050, 2000)):
        for _y, row in sorted(rows.items()):
            values = sorted(
                (item for item in row if start <= int(item["x"]) < end),
                key=lambda item: int(item["x"]),
            )
            if len(values) < 4:
                continue
            # "Qat Pays" draws each leg with its dash attached ("9-", "1-").
            runners = [
                match.group(1)
                for item in values[:-1]
                if (match := re.fullmatch(r"(\d{1,2}[A-Za-z]?)-?", item["text"]))
            ]
            amount = _money_cents(values[-1]["text"])
            if len(runners) >= 2 and amount is not None and amount > 0:
                entries.append({"runners": runners, "amount": amount})
    return {
        "type": "feature",
        "pool_code": pool_code,
        "title": f"{pool_code} Lowest Probables",
        "pool_total": _page_total(fields),
        "carry_in": _page_carry_in(fields),
        "entries": entries,
    }


def _decode_odds_totals(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """Read the Win/Pla Totals and Carryin rows of REcom's Odds page."""
    columns: dict[str, int] = {}
    for field in fields:
        if int(field["y"]) < 140:
            code = {"win": "WIN", "pla": "PLC", "place": "PLC"}.get(field["text"].strip().lower())
            if code:
                columns[code] = int(field["x"])
    entries: dict[str, dict[str, Any]] = {}
    for label, key in (("totals", "amount"), ("carryin", "carry_in")):
        marker = next(
            (field for field in fields if re.sub(r"[^a-z]", "", field["text"].lower()) == label),
            None,
        )
        if not marker:
            continue
        for code, x in columns.items():
            values = [
                field for field in fields
                if abs(int(field["y"]) - int(marker["y"])) <= 4
                and abs(int(field["x"]) - x) <= 150
                and re.search(r"\d", field["text"])
            ]
            amount = _money_cents(values[-1]["text"]) if values else None
            # REcom fills these rows with 0 until the pools open; a zero is
            # no information and must not replace a known total.
            if amount:
                entry = entries.setdefault(code, {"pool_code": code, "amount": None, "carry_in": 0})
                entry[key] = amount
    return {"type": "odds", "title": "Odds", "entries": list(entries.values())}


def _decode_pool_page(fields: list[dict[str, Any]]) -> dict[str, Any]:
    totals = _decode_pool_totals(fields)
    carries = _decode_carry_ins(fields)
    return {
        "type": "pools",
        "title": "Pool Totals",
        "entries": [
            {"pool_code": code, "amount": amount, "carry_in": carries.get(code, 0)}
            for code, amount in totals.items()
        ],
    }


def _result_terminal_flags(fields: list[dict[str, Any]]) -> tuple[bool, bool]:
    """Exact terminal labels, not speculation such as 'race may be abandoned'."""
    no_race = any(re.fullmatch(r"no\s+race", field["text"], re.I) for field in fields)
    abandoned = any(re.fullmatch(r"(?:race\s+)?abandoned(?:\s+race)?", field["text"], re.I) for field in fields)
    return bool(no_race or abandoned), bool(abandoned)


def _result_runner_note(fields: list[dict[str, Any]], label: str) -> list[str]:
    """Runner lists explicitly drawn beside a note, never nearby dividends."""
    runners = []
    for marker in fields:
        if int(marker["x"]) >= 650:
            continue
        match = re.fullmatch(rf"(?:{label})\s*:?\s*(.*)", marker["text"], re.I)
        if not match:
            continue
        candidates = [match.group(1), *[
            field["text"] for field in fields
            if abs(int(field["y"]) - int(marker["y"])) <= 4
            and int(field["x"]) > int(marker["x"])
        ]]
        for value in candidates:
            if re.fullmatch(r"\d{1,2}(?:\s*[,;]\s*\d{1,2}|\s+\d{1,2})*", value):
                runners.extend(str(int(number)) for number in re.findall(r"\d{1,2}", value) if 0 < int(number) < 100)
    return list(dict.fromkeys(runners))


def _decode_results(fields: list[dict[str, Any]], venue: str, race: int | None) -> dict[str, Any]:
    rows: dict[int, list[dict[str, Any]]] = {}
    for field in fields:
        rows.setdefault(int(field["y"]), []).append(field)

    finish_positions = []
    prices = []
    position_number = 1
    for y in sorted(rows):
        row = sorted(rows[y], key=lambda item: int(item["x"]))
        if not 125 <= y <= 255:
            continue
        runner_fields = [item for item in row if 120 <= int(item["x"]) <= 650 and re.fullmatch(r"\d{1,2}[A-Za-z]?", item["text"])]
        if not runner_fields:
            continue
        runner = runner_fields[-1]["text"]
        base_runner = re.match(r"\d+", runner)
        runner_number = base_runner.group(0) if base_runner else runner
        suffix = runner[len(runner_number):]
        finish_positions.append({"position": position_number, "runners": [{"runner": runner_number, "entry": suffix}]})
        position_number += 1
        win_values = [item for item in row if 750 <= int(item["x"]) < 1200]
        place_values = [item for item in row if 1200 <= int(item["x"]) < 1650]
        if win_values and (amount := _money_cents(win_values[0]["text"])) is not None:
            prices.append({"pool_code": "WIN", "pool_label": "WIN", "combination": runner_number, "amount": amount, "status": "OFFICIAL"})
        if place_values and (amount := _money_cents(place_values[0]["text"])) is not None:
            prices.append({"pool_code": "PLC", "pool_label": "PLA", "combination": runner_number, "amount": amount, "status": "OFFICIAL"})

    for y in sorted(rows):
        if y < 256:
            continue
        row = sorted(rows[y], key=lambda item: int(item["x"]))
        # A pool nobody won: "Qat}Carryover" as one label at x=150 and the
        # carried amount at x=1775, with no selection (every carryover on
        # 26-27/9, e.g. Selangor "Qat Carryover 179.00", "Tro Carryover").
        carry_labels = [
            match for item in row
            if int(item["x"]) < 650 and (match := re.fullmatch(r"(.+?)\s+Carry\s*over", item["text"], re.I))
        ]
        if carry_labels:
            carried = [item for item in row if int(item["x"]) >= 1500]
            carryout = _last_money_cents(carried[-1]["text"]) if carried else None
            if carryout is not None:
                name = carry_labels[-1].group(1).strip()
                prices.append({
                    "pool_code": _pool_code(name), "pool_label": name.upper(), "combination": "",
                    "amount": None, "status": "CARRYOVER", "carryout": carryout,
                })
            continue
        label_fields = [item for item in row if 300 <= int(item["x"]) < 650 and re.search(r"[A-Za-z]", item["text"])]
        combo_fields = [item for item in row if 600 <= int(item["x"]) < 1500 and re.search(r"\d", item["text"])]
        amount_fields = [item for item in row if int(item["x"]) >= 1500]
        if not label_fields and any(_result_status(item["text"]) != "OFFICIAL" for item in amount_fields):
            # Orange race 7, 8/10: "Pick-4" at x=150, "Refund" at x=1775.
            # A terminal pool status needs no selection or numeric dividend.
            label_fields = [item for item in row if int(item["x"]) < 650
                            and _pool_code(item["text"]) in set(POOL_ALIASES.values())]
        if label_fields and combo_fields and not amount_fields:
            # A long selection can push its dividend onto the following VGS
            # line (observed with QAT 8-15-[]-[]). Associate that amount with
            # this pool as long as it is immediately below the selection.
            amount_fields = [
                item for item in fields
                if y < int(item["y"]) <= y + 40 and int(item["x"]) >= 1500
            ]
        if not label_fields or not amount_fields:
            continue
        label = label_fields[-1]["text"]
        code = _pool_code(label)
        monetary_fields = [
            item for item in amount_fields
            if re.search(r"-?\d[\d,]*\.\d{1,2}", item["text"])
        ]
        amount_text = (monetary_fields or amount_fields)[-1]["text"]
        amount = _last_money_cents(amount_text)
        if amount is None:
            amount = _money_cents(amount_text)
        raw_combination = combo_fields[-1]["text"] if combo_fields else ""
        combination_incomplete = "[]" in raw_combination
        combination = raw_combination.replace("-", "/")
        status = _result_status(amount_text)
        if code and (amount is not None or status != "OFFICIAL"):
            item = {"pool_code": code, "pool_label": label.upper(), "combination": combination, "amount": amount, "status": status}
            # REcom prints the pool's stake before each dividend ("$2 Tfc").
            # Exotic probable pages carry no stake, so this is where the
            # display learns it (e.g. RM2 for RSTC's FCT/TRF/QAT).
            stake_fields = [
                field for field in row
                if int(field["x"]) < 650 and re.fullmatch(r"\$\s*\d+(?:\.\d{1,2})?", field["text"])
            ]
            if stake_fields:
                item["stake"] = _money_cents(stake_fields[-1]["text"])
            if combination_incomplete:
                item["combination_incomplete"] = True
                item["raw_combination"] = raw_combination
            if status == "CARRYOVER" and amount is not None:
                item["carryout"] = amount
                item["amount"] = None
            prices.append(item)

    # Pick 4 uses a separate payout row labelled "4 Out Of 4", with a
    # tote-prefixed amount (e.g. "6E2 3,741.00"). Its selection may wrap
    # across several rows (Ipswich R7, 15/10), so search the whole section,
    # stopping before another pool, runner note or footer.
    pick4_markers = [
        field for field in fields
        if re.sub(r"[^A-Z0-9]", "", field["text"].upper()) == "PICK4"
    ]
    for marker in pick4_markers:
        start_y = int(marker["y"])
        section_end = min([
            int(field["y"]) for field in fields
            if int(field["y"]) > start_y and (
                (int(field["x"]) < 650 and (
                    _pool_code(field["text"]) in POOL_ALIASES.values()
                    or re.match(r"(?:Substitute|Refunds?|Scratched|Scratchings?)\b", field["text"], re.I)
                    or re.fullmatch(r".+?\s+Carry\s*over", field["text"], re.I)
                ))
                or re.fullmatch(r"-?\s*(?:More\s+to\s+Come|End)\s*-?", field["text"], re.I)
            )
        ] + [440])
        payout_markers = [
            field for field in sorted(fields, key=lambda item: int(item["y"]))
            if start_y <= int(field["y"]) < section_end
            and re.search(r"\b4\s+Out\s+Of\s+4\b", field["text"], re.I)
        ]
        if not payout_markers:
            continue
        payout_y = int(payout_markers[0]["y"])
        combo_parts = [
            field["text"] for field in sorted(fields, key=lambda item: (int(item["y"]), int(item["x"])))
            if start_y <= int(field["y"]) <= payout_y
            and 600 <= int(field["x"]) < 1500
            and re.search(r"\d", field["text"])
        ]
        amount_fields = [
            field for field in fields
            if abs(int(field["y"]) - payout_y) <= 4 and int(field["x"]) >= 1500
        ]
        amount = _last_money_cents(amount_fields[-1]["text"]) if amount_fields else None
        # REcom can send the dividend without a selection (Toowoomba race 6,
        # 26/9: "4 Out Of 4 ... 832.00"); show it as sent.
        combination = _pick_combination(combo_parts) if combo_parts else ""
        if amount is not None:
            prices.append({
                "pool_code": "PK4",
                "pool_label": "PICK 4",
                "combination": combination,
                "amount": amount,
                "status": "OFFICIAL",
            })

    all_text = " ".join(field["text"] for field in fields)
    substitute = None
    substitute_fields = [field for field in fields if "substitute" in field["text"].lower()]
    if substitute_fields:
        marker = substitute_fields[-1]
        candidates = [field for field in fields if abs(int(field["y"]) - int(marker["y"])) <= 4 and int(field["x"]) >= int(marker["x"]) and re.search(r"\d", field["text"])]
        if candidates:
            substitute = candidates[-1]["text"]
    no_race, abandoned = _result_terminal_flags(fields)
    scratched = _result_runner_note(fields, r"Scratched(?:\s+runners)?|Scratchings?")
    refunded = _result_runner_note(fields, r"Refunds?|Refunded\s+runners")
    return {
        "type": "results",
        "title": "Race Abandoned" if abandoned else "No Race" if no_race else "Official Results",
        "race_number": race,
        "finish": {"positions": finish_positions},
        "prices": prices,
        "substitute_runner": substitute,
        "scratched_runners": scratched,
        "refunded_runners": refunded,
        "no_race": no_race,
        "abandoned": abandoned,
        "page": 1,
        "page_count": 2 if "more to come" in all_text.lower() else 1,
        "more_to_come": "more to come" in all_text.lower(),
        "event": {"track_name": venue, "meet_name": venue, "currency": "RM"},
    }


def decode_page(payload: bytes, gdi: int) -> dict[str, Any]:
    fields = extract_positioned_text(payload)
    venue, race = _decode_header(fields)
    joined = " ".join(field["text"] for field in fields)
    lower = joined.lower()
    countdown_match = re.search(r"\b(\d{1,4})\s+Minutes?\s+To\s+Race\b", joined, re.I)
    page_type = "unknown"
    pool_name = ""
    terminal, _abandoned = _result_terminal_flags(fields)
    if "official" in lower and ("results" in lower or terminal):
        page_type = "results"
    elif "pool total" in lower and "carryin" in lower:
        page_type = "pools"
    elif "win probable" in lower:
        page_type = "win"
    elif "place probable" in lower:
        page_type = "place"
    elif "lowest probables" in lower:
        page_type = "feature"
        match = re.search(r"([A-Za-z0-9 -]{2,20})\s+lowest\s+probables", joined, re.I)
        pool_name = _clean_text(match.group(1)).split()[-1] if match else ""
    elif "qat pays" in lower:
        # REcom's QAT probables page. Its footer carries the QAT total,
        # including a guaranteed pool until wagering overtakes it.
        page_type = "feature"
        pool_name = "QAT"
    elif re.search(r"\bodds\b", lower) and "totals" in lower and "carryin" in lower:
        page_type = "odds"
    elif any(word in lower for word in ("standby", "waiting", "no meeting")):
        page_type = "standby"

    result: dict[str, Any] = {
        "gdi": gdi,
        "page_type": page_type,
        "venue": venue,
        "race_number": race,
        "pool_name": pool_name,
        "pool_code": _pool_code(pool_name) if pool_name else "",
        "minutes_to_race": int(countdown_match.group(1)) if countdown_match else None,
        "fields": fields,
        "text": joined,
    }
    if page_type == "pools":
        result["carry_ins"] = _decode_carry_ins(fields)
        result["pool_totals"] = _decode_pool_totals(fields)
        result["live_page"] = _decode_pool_page(fields)
    elif page_type in {"win", "place"}:
        result["live_page"] = _decode_probable_values(fields, page_type)
    elif page_type == "feature":
        result["live_page"] = _decode_feature_values(fields, result["pool_code"])
    elif page_type == "odds":
        result["live_page"] = _decode_odds_totals(fields)
    elif page_type == "results":
        result["result_page"] = _decode_results(fields, venue, race)
    if result.get("live_page"):
        result["live_page"]["race_number"] = race

    identity_parts: list[Any] = [venue.lower(), race, page_type, result.get("pool_code", "")]
    if page_type == "results":
        result_page = result["result_page"]
        identity_parts.extend(
            [
                [(position["position"], [runner["runner"] for runner in position["runners"]]) for position in result_page["finish"]["positions"]],
                [(price["pool_code"], price["combination"]) for price in result_page["prices"] if price["pool_code"] not in {"WIN", "PLC"}],
                result_page["more_to_come"],
            ]
        )
    elif page_type == "unknown":
        identity_parts.append([(field["x"], field["y"], field["text"]) for field in fields])
    result["identity"] = hashlib.sha1(repr(identity_parts).encode("utf-8")).hexdigest()
    return result


class RecomUdpService:
    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 1236,
        allowed_ip: str = "192.0.2.74",
        stale_seconds: int = 60,
        capture: RecomCaptureWriter | None = None,
        page_callback: Any = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.allowed_ip = allowed_ip.strip()
        self.stale_seconds = max(5, int(stale_seconds))
        self.capture = capture
        self.page_callback = page_callback
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._socket: socket.socket | None = None
        self._assemblies: dict[int, dict[str, Any]] = {}
        self._pages: dict[int, dict[str, Any]] = {}
        self._pool_totals_cache: dict[tuple[int, str, int], dict[str, Any]] = {}
        self._display_cache: dict[tuple[str, str, int, str], dict[str, Any]] = {}
        # Amended results still arriving (More to Come), keyed by day/venue/race.
        self._pending_results: dict[tuple[str, str, int], dict[str, Any]] = {}
        # Count of cached live pages received per day/venue/race, used to
        # notice a page type REcom has stopped sending.
        self._race_receipts: Counter = Counter()
        # Recent (time, venue key) of complete pages per GDI, to detect a
        # console mix; mix order, display names and, per GDI, the venue its
        # mixed-venue TV (TV4-TV6) shows: (meeting day, venue key).
        self._gdi_history: dict[int, deque] = {gdi: deque() for gdi in VALID_GDIS}
        self._mix_order: dict[int, list[str]] = {}
        self._venue_names: dict[str, str] = {}
        self._secondary: dict[int, tuple[str, str]] = {}
        # Carry-ins of pools without bets yet, per (day, venue, race): {code:
        # {"carry_in", "pool_total"}}.
        self._carry_ins: dict[tuple[str, str, int], dict[str, dict[str, Any]]] = {}
        self._assignments: dict[int, dict[str, Any]] = {}
        self._active_races: dict[tuple[str, str], int] = {}
        self._timing: dict[tuple[str, str, int], dict[str, Any]] = {}
        self._cache_day = ""
        self._data_revision = 0
        self._restored_records = 0
        self._restore_files: list[str] = []
        self._restore_complete = False
        self._last_unknown_pages: dict[int, dict[str, Any]] = {}
        self._sequence = Counter()
        self._counters = Counter()
        self._last_packet_at: float | None = None
        self._last_sender: str | None = None
        self._error: str | None = None

    def start(self) -> None:
        if self.capture:
            self.capture.cleanup()
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="recom-udp", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        sock = self._socket
        if sock:
            try:
                sock.close()
            except OSError:
                pass
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=2)

    def _run(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(1.0)
        try:
            sock.bind((self.host, self.port))
            with self._lock:
                self._socket = sock
                self._error = None
            while not self._stop.is_set():
                try:
                    data, address = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError as exc:
                    if not self._stop.is_set():
                        with self._lock:
                            self._error = str(exc)
                    break
                self.process_datagram(data, address[0])
        except OSError as exc:
            with self._lock:
                self._error = str(exc)
        finally:
            with self._lock:
                self._socket = None
            try:
                sock.close()
            except OSError:
                pass

    @timed("recom.datagram")
    def process_datagram(
        self,
        data: bytes,
        sender_ip: str = "",
        *,
        record_capture: bool = True,
        invoke_callback: bool = True,
        received_at: float | None = None,
        bypass_sender_filter: bool = False,
    ) -> bool:
        now = received_at if received_at is not None else time.time()
        if self.capture and record_capture:
            self.capture.write(data, sender_ip)
        with self._lock:
            self._counters["packets"] += 1
            self._last_packet_at = now
            self._last_sender = sender_ip or None
            if not bypass_sender_filter and self.allowed_ip and sender_ip and sender_ip != self.allowed_ip:
                self._counters["rejected_senders"] += 1
                return False
            if len(data) < 9:
                self._counters["malformed"] += 1
                return False
            gdi, length = struct.unpack(">II", data[:8])
            payload = data[8:]
            if gdi not in VALID_GDIS or length != len(payload) or not 1 <= length <= MAX_SEGMENT_LENGTH:
                self._counters["malformed"] += 1
                return False
            letter = chr(payload[0])
            if letter not in SEGMENT_LETTERS:
                self._counters["malformed"] += 1
                return False
            self._counters[f"gdi_{gdi}_packets"] += 1
            expected = "A"
            assembly = self._assemblies.get(gdi)
            if letter == "A":
                if assembly:
                    self._counters["dropped_sequences"] += 1
                assembly = {"next": "B", "parts": [payload[1:]], "started_at": now}
                self._assemblies[gdi] = assembly
            else:
                if not assembly or assembly["next"] != letter:
                    self._counters["dropped_sequences"] += 1
                    self._assemblies.pop(gdi, None)
                    return False
                assembly["parts"].append(payload[1:])
                assembly["next"] = chr(ord(letter) + 1)

            if length == MAX_SEGMENT_LENGTH:
                return False
            complete = b"".join(assembly["parts"])
            self._assemblies.pop(gdi, None)
            try:
                decoded = decode_page(complete, gdi)
            except Exception:
                self._counters["decode_errors"] += 1
                return False
            self._counters["completed_pages"] += 1
            minutes_to_race = decoded.get("minutes_to_race")
            if minutes_to_race is not None:
                decoded["countdown_target_at"] = now + int(minutes_to_race) * 60
            self._observe_display_cache(gdi, decoded, now)
            if decoded["page_type"] == "unknown":
                self._counters["unknown_pages"] += 1
                self._last_unknown_pages[gdi] = {
                    "received_at": now,
                    "venue": decoded.get("venue"),
                    "race_number": decoded.get("race_number"),
                    "text": decoded.get("text", "")[:500],
                }
                # Unknown layouts are useful diagnostics, not display pages.
                # Keep the last recognised page on air until REcom sends a
                # page type that the modern display understands.
                return True
            venue_key = re.sub(r"\s+", " ", str(decoded.get("venue", "")).strip().lower())
            race_number = decoded.get("race_number")
            cache_key = (
                (gdi, venue_key, int(race_number))
                if venue_key and isinstance(race_number, int)
                else None
            )
            if cache_key and decoded["page_type"] == "pools":
                totals = {
                    str(code).upper(): amount
                    for code, amount in decoded.get("pool_totals", {}).items()
                    if isinstance(amount, int)
                }
                if totals:
                    self._pool_totals_cache[cache_key] = {
                        "totals": totals,
                        "received_at": now,
                    }
                    if len(self._pool_totals_cache) > 256:
                        oldest = min(
                            self._pool_totals_cache,
                            key=lambda key: self._pool_totals_cache[key]["received_at"],
                        )
                        self._pool_totals_cache.pop(oldest, None)
            cached_totals = self._pool_totals_cache.get(cache_key) if cache_key else None
            if cached_totals:
                decoded["cached_pool_totals"] = copy.deepcopy(cached_totals["totals"])
                decoded["cached_pool_totals_at"] = cached_totals["received_at"]
            current = self._pages.get(gdi)
            if current and current.get("identity") == decoded.get("identity"):
                self._counters["value_refreshes"] += 1
                decoded.update({
                    "sequence": current["sequence"],
                    "value_revision": int(current.get("value_revision", 1)) + 1,
                    "received_at": now,
                    "last_seen_at": now,
                })
                self._pages[gdi] = decoded
                if self.page_callback and invoke_callback:
                    try:
                        self.page_callback(copy.deepcopy(decoded))
                    except Exception:
                        self._counters["page_callback_errors"] += 1
                return True
            self._sequence[gdi] += 1
            decoded.update({
                "sequence": self._sequence[gdi],
                "value_revision": 1,
                "received_at": now,
                "last_seen_at": now,
            })
            self._pages[gdi] = decoded
            self._counters["published_pages"] += 1
            if self.page_callback and invoke_callback:
                try:
                    self.page_callback(copy.deepcopy(decoded))
                except Exception:
                    # Archiving is auxiliary: it must never interrupt the
                    # live UDP receiver or replace the last valid page.
                    self._counters["page_callback_errors"] += 1
            return True

    @staticmethod
    def _meeting_day(timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp, KUALA_LUMPUR_TZ).date().isoformat()

    @staticmethod
    def _valid_live_page(decoded: dict[str, Any]) -> bool:
        page = decoded.get("live_page")
        return bool(
            isinstance(page, dict)
            and decoded.get("page_type") in {"win", "place", "feature", "pools", "odds"}
            and page.get("entries")
        )

    @staticmethod
    def _finish_order(result: dict[str, Any] | None) -> list[tuple[str, ...]]:
        return [
            tuple(str(runner.get("runner")) for runner in position.get("runners", []))
            for position in (result or {}).get("finish", {}).get("positions", [])
        ]

    @classmethod
    def _is_amended_result(cls, previous: dict[str, Any] | None, supplied: dict[str, Any]) -> bool:
        """True when REcom now declares different placings or a no-race change.

        Continuation pages of one result repeat the same placings, so only a
        genuinely new declaration differs from the result already held.
        """
        if not previous:
            return False
        incoming = cls._finish_order(supplied)
        held = cls._finish_order(previous)
        if incoming and held and incoming != held:
            return True
        return bool(supplied.get("no_race")) != bool(previous.get("no_race")) and bool(
            incoming or supplied.get("no_race")
        )

    @staticmethod
    def _merge_result_page(previous: dict[str, Any] | None, supplied: dict[str, Any]) -> dict[str, Any]:
        """Merge REcom's paged result output without requiring archive IO."""
        if not previous:
            return copy.deepcopy(supplied)
        merged = copy.deepcopy(previous)
        incoming_positions = supplied.get("finish", {}).get("positions", [])
        if incoming_positions:
            merged["finish"] = copy.deepcopy(supplied.get("finish", {}))
        merged["no_race"] = bool(merged.get("no_race") or supplied.get("no_race"))
        merged["abandoned"] = bool(merged.get("abandoned") or supplied.get("abandoned"))
        if merged["no_race"]:
            merged["title"] = "Race Abandoned" if merged["abandoned"] else "No Race"
        if supplied.get("substitute_runner"):
            merged["substitute_runner"] = supplied["substitute_runner"]
        for note in ("scratched_runners", "refunded_runners"):
            merged[note] = list(dict.fromkeys([*merged.get(note, []), *supplied.get(note, [])]))
        prices = [*merged.get("prices", []), *copy.deepcopy(supplied.get("prices", []))]
        unique: list[dict[str, Any]] = []
        positions: dict[tuple[Any, ...], int] = {}
        for price in prices:
            combination = re.sub(r"\s+", "", str(price.get("combination", "")))
            if price.get("combination_incomplete") or "[]" in combination or "?" in combination:
                combination = "/".join(
                    part for part in combination.replace("-", "/").split("/")
                    if part not in {"", "[]", "?"}
                )
            key = (
                str(price.get("pool_code", "")).upper(),
                combination,
                str(price.get("status", "")).upper(),
            )
            if key in positions:
                unique[positions[key]] = price
            else:
                positions[key] = len(unique)
                unique.append(price)
        merged["prices"] = unique
        # Once a complete official result has arrived, a repeated earlier
        # continuation must not make it incomplete again.
        merged["more_to_come"] = bool(
            previous.get("more_to_come", True)
            and supplied.get("more_to_come", True)
        )
        merged.update({
            key: supplied[key]
            for key in ("received_at", "last_seen_at", "venue", "venue_key", "meeting_date")
            if key in supplied
        })
        return merged

    def _observe_display_cache(self, gdi: int, decoded: dict[str, Any], now: float) -> None:
        """Update venue assignment and last-good content from one complete page."""
        venue = str(decoded.get("venue") or "").strip()
        venue_key = normalize_venue_key(venue)
        race = decoded.get("race_number")
        day = self._meeting_day(now)
        page_type = str(decoded.get("page_type") or "unknown")

        if self._cache_day != day:
            self._display_cache.clear()
            self._carry_ins.clear()
            self._pending_results.clear()
            self._race_receipts.clear()
            self._assignments.clear()
            self._active_races.clear()
            self._timing.clear()
            self._gdi_history = {gdi: deque() for gdi in VALID_GDIS}
            self._mix_order.clear()
            self._secondary.clear()
            self._venue_names.clear()
            self._cache_day = day
            self._data_revision += 1

        # Every complete page containing a venue controls its GDI assignment,
        # even when the visual layout itself is not supported.
        if venue_key:
            previous = self._assignments.get(gdi)
            changed = not previous or previous.get("venue_key") != venue_key
            self._assignments[gdi] = {
                "gdi": gdi,
                "meeting_date": day,
                "venue": venue,
                "venue_key": venue_key,
                "last_seen_at": now,
                "upstream_page_type": page_type,
                "upstream_race_number": race if isinstance(race, int) else None,
            }
            if changed:
                self._data_revision += 1
            self._venue_names[venue_key] = venue
            history = self._gdi_history.setdefault(gdi, deque())
            history.append((now, venue_key))
            while history and now - history[0][0] > MIX_HISTORY_SECONDS:
                history.popleft()
            # Routing must reconstruct identically during capture replay,
            # even when no browser queried snapshots as the pages arrived.
            self._mix_locked(gdi, now)

        if not venue_key or not isinstance(race, int):
            return

        valid_live = self._valid_live_page(decoded)
        # An Odds page whose Totals/Carryin rows are still zero carries no
        # values, but it still shows which race the console is on.
        valid_unknown = page_type in {"unknown", "odds"} and bool(str(decoded.get("text") or "").strip())
        # A pool with a carry-in but no bets yet has no probables to show
        # (1/10 Hk Local Pool: "Qat Pays", Total $0.00, Carryin $235.57). Its
        # carry-in is kept for the Pool Totals page.
        live = decoded.get("live_page") or {}
        carry_only = (
            page_type == "feature" and not live.get("entries")
            and isinstance(live.get("carry_in"), int) and live["carry_in"] > 0
        )
        if carry_only:
            code = _pool_code(str(decoded.get("pool_code") or live.get("pool_code") or ""))
            carried = self._carry_ins.setdefault((day, venue_key, race), {})
            entry = {"carry_in": live["carry_in"], "pool_total": live.get("pool_total")}
            if code and carried.get(code) != entry:
                carried[code] = entry
                self._data_revision += 1
        if valid_live or valid_unknown or carry_only:
            # Complete non-result data selects the active race, even if its
            # layout is unsupported. This is important for assignments such
            # as HK Direct whose odds page may be diagnostic-only. Results
            # themselves never move a channel backward.
            self._active_races[(day, venue_key)] = race
            self._timing[(day, venue_key, race)] = {
                "minutes_to_race": decoded.get("minutes_to_race"),
                "countdown_target_at": decoded.get("countdown_target_at"),
                "last_seen_at": now,
            }
            # After a meeting's last race REcom keeps sending that race's odds
            # pages without a countdown; the result must stay on air then. A
            # countdown, however, means betting on this race is open again (a
            # restarted day or re-run race), so the old result is withdrawn.
            result_key = (day, venue_key, race, "results")
            if decoded.get("minutes_to_race") is not None and (
                result_key in self._display_cache or (day, venue_key, race) in self._pending_results
            ):
                self._display_cache.pop(result_key, None)
                self._pending_results.pop((day, venue_key, race), None)
                self._data_revision += 1
        if valid_live:
            if page_type == "feature":
                code = _pool_code(str(
                    decoded.get("pool_code")
                    or decoded.get("live_page", {}).get("pool_code")
                    or ""
                ))
                if not code:
                    return
                page_key = f"feature:{code}"
            else:
                page_key = page_type
            cached = copy.deepcopy(decoded["live_page"])
            cached.update({
                "race_number": race,
                "received_at": now,
                "last_seen_at": now,
                "venue": venue,
                "venue_key": venue_key,
                "meeting_date": day,
            })
            if page_type == "feature":
                cached["pool_code"] = _pool_code(str(
                    cached.get("pool_code") or decoded.get("pool_code") or ""
                ))
            self._race_receipts[(day, venue_key, race)] += 1
            cached["receipt_seq"] = self._race_receipts[(day, venue_key, race)]
            # How many consecutive refreshes carried this same footer total:
            # a guaranteed pool is held unchanged for many refreshes, while a
            # growing pool changes on almost every one.
            previous = self._display_cache.get((day, venue_key, race, page_key))
            total = cached.get("pool_total")
            if previous and isinstance(total, int) and previous.get("pool_total") == total:
                cached["pool_total_repeats"] = int(previous.get("pool_total_repeats", 1)) + 1
            else:
                cached["pool_total_repeats"] = 1
            self._display_cache[(day, venue_key, race, page_key)] = cached
            self._data_revision += 1
            return

        if page_type == "results" and isinstance(decoded.get("result_page"), dict):
            supplied = copy.deepcopy(decoded["result_page"])
            has_content = bool(
                supplied.get("no_race")
                or supplied.get("finish", {}).get("positions")
                or supplied.get("prices")
                or supplied.get("refunded_runners")
                or supplied.get("scratched_runners")
            )
            if not has_content:
                return
            supplied.update({
                "received_at": now,
                "last_seen_at": now,
                # Kept from the first page by the merge: REcom repeats a result
                # for as long as the console shows it (~53 s for HK Direct).
                "first_received_at": now,
                "venue": venue,
                "venue_key": venue_key,
                "meeting_date": day,
            })
            result_key = (day, venue_key, race, "results")
            current = self._display_cache.get(result_key)
            pending = self._pending_results.get((day, venue_key, race))
            if pending is not None or self._is_amended_result(current, supplied):
                # An amended declaration must not inherit the first one's
                # prices (a stale WIN/PLA for a runner no longer placed would
                # fall into the dividend list). Assemble it on its own and
                # swap it in only once complete, keeping the previous result
                # on air meanwhile.
                if pending is not None and self._is_amended_result(pending, supplied):
                    pending = None
                pending = self._merge_result_page(pending, supplied)
                if pending.get("more_to_come", True):
                    self._pending_results[(day, venue_key, race)] = pending
                    return
                self._pending_results.pop((day, venue_key, race), None)
                self._display_cache[result_key] = pending
            else:
                self._display_cache[result_key] = self._merge_result_page(current, supplied)
            self._data_revision += 1

    def restore_today(self) -> dict[str, Any]:
        """Replay today's bounded REcom captures without writing duplicates."""
        if self._restore_complete:
            return {"records": self._restored_records, "files": list(self._restore_files)}
        if not self.capture:
            self._restore_complete = True
            return {"records": 0, "files": []}
        day = datetime.now(KUALA_LUMPUR_TZ).date().isoformat()
        directory = self.capture.directory
        def capture_order(path: Path) -> tuple[int, str]:
            match = re.fullmatch(rf"{re.escape(day)}(?:-(\d+))?\.recom\.jsonl", path.name)
            return (int(match.group(1)) if match and match.group(1) else 1, path.name)
        try:
            paths = sorted(
                (path for path in directory.glob(f"{day}*.recom.jsonl") if path.is_file()),
                key=capture_order,
            )
        except OSError:
            paths = []
        restored = 0
        for path in paths:
            try:
                with path.open("r", encoding="utf-8") as handle:
                    for line in handle:
                        try:
                            record = json.loads(line)
                            stamp = datetime.fromisoformat(str(record["received_at"])).timestamp()
                            if self._meeting_day(stamp) != day:
                                continue
                            data = base64.b64decode(record["raw_b64"], validate=True)
                            self.process_datagram(
                                data,
                                str(record.get("sender") or ""),
                                record_capture=False,
                                invoke_callback=False,
                                received_at=stamp,
                                bypass_sender_filter=True,
                            )
                            restored += 1
                        except (KeyError, ValueError, TypeError, json.JSONDecodeError):
                            continue
            except OSError:
                continue
        with self._lock:
            self._restored_records = restored
            self._restore_files = [path.name for path in paths]
            self._restore_complete = True
            self._assemblies.clear()
        return {"records": restored, "files": list(self._restore_files)}

    def _runs_locked(self, gdi: int) -> list[list[Any]]:
        """Consecutive pages of one venue on a GDI: [venue key, start, end, pages]."""
        runs: list[list[Any]] = []
        for at, key in self._gdi_history.get(gdi, ()):
            if runs and runs[-1][0] == key:
                runs[-1][2] = at
                runs[-1][3] += 1
            else:
                runs.append([key, at, at, 1])
        return runs

    def _mix_locked(self, gdi: int, now: float) -> list[str]:
        """Venue keys the console is currently alternating on one GDI.

        The console can start or stop mixing a venue into any GDI midway
        through a meeting, and may show the second venue only occasionally
        (27/9: one HK Direct page about every 53 s between Hk Local Pool
        pages). A mix is genuine back-and-forth within a window that adapts
        to how often each venue comes round; a venue that has missed its
        window has been taken out. A one-off venue change is not a mix.
        Initial order uses airtime. Once established, roles stay fixed until
        a member actually leaves; page refresh frequency cannot reverse TVs.
        """
        runs = self._runs_locked(gdi)
        if len(runs) < 3:
            return []
        gaps: dict[str, list[float]] = {}
        last_run: dict[str, list[Any]] = {}
        for run in runs:
            previous = last_run.get(run[0])
            if previous is not None:
                gaps.setdefault(run[0], []).append(run[1] - previous[2])
            last_run[run[0]] = run
        window = MIX_WINDOW_SECONDS
        for venue_gaps in gaps.values():
            window = max(window, MIX_GAP_MULTIPLE * sorted(venue_gaps)[len(venue_gaps) // 2])
        members = [key for key, run in last_run.items() if now - run[2] <= window]
        recent = [run for run in runs if now - run[2] <= window and run[0] in members]
        switches = sum(1 for before, after in zip(recent, recent[1:]) if before[0] != after[0])
        if len(members) < 2 or switches < MIX_MIN_SWITCHES:
            if len(members) == 1 and now - runs[-1][2] <= self.stale_seconds:
                # Live single-venue takeover, unlike an outage where the
                # clock alone ages every member out of the mix window.
                self._mix_order[gdi] = members
            return []
        airtime = Counter()
        for run in recent:
            airtime[run[0]] += run[3]
        # 8/10 GDI 2: six-page turns of Kyneton and Orange produce temporary
        # 2:1 page-count leads as the rolling window slides. Those are not
        # routing commands. Preserve established roles while both return;
        # true venue removals still drop out of members after their window.
        previous_order = [key for key in self._mix_order.get(gdi, []) if key in members]
        newcomers = sorted((key for key in members if key not in previous_order), key=lambda key: -airtime[key])
        if not previous_order:
            ordered = newcomers
        else:
            ordered = previous_order + newcomers
        self._mix_order[gdi] = ordered
        return ordered

    def _held_venue_locked(self, gdi: int, now: float) -> str | None:
        """The venue a GDI's TV keeps while a newly sent venue proves itself.

        When the console first sends a different venue, it may be starting a
        mix rather than changing meeting. Keep the previous venue for up to
        NEW_VENUE_CONFIRM_SECONDS; if the previous venue comes back it is a
        mix, otherwise the TV then follows the new venue.
        """
        runs = self._runs_locked(gdi)
        if len(runs) < 2:
            return None
        current, previous = runs[-1], runs[-2]
        if any(run[0] == current[0] for run in runs[:-1]):
            return None  # not new on this GDI
        if now - current[1] >= NEW_VENUE_CONFIRM_SECONDS:
            return None
        return previous[0]

    def _venue_assignment_locked(self, gdi: int, venue_key: str, role: str, today: str) -> dict[str, Any]:
        """An assignment for one venue of a mix; freshness follows the GDI."""
        base = self._assignments.get(gdi, {})
        return {
            "gdi": gdi,
            "meeting_date": today,
            "venue": self._venue_names.get(venue_key, venue_key),
            "venue_key": venue_key,
            "last_seen_at": base.get("last_seen_at", 0),
            "upstream_page_type": base.get("upstream_page_type"),
            "upstream_race_number": None,
            "mix_role": role,
        }

    def mixes(self) -> dict[int, list[str]]:
        """Venue names mixed on each GDI right now (diagnostics)."""
        now = time.time()
        with self._lock:
            return {
                gdi: [self._venue_names.get(key, key) for key in mix]
                for gdi in sorted(VALID_GDIS)
                if (mix := self._mix_locked(gdi, now))
            }

    def secondary_snapshot(self, gdi: int) -> dict[str, Any] | None:
        """A GDI's mixed-venue TV (TV4-TV6 for GDI 1-3): the venue the console
        mixes in beside the GDI's main one (27/9 GDI 2: HK Direct beside Hk
        Local Pool). When the GDI stops mixing, it keeps that venue on air.
        """
        now = time.time()
        today = self._meeting_day(now)
        gdi = int(gdi)
        with self._lock:
            mix = self._mix_locked(gdi, now)
            main = self._assignments.get(gdi, {}).get("venue_key")
            if len(mix) >= 2:
                # The second-most airtime: a third mixed venue is only on the
                # GDI's public TV.
                self._secondary[gdi] = (today, mix[1])
            elif main in PAIRED_VENUES and self._assignments[gdi].get("meeting_date") == today:
                # HK Direct airs beside Hk Local Pool, but REcom sends it only
                # once it has results; show it (from SDL) from the start.
                paired, name = PAIRED_VENUES[main]
                self._venue_names.setdefault(paired, name)
                self._secondary[gdi] = (today, paired)
            remembered = self._secondary.get(gdi)
            if not remembered or remembered[0] != today:
                return None
            assignment = self._venue_assignment_locked(gdi, remembered[1], "secondary", today)
            return self._venue_snapshot_locked(assignment, today, now)

    def mix_snapshots(self, gdi: int) -> list[dict[str, Any]]:
        """One snapshot per venue the console is mixing on a GDI, most
        airtime first; empty when the GDI is not mixing."""
        now = time.time()
        today = self._meeting_day(now)
        with self._lock:
            mix = self._mix_locked(int(gdi), now)
            if len(mix) < 2:
                return []
            return [
                self._venue_snapshot_locked(
                    self._venue_assignment_locked(int(gdi), key, "primary" if index == 0 else "secondary", today),
                    today,
                    now,
                )
                for index, key in enumerate(mix)
            ]

    def venue_snapshot(self, venue_key: str) -> dict[str, Any] | None:
        """Pinned venue view; today's cache, independent of changing GDIs.

        Freshness uses this venue's receipts, not another venue's GDI traffic.
        An explicitly paired venue may exist before its first result page.
        """
        now = time.time()
        today = self._meeting_day(now)
        with self._lock:
            if self._cache_day != today:
                return None
            name = self._venue_names.get(venue_key)
            if not name:
                name = next((label for key, (paired, label) in PAIRED_VENUES.items()
                             if key in self._venue_names and paired == venue_key), None)
            if not name:
                return None
            receipts = [(at, gdi) for gdi, history in self._gdi_history.items()
                        for at, key in history if key == venue_key]
            gdi = max(receipts)[1] if receipts else None
            stamps = [at for at, _gdi in receipts]
            stamps.extend(float(page.get("last_seen_at") or page.get("received_at") or 0)
                          for (day, key, _race, _page), page in self._display_cache.items()
                          if day == today and key == venue_key)
            assignment = {"gdi": gdi, "meeting_date": today, "venue": name,
                          "venue_key": venue_key, "last_seen_at": max(stamps, default=0)}
            return self._venue_snapshot_locked(assignment, today, now)

    def display_snapshot(self, gdi: int) -> dict[str, Any] | None:
        """Return every cached page for the venue shown on one GDI's TV.

        Normally that is the GDI's current assignment. While the console mixes
        venues on the GDI, its TV keeps the established primary venue and the
        paired extra TV keeps the secondary (see secondary_snapshot).
        """
        now = time.time()
        today = self._meeting_day(now)
        with self._lock:
            assignment = self._assignments.get(int(gdi))
            if not assignment or assignment.get("meeting_date") != today:
                return None
            mix = self._mix_locked(int(gdi), now)
            if mix:
                assignment = self._venue_assignment_locked(int(gdi), mix[0], "primary", today)
            elif (held := self._held_venue_locked(int(gdi), now)) is not None:
                # A newly sent venue has not proved itself yet (a mix may be
                # starting): stay on the previous venue for now.
                assignment = self._venue_assignment_locked(int(gdi), held, None, today)
            elif now - float(assignment.get("last_seen_at", 0)) > self.stale_seconds:
                order = self._mix_order.get(int(gdi), [])
                if len(order) >= 2 and assignment.get("venue_key") in order:
                    # Loss of the feed is not a command to swap split TVs.
                    assignment = self._venue_assignment_locked(int(gdi), order[0], "primary", today)
            return self._venue_snapshot_locked(assignment, today, now)

    def _venue_snapshot_locked(self, assignment: dict[str, Any], today: str, now: float) -> dict[str, Any]:
        """Every cached page, result and timing for the assignment's venue."""
        with self._lock:  # re-entrant: callers normally hold it already
            venue_key = assignment["venue_key"]
            race = self._active_races.get((today, venue_key))
            if not isinstance(race, int):
                # A venue REcom only ever shows results for has no odds page
                # to select its race (27/9: 621Hk Direct, mixed onto GDI 2,
                # sent nothing but Official Results). Follow its latest one.
                finished = [
                    (float(page.get("received_at") or 0), cached_race)
                    for (day, key, cached_race, page_key), page in self._display_cache.items()
                    if day == today and key == venue_key and page_key == "results"
                    and not page.get("more_to_come", True)
                ]
                if finished:
                    race = max(finished)[1]
            if not isinstance(race, int):
                return {
                    "assignment": copy.deepcopy(assignment),
                    "race_number": None,
                    "pages": [],
                    "result": None,
                    "timing": {},
                    "data_revision": self._data_revision,
                    "stale": now - float(assignment.get("last_seen_at", 0)) > self.stale_seconds,
                }
            records: list[tuple[str, dict[str, Any]]] = []
            for (day, key, cached_race, page_key), page in self._display_cache.items():
                if day == today and key == venue_key and cached_race == race and page_key != "results":
                    records.append((page_key, copy.deepcopy(page)))
            # REcom refreshes each page about once a minute (27/9: p99 97 s).
            # A page type it has stopped sending while the rest of the race
            # has cycled about ten times over is left out of the rotation. It
            # stays cached and returns as soon as REcom sends it again.
            received = self._race_receipts.get((today, venue_key, race), 0)
            window = STOPPED_PAGE_CYCLES * max(1, len(records))
            records = [
                (page_key, page) for page_key, page in records
                if received - int(page.get("receipt_seq", received)) <= window
            ]

            def order(item: tuple[str, dict[str, Any]]) -> tuple[int, str]:
                page_key = item[0]
                if page_key == "win":
                    return (0, page_key)
                if page_key == "place":
                    return (10, page_key)
                if page_key.startswith("feature:"):
                    code = page_key.split(":", 1)[1]
                    return (FEATURE_POOL_ORDER.get(code, 1_000), code)
                if page_key == "pools":
                    return (20_000, page_key)
                return (19_000, page_key)

            records.sort(key=order)
            result = self._display_cache.get((today, venue_key, race, "results"))
            displayable = [item for item in records if item[0] != "odds"]
            # The venue's latest complete official result: it closes every
            # normal cycle (win > place > exotics > pools > results).
            finished = [
                (cached_race, page)
                for (day, key, cached_race, page_key), page in self._display_cache.items()
                if day == today and key == venue_key and page_key == "results"
                and cached_race <= race and not page.get("more_to_come", True)
            ]
            latest_race, latest = max(finished, key=lambda item: item[0]) if finished else (None, None)
            # A later race's result is still arriving ("More to Come" parts):
            # the earlier race's result is out of date, so it is not shown
            # meanwhile. The new one goes on air once its "End" part arrives.
            arriving = [
                cached_race
                for (day, key, cached_race, page_key), page in self._display_cache.items()
                if day == today and key == venue_key and page_key == "results"
                and cached_race <= race and page.get("more_to_come", True)
            ]
            if latest is not None and arriving and max(arriving) > latest_race:
                latest = None
            if latest is not None and not (result and not result.get("more_to_come", True)):
                fresh = now - float(latest.get("first_received_at") or 0) < result_override_seconds(latest)
                if fresh or not displayable:
                    # A new official result takes over for at least
                    # RESULT_OVERRIDE_SECONDS, and after that for as long as
                    # the next race has no probables: REcom only sends them
                    # once its pools hold money (often minutes later for
                    # RSTC's own pools, e.g. Hk Local Pool on 27/9).
                    result = latest
            # Pick pools stay on the Pool Totals page from their first leg
            # until their last leg's result is out, although REcom lists them
            # only on the first leg's page.
            carried = self._running_pick_entries_locked(today, venue_key, race)
            if carried:
                pools = next((page for key, page in records if key == "pools"), None)
                if pools is None:
                    pools = {"type": "pools", "title": "Pool Totals", "entries": [], "race_number": race}
                    records.append(("pools", pools))
                pools["entries"] = [*pools.get("entries", []), *carried]
            return {
                "assignment": copy.deepcopy(assignment),
                "race_number": race,
                "pages": [{"cache_key": key, "page": page} for key, page in records],
                "carry_ins": copy.deepcopy(self._carry_ins.get((today, venue_key, race), {})),
                "result": self._result_dividend_coverage_locked(result, today, venue_key),
                "cycle_result": self._result_dividend_coverage_locked(latest, today, venue_key),
                "timing": copy.deepcopy(self._timing.get((today, venue_key, race), {})),
                "data_revision": self._data_revision,
                "stale": now - float(assignment.get("last_seen_at", 0)) > self.stale_seconds,
            }

    def _result_dividend_coverage_locked(
        self, result: dict[str, Any] | None, today: str, venue_key: str,
    ) -> dict[str, Any] | None:
        """Official placings do not certify that every funded pool is declared.

        Use the resulted race's retained pages, not the active/next race's
        rotation. A double or pick pool is due only on its final leg.
        """
        if not result:
            return None
        page = copy.deepcopy(result)
        race = page.get("race_number")
        expected: set[str] = set()
        pool_pages: dict[int, dict[str, Any]] = {}

        def funded(entry: dict[str, Any]) -> bool:
            return any(isinstance(entry.get(key), int) and entry[key] > 0
                       for key in ("amount", "carry_in", "probable", "low", "high"))

        for (day, venue, number, key), cached in self._display_cache.items():
            if day != today or venue != venue_key or not isinstance(race, int) or number > race:
                continue
            if key == "pools":
                pool_pages[number] = cached
            if number != race:
                continue
            if key in {"pools", "odds"}:
                expected.update(canonical_pool_code(entry.get("pool_code"))
                                for entry in cached.get("entries", []) if funded(entry))
            elif key in {"win", "place"} or key.startswith("feature:"):
                code = {"win": "WIN", "place": "PLC"}.get(key, cached.get("pool_code"))
                if any(funded(entry) for entry in cached.get("entries", [])):
                    expected.add(canonical_pool_code(code))
        expected = {code for code in expected if code and code != "TOTAL"
                    and code != "DBL" and not pick_legs(code)}
        # A Daily Double listed on race N pays on N+1, not N. Pick pools use
        # the same first-leg convention as the running-pool display.
        pick_runs: dict[str, tuple[int, dict[str, Any]]] = {}
        for number in sorted(pool_pages):
            for entry in pool_pages[number].get("entries", []):
                code = canonical_pool_code(entry.get("pool_code"))
                if code == "DBL" and number == race - 1 and funded(entry):
                    expected.add(code)
                if not pick_legs(code):
                    continue
                first, _ = pick_runs.get(code, (number, entry))
                if not any(canonical_pool_code(item.get("pool_code")) == code
                           for item in pool_pages.get(number - 1, {}).get("entries", [])):
                    first = number
                pick_runs[code] = (first, entry)
        expected.update(code for code, (first, entry) in pick_runs.items()
                        if first + pick_legs(code) - 1 == race and funded(entry))
        declared = {canonical_pool_code(price.get("pool_code"))
                    for price in page.get("prices", [])
                    if isinstance(price.get("amount"), int)
                    or price.get("status") in {"REFUNDED", "CARRYOVER", "NO_PRICE"}}
        pending = expected - declared
        # No earlier pool coverage: don't claim that a Win/Place-only result
        # proves there are no exotic dividends. It can be a first update.
        unknown = race not in pool_pages and not ((expected | declared) - {"WIN", "PLC"})
        page.update(
            expected_pool_codes=sorted(expected),
            pending_pool_codes=sorted(pending),
            dividend_coverage_known=bool(expected) and not unknown,
            dividends_pending=not page.get("no_race") and bool(pending or unknown or page.get("more_to_come")),
        )
        return page

    def _running_pick_entries_locked(self, today: str, venue_key: str, race: int) -> list[dict[str, Any]]:
        """Pick pool rows from earlier races' Pool Totals pages still running
        on this race, with the last total REcom sent for them.

        REcom lists a Pick pool on its first leg's page (26/9 Toowoomba:
        PICK-3 on race 1, PICK-4 on race 3), so a pool first seen on race F
        covers races F to F + legs - 1. It is dropped once the last leg's
        official result is out, and whenever REcom lists the pool on this
        race's page itself.
        """
        pages = {
            cached_race: page
            for (day, key, cached_race, page_key), page in self._display_cache.items()
            if day == today and key == venue_key and page_key == "pools" and cached_race <= race
        }
        listed_here = {canonical_pool_code(entry.get("pool_code")) for entry in pages.get(race, {}).get("entries", [])}
        runs: dict[str, tuple[int, dict[str, Any]]] = {}
        for cached_race in sorted(pages):
            for entry in pages[cached_race].get("entries", []):
                code = canonical_pool_code(entry.get("pool_code"))
                if not pick_legs(code) or code in listed_here:
                    continue
                first, _latest = runs.get(code, (cached_race, entry))
                # A new run starts where the pool was not on the previous race's page.
                if not any(canonical_pool_code(item.get("pool_code")) == code
                           for item in pages.get(cached_race - 1, {}).get("entries", [])):
                    first = cached_race
                runs[code] = (first, {**entry, "received_at": pages[cached_race].get("received_at")})
        entries = []
        for code, (first, entry) in runs.items():
            last = first + pick_legs(code) - 1
            if not first < race <= last:
                continue
            final = self._display_cache.get((today, venue_key, last, "results"))
            if final and not final.get("more_to_come", True):
                continue
            entries.append({**copy.deepcopy(entry), "carried_from_race": first, "pick_legs": [first, last]})
        return entries

    def page(self, gdi: int) -> dict[str, Any] | None:
        with self._lock:
            page = self._pages.get(int(gdi))
            return copy.deepcopy(page) if page else None

    def status(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            today = self._meeting_day(now)
            pages = {}
            for gdi, assignment in self._assignments.items():
                venue_key = assignment.get("venue_key", "")
                race = self._active_races.get((today, venue_key))
                cache_keys = [
                    page_key
                    for (day, key, cached_race, page_key) in self._display_cache
                    if day == today and key == venue_key and cached_race == race
                ] if isinstance(race, int) else []
                pages[str(gdi)] = {
                    **copy.deepcopy(assignment),
                    "race_number": race,
                    "page_type": "cached rotation" if cache_keys else assignment.get("upstream_page_type"),
                    "cached_page_count": len(cache_keys),
                    "cache_pages": sorted(cache_keys),
                    "stale": now - float(assignment.get("last_seen_at", 0)) > self.stale_seconds,
                }
            return {
                "udp_host": self.host,
                "udp_port": self.port,
                "allowed_ip": self.allowed_ip or "any",
                "listening": bool(self._socket),
                "last_packet_at": self._last_packet_at,
                "last_sender": self._last_sender,
                "error": self._error,
                "capture": self.capture.status() if self.capture else None,
                "counters": dict(self._counters),
                "data_revision": self._data_revision,
                "restore": {
                    "complete": self._restore_complete,
                    "records": self._restored_records,
                    "files": list(self._restore_files),
                },
                "displays": pages,
                # Venues the console is alternating per GDI, most airtime first;
                # the GDI's TV shows the first, its mixed-venue TV the second.
                "mixes": {
                    str(gdi): [self._venue_names.get(key, key) for key in mix]
                    for gdi in sorted(VALID_GDIS)
                    if (mix := self._mix_locked(gdi, now))
                },
                # Per GDI, the venue its mixed-venue TV (TV4-TV6) shows.
                "secondary": {
                    str(gdi): self._venue_names.get(venue_key, venue_key)
                    for gdi, (day, venue_key) in sorted(self._secondary.items())
                    if day == today
                },
                "last_unknown_pages": {
                    str(gdi): copy.deepcopy(page)
                    for gdi, page in self._last_unknown_pages.items()
                },
            }
