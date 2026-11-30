"""Interactive race-officiating simulator for the isolated Tote display server.

Serves a local control panel and transmits REcom VGS pages for GDI 1-3 over
UDP, using the same token layout as the live REcom captures. Each GDI carries
one simulated meeting that the operator officiates race by race: open betting,
count down, close, declare the official result and move to the next race.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import itertools
import json
import math
import os
import random
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

TOOL_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = TOOL_ROOT.parents[1]
RUNTIME_DATA = TOOL_ROOT / "runtime-data"
EDGE_PROFILES = RUNTIME_DATA / "edge-profiles"
sys.path.insert(0, str(PROJECT_ROOT))

from recom_service import decode_page, normalize_venue_key  # noqa: E402
from sdl_protocol import build_frame  # noqa: E402


SEGMENT_BYTES = 241
MAX_SEGMENTS = 6
# The receiver treats a full 242-byte segment as "more follows", so a page
# must end in a short segment and fit within A-F.
MAX_PAYLOAD = SEGMENT_BYTES * MAX_SEGMENTS - 1
PREAMBLE = "\t2\x0b0000448C00C0C3100D0BB0EEE0000DD620250888333EEE00C6660CCEF"


@dataclass(frozen=True)
class Pool:
    code: str
    result_label: str
    feature_title: str | None
    legs: int
    ordered: bool
    growth_rm_per_minute: float
    default_on: bool
    sdl_code: str


POOLS: dict[str, Pool] = {
    pool.code: pool
    for pool in (
        Pool("WIN", "Win", None, 1, True, 600, True, "WIN"),
        Pool("PLA", "Pla", None, 1, True, 300, True, "PLC"),
        Pool("FCT", "Fct", "FCT", 2, False, 150, True, "QU"),
        Pool("TFC", "Tfc", "EXA", 2, True, 150, True, "EX"),
        Pool("TRF", "Trf", "TRF", 3, True, 250, True, "TRI"),
        # REcom draws QAT on its own "Qat Pays" page, not a Lowest Probables page.
        Pool("QAT", "Qat", "QAT", 4, True, 120, False, "SPR"),
        Pool("QPS", "Qps", None, 2, False, 60, False, "OMN"),
        Pool("TRO", "Tro", None, 3, False, 80, False, "TRO"),
        # SDL calls the Daily Double "DD" (Belmont/Toowoomba 26/9).
        Pool("DBL", "Dbl", None, 2, True, 90, False, "DD"),
    )
}
# Pool Totals page names as REcom draws them (26/9: "TRIO", "DOUBLE").
POOLS_PAGE_LABELS = {"TRO": "TRIO", "DBL": "DOUBLE"}


@dataclass(frozen=True)
class PickPool:
    """A multi-race pool: bet before its first leg, paid on its last."""
    code: str
    legs: int
    pools_label: str   # Pool Totals page row
    result_label: str  # dividend row ("$2 Pk3 12-6-1 606.00")
    sdl_code: str
    growth_rm_per_minute: float


# As seen on 26/9 (Toowoomba, Belmont). REcom lists a Pick pool only on its
# first leg's Pool Totals page ("PICK-3") and SDL sends its PT total under that
# race; the dividend comes with the last leg's result. Pick 4 uses its own
# two-row layout ("Pick-4" + selection, then "4 Out Of 4" + dividend). Pick 6
# has not been seen: its labels and SDL code "P06" follow Pick 3.
PICK_POOLS: dict[str, PickPool] = {
    pool.code: pool
    for pool in (
        PickPool("PK3", 3, "PICK-3", "Pk3", "P03", 120),
        PickPool("PK4", 4, "PICK-4", "Pick-4", "P04", 150),
        PickPool("PK6", 6, "PICK-6", "Pk6", "P06", 200),
    )
}
PICK_STAKE = 2
PICK_TAKEOUT = 0.25

# The stake each pool is bet and quoted in, as REcom prints it (Win/Place
# "$5 Win Probable", exotics "$2 Trf" on results). Fixed, like the tote's own
# pool set-up: never an operator setting.
STAKES = {code: 5 if code in {"WIN", "PLA"} else 2 for code in POOLS}
# QAT from live 27/9: one RM2 bet under the RM2,000 / RM3,000 guarantees showed
# 1120 / 1680, i.e. 56% of the pool is paid out.
TAKEOUT = {"WIN": 0.18, "PLA": 0.20, "QAT": 0.44}
DEFAULT_TAKEOUT = 0.22
# Pools whose probables are built from the bets on each selection.
BET_SELECTION_POOLS = {"WIN", "PLA", "FCT", "TFC", "TRF", "QAT"}

TVS = (1, 2, 3)  # REcom GDIs
# TV windows, as on the real display. Individual screens, one venue each:
# TV1-TV3 the main venue of GDI 1-3, TV4-TV6 the venue mixed onto GDI 1-3.
# Public screens: TV7-TV9 show GDI 1-3 as sent, cycling a mix.
INDIVIDUAL_TVS = (1, 2, 3, 4, 5, 6)
PUBLIC_TVS = (7, 8, 9)
DISPLAY_TVS = INDIVIDUAL_TVS + PUBLIC_TVS

# (GDI, REcom venue, runners, SDL meet name, guarantees in cents, airtime s).
# The SDL names and Tambalang race 1 guarantees are those seen live on 27/9.
# That day the console mixed two venues on GDI 2, alternating about 30 s of
# Hk Local Pool (RSTC's own pool) with about 10 s of the commingled HK Direct
# pool (SDL "RSTC HK ESI").
DEFAULT_MEETINGS = (
    (1, "Tambalang", 10, "RSTC TAMBALANG 2023", {"TRF": 50_000, "QAT": 200_000}, 30),
    (2, "Hk Local Pool", 12, "RSTC HONG KONG 2023", {}, 30),
    # HK Direct's SDL meeting as on the live VGS feed (27/9): the display
    # takes its probables and Pool Totals from SDL, results from REcom.
    (2, "621Hk Direct", 12, "RSTC HK ESI", {}, 10),
    (3, "Selangor", 8, "SELANGOR ( MY)", {}, 30),
)
# Pick pools per meeting id: first-leg races of each. Selangor runs them as
# Toowoomba did on 26/9: Pick 3 on legs 1-3 and 4-6, Pick 4 on legs 3-6.
DEFAULT_PICKS = {4: {"PK3": [1, 4], "PK4": [3]}}
# Pools switched on per meeting id at start; every other pool starts off.
# Tambalang and Hk Local Pool had no Win/Place pages from REcom on 27/9.
DEFAULT_POOLS = {
    1: {"FCT", "TRF", "QAT"},                         # Tambalang
    2: {"FCT", "TRF", "QAT"},                         # Hk Local Pool
    3: {"WIN", "PLA", "TFC", "QPS"},                  # 621Hk Direct
    4: {"WIN", "PLA", "FCT", "TFC", "TRF", "TRO"},    # Selangor
}


def vgs_text(value: str) -> str:
    """REcom draws spaces as '}'."""
    return str(value).replace(" ", "}")


def money_text(cents: int) -> str:
    return f"{cents / 100:,.2f}"


class Canvas:
    """Collects VGS drawing tokens in REcom's 0x0e-delimited layout."""

    def __init__(self) -> None:
        self.tokens = [PREAMBLE, "1801\x081", "30", "80\x0c08+0", "31"]

    def raw(self, *tokens: str) -> None:
        self.tokens.extend(tokens)

    def at(self, x: int, y: int, inline: str = "") -> None:
        self.tokens.append(f"4{x:04d}{y:03d}{inline}")

    def payload(self) -> bytes:
        data = ("\x0e".join(self.tokens) + "\x0e30\x071").encode("latin-1", errors="replace")
        if len(data) % SEGMENT_BYTES == 0:
            data += b"\x0e30"
        return data


