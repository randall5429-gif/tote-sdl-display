"""Sportech Serial Data Link 7.x framing and message parsers.

The wire format is ASCII and intentionally parsed without third-party packages.
Monetary values are retained as integer minor units (cents).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


STX = 0x02
ETX = 0x03
HEADER_LENGTH = 65
CHECKSUM_LENGTH = 5


class SDLParseError(ValueError):
    pass


@dataclass(frozen=True)
class SDLHeader:
    version: str
    source_id: str
    session_number: str
    message_type: str
    meet_name: str
    meet_number: str
    tra_meet_id: str
    performance_number: str
    performance_type: str
    race_number: int
    message_length: int

    @property
    def event_id(self) -> str:
        parts = (
            self.source_id,
            self.session_number,
            self.meet_number,
            self.tra_meet_id,
            self.performance_number,
        )
        return "-".join(part.strip() or "_" for part in parts)


@dataclass(frozen=True)
class SDLMessage:
    header: SDLHeader
    data: dict[str, Any]
    raw: bytes

    def to_dict(self) -> dict[str, Any]:
        return {"header": asdict(self.header), "data": self.data}


class FrameDecoder:
    """Incrementally separates arbitrary TCP chunks into STX/ETX frames."""

    def __init__(self, max_frame_bytes: int = 2_000_000) -> None:
        self.buffer = bytearray()
        self.max_frame_bytes = max_frame_bytes
        self.discarded_bytes = 0

    def feed(self, chunk: bytes) -> list[bytes]:
        if not chunk:
            return []
        self.buffer.extend(chunk)
        frames: list[bytes] = []
        while True:
            try:
                start = self.buffer.index(STX)
            except ValueError:
                self.discarded_bytes += len(self.buffer)
                self.buffer.clear()
                break
            if start:
                self.discarded_bytes += start
                del self.buffer[:start]
            try:
                end = self.buffer.index(ETX, 1)
            except ValueError:
                if len(self.buffer) > self.max_frame_bytes:
                    self.discarded_bytes += 1
                    del self.buffer[0]
                break
            frames.append(bytes(self.buffer[1:end]))
            del self.buffer[: end + 1]
        return frames


class Reader:
    def __init__(self, value: str) -> None:
        self.value = value
        self.pos = 0

    @property
    def remaining(self) -> int:
        return len(self.value) - self.pos

    def read(self, length: int, label: str = "field") -> str:
        if length < 0 or self.pos + length > len(self.value):
            raise SDLParseError(f"short {label}: need {length}, have {self.remaining}")
        result = self.value[self.pos : self.pos + length]
        self.pos += length
        return result

    def integer(self, length: int, label: str) -> int:
        raw = self.read(length, label)
        # SDL cards use both zero-filled and space-padded numeric fields.
        # Consume the original width; padding must not shift later fields.
        value = raw.strip(" ")
        if not value.isdigit():
            raise SDLParseError(f"invalid {label}: {raw!r}")
        return int(value)

    def amount(self, length: int, label: str) -> int | None:
        raw = self.read(length, label)
        if raw == "." * length:
            return None
        value = raw.strip(" ")
        if not value.isdigit():
            raise SDLParseError(f"invalid {label}: {raw!r}")
        return int(value)


def checksum_for(body: bytes) -> int:
    return sum(body) % 32768


def parse_header(text: str) -> SDLHeader:
    if len(text) < HEADER_LENGTH:
        raise SDLParseError("message is shorter than the 65-byte header")
    r = Reader(text[:HEADER_LENGTH])
    return SDLHeader(
        version=r.read(3, "protocol version"),
        source_id=r.read(2, "source id").strip(),
        session_number=r.read(4, "session number"),
        message_type=r.read(2, "message type").strip().upper(),
        meet_name=r.read(30, "meet name").strip(),
        meet_number=r.read(5, "meet number"),
        tra_meet_id=r.read(3, "TRA meet id").strip(),
        performance_number=r.read(4, "performance number"),
        performance_type=r.read(4, "performance type").strip(),
        race_number=r.integer(2, "race number"),
        message_length=r.integer(6, "message length"),
    )


def parse_frame(frame: bytes) -> SDLMessage:
    if len(frame) < HEADER_LENGTH + CHECKSUM_LENGTH:
        raise SDLParseError("frame is too short")
    try:
        frame.decode("ascii")
    except UnicodeDecodeError as exc:
        raise SDLParseError("frame is not ASCII") from exc
    body, checksum_text = frame[:-CHECKSUM_LENGTH], frame[-CHECKSUM_LENGTH:]
    if not checksum_text.isdigit():
        raise SDLParseError("checksum is not five decimal digits")
    expected = checksum_for(body)
    received = int(checksum_text)
    if received != expected:
        raise SDLParseError(f"checksum mismatch: received {received:05d}, expected {expected:05d}")
    text = frame.decode("ascii")
    header = parse_header(text)
    if header.message_length != len(frame):
        raise SDLParseError(
            f"length mismatch: header says {header.message_length}, received {len(frame)}"
        )
    data_text = text[HEADER_LENGTH:-CHECKSUM_LENGTH]
    parser = PARSERS.get(header.message_type)
    if parser is None:
        data = {"raw": data_text, "supported": False}
    else:
        data = parser(data_text)
        data["supported"] = True
    return SDLMessage(header=header, data=data, raw=frame)


def _date(r: Reader) -> str:
    raw = r.read(8, "date")
    return f"{raw[4:8]}-{raw[0:2]}-{raw[2:4]}"


def _clock(r: Reader, label: str = "time") -> str | None:
    raw = r.read(6, label)
    if raw == "......":
        return None
    if not raw.isdigit():
        raise SDLParseError(f"invalid {label}: {raw!r}")
    return f"{raw[0:2]}:{raw[2:4]}:{raw[4:6]}"


def parse_ri(text: str) -> dict[str, Any]:
    r = Reader(text)
    result = {
        "date": _date(r),
        "time": _clock(r),
        "post_time": _clock(r, "post time"),
        "track_type": r.read(5, "track type").strip(),
        "condition": r.read(6, "condition").strip(),
        "race_status": r.read(8, "race status").strip().upper(),
    }
    _finish(r)
    return result


def parse_bi(text: str) -> dict[str, Any]:
    r = Reader(text)
    count = r.integer(2, "number of races")
    statuses = [r.read(1, "race betting status") for _ in range(count)]
    _finish(r)
    return {"race_count": count, "statuses": statuses}


def parse_wo(text: str) -> dict[str, Any]:
    r = Reader(text)
    result: dict[str, Any] = {
        "date": _date(r),
        "time": _clock(r),
        "post_time": _clock(r, "post time"),
        "odds_type": r.read(1, "odds type"),
    }
    count = r.integer(2, "odds count")
    result["entries"] = [
        {"runner": r.read(2, "runner").strip(), "odds": r.read(3, "odds").strip()}
        for _ in range(count)
    ]
    _finish(r)
    return result


def _parse_wps_block(r: Reader, pool: str) -> dict[str, Any]:
    actual = r.read(3, f"{pool} pool").strip()
    status = r.read(1, f"{pool} status")
    posting_price = r.amount(7, f"{pool} posting price")
    count = r.integer(2, f"{pool} runners")
    entries = []
    for _ in range(count):
        runner = r.read(2, "runner").strip()
        if pool == "WIN":
            entries.append({"runner": runner, "probable": r.amount(10, "probable")})
        else:
            entries.append(
                {
                    "runner": runner,
                    "high": r.amount(10, "high probable"),
                    "low": r.amount(10, "low probable"),
                }
            )
    return {
        "pool_code": actual,
        "status": status,
        "posting_price": posting_price,
        "entries": entries,
        "pool_total": r.amount(10, f"{pool} pool total"),
    }


def parse_sp(text: str) -> dict[str, Any]:
    r = Reader(text)
    pools = {
        "WIN": _parse_wps_block(r, "WIN"),
        "PLC": _parse_wps_block(r, "PLC"),
    }
    # Some association feeds (including the Australian WPS feed) omit SHOW
    # and leave only its ten-byte unavailable-total placeholder. Other feeds
    # transmit the complete SHOW block. Accept both SDL variants.
    if r.remaining == 10:
        pools["SHW"] = {
            "pool_code": "",
            "status": "",
            "posting_price": None,
            "entries": [],
            "pool_total": r.amount(10, "SHOW unavailable pool total"),
        }
    elif r.remaining:
        pools["SHW"] = _parse_wps_block(r, "SHW")
    _finish(r)
    return {"pools": pools}


def parse_cc(text: str) -> dict[str, Any]:
    """Parse card changes containing the current scratches for each race."""
    if text.strip().upper() == "NO CHANGES":
        return {"races": [], "no_changes": True}

    r = Reader(text)

    def spaced_integer(length: int, label: str) -> int:
        raw = r.read(length, label).strip()
        if not raw.isdigit():
            raise SDLParseError(f"invalid {label}: {raw!r}")
        return int(raw)

    races = []
    race_count = spaced_integer(2, "scratch race count")
    for _ in range(race_count):
        race_number = spaced_integer(2, "scratch race number")
        scratch_count = spaced_integer(2, "scratched runner count")
        runners = []
        for _ in range(scratch_count):
            runner = r.read(2, "scratched runner").strip()
            status = r.read(9, "runner change status").strip().upper()
            if runner and status == "SCRATCHED":
                runners.append(runner)
        races.append({"race_number": race_number, "scratched_runners": runners})
    _finish(r)
    return {"races": races, "no_changes": False}


def parse_tf(text: str) -> dict[str, Any]:
    r = Reader(text)
    pool_code = r.read(3, "pool code").strip()
    status = r.read(1, "pool status")
    posting_price = r.amount(7, "posting price")
    total = r.amount(10, "pool total")
    legs = r.integer(2, "legs")
    count = r.integer(2, "combination count")
    entries = []
    for _ in range(count):
        runners = [r.read(2, "combination runner").strip() for _ in range(legs)]
        entries.append({"runners": runners, "amount": r.amount(10, "probable")})
    _finish(r)
    return {
        "pool_code": pool_code,
        "status": status,
        "posting_price": posting_price,
        "pool_total": total,
        "legs": legs,
        "entries": entries,
    }


def parse_pb(text: str) -> dict[str, Any]:
    r = Reader(text)
    pool_code = r.read(3, "pool code").strip()
    rows = r.integer(2, "rows")
    status = r.read(1, "pool status")
    winning_money_status = r.read(1, "winning money status")
    posting_price = r.amount(7, "posting price")
    matrix = []
    for _ in range(rows):
        runner = r.read(2, "row runner").strip()
        columns = r.integer(4, "columns")
        values = []
        # OMN/O uses three seven-digit values per column. Other v1 pools use one ten-digit value.
        if pool_code == "OMN" and winning_money_status == "O":
            for _ in range(columns):
                values.append(
                    {
                        "amount12": r.amount(7, "omni probable 1-2"),
                        "amount13": r.amount(7, "omni probable 1-3"),
                        "amount23": r.amount(7, "omni probable 2-3"),
                    }
                )
        else:
            values = [r.amount(10, "matrix probable") for _ in range(columns)]
        matrix.append({"runner": runner, "values": values})
    pool_total = r.amount(10, "pool total")
    _finish(r)
    return {
        "pool_code": pool_code,
        "rows": matrix,
        "status": status,
        "winning_money_status": winning_money_status,
        "posting_price": posting_price,
        "pool_total": pool_total,
    }


def parse_pt(text: str) -> dict[str, Any]:
    r = Reader(text)
    count = r.integer(2, "pool count")
    pools = []
    for _ in range(count):
        pools.append(
            {
                "pool_code": r.read(3, "pool code").strip(),
                "status": r.read(1, "pool status"),
                "amount": r.amount(12, "pool total"),
                "info": r.read(1, "pool info"),
            }
        )
    _finish(r)
    return {"pools": pools}


def _parse_finish(r: Reader) -> dict[str, Any]:
    count = r.integer(2, "finish positions")
    positions = []
    for _ in range(count):
        position = r.integer(2, "finish position")
        runners = []
        runner_count = r.integer(2, "finish runner count")
        for _ in range(runner_count):
            runners.append(
                {"runner": r.read(2, "finisher").strip(), "entry": r.read(2, "entry").strip()}
            )
        positions.append({"position": position, "runners": runners})
    scratch_count = r.integer(2, "scratch count")
    scratches = [r.read(2, "scratched runner").strip() for _ in range(scratch_count)]
    return {
        "positions": positions,
        "scratches": scratches,
        "substitute": r.read(2, "substitute").strip(),
        "special_favourite": r.read(2, "special favourite").strip(),
    }


def parse_fn(text: str) -> dict[str, Any]:
    r = Reader(text)
    result = _parse_finish(r)
    _finish(r)
    return result


def _parse_result(r: Reader) -> dict[str, Any]:
    pool_code = r.read(3, "pool code").strip()
    carryout = r.amount(9, "carryout")
    posting_price = r.amount(7, "posting price")
    count = r.integer(2, "price count")
    prices = []
    for _ in range(count):
        status = r.read(1, "result status")
        if status.upper() == "F":
            # PMU bonus prices are not used by the current screens. Retain the remaining raw block.
            raise SDLParseError("PMU bonus result price is not supported in v1")
        required = r.integer(2, "positions required")
        result_positions = []
        for position_index in range(required):
            runners = [r.read(2, "result runner").strip()]
            while r.remaining and r.value[r.pos] == ",":
                r.read(1, "dead heat separator")
                runners.append(r.read(2, "result runner").strip())
            result_positions.append(runners)
            if position_index < required - 1:
                if r.read(1, "position separator") != "/":
                    raise SDLParseError("missing result position separator")
        prices.append(
            {
                "status": status,
                "positions_required": required,
                "results": result_positions,
                "amount": r.amount(9, "price amount"),
                "winning_money": r.amount(12, "winning money"),
            }
        )
    return {
        "pool_code": pool_code,
        "carryout": carryout,
        "posting_price": posting_price,
        "prices": prices,
    }


def parse_rs(text: str) -> dict[str, Any]:
    r = Reader(text)
    result = _parse_result(r)
    _finish(r)
    return result


def parse_py(text: str) -> dict[str, Any]:
    r = Reader(text)
    finish = _parse_finish(r)
    count = r.integer(2, "pool result count")
    results = [_parse_result(r) for _ in range(count)]
    _finish(r)
    return {"finish": finish, "results": results}


def parse_ci(text: str) -> dict[str, Any]:
    r = Reader(text)
    result: dict[str, Any] = {
        "track_name": r.read(20, "track name").strip(),
        "performance_date": _date(r),
        "race_count": r.integer(2, "race count"),
    }
    race = {
        "race_number": r.integer(2, "card race number"),
        "distance": r.read(10, "distance").strip(),
        "breed": r.read(4, "breed").strip(),
        "surface": r.read(20, "surface").strip(),
        "purse": r.read(13, "purse").strip(),
        "race_type": r.read(25, "race type").strip(),
        "race_name": r.read(20, "race name").strip(),
    }
    runner_count = r.integer(2, "runner count")
    runners = []
    for _ in range(runner_count):
        runners.append(
            {
                "number": r.read(3, "full runner number").strip(),
                "name": r.read(18, "runner name").strip(),
                "jockey": r.read(18, "jockey name").strip(),
                "program_weight": r.read(4, "program weight"),
                "post_weight": r.read(4, "post weight"),
                "morning_line": r.read(3, "morning line").strip(),
            }
        )
    race["runners"] = runners
    single_count = r.integer(2, "single race pool count")
    race["single_pools"] = [r.read(3, "single race pool").strip() for _ in range(single_count)]
    multi_count = r.integer(2, "multi-race pool count")
    multi_pools = []
    for _ in range(multi_count):
        pool_code = r.read(3, "multi-race pool").strip()
        legs_count = r.integer(2, "multi-race legs")
        legs = []
        for _ in range(legs_count):
            legs.append(
                {
                    "leg": r.integer(2, "leg number"),
                    "finish_position": r.integer(2, "finish position"),
                    "meet_number": r.read(4, "leg meet number"),
                    "performance_number": r.read(4, "leg performance number"),
                    "race_number": r.integer(2, "leg race number"),
                }
            )
        multi_pools.append({"pool_code": pool_code, "legs": legs})
    race["multi_pools"] = multi_pools
    result["race"] = race
    _finish(r)
    return result


def parse_co(text: str) -> dict[str, Any]:
    r = Reader(text)
    count = r.integer(2, "carryover entry count")
    entries = []
    for _ in range(count):
        performance = r.read(4, "carryover performance")
        race = r.integer(2, "carryover race")
        pool_count = r.integer(2, "carryover pool count")
        pools = []
        for _ in range(pool_count):
            pools.append(
                {
                    "pool_code": r.read(3, "carryover pool").strip(),
                    "carry_amount": r.amount(12, "carry amount"),
                    "gross_carry": r.amount(12, "gross carry"),
                    "guarantee_amount": r.amount(12, "guarantee"),
                }
            )
        entries.append({"performance_number": performance, "race_number": race, "pools": pools})
    _finish(r)
    return {"entries": entries}


def parse_pg(text: str) -> dict[str, Any]:
    r = Reader(text)
    race_count = r.integer(2, "race count")
    pool_count = r.integer(2, "guarantee pool count")
    pools = []
    for _ in range(pool_count):
        pools.append(
            {
                "pool_code": r.read(3, "pool code").strip(),
                "race_number": r.integer(2, "guarantee race"),
                "guaranteed": r.amount(12, "guaranteed amount"),
                "carry_in": r.amount(12, "carry in"),
                "sales": r.amount(12, "sales"),
            }
        )
    _finish(r)
    return {"race_count": race_count, "pools": pools}


def parse_cu(text: str) -> dict[str, Any]:
    r = Reader(text)
    result = {
        "host_currency": r.read(4, "host currency").strip(),
        "guest_currency": r.read(4, "guest currency").strip(),
        "host_value": r.amount(10, "host currency value"),
        "guest_value": r.amount(10, "guest currency value"),
        "round_unit": r.amount(5, "round unit"),
    }
    _finish(r)
    return result


def _finish(r: Reader) -> None:
    if r.remaining:
        raise SDLParseError(f"unexpected trailing data ({r.remaining} bytes)")


PARSERS = {
    "CC": parse_cc,
    "RI": parse_ri,
    "BI": parse_bi,
    "WO": parse_wo,
    "PB": parse_pb,
    "SP": parse_sp,
    "TF": parse_tf,
    "PT": parse_pt,
    "FN": parse_fn,
    "RS": parse_rs,
    "PY": parse_py,
    "CI": parse_ci,
    "CO": parse_co,
    "PG": parse_pg,
    "CU": parse_cu,
}


def build_frame(
    message_type: str,
    data: str,
    *,
    version: str = "7.3",
    source_id: str = "MY",
    session: str = "0001",
    meet_name: str = "SAMPLE VENUE",
    meet_number: str = "00001",
    tra_meet_id: str = "RST",
    performance: str = "0001",
    performance_type: str = "MAT",
    race_number: int = 1,
) -> bytes:
    """Build a valid frame for tests and offline replay fixtures."""
    prefix = (
        f"{version[:3]:<3}{source_id[:2]:<2}{session[-4:]:0>4}{message_type[:2]:<2}"
        f"{meet_name[:30]:<30}{meet_number[-5:]:0>5}{tra_meet_id[:3]:<3}"
        f"{performance[-4:]:0>4}{performance_type[:4]:<4}{race_number:02d}"
    )
    message_length = HEADER_LENGTH + len(data) + CHECKSUM_LENGTH
    body = f"{prefix}{message_length:06d}{data}".encode("ascii")
    return bytes([STX]) + body + f"{checksum_for(body):05d}".encode("ascii") + bytes([ETX])