def datagrams(gdi: int, payload: bytes) -> list[bytes]:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"page is {len(payload)} bytes; REcom pages hold at most {MAX_PAYLOAD}")
    packets = []
    for index in range(0, len(payload), SEGMENT_BYTES):
        segment = bytes((ord("A") + index // SEGMENT_BYTES,)) + payload[index:index + SEGMENT_BYTES]
        packets.append(struct.pack(">II", gdi, len(segment)) + segment)
    return packets


def harville(probabilities: dict[int, float], sequence: tuple[int, ...]) -> float:
    """Probability that runners finish in exactly this leading order."""
    chance = 1.0
    used = 0.0
    for runner in sequence:
        remaining = 1.0 - used
        if remaining <= 1e-9:
            return 0.0
        chance *= probabilities[runner] / remaining
        used += probabilities[runner]
    return chance


def unordered_chance(probabilities: dict[int, float], runners: tuple[int, ...]) -> float:
    return sum(harville(probabilities, order) for order in itertools.permutations(runners))


def in_top_chance(probabilities: dict[int, float], runners: tuple[int, ...], places: int) -> float:
    """Probability that every given runner finishes within the first `places`."""
    others = [runner for runner in probabilities if runner not in runners]
    total = 0.0
    for fillers in itertools.permutations(others, places - len(runners)):
        for order in itertools.permutations((*runners, *fillers)):
            total += harville(probabilities, order)
    return total


def unit_return(unit_dollars: int, chance: float, takeout: float = 0.18) -> int:
    if chance <= 0:
        return 999_999
    return max(unit_dollars, min(999_999, round(unit_dollars * (1 - takeout) / chance)))


class Meeting:
    """One GDI's simulated meeting and the officiating state of its race."""

    def __init__(
        self,
        meeting_id: int,
        gdi: int,
        venue: str,
        runners: int,
        sdl_meet_name: str | None = None,
        guarantees: dict[str, int] | None = None,
        airtime: int = 30,
    ) -> None:
        now = time.time()
        self.id = meeting_id
        self.gdi = gdi
        self.venue = venue
        # An empty SDL name means this venue has no SDL feed (e.g. HK Direct).
        self.sdl_meet_name = venue.upper()[:30] if sdl_meet_name is None else sdl_meet_name
        # Seconds this venue stays on air before the console switches the GDI
        # to the next venue mixed on it.
        self.airtime = airtime
        self.race = 1
        self.races_total = 8
        self.runner_count = runners
        self.scratched: set[int] = set()
        self.strengths: dict[int, float] = {}
        self.phase = "betting"
        self.phase_since = now
        self.default_minutes = 10
        self.post_at = now + self.default_minutes * 60
        self.sending = True
        self.drift = True
        self.turnover = 1.0
        # Live REcom has not been seen sending a Pool Totals page, so it is
        # off by default; Win/Pla totals travel on the Odds page instead.
        self.send_pools_page = False
        self.part_delay = 8.0
        self.auto = {"enabled": False, "betting_secs": 60, "running_secs": 20, "results_secs": 40}
        self.pools_enabled = {code: pool.default_on for code, pool in POOLS.items()}
        # pool_totals are the actual wagered amounts (what SDL PT reports).
        self.pool_totals: dict[str, int] = {}
        self.carry_ins = {code: 0 for code in POOLS}
        self.guarantees = {code: 0 for code in POOLS}
        self.stakes = dict(STAKES)
        # Stakes bet on each selection this race, and part-bets carried
        # between ticks so slow pools still receive whole bets.
        self.units: dict[str, collections.Counter] = {}
        self._bet_carry: dict[str, float] = {}
        for code, cents in (guarantees or {}).items():
            self.guarantees[code] = cents
            self.pools_enabled[code] = True
        self.result: dict[str, Any] | None = None
        self.parts_released = 0
        self.next_part_at = 0.0
        self.previous_winner: tuple[int, float] | None = None
        self.cursor = 0
        self.last_action: dict[str, Any] | None = None
        self.last_drift = now
        self.last_growth = now
        # Seconds after a race opens before its first bets arrive. REcom only
        # sends a pool's probable page once that pool holds money, which is
        # slow for RSTC's own pools (Tambalang, Hk Local Pool).
        self.money_delay = 30
        self.money_at = now
        # Pick pools: the first-leg races of each, and the pools running now
        # keyed "PK3@1" (total bet, stakes, each leg's winner and its chance).
        self.pick_schedule: dict[str, list[int]] = {code: [] for code in PICK_POOLS}
        self.picks: dict[str, dict[str, Any]] = {}
        self.new_field()

    # ----- Pick pools -----------------------------------------------------
    def set_pick_schedule(self, code: str, first_legs: list[int]) -> None:
        legs = PICK_POOLS[code].legs
        self.pick_schedule[code] = sorted({int(race) for race in first_legs if 1 <= int(race) <= 99 - legs + 1})
        if any(self.pick_schedule.values()):
            # Pick totals only reach the TV on the Pool Totals page.
            self.send_pools_page = True

    def picks_opening(self) -> list[tuple[str, int]]:
        """Pick pools whose first leg is this race: bet on until it goes off,
        listed on its Pool Totals page and in its SDL PT."""
        return [
            (code, self.race)
            for code, firsts in self.pick_schedule.items()
            if self.race in firsts and self.race + PICK_POOLS[code].legs - 1 <= self.races_total
        ]

    def pick_state(self, code: str, first: int) -> dict[str, Any]:
        return self.picks.setdefault(f"{code}@{first}", {
            "code": code, "first": first, "total": 0, "units": 0, "carry": 0.0, "legs": {},
        })

    def pick_total(self, code: str, first: int) -> int:
        state = self.picks.get(f"{code}@{first}")
        return state["total"] if state else 0

    def pick_leg(self, order: list[int], no_race: bool) -> tuple[int | None, float, tuple[int, ...]]:
        """This race as a Pick leg: winner, its chance and the scratched
        runners, which also count as winning selections."""
        if no_race or not order:
            return (None, 1.0, ())
        return (order[0], self.probabilities().get(order[0], 0.1), tuple(sorted(self.scratched)))

    def pick_rows(self, order: list[int], no_race: bool) -> list[dict[str, Any]]:
        """Dividends of the Pick pools whose last leg is this race, if it
        finished in this order; a pool nobody hit carries over."""
        this_leg = self.pick_leg(order, no_race)
        rows = []
        for key, state in sorted(self.picks.items()):
            pool = PICK_POOLS[state["code"]]
            if state["first"] + pool.legs - 1 != self.race or not state["units"]:
                continue
            legs = [state["legs"].get(race) for race in range(state["first"], self.race)] + [this_leg]
            if any(leg is None for leg in legs):
                continue  # an earlier leg was never declared
            winners = [leg[0] for leg in legs]
            net = state["total"] * (1 - PICK_TAKEOUT)
            if None in winners:
                combination = "-".join(str(runner) for runner in winners if runner is not None)
                rows.append({"code": pool.code, "combination": combination, "amount": None, "status": "REFUNDED"})
                continue
            # A leg's scratched runners count as winning selections, so each
            # combination is paid (Toowoomba race 6, 26/9: 60 Pick 3 rows).
            combinations = [
                "-".join(str(runner) for runner in picked)
                for picked in itertools.product(*(sorted({leg[0], *leg[2]}) for leg in legs))
            ]
            # Winning stakes: the bets expected on the winning sequences,
            # drawn the same way each time this result is priced.
            expected = state["units"] * math.prod(leg[1] * (1 + 0.3 * len(leg[2])) for leg in legs)
            draw = random.Random(f"{self.id}:{key}:{combinations[0]}").random()
            hits = int(expected) + (1 if draw < expected - int(expected) else 0)
            if not hits:
                rows.append({"code": pool.code, "combination": "", "amount": int(net), "status": "CARRYOVER"})
                continue
            amount = max(PICK_STAKE * 100, int(net / hits) // 100 * 100)
            if pool.code == "PK4" and len(combinations) > 1:
                # REcom's two-row Pick 4 has room for one selection; with
                # alternatives it sent the dividend alone (Toowoomba race 6).
                combinations = [""]
            rows += [
                {"code": pool.code, "combination": combination, "amount": amount, "status": "OFFICIAL"}
                for combination in combinations
            ]
        return rows

    def record_pick_leg(self, order: list[int], no_race: bool) -> None:
        leg = self.pick_leg(order, no_race)
        for state in self.picks.values():
            if state["first"] <= self.race < state["first"] + PICK_POOLS[state["code"]].legs:
                state["legs"][self.race] = leg

    # ----- field and odds -------------------------------------------------
    def new_field(self) -> None:
        self.scratched.clear()
        self.strengths = {
            runner: random.lognormvariate(0, 0.75)
            for runner in range(1, self.runner_count + 1)
        }
        self.pool_totals = {code: 0 for code in POOLS}
        self.units = {code: collections.Counter() for code in POOLS}
        self._bet_carry = {code: 0.0 for code in POOLS}
        self.money_at = time.time() + self.money_delay

    def has_money(self, code: str) -> bool:
        return self.pool_totals.get(code, 0) > 0

    # ----- bets --------------------------------------------------------------
    def pick_selection(self, code: str, runners: list[int], weights: list[float]) -> Any:
        """One bettor's selection, drawn from the runners' chances."""
        pool = POOLS[code]
        if code not in BET_SELECTION_POOLS or len(runners) < pool.legs:
            return None
        remaining, remaining_weights, picked = list(runners), list(weights), []
        for _ in range(pool.legs):
            index = random.choices(range(len(remaining)), weights=remaining_weights)[0]
            picked.append(remaining.pop(index))
            remaining_weights.pop(index)
        if pool.legs == 1:
            return picked[0]
        return tuple(picked) if pool.ordered else tuple(sorted(picked))

    def place_bets(self, seconds: float) -> None:
        """Bets arrive one stake at a time, so totals and probables climb in
        whole stakes, as live (27/9 TRF RM514, 526, 546 ...)."""
        chances = self.probabilities()
        runners = list(chances)
        weights = [chances[runner] for runner in runners]
        for code, pool in POOLS.items():
            if not self.pools_enabled[code] or not runners:
                continue
            stake = self.stakes[code]
            rate = pool.growth_rm_per_minute / 60 * self.turnover
            self._bet_carry[code] += rate * seconds * random.uniform(0.3, 1.7) / stake
            bets = int(self._bet_carry[code])
            self._bet_carry[code] -= bets
            for _ in range(bets):
                self.pool_totals[code] += stake * 100
                selection = self.pick_selection(code, runners, weights)
                if selection is not None:
                    self.units[code][selection] += 1
        for code, first in self.picks_opening():
            state = self.pick_state(code, first)
            state["carry"] += PICK_POOLS[code].growth_rm_per_minute / 60 * self.turnover * seconds * random.uniform(0.3, 1.7) / PICK_STAKE
            bets = int(state["carry"])
            state["carry"] -= bets
            state["total"] += bets * PICK_STAKE * 100
            state["units"] += bets

    def net_pool(self, code: str) -> float:
        """RM left to pay out: REcom's shown total (a guarantee while it holds)."""
        return self.displayed_total(code) / 100 * (1 - TAKEOUT.get(code, DEFAULT_TAKEOUT))

    def bet_return(self, code: str, stakes_on_selection: int, share: int = 1) -> int:
        """Return on one stake: the net pool split over the stakes on it."""
        if stakes_on_selection <= 0:
            return 0
        return max(self.stakes[code], int(self.net_pool(code) / share / stakes_on_selection))

    def displayed_total(self, code: str) -> int:
        """REcom shows a guaranteed pool until wagering overtakes it."""
        return max(self.guarantees.get(code, 0), self.pool_totals.get(code, 0))

    def active_runners(self) -> list[int]:
        return [runner for runner in sorted(self.strengths) if runner not in self.scratched]

    def probabilities(self) -> dict[int, float]:
        active = self.active_runners()
        total = sum(self.strengths[runner] for runner in active) or 1.0
        return {runner: self.strengths[runner] / total for runner in active}

    def places_paid(self) -> int:
        return 3 if len(self.active_runners()) >= 8 else 2

    def win_values(self) -> dict[int, int]:
        # A runner nobody has backed shows 0, as on live Win pages.
        return {runner: self.bet_return("WIN", self.units["WIN"][runner]) for runner in self.probabilities()}

    def place_values(self) -> dict[int, int]:
        places = self.places_paid()
        return {
            runner: self.bet_return("PLA", self.units["PLA"][runner], share=places)
            for runner in self.probabilities()
        }

    def favourite(self) -> int | None:
        chances = self.probabilities()
        if not chances:
            return None
        backed = {runner: self.units["WIN"][runner] for runner in chances if self.units["WIN"][runner]}
        return max(backed, key=backed.get) if backed else max(chances, key=chances.get)

    def set_win_value(self, runner: int, value: int) -> None:
        """Re-weight one runner so its Win probable lands near `value`."""
        chances = self.probabilities()
        if runner not in chances or value <= 0:
            return
        target = min(0.95, max(0.001, self.stakes["WIN"] * 0.82 / value))
        others = sum(self.strengths[item] for item in chances if item != runner) or 1.0
        self.strengths[runner] = target * others / (1 - target)

    def feature_entries(self, code: str) -> list[tuple[tuple[int, ...], int]]:
        """Lowest probables among the combinations actually backed."""
        entries = [
            (combo, self.bet_return(code, count))
            for combo, count in self.units[code].items()
            if count and not any(runner in self.scratched for runner in combo)
        ]
        entries.sort(key=lambda item: (item[1], item[0]))
        return entries[:16]

    def minutes_to_race(self, now: float) -> int | None:
        if self.phase != "betting":
            return None
        return max(0, math.ceil((self.post_at - now) / 60))

    # ----- results --------------------------------------------------------
    def suggested_dividends(self, order: list[int], no_race: bool) -> list[dict[str, Any]]:
        if no_race or len(order) < 2:
            return []
        chances = self.probabilities()
        order = [runner for runner in order if runner in chances]
        if len(order) < 2:
            return []
        paid = self.places_paid()

        def payout(code: str, selection: Any, chance: float, share: int = 1) -> int:
            """Dividend on one stake, from the bets on the winning selection;
            a selection nobody backed falls back to its fair price."""
            backed = self.units[code][selection] if code in BET_SELECTION_POOLS else 0
            if backed:
                return self.bet_return(code, backed, share) * 100
            return unit_return(self.stakes[code], chance, takeout=TAKEOUT.get(code, DEFAULT_TAKEOUT)) * 100

        rows: list[dict[str, Any]] = []
        if self.pools_enabled.get("WIN"):
            rows.append({"code": "WIN", "combination": str(order[0]),
                         "amount": payout("WIN", order[0], chances[order[0]]), "status": "OFFICIAL"})
        if self.pools_enabled.get("PLA"):
            for runner in order[:paid]:
                chance = in_top_chance(chances, (runner,), paid)
                rows.append({"code": "PLA", "combination": str(runner),
                             "amount": payout("PLA", runner, chance, share=paid), "status": "OFFICIAL"})

        def exotic(code: str, runners: tuple[int, ...], chance: float) -> None:
            if self.pools_enabled.get(code) and len(runners) == POOLS[code].legs:
                selection = runners if POOLS[code].ordered else tuple(sorted(runners))
                rows.append({
                    "code": code,
                    "combination": "-".join(str(runner) for runner in runners),
                    "amount": payout(code, selection, chance),
                    "status": "OFFICIAL",
                })

        exotic("TFC", tuple(order[:2]), harville(chances, tuple(order[:2])))
        exotic("FCT", tuple(order[:2]), unordered_chance(chances, tuple(order[:2])))
        if len(order) >= 3:
            exotic("TRF", tuple(order[:3]), harville(chances, tuple(order[:3])))
            if self.pools_enabled.get("QPS"):
                for pair in itertools.combinations(order[:3], 2):
                    exotic("QPS", pair, in_top_chance(chances, pair, 3))
            exotic("TRO", tuple(order[:3]), unordered_chance(chances, tuple(order[:3])))
        if len(order) >= 4:
            exotic("QAT", tuple(order[:4]), harville(chances, tuple(order[:4])))
        if self.previous_winner and self.race > 1:
            previous_runner, previous_chance = self.previous_winner
            exotic("DBL", (previous_runner, order[0]), previous_chance * chances[order[0]])
        return rows + self.pick_rows(order, no_race)

    def weighted_finish(self) -> list[int]:
        chances = self.probabilities()
        remaining = dict(chances)
        order = []
        while remaining and len(order) < 4:
            pick = random.choices(list(remaining), weights=list(remaining.values()))[0]
            order.append(pick)
            remaining.pop(pick)
        return order

    # ----- serialisation --------------------------------------------------
    def snapshot(self, now: float) -> dict[str, Any]:
        wins = self.win_values()
        places = self.place_values()
        favourite = self.favourite()
        return {
            "id": self.id,
            "gdi": self.gdi,
            "channel": f"tv{self.gdi}",
            "airtime": self.airtime,
            "venue": self.venue,
            "sdl_meet_name": self.sdl_meet_name,
            "race": self.race,
            "races_total": self.races_total,
            "runner_count": self.runner_count,
            "phase": self.phase,
            "phase_since": self.phase_since,
            "post_at": self.post_at if self.phase == "betting" else None,
            "minutes_to_race": self.minutes_to_race(now),
            "default_minutes": self.default_minutes,
            "sending": self.sending,
            "drift": self.drift,
            "turnover": self.turnover,
            "send_pools_page": self.send_pools_page,
            "part_delay": self.part_delay,
            "money_delay": self.money_delay,
            "money_at": self.money_at,
            "auto": dict(self.auto),
            "runners": [
                {
                    "runner": runner,
                    "scratched": runner in self.scratched,
                    "win": wins.get(runner),
                    "place": places.get(runner),
                    "favourite": runner == favourite,
                }
                for runner in sorted(self.strengths)
            ],
            "places_paid": self.places_paid(),
            "pools": [
                {
                    "code": code,
                    "enabled": self.pools_enabled[code],
                    "feature": bool(pool.feature_title),
                    "total": self.pool_totals.get(code, 0),
                    "guarantee": self.guarantees.get(code, 0),
                    "stake": self.stakes.get(code, 2),
                    "displayed": self.displayed_total(code),
                    "carry_in": self.carry_ins.get(code, 0),
                }
                for code, pool in POOLS.items()
            ],
            "picks": [
                {
                    "code": code,
                    "legs": pool.legs,
                    "first_legs": self.pick_schedule[code],
                    "running": [
                        {
                            "first": state["first"],
                            "last": state["first"] + pool.legs - 1,
                            "total": state["total"],
                            "open": (code, state["first"]) in self.picks_opening() and self.phase == "betting",
                            "winners": [
                                state["legs"][race][0]
                                for race in sorted(state["legs"])
                            ],
                        }
                        for state in sorted(self.picks.values(), key=lambda item: item["first"])
                        if state["code"] == code
                    ],
                }
                for code, pool in PICK_POOLS.items()
            ],
            "result": self.result,
            "parts_total": len(result_parts(self)) if self.result else 0,
            "parts_released": self.parts_released,
            "previous_winner": self.previous_winner[0] if self.previous_winner else None,
            "last_action": self.last_action,
        }


# ----- REcom page builders ------------------------------------------------

def live_header(canvas: Canvas, meeting: Meeting, now: float) -> None:
    canvas.at(350, 65)
    canvas.raw("671" + vgs_text(meeting.venue), "30")
    canvas.at(605, 65)
    canvas.raw("661\x0c09+0" + datetime.fromtimestamp(meeting.post_at).strftime("%H:%M"))
    minutes = meeting.minutes_to_race(now)
    canvas.at(1125, 65, "\x0c10+0")
    if minutes is None:
        canvas.at(1350, 65)
        canvas.raw("671\x0c10+0Race", "661")
        canvas.at(1687, 65, f"\x0c10+0{meeting.race}")
    else:
        canvas.raw(f"661{minutes}")
        canvas.at(950, 38, "\x0c08+0")
        canvas.raw("671", "31}")
        canvas.at(1450, 38, "\x0c08+0")
        canvas.raw("671", "31Minute" if minutes == 1 else "31Minutes")
        canvas.at(1450, 65, "To}Race")
        canvas.raw("30", "661")
        canvas.at(1640, 65, f"\x0c10+0{meeting.race}")
    canvas.raw("671\x0c09+0")


def probable_page(meeting: Meeting, now: float, place: bool) -> bytes:
    canvas = Canvas()
    live_header(canvas, meeting, now)
    canvas.at(960, 120)
    stake = meeting.stakes["PLA" if place else "WIN"]
    title = "}}Place}Probable" if place else "}}Win}Probable"
    canvas.raw("31$" + str(stake) + title + "\x0c08+0", "671")
    values = meeting.place_values() if place else meeting.win_values()
    favourite = meeting.favourite()
    runners = sorted(meeting.strengths)
    rows = max(4, math.ceil(len(runners) / 3))
    step = 60 if rows <= 4 else 45
    slots = []
    for index, runner in enumerate(runners[: rows * 3]):
        column, row = divmod(index, rows)
        slots.append((runner, (180, 740, 1310)[column], 177 + row * step))
    # Live REcom highlights the favourite (6F1 prefix) on Win pages only.
    highlight = None if place else favourite
    for runner, x, y in slots:
        canvas.at(x, y)
        if runner == highlight:
            canvas.raw(f"6F1{runner}", "671")
        else:
            canvas.raw(f"671{runner}")
    canvas.raw("661\x0c09+0", "30")
    for runner, x, y in slots:
        if runner in meeting.scratched:
            canvas.at(x + 75, y, "   -   ")
        elif runner == highlight:
            canvas.at(x + 75, y)
            canvas.raw(f"6F1{values[runner]:>5}")
        else:
            canvas.at(x + 75, y, f"{values[runner]:>5}")
        canvas.raw("661")
    return canvas.payload()


def odds_page(meeting: Meeting, now: float) -> bytes:
    """REcom's Odds page: per-runner rows plus Win/Pla Totals and Carryin."""
    canvas = Canvas()
    live_header(canvas, meeting, now)
    canvas.at(450, 111, "Odds")
    canvas.at(850, 111, "Win")
    canvas.at(1300, 111, "Pla")
    runners = sorted(meeting.strengths)[:12]
    for index, runner in enumerate(runners):
        y = 145 + index * 22
        canvas.at(175, y, str(runner))
        canvas.at(330, y, "1/9")
        canvas.at(850, y, "0")
        canvas.at(1300, y, "0")
    totals_y = 157 + max(len(runners), 11) * 22  # 399 for 11 runners, 421 for 12
    canvas.at(270, totals_y, "Totals")
    canvas.at(270, totals_y + 34, "Carryin")
    for code, x in (("WIN", 850), ("PLA", 1300)):
        # A pool that is switched off shows zeros, which the display ignores.
        on = meeting.pools_enabled.get(code)
        canvas.at(x, totals_y, money_text(meeting.displayed_total(code) if on else 0).replace(",", ""))
        canvas.at(x, totals_y + 34, money_text(meeting.carry_ins.get(code, 0) if on else 0).replace(",", ""))
    return canvas.payload()


def qat_pays_page(meeting: Meeting, now: float) -> bytes:
    """REcom's QAT probables page ("Qat Pays"), laid out as seen live."""
    entries = meeting.feature_entries("QAT")[:12]
    total = meeting.displayed_total("QAT")
    carry = meeting.carry_ins.get("QAT", 0)
    canvas = Canvas()
    live_header(canvas, meeting, now)
    canvas.at(950, 120, "Qat}Pays")
    for index, (runners, amount) in enumerate(entries):
        band, row = divmod(index, 6)
        y = 200 + row * 40
        base = (140, 1100)[band]
        for leg, runner in enumerate(runners):
            canvas.at(base + leg * 140, y, f"{runner}-" if leg < len(runners) - 1 else str(runner))
        canvas.at((860, 1820)[band], y, str(amount))
    canvas.at(20, 470, "Total")
    canvas.at(380, 470, "$" + money_text(total))
    if carry:
        canvas.at(980, 470, "Carryin")
        canvas.at(1420, 470, "$" + money_text(carry))
    return canvas.payload()


def feature_page(meeting: Meeting, now: float, code: str) -> bytes:
    if code == "QAT":
        return qat_pays_page(meeting, now)
    pool = POOLS[code]
    entries = meeting.feature_entries(code)
    total = meeting.displayed_total(code)
    carry = meeting.carry_ins.get(code, 0)
    while True:
        canvas = Canvas()
        live_header(canvas, meeting, now)
        canvas.at(1000, 110)
        canvas.raw("31\x0c08+0", f"671{pool.feature_title}}}lowest}}probables", "671\x0c08+0", "30", "81")
        placed = []
        for index, (runners, amount) in enumerate(entries):
            band, row = divmod(index, 8)
            y = 160 + row * 40
            base = (260, 1120)[band]
            for leg, runner in enumerate(runners):
                if leg:
                    canvas.at(base + leg * 140 - 100, y, "-")
                canvas.at(base + leg * 140, y, str(runner))
            placed.append(((960, 1820)[band], y, amount))
        canvas.raw("\x0c08+0", "661", "81")
        for x, y, amount in placed:
            canvas.at(x, y, f"{amount:>8}  ")
        canvas.raw("80", "31")
        if carry:
            # Layout observed on pages carrying a jackpot: label/value pairs
            # far enough apart that each amount follows its own label.
            canvas.at(20, 480, "Total")
            canvas.at(380, 480, "$" + money_text(total))
            canvas.at(980, 480, "Carryin")
            canvas.at(1420, 480, "$" + money_text(carry))
        else:
            # Live REcom layout: the amount shares the coordinate token.
            canvas.at(600, 480, "\x0c09+0")
            canvas.raw("671Total}}", "661")
            canvas.at(1400, 480, money_text(total).replace(",", "") + "}$")
        canvas.raw("30", "80")
        payload = canvas.payload()
        if len(payload) <= MAX_PAYLOAD or not entries:
            return payload
        entries = entries[:-1]


def pools_page(meeting: Meeting, now: float) -> bytes:
    canvas = Canvas()
    live_header(canvas, meeting, now)
    canvas.at(260, 120, "Pool}Total")
    canvas.at(1800, 120, "Carryin")
    # (label, total, carry-in); Pick pools opening on this race follow, as
    # live ("PICK-3" under "DOUBLE" on Toowoomba race 1, 26/9).
    rows = [
        (POOLS_PAGE_LABELS.get(code, code), meeting.displayed_total(code), meeting.carry_ins.get(code, 0))
        for code in POOLS if meeting.pools_enabled[code]
    ] + [
        (PICK_POOLS[code].pools_label, meeting.pick_total(code, first), 0)
        for code, first in meeting.picks_opening()
    ]
    step = 40 if len(rows) <= 7 else 30
    for index, (label, total, carry) in enumerate(rows):
        y = 180 + index * step if step == 40 else 170 + index * step
        canvas.at(20, y, label)
        canvas.at(1260, y)
        canvas.raw("661" + money_text(total).replace(",", ""))
        canvas.at(1800, y)
        canvas.raw("661" + money_text(carry).replace(",", ""))
    return canvas.payload()


def result_header(canvas: Canvas, meeting: Meeting) -> None:
    canvas.at(350, 66)
    canvas.raw("671" + vgs_text(meeting.venue), "30")
    canvas.at(650, 65)
    canvas.raw("671\x0c09+0Race}", f"661\x0c10+0{meeting.race}\x0c10+1", "671")
    canvas.at(1200, 65, "Official")
    canvas.at(110, 110, "\x0c09+0")
    canvas.raw("671Results", "81")
    canvas.at(900, 110, "Win")
    canvas.raw("80", "81")
    canvas.at(1350, 110, "Pla")
    canvas.raw("80", "661", "31")


def dividend_amount_text(row: dict[str, Any]) -> str:
    status = row.get("status", "OFFICIAL")
    if status == "REFUNDED":
        return "Refunded"
    if status == "NO_PRICE":
        return "No}Price"
    amount = row.get("amount")
    return money_text(int(amount)) if isinstance(amount, (int, float)) else "0.00"


def result_label(code: str) -> str:
    return PICK_POOLS[code].result_label if code in PICK_POOLS else POOLS[code].result_label


def result_page_lines(meeting: Meeting) -> list[list[tuple[str, int, Any]]]:
    """The declared result's rows below the placings, split into REcom pages."""
    result = meeting.result or {}
    lines: list[tuple[str, int, Any]] = []
    for row in result.get("dividends", []):
        if row["code"] in {"WIN", "PLA"}:
            continue
        # Pick 4 takes two lines: "Pick-4" + selection, "4 Out Of 4" + dividend.
        pick4 = row["code"] == "PK4" and row.get("status") != "CARRYOVER"
        lines.append(("pick4" if pick4 else "dividend", 72 if pick4 else 36, row))
    if result.get("scratched"):
        lines.append(("refunds", 23, ", ".join(str(runner) for runner in result["scratched"])))
    pages: list[list[tuple[str, int, Any]]] = [[]]
    y = 263
    for line in lines:
        # Keep a two-line Pick 4 clear of the "End" footer at y=440.
        if y > 420 or (line[1] > 36 and y + line[1] - 36 > 420):
            pages.append([])
            y = 263
        pages[-1].append(line)
        y += line[1]
    return pages


def result_parts(meeting: Meeting) -> list[bytes]:
    """Split the declared result into REcom pages of at most five rows."""
    result = meeting.result or {}
    rows = result.get("dividends", [])
    order = result.get("order", [])
    no_race = bool(result.get("no_race"))
    wins = {row["combination"]: row for row in rows if row["code"] == "WIN"}
    places = {row["combination"]: row for row in rows if row["code"] == "PLA"}
    pages = result_page_lines(meeting)

    payloads = []
    for number, page_lines in enumerate(pages, start=1):
        canvas = Canvas()
        result_header(canvas, meeting)
        if no_race:
            canvas.at(500, 140, "NO}RACE")
        else:
            for position, runner in enumerate(order[:3]):
                y = 140 + position * 36
                canvas.raw("31")
                canvas.at(240, y, f"\x0c09+0{runner}")
                canvas.raw("30")
                win = wins.get(str(runner))
                if position == 0 and win:
                    canvas.at(900, y)
                    canvas.raw("81" + dividend_amount_text(win).rjust(8), "80")
                place = places.get(str(runner))
                if place:
                    canvas.at(1350, y)
                    canvas.raw("81" + dividend_amount_text(place).rjust(6), "80")
        y = 263
        for kind, height, value in page_lines:
            if kind == "pick4":
                # Live layout (Belmont race 5, 26/9), including REcom's "6E2"
                # prefix on the dividend.
                canvas.at(150, y, "\x0c09+0")
                canvas.raw("672Pick-4")
                canvas.at(670, y, str(value["combination"]))
                canvas.at(150, y + 36, "4}Out}Of}4")
                canvas.at(1775, y + 36)
                canvas.raw("81", "6E2" + dividend_amount_text(value).rjust(10), "80")
            elif kind == "dividend":
                label = result_label(value["code"])
                if value.get("status") == "CARRYOVER":
                    # Live layout: pool name and "Carryover" share one label
                    # at x=150, followed by the carried amount.
                    canvas.at(150, y, "\x0c09+0")
                    canvas.raw(f"661{label}}}Carryover")
                    canvas.at(1775, y)
                    canvas.raw("81" + money_text(int(value.get("amount") or 0)).rjust(14), "80")
                else:
                    canvas.raw("661")
                    canvas.at(350, y)
                    canvas.raw(f"81${meeting.stakes.get(value['code'], PICK_STAKE)}", "80")
                    canvas.at(400, y, label)
                    canvas.at(670, y, str(value["combination"]))
                    canvas.at(1775, y)
                    canvas.raw("81" + dividend_amount_text(value).rjust(12), "80 \x0c09+0")
            else:
                canvas.at(150, y, "\x0c08+0")
                canvas.raw("671Refunds")
                canvas.at(650, y)
                canvas.raw("661" + vgs_text(value))
            y += height
        canvas.raw("31")
        canvas.at(960, 440, "\x0c08+2")
        canvas.raw("671End" if number == len(pages) else "671-}}More}}to}}Come}}-", "30")
        payloads.append(canvas.payload())
    return payloads


# ----- SDL probables --------------------------------------------------------

def sdl_amount(cents: int | None, width: int) -> str:
    """An SDL amount field; dots mean no value."""
    return "." * width if cents is None else f"{int(cents):0{width}d}"


def sdl_probables(meeting: Meeting) -> list[tuple[str, str]]:
    """SP (Win/Place) and PB (Exacta, Forecast, QPS grid) messages, in cents
    per stake, as SDL sends probables. The display shows them for an SDL-fed
    venue such as HK Direct (RSTC HK ESI), whose REcom sends only results."""
    status = "O" if meeting.phase == "betting" else "C"
    runners = sorted(meeting.strengths)
    scratched = meeting.scratched
    messages: list[tuple[str, str]] = []

    def cents(value: int | None) -> int | None:
        return None if value is None else value * 100

    def wps(code: str, pool: str, values: dict[int, int], pair: bool) -> str:
        on = meeting.pools_enabled.get(pool)
        encoded = [code, status, sdl_amount(meeting.stakes[pool] * 100, 7), f"{len(runners):02d}"]
        for runner in runners:
            value = None if runner in scratched or not on else cents(values.get(runner))
            encoded.append(f"{runner:02d}")
            encoded += [sdl_amount(value, 10)] * (2 if pair else 1)
        encoded.append(sdl_amount(meeting.pool_totals.get(pool, 0) if on else 0, 10))
        return "".join(encoded)

    if meeting.pools_enabled.get("WIN") or meeting.pools_enabled.get("PLA"):
        # No SHOW pool: its ten-byte unavailable total, as on the AUS feed.
        messages.append(("SP", wps("WIN", "WIN", meeting.win_values(), False)
                         + wps("PLC", "PLA", meeting.place_values(), True) + sdl_amount(None, 10)))

    chances = meeting.probabilities()
    for pool, code in (("TFC", "EX"), ("FCT", "QU"), ("QPS", "OMN")):
        if not meeting.pools_enabled.get(pool):
            continue
        stake = meeting.stakes[pool]

        def value(first: int, second: int) -> int | None:
            if first in scratched or second in scratched:
                return None
            if pool == "QPS":
                # QPS bets are not tracked per pair: its fair price.
                chance = in_top_chance(chances, (first, second), 3)
                return unit_return(stake, chance, TAKEOUT.get(pool, DEFAULT_TAKEOUT)) * 100
            selection = (first, second) if POOLS[pool].ordered else tuple(sorted((first, second)))
            backed = meeting.units[pool][selection]
            return meeting.bet_return(pool, backed) * 100 if backed else 0

        if pool == "QPS":
            # Unordered grid without the diagonal, as Selangor's QPS: each row
            # holds only the later runners.
            rows = [(runner, [value(runner, other) for other in runners[index + 1:]]) for index, runner in enumerate(runners[:-1])]
        else:
            rows = [(runner, [None if other == runner else value(runner, other) for other in runners]) for runner in runners]
        encoded = [f"{code:<3}", f"{len(rows):02d}", status, "I", sdl_amount(stake * 100, 7)]
        for runner, values in rows:
            encoded += [f"{runner:02d}", f"{len(values):04d}", *(sdl_amount(item, 10) for item in values)]
        encoded.append(sdl_amount(meeting.pool_totals.get(pool, 0), 10))
        messages.append(("PB", "".join(encoded)))
    return messages


# ----- simulator ----------------------------------------------------------

class Simulator:
    def __init__(
        self,
        recom_endpoint: tuple[str, int],
        display_base: str,
        sdl_endpoint: tuple[str, int] | None = None,
    ) -> None:
        self.lock = threading.RLock()
        self.recom_endpoint = recom_endpoint
        self.sdl_endpoint = sdl_endpoint
        self.sdl_status = {"connected": False, "error": None, "frames": 0}
        self.display_base = display_base.rstrip("/")
        # Meetings keyed by id; several may share one GDI (a console venue mix).
        self.meetings = {
            meeting_id: Meeting(meeting_id, gdi, venue, runners, sdl_name, guarantees, airtime)
            for meeting_id, (gdi, venue, runners, sdl_name, guarantees, airtime)
            in enumerate(DEFAULT_MEETINGS, start=1)
        }
        for meeting_id, enabled in DEFAULT_POOLS.items():
            for code in POOLS:
                self.meetings[meeting_id].pools_enabled[code] = code in enabled
        for meeting_id, schedule in DEFAULT_PICKS.items():
            for code, first_legs in schedule.items():
                self.meetings[meeting_id].set_pick_schedule(code, first_legs)
        self.next_meeting_id = len(self.meetings) + 1
        # Per GDI: which of its meetings is on air and since when.
        self.mix_state = {gdi: {"index": 0, "since": time.time(), "meeting_id": None} for gdi in TVS}
        self.log: deque[dict[str, Any]] = deque(maxlen=400)
        self.validation: dict[int, dict[str, dict[str, Any]]] = {meeting_id: {} for meeting_id in self.meetings}
        self._decoded: dict[str, dict[str, Any]] = {}
        self._warned: dict[tuple[Any, ...], float] = {}
        self.displays: dict[int, dict[str, Any]] = {}
        self.sent_pages = 0
        self.send_errors = 0
        self.stop = threading.Event()
        self.socket = self.open_socket()
        self.edge_processes: list[subprocess.Popen] = []

    # ----- transport -------------------------------------------------------
    # The browser build (web/sim_bridge.py) overrides these three methods to
    # hand pages and frames straight to the display server in the same
    # process instead of over UDP/TCP.
    def open_socket(self) -> socket.socket | None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((self.recom_endpoint[0], 0))
        return sock

    def send_datagram(self, packet: bytes) -> None:
        self.socket.sendto(packet, self.recom_endpoint)

    def fetch_display(self, tv: int) -> dict[str, Any]:
        url = f"{self.display_base}/api/display/tv{tv}?t={time.time()}&preview=1"
        with urllib.request.urlopen(url, timeout=2) as response:
            return json.loads(response.read().decode("utf-8"))

    # ----- logging ---------------------------------------------------------
    def note(self, gdi: int | None, text: str, level: str = "info") -> None:
        self.log.appendleft({"at": time.time(), "gdi": gdi, "level": level, "text": text})

    def say(self, meeting: Meeting, text: str, level: str = "info") -> None:
        """Log for one meeting; the venue name tells mixed meetings apart."""
        self.note(meeting.gdi, f"{meeting.venue} · {text}", level)

    def action(self, meeting: Meeting, text: str) -> None:
        meeting.last_action = {"text": f"{meeting.venue} · {text}", "at": time.time()}
        self.say(meeting, text, "action")

    def meetings_on(self, gdi: int) -> list[Meeting]:
        return [meeting for meeting in self.meetings.values() if meeting.gdi == gdi]

    def on_air(self, gdi: int, now: float) -> Meeting | None:
        """The meeting the console currently shows on this GDI.

        A mixed GDI cycles through its (feeding) meetings, holding each for
        its airtime, as the console did with Hk Local Pool and HK Direct.
        """
        candidates = [meeting for meeting in self.meetings_on(gdi) if meeting.sending]
        state = self.mix_state[gdi]
        if not candidates:
            state["meeting_id"] = None
            return None
        current = next((m for m in candidates if m.id == state["meeting_id"]), None)
        if current is None:
            current = candidates[state["index"] % len(candidates)]
            state.update(meeting_id=current.id, since=now)
        elif len(candidates) > 1 and now - state["since"] >= max(1, current.airtime):
            state["index"] = (candidates.index(current) + 1) % len(candidates)
            current = candidates[state["index"]]
            state.update(meeting_id=current.id, since=now)
        return current

    # ----- officiating -----------------------------------------------------
    def open_betting(self, meeting: Meeting, minutes: float | None = None, seconds: float | None = None) -> None:
        now = time.time()
        meeting.phase = "betting"
        meeting.phase_since = now
        if seconds is None:
            seconds = (minutes if minutes is not None else meeting.default_minutes) * 60
        meeting.post_at = now + seconds
        meeting.result = None
        meeting.parts_released = 0
        meeting.cursor = 0
        self.action(meeting, f"Race {meeting.race}: betting open, {math.ceil((meeting.post_at - now) / 60)} min to post")

    def close_betting(self, meeting: Meeting) -> None:
        if meeting.phase != "betting":
            return
        meeting.phase = "running"
        meeting.phase_since = time.time()
        self.action(meeting, f"Race {meeting.race}: betting closed, race running")

    def declare(self, meeting: Meeting, order: list[int], no_race: bool, dividends: list[dict[str, Any]] | None) -> None:
        chances = meeting.probabilities()
        order = [int(runner) for runner in order if int(runner) in chances]
        order = list(dict.fromkeys(order))
        if not no_race and len(order) < 2:
            raise ValueError("Select at least 1st and 2nd.")
        rows = dividends if dividends is not None else meeting.suggested_dividends(order, no_race)
        clean_rows = []
        for row in rows:
            code = str(row.get("code", "")).upper()
            if code not in POOLS and code not in PICK_POOLS:
                continue
            status = str(row.get("status") or "OFFICIAL").upper()
            amount = row.get("amount")
            clean_rows.append({
                "code": code,
                "combination": str(row.get("combination", "")).strip(),
                "amount": int(round(float(amount))) if amount not in (None, "") else None,
                "status": status if status in {"OFFICIAL", "REFUNDED", "NO_PRICE", "CARRYOVER"} else "OFFICIAL",
            })
        amended = meeting.phase in {"results", "finished"}
        # This race is a leg of any Pick pool running over it (an amended
        # result replaces the leg).
        meeting.record_pick_leg(order, no_race)
        meeting.result = {
            "order": order,
            "no_race": no_race,
            "dividends": [] if no_race else clean_rows,
            "scratched": sorted(meeting.scratched),
            "declared_at": time.time(),
        }
        meeting.phase = "results"
        meeting.phase_since = time.time()
        meeting.parts_released = 1
        meeting.next_part_at = time.time() + meeting.part_delay
        meeting.cursor = 0
        parts = len(result_parts(meeting))
        if no_race:
            summary = "NO RACE"
        else:
            summary = "-".join(str(runner) for runner in order[:4])
        verb = "amended" if amended else "declared"
        split = f" in {parts} parts ({meeting.part_delay:g}s apart)" if parts > 1 else ""
        self.action(meeting, f"Race {meeting.race}: official result {verb} {summary}{split}")

    def next_race(self, meeting: Meeting) -> None:
        if meeting.race >= meeting.races_total:
            if meeting.phase != "finished":
                meeting.phase = "finished" if meeting.result else meeting.phase
                meeting.phase_since = time.time()
                self.action(meeting, f"Meeting complete after race {meeting.race}")
            return
        if meeting.result and not meeting.result.get("no_race") and meeting.result.get("order"):
            winner = meeting.result["order"][0]
            meeting.previous_winner = (winner, meeting.probabilities().get(winner, 0.1))
        else:
            meeting.previous_winner = None
        meeting.race += 1
        meeting.new_field()
        seconds = meeting.auto["betting_secs"] if meeting.auto["enabled"] else None
        self.open_betting(meeting, seconds=seconds)

    def apply_meeting(self, meeting: Meeting, body: dict[str, Any]) -> None:
        venue = str(body.get("venue") or meeting.venue).strip()[:40] or meeting.venue
        race = max(1, min(99, int(body.get("race", meeting.race))))
        races_total = max(race, min(99, int(body.get("races_total", meeting.races_total))))
        runners = max(2, min(18, int(body.get("runners", meeting.runner_count))))
        venue_changed = normalize_venue_key(venue) != normalize_venue_key(meeting.venue)
        field_changed = race != meeting.race or runners != meeting.runner_count or venue_changed
        # A restarted or re-set meeting starts its Pick pools afresh.
        restart_picks = race != meeting.race or venue_changed
        # An edited SDL name wins (empty = no SDL feed); a new venue with an
        # untouched SDL name gets a default one.
        sdl_name = body.get("sdl_meet_name")
        if sdl_name is not None and str(sdl_name).strip()[:30] != meeting.sdl_meet_name:
            meeting.sdl_meet_name = str(sdl_name).strip()[:30]
        elif venue_changed:
            meeting.sdl_meet_name = venue.upper()[:30]
        meeting.venue = venue
        meeting.race = race
        meeting.races_total = races_total
        meeting.runner_count = runners
        if field_changed:
            meeting.previous_winner = None
            if restart_picks:
                meeting.picks.clear()
            meeting.new_field()
            self.open_betting(meeting)
            self.say(meeting, f"meeting set to race {race} of {races_total}, {runners} runners", "action")
        else:
            self.say(meeting, f"meeting length set to {races_total} races", "action")

    def update_settings(self, meeting: Meeting, body: dict[str, Any]) -> None:
        if "sending" in body:
            meeting.sending = bool(body["sending"])
            self.action(meeting, "REcom feed resumed" if meeting.sending else "REcom feed stopped (display will go stale)")
        for key in ("drift", "send_pools_page"):
            if key in body:
                setattr(meeting, key, bool(body[key]))
        if "turnover" in body:
            meeting.turnover = max(0.0, min(50.0, float(body["turnover"])))
        if "part_delay" in body:
            meeting.part_delay = max(1.0, min(120.0, float(body["part_delay"])))
        if "default_minutes" in body:
            meeting.default_minutes = max(0, min(99, int(body["default_minutes"])))
        if "money_delay" in body:
            meeting.money_delay = max(0, min(3600, int(body["money_delay"])))
        if "airtime" in body:
            meeting.airtime = max(3, min(3600, int(body["airtime"])))
        if isinstance(body.get("auto"), dict):
            for key in ("betting_secs", "running_secs", "results_secs"):
                if key in body["auto"]:
                    meeting.auto[key] = max(5, min(3600, int(body["auto"][key])))
            if "enabled" in body["auto"]:
                enabled = bool(body["auto"]["enabled"])
                if enabled != meeting.auto["enabled"]:
                    meeting.auto["enabled"] = enabled
                    if enabled and meeting.phase == "betting":
                        meeting.post_at = min(meeting.post_at, time.time() + meeting.auto["betting_secs"])
                    self.action(meeting, "Auto-officiate on" if enabled else "Auto-officiate off")
        for code, first_legs in (body.get("pick_schedule") or {}).items():
            if code in PICK_POOLS:
                if isinstance(first_legs, str):
                    first_legs = [part for part in first_legs.replace(",", " ").split() if part.isdigit()]
                meeting.set_pick_schedule(code, [int(race) for race in first_legs])
                races = meeting.pick_schedule[code]
                legs = PICK_POOLS[code].legs
                self.action(meeting, f"{code} " + (
                    ", ".join(f"legs {race}-{race + legs - 1}" for race in races) if races else "off"
                ))
        for code, enabled in (body.get("pools_enabled") or {}).items():
            if code in POOLS and meeting.pools_enabled[code] != bool(enabled):
                meeting.pools_enabled[code] = bool(enabled)
                self.action(meeting, f"{code} pool {'on' if enabled else 'off'}")
        for field, target in (
            ("pool_totals", meeting.pool_totals),
            ("carry_ins", meeting.carry_ins),
            ("guarantees", meeting.guarantees),
        ):
            for code, value in (body.get(field) or {}).items():
                if code in POOLS and value not in (None, ""):
                    target[code] = max(0, int(round(float(value) * 100)))

    def update_runner(self, meeting: Meeting, body: dict[str, Any]) -> None:
        runner = int(body["runner"])
        if runner not in meeting.strengths:
            raise ValueError("Unknown runner.")
        if "scratched" in body:
            if body["scratched"]:
                if len(meeting.active_runners()) <= 2:
                    raise ValueError("At least two runners must remain.")
                meeting.scratched.add(runner)
                self.action(meeting, f"Race {meeting.race}: runner {runner} scratched")
            else:
                meeting.scratched.discard(runner)
                self.action(meeting, f"Race {meeting.race}: runner {runner} reinstated")
        if body.get("win"):
            meeting.set_win_value(runner, int(body["win"]))

    # ----- periodic work ---------------------------------------------------
    def tick(self, now: float) -> None:
        for meeting in self.meetings.values():
            if meeting.phase == "betting" and now >= meeting.money_at:
                elapsed = max(0.0, now - max(meeting.last_growth, meeting.money_at))
                meeting.place_bets(elapsed)
                if meeting.drift and now - meeting.last_drift >= 4:
                    for runner in meeting.strengths:
                        meeting.strengths[runner] *= random.lognormvariate(0, 0.05)
                    meeting.last_drift = now
            meeting.last_growth = now
            if meeting.phase == "results" and meeting.result:
                total = len(result_parts(meeting))
                if meeting.parts_released < total and now >= meeting.next_part_at:
                    meeting.parts_released += 1
                    meeting.next_part_at = now + meeting.part_delay
                    final = " (final part: End)" if meeting.parts_released == total else ""
                    self.say(meeting, f"Race {meeting.race}: result part {meeting.parts_released}/{total} released{final}")
            if not meeting.auto["enabled"]:
                continue
            in_phase = now - meeting.phase_since
            if meeting.phase == "betting" and now >= meeting.post_at:
                self.close_betting(meeting)
            elif meeting.phase == "running" and in_phase >= meeting.auto["running_secs"]:
                self.declare(meeting, meeting.weighted_finish(), False, None)
            elif (
                meeting.phase == "results"
                and meeting.parts_released >= len(result_parts(meeting))
                and in_phase >= meeting.auto["results_secs"]
            ):
                self.next_race(meeting)

    def page_kinds(self, meeting: Meeting) -> list[str]:
        if meeting.phase in {"results", "finished"} and meeting.result:
            return [f"result:{index}" for index in range(max(1, meeting.parts_released))]
        # Like REcom, a pool's probable page is only sent once the pool holds
        # money; until then the Odds page (with zero totals) goes out alone.
        kinds = []
        if meeting.pools_enabled["WIN"] and meeting.has_money("WIN"):
            kinds.append("win")
        if meeting.pools_enabled["PLA"] and meeting.has_money("PLA"):
            kinds.append("place")
        if meeting.pools_enabled["WIN"] or meeting.pools_enabled["PLA"]:
            kinds.append("odds")
        kinds += [
            f"feature:{code}"
            for code, pool in POOLS.items()
            if pool.feature_title and meeting.pools_enabled[code] and meeting.has_money(code)
        ]
        if meeting.send_pools_page and (
            any(meeting.has_money(code) for code in POOLS)
            or any(meeting.pick_total(code, first) for code, first in meeting.picks_opening())
        ):
            kinds.append("pools")
        return kinds

    def build_page(self, meeting: Meeting, kind: str, now: float) -> bytes:
        if kind == "win":
            return probable_page(meeting, now, place=False)
        if kind == "place":
            return probable_page(meeting, now, place=True)
        if kind == "pools":
            return pools_page(meeting, now)
        if kind == "odds":
            return odds_page(meeting, now)
        if kind.startswith("feature:"):
            return feature_page(meeting, now, kind.split(":", 1)[1])
        parts = result_parts(meeting)
        return parts[min(int(kind.split(":", 1)[1]), len(parts) - 1)]

    def validate(self, meeting: Meeting, kind: str, payload: bytes) -> None:
        """Run the production decoder on every distinct page that is sent."""
        digest = hashlib.sha1(payload).hexdigest()
        cached = self._decoded.get(digest)
        if cached is None:
            decoded = decode_page(payload, meeting.gdi)
            expected = "results" if kind.startswith("result:") else kind.split(":", 1)[0]
            expected = "feature" if expected == "feature" else expected
            problems = []
            if decoded["page_type"] != expected:
                problems.append(f"decoded as {decoded['page_type']}")
            if normalize_venue_key(decoded["venue"]) != normalize_venue_key(meeting.venue):
                problems.append(f"venue read as {decoded['venue']!r}")
            if decoded["race_number"] != meeting.race:
                problems.append(f"race read as {decoded['race_number']}")
            summary = ""
            if decoded.get("live_page"):
                live = decoded["live_page"]
                summary = f"{len(live.get('entries', []))} entries"
                # The Odds page legitimately carries only zeros before money.
                if not live.get("entries") and kind != "odds":
                    problems.append("no entries decoded")
                if kind.startswith("feature:"):
                    code = kind.split(":", 1)[1]
                    expected_total = meeting.displayed_total(code)
                    if live.get("pool_total") not in (None, expected_total):
                        problems.append(
                            f"footer total RM{money_text(expected_total)} decoded as RM{money_text(live['pool_total'])}"
                        )
            elif decoded.get("result_page"):
                result = decoded["result_page"]
                finish = len(result["finish"]["positions"])
                prices = len(result["prices"])
                summary = f"{finish} placings, {prices} prices, {'More to Come' if result['more_to_come'] else 'End'}"
                # Every Pick dividend or carryover on this part must decode,
                # with the amount that was sent.
                pages = result_page_lines(meeting)
                part = pages[min(int(kind.split(":", 1)[1]), len(pages) - 1)] if kind.startswith("result:") else []
                decoded_picks = collections.Counter(
                    (price["pool_code"], price.get("carryout") if price.get("status") == "CARRYOVER" else price.get("amount"))
                    for price in result["prices"] if price["pool_code"] in PICK_POOLS
                )
                sent_picks = collections.Counter(
                    (row["code"], row.get("amount"))
                    for _line, _height, row in part
                    if isinstance(row, dict) and row.get("code") in PICK_POOLS
                )
                if decoded_picks != sent_picks:
                    problems.append(f"Pick dividends sent {dict(sent_picks)} decoded as {dict(decoded_picks)}")
            if decoded.get("minutes_to_race") is not None:
                summary += f", {decoded['minutes_to_race']} min"
            cached = {"ok": not problems, "summary": summary, "problems": problems}
            if len(self._decoded) > 2000:
                self._decoded.clear()
            self._decoded[digest] = cached
            # Pool totals change every second, so report each kind of problem
            # at most once a minute per page rather than on every new value.
            warn_key = (meeting.id, kind, tuple(problem.split(" ", 2)[0] for problem in problems))
            if problems and time.time() - self._warned.get(warn_key, 0) > 60:
                self._warned[warn_key] = time.time()
                self.say(meeting, f"Decoder check on {kind}: {'; '.join(problems)}", "warn")
        self.validation.setdefault(meeting.id, {})[kind] = {**cached, "at": time.time()}

    def build_batch(self) -> list[tuple[int, bytes]]:
        """Advance the meetings and build the next page for each GDI."""
        batch: list[tuple[int, bytes]] = []
        with self.lock:
            now = time.time()
            self.tick(now)
            for gdi in TVS:
                # Only the venue the console has on air reaches this GDI;
                # mixed venues keep racing in the background meanwhile.
                meeting = self.on_air(gdi, now)
                if meeting is None:
                    continue
                kinds = self.page_kinds(meeting)
                if not kinds:
                    continue
                kind = kinds[meeting.cursor % len(kinds)]
                meeting.cursor += 1
                try:
                    payload = self.build_page(meeting, kind, now)
                    self.validate(meeting, kind, payload)
                    batch.extend((meeting.gdi, packet) for packet in datagrams(meeting.gdi, payload))
                except Exception as exc:  # keep the feed alive; report the page
                    self.send_errors += 1
                    self.say(meeting, f"Could not build {kind}: {exc}", "warn")
        return batch

    def send_batch(self, batch: list[tuple[int, bytes]], gap: float = 0.004) -> None:
        for _gdi, packet in batch:
            try:
                self.send_datagram(packet)
            except OSError as exc:
                self.send_errors += 1
                self.note(None, f"UDP send failed: {exc}", "warn")
                break
            if gap:
                time.sleep(gap)
        self.sent_pages += len({gdi for gdi, _ in batch})

    def broadcast_loop(self, interval: float) -> None:
        while not self.stop.is_set():
            self.send_batch(self.build_batch())
            self.stop.wait(interval)

    def sdl_frames(self, meeting: Meeting) -> list[bytes]:
        """RI/BI/PT frames: race identity plus the actual (raw) pool totals."""
        now = datetime.now()
        post = datetime.fromtimestamp(meeting.post_at)
        betting = meeting.phase == "betting"
        race_info = (
            f"{now:%m%d%Y}{now:%H%M%S}{post:%H%M%S}"
            f"{'TURF':<5}{'GOOD':<6}{'OPEN' if betting else 'CLOSED':<8}"
        )
        statuses = "".join(
            "C" if race < meeting.race or (race == meeting.race and not betting) else "O"
            for race in range(1, meeting.races_total + 1)
        )
        pools = [
            (pool.sdl_code, meeting.pool_totals.get(code, 0))
            for code, pool in POOLS.items()
            if meeting.pools_enabled[code]
        ] + [
            # SDL sends a Pick pool's total under its first leg (26/9:
            # Toowoomba P03 on races 1 and 4, P04 on race 3).
            (PICK_POOLS[code].sdl_code, meeting.pick_total(code, first))
            for code, first in meeting.picks_opening()
        ]
        totals = f"{len(pools):02d}" + "".join(
            f"{sdl_code:<3}{'O' if betting else 'C'}{amount:012d} " for sdl_code, amount in pools
        )
        # Each meeting its own SDL meeting number, as live (Belmont 0091):
        # the display tells SDL meetings apart by it, so shared numbers would
        # merge every venue's pools into one meeting.
        header = {"meet_name": meeting.sdl_meet_name, "meet_number": f"{meeting.id:05d}", "race_number": meeting.race}
        return [
            build_frame("RI", race_info, **header),
            build_frame("BI", f"{meeting.races_total:02d}{statuses}", **header),
            build_frame("PT", totals, **header),
            *(build_frame(kind, data, **header) for kind, data in sdl_probables(meeting)),
        ]

    def sdl_batch(self) -> list[bytes]:
        with self.lock:
            return [
                frame
                for meeting in self.meetings.values()
                # SDL is independent of the console mix, but a venue
                # without an SDL name (HK Direct) has no feed here.
                if meeting.sending and meeting.sdl_meet_name
                for frame in self.sdl_frames(meeting)
            ]

    def sdl_loop(self, interval: float = 2.0) -> None:
        """Feed the server's SDL listener so guaranteed pools show the actual."""
        host, port = self.sdl_endpoint
        connection: socket.socket | None = None
        while not self.stop.is_set():
            if connection is None:
                try:
                    connection = socket.create_connection((host, port), timeout=3)
                    with self.lock:
                        self.sdl_status.update(connected=True, error=None)
                        self.note(None, f"SDL connected to {host}:{port}")
                except OSError as exc:
                    with self.lock:
                        if self.sdl_status["connected"] or self.sdl_status["error"] is None:
                            self.note(None, f"SDL listener {host}:{port} unavailable: {exc}", "warn")
                        self.sdl_status.update(connected=False, error=str(exc))
                    self.stop.wait(2)
                    continue
            frames = self.sdl_batch()
            try:
                for frame in frames:
                    connection.sendall(frame)
                with self.lock:
                    self.sdl_status["frames"] += len(frames)
            except OSError as exc:
                connection.close()
                connection = None
                with self.lock:
                    self.sdl_status.update(connected=False, error=str(exc))
                    self.note(None, f"SDL connection lost: {exc}", "warn")
                continue
            self.stop.wait(interval)
        if connection:
            connection.close()

    def readback_once(self) -> None:
        """Read what the display server publishes for each TV, once."""
        for gdi in DISPLAY_TVS:
            try:
                payload = self.fetch_display(gdi)
                pages = payload.get("pages") or []
                view = {
                    "ok": True,
                    "venue": payload.get("assigned_venue"),
                    "race": payload.get("current_race"),
                    "mode": payload.get("end_of_meeting_mode"),
                    "stale": bool(payload.get("stale")),
                    "loading": bool(payload.get("loading")),
                    "coverage": payload.get("cache_coverage") or [],
                    "page_titles": [page.get("title") or page.get("type") for page in pages],
                    # Guaranteed pools the TV shows with an SDL actual in brackets.
                    "brackets": [
                        f"{page.get('title')}: RM {page['pool_total'] // 100:,} ({page['actual_pool_total'] // 100:,})"
                        for page in pages
                        if isinstance(page.get("actual_pool_total"), int) and isinstance(page.get("pool_total"), int)
                    ] + [
                        f"Pool Totals {entry.get('pool_label')}: RM {entry['amount'] // 100:,} ({entry['actual_amount'] // 100:,})"
                        for page in pages if page.get("type") == "pools"
                        for entry in page.get("entries", [])
                        if isinstance(entry.get("actual_amount"), int)
                    ],
                    "carry_ins": [
                        f"{page.get('title')}: RM {page['carry_in'] // 100:,}"
                        for page in pages
                        if isinstance(page.get("carry_in"), int) and page["carry_in"] > 0
                    ],
                    "minutes_to_race": payload.get("minutes_to_race"),
                    "mix_mode": payload.get("mix_mode"),
                    "mix_venues": payload.get("mix_venues") or [],
                    "at": time.time(),
                }
            except Exception as exc:
                view = {"ok": False, "error": str(exc), "at": time.time()}
            with self.lock:
                previous = self.displays.get(gdi)
                self.displays[gdi] = view
                self._report_transition(gdi, previous, view)

    def readback_loop(self) -> None:
        """Follow what the display server publishes for each TV."""
        while not self.stop.is_set():
            self.readback_once()
            self.stop.wait(1.0)

    def _report_transition(self, tv: int, previous: dict[str, Any] | None, view: dict[str, Any]) -> None:
        def key(item: dict[str, Any] | None) -> tuple[Any, ...] | None:
            if not item or not item.get("ok"):
                return None
            return (item.get("venue"), item.get("race"), item.get("mode"), item.get("stale"),
                    bool(item.get("loading")), item.get("mix_mode"))

        if key(previous) == key(view):
            return
        if not view.get("ok"):
            if (previous is None or previous.get("ok")) and tv == DISPLAY_TVS[0]:
                self.note(None, f"Display server unreachable: {view.get('error')}", "warn")
            return
        # TV n, n+3 and n+6 all belong to GDI n.
        gdi = (tv - 1) % 3 + 1
        # Time the change against the latest action on any venue of this TV
        # (or the console switching the GDI to another mixed venue).
        actions = [m.last_action for m in self.meetings_on(gdi) if m.last_action]
        switch = self.mix_state.get(gdi, {})
        if len(self.meetings_on(gdi)) > 1 and switch.get("meeting_id") in self.meetings:
            actions.append({
                "text": f"console switched GDI {gdi} to {self.meetings[switch['meeting_id']].venue}",
                "at": switch["since"],
            })
        latest = max(actions, key=lambda item: float(item["at"]), default=None)
        latency = ""
        if latest:
            delta = time.time() - float(latest["at"])
            if delta < 120:
                latency = f" ({delta:.1f}s after “{latest['text']}”)"
        mode = view.get("mode")
        state = "STALE" if view.get("stale") else ("results" if mode == "results" else "odds rotation")
        if view.get("loading"):
            state = "waiting for pages"
        if view.get("mix_mode") == "cycle":
            state = f"cycling {' + '.join(view.get('mix_venues') or [])}"
        pages = ", ".join(str(title) for title in view.get("page_titles", [])[:6])
        self.note(
            gdi if gdi in TVS else None,
            f"TV{tv} now shows {view.get('venue') or '—'} race {view.get('race') or '—'}: {state}"
            + (f" [{pages}]" if pages else "")
            + latency,
            "display",
        )

    # ----- TV windows ------------------------------------------------------
    def find_edge(self) -> str | None:
        for candidate in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("LocalAppData", "")) / "Microsoft/Edge/Application/msedge.exe",
        ):
            if candidate.is_file():
                return str(candidate)
        return None

    def open_windows(self, layout: str = "public") -> str:
        self.close_windows(quiet=True)
        # "public" opens TV7-TV9, what the VGS monitors send to the public;
        # "individual" opens TV1-TV6, one venue each; "split" opens TV1-TV6 in
        # one window.
        numbers = INDIVIDUAL_TVS if layout == "individual" else PUBLIC_TVS
        urls = [f"{self.display_base}/display/tv{number}" for number in numbers]
        if layout == "split":
            numbers = ()
            urls = [f"{self.display_base}/display/all"]
        edge = self.find_edge()
        if not edge:
            for url in urls:
                webbrowser.open(url)
            return "Microsoft Edge not found; opened the displays in the default browser."
        try:
            import ctypes
            screen_w = ctypes.windll.user32.GetSystemMetrics(0)
            screen_h = ctypes.windll.user32.GetSystemMetrics(1)
        except Exception:
            screen_w, screen_h = 1920, 1080
        if layout == "split":
            # Three columns (GDI 1-3) of two 4:3 screens: about 2:1.
            width = min(1600, screen_w)
            height = min(width // 2, screen_h - 60)
            positions = [(max(0, (screen_w - width) // 2), 0)]
        else:
            # One window per GDI across; the individual TVs in two rows, each
            # GDI's mixed venue (TV4-TV6) under its main venue (TV1-TV3).
            columns = 3
            rows = math.ceil(len(urls) / columns)
            width = min(800, screen_w // columns)
            height = width * 3 // 4
            top = max(0, screen_h - rows * height - 60)
            positions = [(column * width, top + row * height)
                         for row, column in (divmod(index, columns) for index in range(len(urls)))]
        for index, (url, (x, y)) in enumerate(zip(urls, positions)):
            profile = EDGE_PROFILES / ("split" if layout == "split" else f"tv{numbers[index]}")
            profile.mkdir(parents=True, exist_ok=True)
            self.edge_processes.append(subprocess.Popen([
                edge,
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--disable-session-crashed-bubble",
                f"--window-position={x},{y}",
                f"--window-size={width},{height}",
                f"--app={url}",
            ]))
        self.note(None, f"Opened {len(urls)} display window(s) at {width}x{height}", "action")
        return "ok"

    def close_windows(self, quiet: bool = False) -> None:
        for process in self.edge_processes:
            try:
                process.terminate()
            except OSError:
                pass
        self.edge_processes.clear()
        if EDGE_PROFILES.exists():
            script = (
                "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
                f"Where-Object {{ $_.CommandLine -and $_.CommandLine.IndexOf('{str(EDGE_PROFILES).replace(chr(39), chr(39) * 2)}', "
                "[StringComparison]::OrdinalIgnoreCase) -ge 0 } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        if not quiet:
            self.note(None, "Closed the display windows", "action")

    # ----- API -------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        with self.lock:
            now = time.time()
            return {
                "server_time": now,
                "display_base": self.display_base,
                # The panel builds TV addresses from the host it was opened
                # on, so the previews also work from another device.
                "display_port": urllib.parse.urlsplit(self.display_base).port,
                "recom_endpoint": f"{self.recom_endpoint[0]}:{self.recom_endpoint[1]}",
                "sdl_endpoint": f"{self.sdl_endpoint[0]}:{self.sdl_endpoint[1]}" if self.sdl_endpoint else None,
                "sdl": dict(self.sdl_status),
                "sent_pages": self.sent_pages,
                "send_errors": self.send_errors,
                "meetings": [
                    {
                        **meeting.snapshot(now),
                        "on_air": self.mix_state[meeting.gdi]["meeting_id"] == meeting.id,
                        "mix_size": len(self.meetings_on(meeting.gdi)),
                        "on_air_since": self.mix_state[meeting.gdi]["since"],
                    }
                    for meeting in sorted(self.meetings.values(), key=lambda m: (m.gdi, m.id))
                ],
                "validation": {str(meeting_id): value for meeting_id, value in self.validation.items()},
                "displays": {str(gdi): value for gdi, value in self.displays.items()},
                "log": list(self.log)[:150],
                "pool_labels": {
                    **{code: pool.result_label for code, pool in POOLS.items()},
                    **{code: pool.result_label for code, pool in PICK_POOLS.items()},
                },
            }

    def handle(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        parts = [part for part in path.split("/") if part]
        if parts[:2] == ["api", "windows"] and len(parts) == 3:
            if parts[2] == "open":
                return {"message": self.open_windows(str(body.get("layout") or "public"))}
            if parts[2] == "close":
                self.close_windows()
                return {"message": "closed"}
        if len(parts) == 4 and parts[:2] == ["api", "tv"] and parts[3] == "add_venue":
            # Mix another venue onto this GDI, as the console can.
            gdi = int(parts[2])
            if gdi not in TVS:
                raise LookupError(path)
            with self.lock:
                venue = str(body.get("venue") or f"Venue {self.next_meeting_id}").strip()[:40]
                meeting = Meeting(self.next_meeting_id, gdi, venue, int(body.get("runners") or 10), airtime=10)
                self.meetings[meeting.id] = meeting
                self.validation[meeting.id] = {}
                self.next_meeting_id += 1
                self.action(meeting, f"added to TV{gdi}; the console now mixes {len(self.meetings_on(gdi))} venues")
            return {"ok": True, "id": meeting.id}
        if len(parts) != 4 or parts[:2] != ["api", "meeting"]:
            raise LookupError(path)
        meeting_id = int(parts[2])
        action = parts[3]
        with self.lock:
            meeting = self.meetings.get(meeting_id)
            if not meeting:
                raise LookupError(path)
            if action == "remove":
                if len(self.meetings_on(meeting.gdi)) < 2:
                    raise ValueError("Each TV keeps at least one venue.")
                self.meetings.pop(meeting.id)
                self.validation.pop(meeting.id, None)
                self.note(meeting.gdi, f"{meeting.venue} · removed from TV{meeting.gdi}", "action")
                return {"ok": True}
            if action == "apply":
                self.apply_meeting(meeting, body)
            elif action == "settings":
                self.update_settings(meeting, body)
            elif action == "runner":
                self.update_runner(meeting, body)
            elif action == "randomise":
                meeting.strengths = {runner: random.lognormvariate(0, 0.75) for runner in meeting.strengths}
                self.action(meeting, f"Race {meeting.race}: odds reshuffled")
            elif action == "open_betting":
                self.open_betting(meeting, minutes=float(body.get("minutes", meeting.default_minutes)))
            elif action == "countdown":
                if meeting.phase == "betting":
                    if "minutes" in body:
                        meeting.post_at = time.time() + float(body["minutes"]) * 60
                    else:
                        meeting.post_at = max(time.time(), meeting.post_at + float(body.get("delta_minutes", 0)) * 60)
                    self.action(meeting, f"Race {meeting.race}: {meeting.minutes_to_race(time.time())} min to post")
            elif action == "close_betting":
                self.close_betting(meeting)
            elif action == "suggest_result":
                order = [int(runner) for runner in body.get("order") or [] if str(runner).strip()]
                if body.get("random"):
                    order = meeting.weighted_finish()
                return {
                    "order": order,
                    "dividends": meeting.suggested_dividends(order, bool(body.get("no_race"))),
                }
            elif action == "declare":
                self.declare(
                    meeting,
                    [int(runner) for runner in body.get("order") or [] if str(runner).strip()],
                    bool(body.get("no_race")),
                    body.get("dividends"),
                )
            elif action == "next_race":
                self.next_race(meeting)
            else:
                raise LookupError(path)
        return {"ok": True}


def make_handler(simulator: Simulator) -> type[BaseHTTPRequestHandler]:
    panel = TOOL_ROOT / "panel.html"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def send_json(self, value: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
            data = json.dumps(value).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in {"/", "/index.html"}:
                data = panel.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == "/api/state":
                self.send_json(simulator.state())
            else:
                self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                self.send_json(simulator.handle(self.path.split("?", 1)[0], body))
            except LookupError:
                self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            except (ValueError, TypeError, KeyError) as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive REcom race-officiating simulator")
    parser.add_argument("--recom-host", default="127.0.0.1")
    parser.add_argument("--recom-port", type=int, default=11246)
    parser.add_argument("--sdl-port", type=int, default=17012, help="display server SDL listener; 0 disables")
    parser.add_argument("--display-url", default="http://127.0.0.1:18020")
    parser.add_argument("--panel-port", type=int, default=18021)
    parser.add_argument("--panel-host", default="127.0.0.1", help="0.0.0.0 lets other devices open the panel")
    parser.add_argument("--interval", type=float, default=0.6, help="seconds between pages per GDI")
    parser.add_argument("--open-windows", action="store_true", help="open the public TV windows (TV7-TV9) on start")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    sdl_endpoint = (args.recom_host, args.sdl_port) if args.sdl_port else None
    simulator = Simulator((args.recom_host, args.recom_port), args.display_url, sdl_endpoint)
    simulator.note(None, f"Sending REcom to {args.recom_host}:{args.recom_port}; display server {args.display_url}")
    threads = [
        threading.Thread(target=simulator.broadcast_loop, args=(args.interval,), name="recom-broadcast", daemon=True),
        threading.Thread(target=simulator.readback_loop, name="display-readback", daemon=True),
    ]
    if sdl_endpoint:
        threads.append(threading.Thread(target=simulator.sdl_loop, name="sdl-feed", daemon=True))
    for thread in threads:
        thread.start()
    server = ThreadingHTTPServer((args.panel_host, args.panel_port), make_handler(simulator))
    panel_url = f"http://127.0.0.1:{args.panel_port}/"
    print(f"Race simulator control panel: {panel_url}")
    print("Press Ctrl+C to stop the simulator, its display windows and the isolated server.")
    if args.open_windows:
        simulator.open_windows()
    if not args.no_browser:
        webbrowser.open(panel_url)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nStopping simulator...")
    finally:
        simulator.stop.set()
        server.server_close()
        simulator.close_windows(quiet=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
