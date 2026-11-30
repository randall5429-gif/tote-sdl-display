from __future__ import annotations

import atexit
import copy
import json
import os
import re
import secrets
import subprocess
import threading
import time
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from flask import Flask, abort, g, jsonify, redirect, render_template, request, session, url_for

from performance import metrics, timed

from feed_service import CaptureWriter, FeedService
from recom_service import (
    RESULT_OVERRIDE_SECONDS,
    RESULT_PRIMARY_POOLS,
    RecomCaptureWriter,
    RecomUdpService,
    canonical_pool_code,
    pick_legs,
    result_page_count,
)
from recom_results import EndOfMeetingSequencer, RecomResultArchive
from settings_store import (
    CAPTURE_DAILY_DEFAULT_MB,
    SettingsStore,
    preset_channel_accent,
)
from tote_state import (
    ToteState,
    _pool_total_order_key,
    build_pages,
    collapse_pick_result_rows,
    limit_pick_result_rows,
    select_current_race,
)
from upstream_service import UpstreamService
from hkjc_service import HkjcRunnerService


ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("TOTE_DATA_DIR", str(ROOT / "data"))).expanduser().resolve()
CAPTURES = DATA / "captures"
LAUNCHER_STATUS = DATA / "display-launcher-status.json"
OPEN_DISPLAY_SCRIPT = ROOT / "open_channel_display.ps1"
DISPLAY_SOURCE = os.environ.get("TOTE_DISPLAY_SOURCE", "recom").strip().lower()
if DISPLAY_SOURCE not in {"recom", "upstream"}:
    raise ValueError("TOTE_DISPLAY_SOURCE must be recom or upstream")

settings = SettingsStore(DATA / "settings.json")
settings_data = settings.snapshot()
state = ToteState()
capture = CaptureWriter(
    CAPTURES,
    retention_days=int(settings_data.get("capture_retention_days", 3)),
    max_mb=int(settings_data.get("capture_max_mb", 50)),
    daily_max_mb=int(settings_data.get("capture_daily_max_mb", CAPTURE_DAILY_DEFAULT_MB)),
    buffered=True,
)
# Upstream captures already preserve the source bytes. The rendered receiver
# stays available for diagnostics, but must not write duplicate logs or run
# REcom capture cleanup in upstream mode.
recom_capture = RecomCaptureWriter(
    CAPTURES,
    retention_days=int(settings_data.get("capture_retention_days", 3)),
    max_mb=int(settings_data.get("capture_max_mb", 50)),
    daily_max_mb=int(settings_data.get("capture_daily_max_mb", CAPTURE_DAILY_DEFAULT_MB)),
    buffered=True,
) if DISPLAY_SOURCE == "recom" else None
result_archive = RecomResultArchive(DATA / "recom-result-history.json")
end_of_meeting = EndOfMeetingSequencer(hold_venue_cycles=3)


def _archive_recom_page(page: dict[str, Any]) -> None:
    result_archive.observe(page)


def _assigned_event_ids() -> set[str]:
    # REcom, not the operator panel, decides which venue reaches a TV. Keep
    # detail captures for every currently discovered SDL event so a console
    # venue switch never loses the matching pool data.
    return set(state.event_index().get("events", {}))


feed = FeedService(
    state,
    capture,
    host=os.environ.get("TOTE_TCP_HOST", "0.0.0.0"),
    port=int(os.environ.get("TOTE_TCP_PORT", "7002")),
    assigned_event_ids=_assigned_event_ids,
    mode=os.environ.get("TOTE_SDL_MODE", "listen"),
    remote_host=os.environ.get("TOTE_SDL_REMOTE_HOST", ""),
    remote_port=int(os.environ.get("TOTE_SDL_REMOTE_PORT", "0")),
)
recom_udp = RecomUdpService(
    host=os.environ.get("TOTE_RECOM_UDP_HOST", "0.0.0.0"),
    port=int(os.environ.get("TOTE_RECOM_UDP_PORT", "1236")),
    allowed_ip=os.environ.get("TOTE_RECOM_ALLOWED_IP", "192.0.2.74"),
    stale_seconds=int(settings_data.get("stale_seconds", 60)),
    capture=recom_capture,
    page_callback=_archive_recom_page if DISPLAY_SOURCE == "recom" else None,
)
recom = recom_udp if DISPLAY_SOURCE == "recom" else RecomUdpService(
    host="127.0.0.1", port=int(os.environ.get("TOTE_UPSTREAM_UDP_PORT", "1237")),
    allowed_ip="", stale_seconds=int(settings_data.get("stale_seconds", 60)),
    page_callback=_archive_recom_page,
)
upstream = UpstreamService(
    recom, port=int(os.environ.get("TOTE_UPSTREAM_UDP_PORT", "1237")),
    directories=[
        Path(os.environ.get("TOTE_UPSTREAM_CAPTURE_DIR", str(CAPTURES))),
        ROOT / "tools" / "recom-upstream-capture" / "captures",
    ],
)
_display_lock = threading.RLock()
_frozen_outputs: dict[str, dict[str, Any]] = {}
# Per GDI n: TV n its main venue, TV n+3 its mixed venue, TV n+6 its public
# screen.
# Main venues, one venue each: TV1-TV3 show the venue GDI 1-3 gives most
# airtime.
CHANNEL_GDI = {"tv1": 1, "tv2": 2, "tv3": 3}
# Mixed venues, one venue each: TV4-TV6 show the venue the console mixes in
# beside GDI 1-3's main one (27/9 GDI 2: HK Direct beside Hk Local Pool, on
# TV5), keeping it after the mix ends.
MIX_CHANNEL_GDI = {"tv4": 1, "tv5": 2, "tv6": 3}
# Public screens, sent out to the public: TV7-TV9 show GDI 1-3 as the console
# sends it, a mix as one full cycle per venue in turn (TV7 = TV1 plus TV4, and
# so on).
PUBLIC_CHANNEL_GDI = {"tv7": 1, "tv8": 2, "tv9": 3}
# Launcher monitor outputs: the public screens only.
TV_TARGETS = ("tv7", "tv8", "tv9")
VENUE_ACCENTS_BY_GDI = {
    1: ("#38bdf8", "#c084fc"),  # blue / violet
    2: ("#f05a78", "#22d3ee"),  # rose / cyan
    3: ("#4ade80", "#fb923c"),  # green / orange
}
_venue_accent_history: dict[int, dict[str, str]] = {}

app = Flask(__name__)
hkjc_runners = HkjcRunnerService(enabled=os.environ.get("TOTE_HKJC_ENABLED", "1") != "0")
_hkjc_races: dict[tuple[str, str | None], int] = {}
app.secret_key = settings_data["secret_key"]
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    MAX_CONTENT_LENGTH=1 * 1024 * 1024,
)


def _state_snapshot() -> dict[str, Any]:
    state.prune_events(datetime.now().astimezone().date().isoformat())
    return state.snapshot()


@app.before_request
def _start_request_timing() -> None:
    g.tote_request_started = time.perf_counter()


@app.after_request
def _finish_request_timing(response):
    if request.url_rule and request.path.startswith("/api/"):
        # Rule names, not channel/query values: a bounded number of series.
        metrics.record(f"http:{request.url_rule.rule}", time.perf_counter() - g.tote_request_started)
    return response


def _display_state_snapshot(
    caches: list[dict[str, Any]], sdl_fallback_pool_codes: set[str] | None = None,
) -> dict[str, Any]:
    state.prune_events(datetime.now().astimezone().date().isoformat())

    def select(index):
        selected: dict[str, set[int]] = {}
        for cached in caches:
            assignment = cached.get("assignment", {})
            matched = _event_for_recom(index, assignment.get("venue", ""))
            if matched:
                selected.setdefault(matched["id"], set())
            if sdl_fallback_pool_codes and isinstance(cached.get("race_number"), int):
                fallback = _sdl_fallback_event(index, assignment.get("venue", ""),
                                               assignment.get("meeting_date", ""))
                if fallback:
                    selected.setdefault(fallback["id"], set()).add(cached["race_number"])
            # HK Direct retains its independent SDL pool and its explicit
            # Sha Tin probable-source mapping. It never borrows HK Local.
            name = SDL_SUPPLIED_VENUES.get(str(assignment.get("venue_key", "")))
            own = next((event for event in index.values()
                        if str(event.get("meet_name", "")).strip().upper() == name), None) if name else None
            if not own or str(own.get("performance_date") or "") != str(assignment.get("meeting_date") or ""):
                continue
            race = select_current_race(own)
            source_name = _sdl_probable_source(name)
            source = next((event for event in index.values()
                           if source_name and _normal_venue(event.get("meet_name", "")) == _normal_venue(source_name)
                           and str(event.get("performance_date") or "") == str(own.get("performance_date") or "")), None)
            for event in (own, source):
                if event:
                    full = selected.setdefault(event["id"], set())
                    if isinstance(race, int):
                        full.add(race)
                    results = [(data.get("result_received_at"), int(number))
                               for number, data in event.get("races", {}).items() if data.get("result_received_at")]
                    if results:
                        full.add(max(results)[1])
        return selected

    return state.display_snapshot(select)


def _launcher_status() -> dict[str, Any]:
    fallback = {
        "healthy": False,
        "checked_at": None,
        "browser_path": None,
        "displays": [],
        "mappings": [],
        "warnings": ["Display launcher has not reported yet."],
        "error": None,
    }
    try:
        supplied = json.loads(LAUNCHER_STATUS.read_text(encoding="utf-8"))
        if not isinstance(supplied, dict):
            return fallback
        return {**fallback, **supplied}
    except FileNotFoundError:
        return fallback
    except (OSError, json.JSONDecodeError) as exc:
        return {**fallback, "error": f"Could not read display launcher status: {exc}"}


def _open_channel_on_tv(channel_id: str, target_tv: str) -> dict[str, Any]:
    """Open one fixed REcom channel on a selected physical TV output."""
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    powershell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not powershell.is_file():
        raise RuntimeError("Windows PowerShell was not found.")
    if not OPEN_DISPLAY_SCRIPT.is_file():
        raise RuntimeError("The fullscreen display launcher is missing.")
    port = int(os.environ.get("TOTE_HTTP_PORT", "8010"))
    completed = subprocess.run(
        [
            str(powershell),
            "-NoProfile",
            "-ExecutionPolicy", "Bypass",
            "-File", str(OPEN_DISPLAY_SCRIPT),
            "-BaseUrl", f"http://127.0.0.1:{port}",
            "-ChannelId", channel_id,
            "-TargetTv", target_tv,
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "Unknown launcher error"
        raise RuntimeError(detail.splitlines()[-1])
    output = completed.stdout.strip().splitlines()
    if not output:
        raise RuntimeError("The fullscreen display launcher returned no status.")
    try:
        return json.loads(output[-1])
    except json.JSONDecodeError as exc:
        raise RuntimeError("The fullscreen display launcher returned invalid status.") from exc


def _authenticated() -> bool:
    return bool(session.get("operator"))


def login_required(function: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if not _authenticated():
            if request.path.startswith("/api/"):
                return jsonify({"error": "authentication required"}), 401
            return redirect(url_for("login", next=request.path))
        return function(*args, **kwargs)

    return wrapped


def csrf_required(function: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        supplied = request.headers.get("X-CSRF-Token", "")
        if not supplied or not secrets.compare_digest(supplied, str(session.get("csrf", ""))):
            return jsonify({"error": "invalid CSRF token"}), 403
        return function(*args, **kwargs)

    return wrapped


def _safe_next(value: str) -> str:
    return value if value.startswith("/") and not value.startswith("//") else "/panel"


@app.get("/")
def index():
    return redirect("/panel")


@app.get("/healthz")
def healthz():
    response = jsonify({"ok": True})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/setup", methods=["GET", "POST"])
def setup_password():
    if settings.has_password():
        return redirect("/login")
    if request.remote_addr not in {"127.0.0.1", "::1"}:
        abort(403, "Initial password setup is only available on the server itself.")
    error = ""
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")
        if len(password) < 8:
            error = "Use at least eight characters."
        elif password != confirm:
            error = "Passwords do not match."
        else:
            settings.set_password(password)
            session.clear()
            session["operator"] = True
            session["csrf"] = secrets.token_urlsafe(32)
            return redirect("/panel")
    return render_template("login.html", setup=True, error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    if not settings.has_password():
        return redirect("/setup")
    error = ""
    if request.method == "POST":
        if settings.verify_password(request.form.get("password", "")):
            session.clear()
            session["operator"] = True
            session["csrf"] = secrets.token_urlsafe(32)
            return redirect(_safe_next(request.form.get("next", "/panel")))
        error = "Incorrect password."
    return render_template("login.html", setup=False, error=error, next=request.args.get("next", "/panel"))


@app.post("/logout")
@login_required
@csrf_required
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/panel")
@login_required
def panel():
    assets = [ROOT / "static" / "css" / "panel.css", ROOT / "static" / "js" / "panel.js"]
    asset_version = str(max(path.stat().st_mtime_ns for path in assets))
    return render_template("panel.html", csrf_token=session["csrf"], asset_version=asset_version)


@app.get("/display/all")
def display_all():
    assets = [ROOT / "static" / "css" / "display-all.css"]
    asset_version = str(max(path.stat().st_mtime_ns for path in assets))
    response = app.make_response(render_template("display-all.html", asset_version=asset_version))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/display/hkjc")
def display_hkjc():
    assets = [ROOT / "static" / "css" / "hkjc.css", ROOT / "static" / "js" / "hkjc.js"]
    response = app.make_response(render_template("hkjc.html", asset_version=str(max(path.stat().st_mtime_ns for path in assets))))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/display/hkjc/<pool>")
def display_hkjc_pool(pool):
    if pool not in {"local", "esi"}:
        abort(404)
    assets = [ROOT / "static" / "css" / "display.css", ROOT / "static" / "js" / "display.js"]
    response = app.make_response(render_template("display.html", channel_id=f"hkjc/{pool}",
                                              asset_version=str(max(path.stat().st_mtime_ns for path in assets))))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/display/<channel_id>")
def display(channel_id: str):
    if not settings.channel(channel_id):
        abort(404)
    assets = [ROOT / "static" / "css" / "display.css", ROOT / "static" / "js" / "display.js"]
    asset_version = str(max(path.stat().st_mtime_ns for path in assets))
    response = app.make_response(render_template(
        "display.html",
        channel_id=channel_id,
        asset_version=asset_version,
    ))
    response.headers["Cache-Control"] = "no-store"
    return response


def _public_event(event: dict[str, Any]) -> dict[str, Any]:
    return {
        key: event.get(key)
        for key in (
            "id",
            "meet_name",
            "track_name",
            "performance_date",
            "currency",
            "performance_number",
        )
    }


def _channel_gdi(channel_id: str) -> int | None:
    key = channel_id.lower()
    return CHANNEL_GDI.get(key) or MIX_CHANNEL_GDI.get(key) or PUBLIC_CHANNEL_GDI.get(key)


def _normal_venue(value: str) -> str:
    value = re.sub(r"\([^)]*\)", " ", str(value)).lower()
    compact = re.sub(r"[^a-z0-9]", "", value)
    aliases = {
        "ipoh": "perak",
        "perak": "perak",
        "hklocalpool": "hongkong",
        "hongkonglocalpool": "hongkong",
        "hk": "hongkong",
        "rstchongkong2023": "hongkong",  # Explicit SDL identity of the HK Local pool.
        "rstchkhapval": "hongkong",
        "rstchkshatin": "hongkong",
        "rstchkesi": "621hkdirect",
    }
    return aliases.get(compact, compact)


def _venue_accent(gdi: int, venue: str, fallback: str) -> str:
    """Give each TV two private colours for its rotating venue identities."""
    key = _normal_venue(venue)
    palette = VENUE_ACCENTS_BY_GDI.get(gdi)
    if not key or not palette:
        return fallback
    with _display_lock:
        assignments = _venue_accent_history.setdefault(gdi, {})
        if key not in assignments:
            # The normal console mix uses two venues on each GDI. Should a
            # third appear, reuse the pair deterministically rather than
            # borrowing a colour reserved for another television.
            assignments[key] = palette[len(assignments) % len(palette)]
        return assignments[key]


def _event_for_recom(events: dict[str, dict[str, Any]], venue: str) -> dict[str, Any] | None:
    wanted = _normal_venue(venue)
    if not wanted:
        return None
    if wanted == "hongkong" and DISPLAY_SOURCE == "upstream":
        label = upstream.display_label("Hk Local Pool")
        exact = [event for event in events.values()
                 if str(event.get("meet_name", "")).strip().casefold() == label.casefold()]
        if len(exact) == 1:
            return exact[0]
    scored: list[tuple[int, dict[str, Any]]] = []
    for event in events.values():
        names = {_normal_venue(event.get("track_name", "")), _normal_venue(event.get("meet_name", ""))}
        names.discard("")
        score = 3 if wanted in names else 2 if any(wanted in name or name in wanted for name in names) else 0
        if score:
            scored.append((score, event))
    if not scored:
        return None
    best = max(score for score, _event in scored)
    matches = [event for score, event in scored if score == best]
    return matches[0] if len(matches) == 1 else None


def _recom_fallback_page(control: dict[str, Any], message: str = "") -> dict[str, Any]:
    page_type = control.get("page_type", "unknown")
    title = "Waiting for tote display"
    if page_type == "standby":
        title = "Standby"
    return {
        "id": f"recom:{control.get('gdi')}:{control.get('sequence')}",
        "type": "recom",
        "title": title,
        "race_number": control.get("race_number"),
        "event": {"track_name": control.get("venue") or "REcom", "meet_name": control.get("venue") or "REcom", "currency": "RM"},
        "message": message or ("Waiting for the next race" if page_type == "standby" else "Waiting for tote data"),
    }


def _pool_matches(page: dict[str, Any], control: dict[str, Any], labels: dict[str, str]) -> bool:
    wanted = str(control.get("pool_code", "")).upper()
    actual = str(page.get("pool_code", "")).upper()
    if actual == wanted:
        return True
    visible = re.sub(r"[^A-Z0-9]", "", str(control.get("pool_name", "")).upper())
    label = re.sub(r"[^A-Z0-9]", "", str(labels.get(actual, actual)).upper())
    return bool(visible and visible == label)


def _has_positive_amount(value: Any) -> bool:
    return isinstance(value, int) and value > 0


def _canonical_live_pool_code(value: Any) -> str:
    return canonical_pool_code(value)


def _merge_recom_live_values(
    page: dict[str, Any],
    live_page: dict[str, Any] | None,
    labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Use values visible on the active GDI page, with SDL as a fallback."""
    if not live_page or page.get("type") != live_page.get("type"):
        return page
    if page.get("type") == "feature" and _canonical_live_pool_code(page.get("pool_code")) != _canonical_live_pool_code(live_page.get("pool_code")):
        return page

    if page.get("type") in {"win", "place", "feature"}:
        live_entries = live_page.get("entries", [])
        if not live_entries:
            return page
        previous = {
            str(entry.get("runner", "")): entry
            for entry in page.get("entries", [])
            if entry.get("runner") is not None
        }
        if page.get("type") in {"win", "place"}:
            live_by_runner = {
                str(entry.get("runner", "")): entry
                for entry in live_entries
                if entry.get("runner") is not None
            }
            merged_entries = []
            for old_entry in page.get("entries", []):
                runner = str(old_entry.get("runner", ""))
                live_entry = live_by_runner.pop(runner, None)
                merged_entries.append({
                    **copy.deepcopy(old_entry),
                    **copy.deepcopy(live_entry or {}),
                })
            merged_entries.extend(copy.deepcopy(list(live_by_runner.values())))
            merged_entries.sort(key=lambda entry: (
                int(match.group(0)) if (match := re.match(r"\d+", str(entry.get("runner", "")))) else 9999,
                str(entry.get("runner", "")),
            ))
            page["entries"] = merged_entries
        else:
            page["entries"] = copy.deepcopy(live_entries)
        # Some REcom probable layouts include a total and others do not.
        # Preserve that distinction instead of injecting an SDL total that
        # may have been sampled at a different instant.
        page["pool_total"] = live_page.get("pool_total")
        if live_page.get("posting_price") is not None:
            page["posting_price"] = live_page["posting_price"]
        if page.get("type") in {"win", "place"}:
            for entry in page["entries"]:
                old = previous.get(str(entry.get("runner", "")), {})
                entry["is_scratched"] = bool(old.get("is_scratched"))
                entry["is_favourite"] = False
            available = [
                entry for entry in page["entries"]
                if not entry.get("is_scratched")
                and (
                    _has_positive_amount(entry.get("probable"))
                    if page.get("type") == "win"
                    else _has_positive_amount(entry.get("low"))
                )
            ]
            if available:
                key = "probable" if page.get("type") == "win" else "low"
                favourite = min(int(entry[key]) for entry in available)
                for entry in available:
                    entry["is_favourite"] = entry.get(key) == favourite
        page["value_source"] = "recom"
        return page

    if page.get("type") == "pools":
        labels = labels or {}
        sdl_by_code = {
            _canonical_live_pool_code(entry.get("pool_code")): entry
            for entry in page.get("entries", [])
        }
        live_entries = live_page.get("entries", [])
        if live_entries:
            # REcom controls the visible rows, order, and current totals. SDL
            # only fills a value that REcom is currently showing as zero or
            # omitting (and may not contain newer pools such as TRIO at all).
            merged_entries = []
            for live_entry in live_entries:
                code = _canonical_live_pool_code(live_entry.get("pool_code"))
                sdl_entry = sdl_by_code.get(code, {})
                sdl_amount = sdl_entry.get("amount")
                live_amount = live_entry.get("amount")
                # Zero is a real value on the REcom pool-total page. Only use
                # SDL when REcom did not provide a parseable amount at all.
                amount = live_amount if isinstance(live_amount, int) else sdl_amount
                merged_entries.append({
                    **copy.deepcopy(sdl_entry),
                    **copy.deepcopy(live_entry),
                    "pool_code": code,
                    "pool_label": labels.get(code, sdl_entry.get("pool_label", code)),
                    "amount": amount,
                })
            page["entries"] = merged_entries
            page["value_source"] = "recom"
            return page

        live_by_code = {
            _canonical_live_pool_code(entry.get("pool_code")): entry
            for entry in live_entries
        }
        replaced = False
        for entry in page.get("entries", []):
            code = _canonical_live_pool_code(entry.get("pool_code"))
            live_entry = live_by_code.get(code, {})
            if not _has_positive_amount(entry.get("amount")) and _has_positive_amount(live_entry.get("amount")):
                entry["amount"] = live_entry["amount"]
                replaced = True
            if code in live_by_code and live_entry.get("carry_in") is not None:
                entry["carry_in"] = live_entry["carry_in"]
        if replaced:
            page["value_source"] = "recom-fallback"
    return page


RESULT_POOL_ORDER = {
    "EX": 10, "QU": 20, "OMN": 30, "TRI": 40, "SPR": 50, "TRO": 60,
    "DBL": 70, "DD": 71, "PK3": 80, "P04": 81, "PK4": 82, "PK6": 83,
}


def _ordered_result_prices(prices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        price for _index, price in sorted(
            enumerate(prices),
            key=lambda item: (
                0 if str(item[1].get("pool_code", "")).upper() in {"WIN", "PLC"} else 1,
                RESULT_POOL_ORDER.get(str(item[1].get("pool_code", "")).upper(), 75),
                item[0],
            ),
        )
    ]


def _dedupe_result_prices(prices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    positions: dict[tuple[Any, ...], int] = {}
    for price in prices:
        combination = str(price.get("combination", ""))
        canonical = "/".join(
            part for part in combination.replace("-", "/").split("/")
            if part not in {"", "[]", "?"}
        ) if price.get("combination_incomplete") or "[]" in combination or "?" in combination else combination
        key = (
            str(price.get("pool_code", "")).upper(), canonical,
            price.get("amount"), str(price.get("status", "")).upper(),
            price.get("carryout"), price.get("carry_add"),
        )
        if key not in positions:
            positions[key] = len(output)
            output.append(price)
            continue
        existing_index = positions[key]
        existing = output[existing_index]
        # Prefer the representation carrying REcom's explicit [] positions.
        if combination.count("[]") > str(existing.get("combination", "")).count("[]"):
            output[existing_index] = price
    return output


def _result_display_pages(page: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not page or page.get("type") != "results" or page.get("more_to_come"):
        return [page] if page else []
    attached = [
        price for price in page.get("prices", [])
        if str(price.get("pool_code", "")).upper() in {"WIN", "PLC"}
    ]
    primary_codes = RESULT_PRIMARY_POOLS  # TFC/FCT, TRF and QAT
    primary = [
        price for price in page.get("prices", [])
        if str(price.get("pool_code", "")).upper() in primary_codes
    ]
    secondary = [
        price for price in page.get("prices", [])
        if str(price.get("pool_code", "")).upper() not in primary_codes | {"WIN", "PLC"}
    ]
    if not primary or not secondary:
        return [page]
    pages = []
    for number, dividends in enumerate((primary, secondary), start=1):
        part = copy.deepcopy(page)
        part["prices"] = [*copy.deepcopy(attached), *copy.deepcopy(dividends)]
        part["page"] = number
        part["page_count"] = 2
        part["id"] = f"{page.get('id')}:dividends:{number}"
        pages.append(part)
    return pages


def _build_hybrid_page(
    control: dict[str, Any],
    state_data: dict[str, Any],
    config: dict[str, Any],
    hidden_pool_codes: set[str] | None = None,
    result_override: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    page_type = "results" if result_override else control.get("page_type")
    hidden = {_canonical_live_pool_code(code) for code in (hidden_pool_codes or set())}
    control_pool_code = {
        "win": "WIN",
        "place": "PLC",
    }.get(str(page_type), str(control.get("pool_code", "")).upper())
    if control_pool_code and control_pool_code in hidden:
        return None, False
    event = _event_for_recom(state_data.get("events", {}), str(control.get("venue", "")))
    public_event = _public_event(event) if event else {
        "id": "",
        "meet_name": control.get("venue") or "REcom",
        "track_name": control.get("venue") or "REcom",
        "performance_date": None,
        "currency": "RM",
        "performance_number": None,
    }

    if page_type == "results":
        page = copy.deepcopy(result_override or control.get("result_page") or _recom_fallback_page(control, "Official result layout could not be decoded."))
        if page.get("type") == "results":
            page["event"] = public_event
            page["prices"] = [
                price
                for price in page.get("prices", [])
                if _canonical_live_pool_code(price.get("pool_code")) not in hidden
            ]
            for price in page.get("prices", []):
                code = str(price.get("pool_code", "")).upper()
                price["pool_label"] = config["pool_labels"].get(code, price.get("pool_label") or code)
                combination = str(price.get("combination", ""))
                if "?" in combination or "[]" in combination:
                    # Migrate result history written by the earlier decoder,
                    # which rendered REcom's empty [] legs as question marks,
                    # and retain the same visible placeholders as the old VGS.
                    price.setdefault("raw_combination", combination)
                    price["combination_incomplete"] = True
                    price["combination"] = "/".join(
                        "[]" if part == "?" else part
                        for part in combination.split("/")
                    )
            page["prices"] = _ordered_result_prices(
                limit_pick_result_rows(collapse_pick_result_rows(_dedupe_result_prices(page.get("prices", []))))
            )
            page["id"] = f"recom-result:{control.get('gdi')}:{control.get('sequence')}:{page.get('race_number')}"
        return page, True

    if page_type == "unknown":
        return None, False
    if page_type == "standby":
        return _recom_fallback_page(control), True
    if not event:
        return _recom_fallback_page(control, "Waiting for the matching SDL venue data."), False

    race_number = control.get("race_number") or select_current_race(event)
    pages, _result_number, _result_at = build_pages(event, race_number, config["pool_labels"])
    selected = None
    if page_type == "feature":
        selected = next((page for page in pages if page.get("type") == "feature" and _pool_matches(page, control, config["pool_labels"])), None)
    else:
        selected = next((page for page in pages if page.get("type") == page_type), None)
    live_page = copy.deepcopy(control.get("live_page"))
    live_matches = bool(
        live_page
        and live_page.get("type") == page_type
        and (
            page_type != "feature"
            or str(live_page.get("pool_code", "")).upper() == str(control.get("pool_code", "")).upper()
        )
    )
    using_live_page = False
    if not selected and live_matches:
        selected = live_page
        using_live_page = True
    if not selected:
        return _recom_fallback_page(control, "Waiting for this SDL pool page."), False

    page = _merge_recom_live_values(copy.deepcopy(selected), live_page, config["pool_labels"])
    if page.get("type") in {"win", "place", "feature"} and page.get("pool_total") is None:
        page_pool_code = {
            "win": "WIN",
            "place": "PLC",
        }.get(str(page.get("type")), str(page.get("pool_code", "")).upper())
        cached_total = control.get("cached_pool_totals", {}).get(
            _canonical_live_pool_code(page_pool_code)
        )
        if isinstance(cached_total, int):
            page["pool_total"] = cached_total
            page["pool_total_source"] = "recom-cache"
            page["pool_total_received_at"] = control.get("cached_pool_totals_at")
    if using_live_page:
        page["value_source"] = "recom-fallback"
        if page_type == "feature":
            page["title"] = f"{config['pool_labels'].get(str(page.get('pool_code', '')).upper(), page.get('pool_code', ''))} Lowest Probables"
    race = event.get("races", {}).get(str(page.get("race_number")), {})
    page["post_time"] = race.get("post_time")
    page["event_id"] = event["id"]
    page["event"] = public_event
    page["id"] = f"recom:{control.get('gdi')}:{control.get('sequence')}:{page.get('id')}"
    if page_type == "pools":
        page["entries"] = [
            entry
            for entry in page.get("entries", [])
            if _canonical_live_pool_code(entry.get("pool_code")) not in hidden
        ]
        if not page["entries"]:
            return None, False
        carries = control.get("carry_ins", {})
        for entry in page.get("entries", []):
            code = str(entry.get("pool_code", "")).upper()
            if code in carries:
                entry["carry_in"] = carries[code]
    return page, True


def _take_pool_total(page: dict[str, Any], cached: tuple[int, float] | None) -> None:
    """A probables page's footer total: the newer of its own footer and the
    total REcom's Pool Totals or Odds page gives the pool. Either can lag or
    read 0.00, and a pool can shrink after a scratching's refunds, so the
    newest real figure counts, not the largest."""
    own = page.get("pool_total")
    own_at = float(page.get("received_at") or 0)
    if cached and not (isinstance(own, int) and own > 0 and own_at > cached[1]):
        page["pool_total"], page["pool_total_at"] = cached
        page["pool_total_source"] = "recom-cache"
    elif isinstance(own, int):
        page["pool_total_at"] = own_at
        page["pool_total_source"] = "recom-page"


def _newer_sdl_total(displayed: Any, displayed_at: Any, actual: dict[str, Any] | None) -> int | None:
    """SDL's PT total for a pool when it should replace REcom's figure: it is
    real (above 0) and newer, or REcom has none. A pool can shrink after a
    scratching's refunds, so this follows the newest figure, not the largest.
    A whole-RM100 REcom figure above SDL's is a guarantee and stays (SDL's
    actual goes in brackets beside it)."""
    amount = actual.get("amount") if isinstance(actual, dict) else None
    if not (isinstance(amount, int) and amount > 0) or amount == displayed:
        return None
    if not (isinstance(displayed, int) and displayed > 0):
        return amount
    if amount < displayed and displayed % GUARANTEE_STEP_CENTS == 0:
        return None
    return amount if float(actual.get("received_at") or 0) > float(displayed_at or 0) else None


def _cached_recom_pages(
    cache: dict[str, Any],
    config: dict[str, Any],
    hidden_pool_codes: set[str],
    gdi: int,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str]:
    """Build display pages solely from the last-good REcom venue cache."""
    assignment = cache["assignment"]
    venue = assignment.get("venue") or "REcom"
    venue_key = assignment.get("venue_key") or _normal_venue(venue)
    race = cache.get("race_number")
    meeting_date = assignment.get("meeting_date")
    event = {
        "id": f"recom:{venue_key}",
        "meet_name": venue,
        "track_name": venue,
        "performance_date": meeting_date,
        "currency": "RM",
        "performance_number": None,
    }
    labels = config["pool_labels"]
    hidden = {_canonical_live_pool_code(code) for code in hidden_pool_codes}
    # Exotic probable pages carry no stake; use the one REcom printed on this
    # venue's latest results (e.g. "RM2 TRF Lowest Probables").
    stakes = result_archive.stakes(venue)
    carry_ins: dict[str, int] = {}
    # The Odds page carries Win/Pla totals and carry-ins, as does a Pool
    # Totals page when REcom sends one: the newer of them counts (a pool can
    # also shrink, after a scratching's refunds). A 0 there is no information:
    # REcom's Pool Totals page can show a pool as 0.00 while it has bets (26/9
    # Toowoomba: TRF 0.00 beside WIN 102.60).
    pool_totals: dict[str, tuple[int, float]] = {}
    for record in cache.get("pages", []):
        page = record.get("page", {})
        if page.get("type") not in {"pools", "odds"}:
            continue
        at = float(page.get("received_at") or 0)
        for entry in page.get("entries", []):
            code = _canonical_live_pool_code(entry.get("pool_code"))
            amount = entry.get("amount")
            if isinstance(amount, int) and amount > 0 and at >= pool_totals.get(code, (0, -1.0))[1]:
                pool_totals[code] = (amount, at)
            if isinstance(entry.get("carry_in"), int) and (page["type"] == "pools" or entry["carry_in"] > 0):
                carry_ins[code] = entry["carry_in"]

    result = cache.get("result")
    if isinstance(result, dict) and not result.get("more_to_come", True):
        return _venue_result_pages(result, event, venue_key, labels, hidden), event, "results"

    pages: list[dict[str, Any]] = []
    for record in cache.get("pages", []):
        cache_key = str(record.get("cache_key") or "")
        page = copy.deepcopy(record.get("page") or {})
        page_type = str(page.get("type") or "")
        code = {
            "win": "WIN",
            "place": "PLC",
        }.get(page_type, _canonical_live_pool_code(page.get("pool_code")))
        if code and code in hidden and page_type != "pools":
            continue
        if page_type == "feature" and pick_legs(code):
            # Pick pools appear only on Pool Totals and, once decided, the
            # dividends; never as a probables page.
            continue
        if page_type in {"win", "place", "feature"} and not any(
            isinstance(entry.get(field), int) and entry[field] > 0
            for entry in page.get("entries", [])
            for field in ("probable", "low", "high", "amount")
        ):
            # Nothing bet yet: every probable 0 (1/10 Hk Local Pool, "$0.01
            # Win Probable" before any bets). The pool's carry-in, if any,
            # shows on Pool Totals instead.
            continue
        if page_type == "pools":
            entries = []
            for entry in page.get("entries", []):
                entry = copy.deepcopy(entry)
                entry_code = _canonical_live_pool_code(entry.get("pool_code"))
                if entry_code in hidden:
                    continue
                entry["pool_code"] = entry_code
                entry["pool_label"] = labels.get(entry_code, entry.get("pool_label") or entry_code)
                entries.append(entry)
            if not entries:
                continue
            page["entries"] = entries
        elif page_type in {"win", "place"}:
            for entry in page.get("entries", []):
                entry.setdefault("is_scratched", False)
                entry.setdefault("is_favourite", False)
            _take_pool_total(page, pool_totals.get(code))
            if code in carry_ins:
                page["carry_in"] = carry_ins[code]
        elif page_type == "feature":
            page["pool_code"] = code
            page["title"] = f"{labels.get(code, code)} Lowest Probables"
            if page.get("posting_price") is None and stakes.get(code):
                page["posting_price"] = stakes[code]
            _take_pool_total(page, pool_totals.get(code))
            if code in carry_ins:
                page["carry_in"] = carry_ins[code]
        else:
            continue
        page.update({
            "id": f"cache:{venue_key}:{race}:{cache_key}",
            "event": event,
            "event_id": event["id"],
            "race_number": race,
            "value_source": "recom-cache",
        })
        pages.append(page)
    # Every cycle ends with the venue's latest official result.
    pages.extend(_venue_result_pages(cache.get("cycle_result"), event, venue_key, labels, hidden))
    return pages, event, "live"


def _venue_result_pages(
    result: dict[str, Any] | None,
    event: dict[str, Any],
    venue_key: str,
    labels: dict[str, str],
    hidden: set[str],
) -> list[dict[str, Any]]:
    """A venue's official result as its (up to two) dividend pages."""
    if not isinstance(result, dict) or result.get("more_to_come", True):
        return []
    page = copy.deepcopy(result)
    page["event"] = event
    page["id"] = f"cache:{venue_key}:{result.get('race_number')}:results"
    page["page"] = 1
    page["page_count"] = 1
    filtered_prices = []
    for price in page.get("prices", []):
        code = _canonical_live_pool_code(price.get("pool_code"))
        if code in hidden:
            continue
        price["pool_code"] = code
        price["pool_label"] = labels.get(code, price.get("pool_label") or code)
        combination = str(price.get("combination", ""))
        if "?" in combination or "[]" in combination:
            price.setdefault("raw_combination", combination)
            price["combination_incomplete"] = True
            price["combination"] = "/".join(
                "[]" if part == "?" else part for part in combination.split("/")
            )
        filtered_prices.append(price)
    page["prices"] = _ordered_result_prices(
        limit_pick_result_rows(collapse_pick_result_rows(_dedupe_result_prices(filtered_prices)))
    )
    pending = [code for code in page.get("pending_pool_codes", []) if code not in hidden]
    page["pending_pool_codes"] = pending
    page["pending_pool_labels"] = [labels.get(code, code) for code in pending]
    page["dividends_pending"] = not page.get("no_race") and bool(
        pending or page.get("more_to_come")
        or (page.get("dividends_pending") and not page.get("dividend_coverage_known"))
    )
    return _result_display_pages(page)


GUARANTEE_STEP_CENTS = 10_000


def _looks_guaranteed(displayed: int, repeats: Any = None) -> bool:
    """Whether a REcom total is a guarantee rather than live wagering.

    SDL does not send guarantees (no PG/CO messages in the live feed), and a
    growing pool's REcom total can briefly run ahead of the last SDL PT, so
    "actual below displayed" alone is not enough. Every guarantee seen live
    (27/9: RM500, RM800, RM1,000, RM1,500, RM2,000, RM3,000, RM5,000) was a
    whole RM100 that REcom repeated unchanged refresh after refresh, whereas a
    growing total lands on a whole hundred for one refresh at most.
    """
    if displayed <= 0 or displayed % GUARANTEE_STEP_CENTS:
        return False
    return repeats is None or int(repeats) >= 2


def _attach_sdl_actual_pool_totals(
    pages: list[dict[str, Any]],
    events: dict[str, dict[str, Any]],
    venue: str,
    meeting_date: str,
    race_number: int | None,
) -> None:
    """Attach raw SDL PT totals only when they explain a REcom guarantee."""
    if not venue or not meeting_date or not isinstance(race_number, int):
        return
    event = _event_for_recom(events, venue)
    if not event or str(event.get("performance_date") or "") != str(meeting_date):
        return

    def race_totals(number: int) -> dict[str, Any]:
        # SDL's codes (DD, P03, P04) under REcom's (DBL, PK3, PK4).
        totals = event.get("races", {}).get(str(number), {}).get("pt_pools", {})
        return {_canonical_live_pool_code(code): pool for code, pool in totals.items()} if isinstance(totals, dict) else {}

    pt_pools = race_totals(race_number)
    for page in pages:
        page_type = str(page.get("type") or "")
        if page_type == "pools":
            for entry in page.get("entries", []):
                # A Pick pool carried onto a later leg: SDL sends its total
                # under its first leg's race.
                first = entry.get("carried_from_race")
                totals = race_totals(first) if isinstance(first, int) else pt_pools
                actual = totals.get(_canonical_live_pool_code(entry.get("pool_code")))
                amount = actual.get("amount") if isinstance(actual, dict) else None
                displayed = entry.get("amount")
                if pick_legs(entry.get("pool_code")):
                    # Pick pools have no guarantee: the newer real figure of
                    # the two feeds counts (a pool can shrink after a
                    # scratching's refunds). On 26/9 REcom left both Pick 3
                    # pools at 0.00 while SDL had the money (Toowoomba P03
                    # race 1: RM85.76).
                    sdl_at = float(actual.get("received_at") or 0) if isinstance(actual, dict) else 0.0
                    if isinstance(amount, int) and amount > 0 and (
                        not (isinstance(displayed, int) and displayed > 0)
                        or sdl_at > float(entry.get("amount_at") or 0)
                    ):
                        entry["amount"] = amount
                        entry["amount_source"] = "sdl"
                elif (
                    isinstance(amount, int) and isinstance(displayed, int)
                    and amount < displayed and _looks_guaranteed(displayed)
                ):
                    entry["actual_amount"] = amount
            continue
        code = {
            "win": "WIN",
            "place": "PLC",
        }.get(page_type, _canonical_live_pool_code(page.get("pool_code")))
        if page_type not in {"win", "place", "feature"} or not code:
            continue
        actual = pt_pools.get(code)
        displayed = page.get("pool_total")
        amount = actual.get("amount") if isinstance(actual, dict) else None
        # Only a footer total read from this very page has a repeat count.
        repeats = page.get("pool_total_repeats") if page.get("pool_total_source") != "recom-cache" else None
        if (
            isinstance(amount, int) and isinstance(displayed, int)
            and amount < displayed and _looks_guaranteed(displayed, repeats)
        ):
            page["actual_pool_total"] = amount
            page["actual_pool_total_source"] = "sdl-pt"
            page["actual_pool_total_received_at"] = actual.get("received_at")
        elif (newer := _newer_sdl_total(displayed, page.get("pool_total_at"), actual)) is not None:
            # REcom's footer is older than SDL's total or reads 0.00 (TRF on
            # every venue, 1/10); SDL's newer total is shown.
            page["pool_total"] = newer
            page["pool_total_source"] = "sdl-pt"
            page["pool_total_at"] = actual.get("received_at")


# REcom venues whose odds come from SDL: REcom shows only their results
# (27/9: 621Hk Direct sent nothing but Official Results), while the Randal SDL
# meeting carries the race's WIN, PLC, EX and OMN (QPS) pools.
SDL_SUPPLIED_VENUES = {"621hkdirect": "RSTC HK ESI"}
# HK ESI is the commingled Hong Kong pool itself: on 1/10 its PT totals matched
# SDL's "SHA TIN ( HK)" meeting to the cent in every pool of race 1, over 141
# updates. HK ESI's own probables are placeholders (Win 5.25 for every runner,
# Exacta/QPS grids 0), so its probables come from that meeting, limited to HK
# ESI's runners (Sha Tin also lists standbys) and to the pools HK ESI carries.
# Its pool totals stay HK ESI's own.
SDL_PROBABLES_SOURCE = {"RSTC HK ESI": "SHA TIN ( HK)"}


def _sdl_probable_source(meet_name: str) -> str | None:
    fallback = SDL_PROBABLES_SOURCE.get(meet_name)
    return upstream.probable_source(fallback) if DISPLAY_SOURCE == "upstream" and fallback else fallback


def _sdl_fallback_event(events: dict[str, dict[str, Any]], venue: str, day: str) -> dict[str, Any] | None:
    """Exact meeting identity only: never fuzzy-match Local and Direct pools."""
    wanted = _normal_venue(venue)
    if not wanted or not day:
        return None
    matches = []
    for event in events.values():
        if str(event.get("performance_date") or "") != str(day):
            continue
        names = {_normal_venue(event.get("meet_name", ""))}
        # HK pool identity comes from the meeting name, not its underlying track.
        if wanted not in {"hongkong", "621hkdirect"}:
            names.add(_normal_venue(event.get("track_name", "")))
        if wanted in names:
            matches.append(event)
    return matches[0] if len(matches) == 1 else None


def _probable_pool_code(page: dict[str, Any]) -> str:
    return {"win": "WIN", "place": "PLC"}.get(
        page.get("type"), _canonical_live_pool_code(page.get("pool_code")),
    ) if page.get("type") in {"win", "place", "feature"} else ""


def _add_sdl_fallback_pages(
    pages: list[dict[str, Any]], cache: dict[str, Any], events: dict[str, dict[str, Any]],
    labels: dict[str, str], hidden: set[str], enabled: set[str], event: dict[str, Any],
) -> list[dict[str, Any]]:
    """Opt-in per pool, only when the last-good REcom rotation has no prices."""
    wanted = {_canonical_live_pool_code(code) for code in enabled} - hidden
    wanted -= {_probable_pool_code(page) for page in pages}
    race = cache.get("race_number")
    if not wanted or not isinstance(race, int):
        return pages
    assignment = cache.get("assignment", {})
    own = _sdl_fallback_event(events, assignment.get("venue", ""), assignment.get("meeting_date", ""))
    if not own:
        return pages
    sdl_race = own.get("races", {}).get(str(race), {})
    additions = []
    for page in build_pages(own, race, labels, result_numbers=[])[0]:
        code = _probable_pool_code(page)
        if code not in wanted or pick_legs(code):
            continue
        positive = {entry[field] for entry in page.get("entries", [])
                    if not entry.get("is_scratched")
                    for field in ("probable", "low", "high", "amount")
                    if _has_positive_amount(entry.get(field))}
        if not positive:
            continue
        raw_pool = sdl_race.get("probables", {}).get(code, {})
        pt = sdl_race.get("pt_pools", {}).get(code, {})
        if code in {"WIN", "PLC"} and positive == {525} and not any(
            _has_positive_amount(total) for total in (raw_pool.get("pool_total"), pt.get("amount"))
        ):
            continue  # HK initialization: every runner 5.25, no money wagered.
        if code in {"WIN", "PLC"}:
            raw_entries = {_runner_key(entry.get("runner")): entry for entry in raw_pool.get("entries", [])}
            for entry in page["entries"]:
                original = raw_entries.get(_runner_key(entry.get("runner")), {})
                for field in ("probable",) if code == "WIN" else ("low", "high"):
                    if original.get(field) == 0 and entry.get(field) is None:
                        entry[field] = 0  # Do not turn an explicit zero into a dash.
        # Use the existing pool-total/guarantee policy, not a different feed's
        # footer. Prefer cached REcom pool/odds totals; PT supplements follow.
        totals = [(int(row["amount"]), float(record["page"].get("received_at") or 0))
                  for record in cache.get("pages", [])
                  if record.get("page", {}).get("type") in {"pools", "odds"}
                  for row in record["page"].get("entries", [])
                  if _canonical_live_pool_code(row.get("pool_code")) == code
                  and _has_positive_amount(row.get("amount"))]
        if totals:
            page["pool_total"], page["pool_total_at"] = max(totals, key=lambda value: value[1])
            page["pool_total_source"] = "recom-cache"
        page.update(id=f"sdl-fallback:{assignment.get('venue_key')}:{race}:{page['id']}",
                    event=event, event_id=event["id"], value_source="sdl-fallback")
        additions.append(page)
    if not additions:
        return pages
    # Match the normal cache order, with totals and official results last.
    return sorted([*pages, *additions], key=lambda page: (
        0 if page.get("type") == "win" else 1 if page.get("type") == "place" else
        2 if page.get("type") == "feature" else 3 if page.get("type") == "pools" else 4,
        _pool_total_order_key(_probable_pool_code(page), labels),
    ))


def _clock_time(value: Any) -> bool:
    """A real HH:MM:SS time of day (not SDL's "25:00:00" placeholder)."""
    match = re.fullmatch(r"(\d{2}):(\d{2}):(\d{2})", str(value or ""))
    return bool(match) and int(match.group(1)) < 24 and int(match.group(2)) < 60


def _runner_key(value: Any) -> str:
    text = str(value or "").strip()
    return str(int(text)) if text.isdigit() else text


def _source_probable_pages(
    events: dict[str, dict[str, Any]],
    event: dict[str, Any],
    meet_name: str,
    race: int,
    labels: dict[str, str],
) -> list[dict[str, Any]] | None:
    """Win/Place/exotic pages for an SDL venue from the meeting that carries
    its probables (SDL_PROBABLES_SOURCE), or None when there is none."""
    source_name = _sdl_probable_source(meet_name)
    source = next((
        item for item in events.values()
        if source_name and _normal_venue(item.get("meet_name", "")) == _normal_venue(source_name)
        and str(item.get("performance_date") or "") == str(event.get("performance_date") or "")
    ), None) if source_name else None
    if not source:
        return None
    own = event.get("races", {}).get(str(race), {})
    field = {
        _runner_key(entry.get("runner"))
        for pool in own.get("probables", {}).values()
        for entry in pool.get("entries", [])
    }
    sold = {_canonical_live_pool_code(code) for code in own.get("pt_pools", {})}
    pages = []
    for page in build_pages(source, race, labels)[0]:
        kind = page.get("type")
        if kind not in {"win", "place", "feature"}:
            continue
        code = {"win": "WIN", "place": "PLC"}.get(kind, _canonical_live_pool_code(page.get("pool_code")))
        if sold and code not in sold:
            continue  # a pool HK ESI does not carry (e.g. Sha Tin's QU, DD)
        if field:
            page["entries"] = [
                entry for entry in page.get("entries", [])
                if all(_runner_key(runner) in field for runner in (entry.get("runners") or [entry.get("runner")]))
            ]
        page["probables_source"] = source_name
        pages.append(page)
    return pages
# HK ESI opens every race at once, so SDL moves to the next race as soon as a
# race is official. REcom's new result overrides the cycle at least this long
# first, as on every TV.
SDL_RESULT_HOLD_SECONDS = RESULT_OVERRIDE_SECONDS


def _sdl_supplied_pages(
    cache: dict[str, Any],
    events: dict[str, dict[str, Any]],
    config: dict[str, Any],
    hidden_pool_codes: set[str],
    now: float,
) -> tuple[list[dict[str, Any]], int] | None:
    """SDL Win/Place/Exacta/QPS probables and Pool Totals for an SDL venue.

    Returns None whenever REcom's result should stay on air instead: while SDL
    has not moved past the resulted race, and for SDL_RESULT_HOLD_SECONDS
    after the result first arrived.
    """
    assignment = cache.get("assignment", {})
    meet_name = SDL_SUPPLIED_VENUES.get(str(assignment.get("venue_key", "")))
    if not meet_name:
        return None
    event = next(
        (item for item in events.values() if str(item.get("meet_name", "")).strip().upper() == meet_name),
        None,
    )
    if not event or str(event.get("performance_date") or "") != str(assignment.get("meeting_date") or ""):
        return None
    race = select_current_race(event)
    if not isinstance(race, int):
        return None
    result = cache.get("result")
    if result and not result.get("more_to_come", True):
        result_race = result.get("race_number")
        if isinstance(result_race, int) and race <= result_race:
            return None
        held = SDL_RESULT_HOLD_SECONDS * result_page_count(result)
        if now - float(result.get("first_received_at") or result.get("received_at") or 0) < held:
            return None

    labels = config["pool_labels"]
    hidden = {_canonical_live_pool_code(code) for code in hidden_pool_codes}
    built, _latest, _received = build_pages(event, race, labels)
    sourced = _source_probable_pages(events, event, meet_name, race, labels)
    if sourced is not None:
        # Probables from the meeting that carries them; Pool Totals our own.
        built = [*sourced, *(page for page in built if page.get("type") == "pools")]
    live_totals = {
        _canonical_live_pool_code(code): pool.get("amount")
        for code, pool in event.get("races", {}).get(str(race), {}).get("pt_pools", {}).items()
    }
    venue = assignment.get("venue") or meet_name
    venue_key = assignment.get("venue_key")
    # REcom sends no countdown for this venue; while SDL has the race open,
    # count down to SDL's post time instead of showing "— Minutes to". HK
    # ESI's own is a placeholder (1/10: "25:00:00"), so the meeting that
    # carries its probables gives it (Sha Tin race 1: 13:00:00).
    sdl_race = event.get("races", {}).get(str(race), {})
    post_time = None
    if sdl_race.get("status") == "OPEN":
        source_name = _sdl_probable_source(meet_name)
        source = next((item for item in events.values()
                       if _normal_venue(item.get("meet_name", "")) == _normal_venue(source_name)
                       and str(item.get("performance_date") or "") == str(event.get("performance_date") or "")), None) if source_name else None
        candidates = [sdl_race.get("post_time"), (source or {}).get("races", {}).get(str(race), {}).get("post_time")]
        post_time = next((value for value in candidates if _clock_time(value)), None)
    public_event = {
        "id": f"sdl:{venue_key}",
        "meet_name": venue,
        "track_name": venue,
        "performance_date": assignment.get("meeting_date"),
        "currency": "RM",
        "performance_number": None,
    }
    pages: list[dict[str, Any]] = []
    for page in built:
        kind = page.get("type")
        if kind not in {"win", "place", "feature", "pools"}:
            continue
        code = {"win": "WIN", "place": "PLC"}.get(kind, _canonical_live_pool_code(page.get("pool_code")))
        if kind != "pools" and code in hidden:
            continue
        if kind == "feature" and pick_legs(code):
            continue  # Pick pools: Pool Totals and dividends only
        if kind in {"win", "place"}:
            field = "probable" if kind == "win" else "low"
            quoted = {entry.get(field) for entry in page.get("entries", []) if entry.get(field)}
            # SDL sends a placeholder until real odds exist (27/9 HK ESI: 5.25
            # for every runner, then 0); leave such a page out.
            if len(quoted) <= 1:
                continue
        if kind == "pools":
            page["entries"] = [
                entry for entry in page.get("entries", [])
                if _canonical_live_pool_code(entry.get("pool_code")) not in hidden
                and isinstance(entry.get("amount"), int) and entry["amount"] > 0
            ]
            if not page["entries"]:
                continue
        else:
            total = live_totals.get(code)
            if isinstance(total, int) and total > 0:
                page["pool_total"] = total
        page.update({
            "id": f"sdl:{venue_key}:{race}:{page.get('id')}",
            "event": public_event,
            "event_id": public_event["id"],
            "race_number": race,
            "value_source": "sdl" if not page.get("probables_source") else f"sdl:{page['probables_source']}",
        })
        if post_time:
            page["post_time"] = post_time
        pages.append(page)
    if not pages:
        return None
    # As on every TV, the cycle ends with the venue's latest official result.
    pages.extend(_venue_result_pages(cache.get("cycle_result"), public_event, str(venue_key), labels, hidden))
    return pages, race



def _sdl_pick_rows(
    events: dict[str, dict[str, Any]],
    venue: str,
    meeting_date: str,
    race: int | None,
    decided_race: int | None,
) -> list[dict[str, Any]] | None:
    """The Pick pools SDL is running over this race, with SDL's totals.

    SDL sends a Pick pool's total under its first leg (26/9 Toowoomba: P03
    under races 1 and 4, P04 under race 3), so P03 under race 1 covers races
    1-3 only. A pool is shown from its first leg until its last leg's official
    result is out. None when SDL has no meeting for this venue today.
    """
    if not venue or not isinstance(race, int):
        return None
    event = _event_for_recom(events, venue)
    if not event or str(event.get("performance_date") or "") != str(meeting_date):
        return None
    rows = []
    for number, data in event.get("races", {}).items():
        if not str(number).isdigit():
            continue
        first = int(number)
        for code, pool in (data.get("pt_pools") or {}).items():
            code = _canonical_live_pool_code(code)
            legs = pick_legs(code)
            amount = pool.get("amount") if isinstance(pool, dict) else None
            if not legs or not isinstance(amount, int) or amount < 0:
                continue
            last = first + legs - 1
            if not first <= race <= last or (isinstance(decided_race, int) and decided_race >= last):
                continue
            rows.append({
                "pool_code": code,
                "amount": amount,
                "carry_in": 0,
                "pick_legs": [first, last],
                "carried_from_race": first,
                "amount_source": "sdl",
                "amount_at": float(pool.get("received_at") or 0),
            })
    return sorted(rows, key=lambda row: (row["pick_legs"][0], row["pool_code"]))


def _apply_pick_rows(
    pages: list[dict[str, Any]],
    sdl_picks: list[dict[str, Any]],
    labels: dict[str, str],
    hidden: set[str],
    event: dict[str, Any] | None,
    venue_key: str,
    race: int,
    decided_race: int | None,
) -> list[dict[str, Any]]:
    """Every Pick pool running over this race on its Pool Totals page, adding
    the page if REcom sent none.

    A pool counts if SDL sends it or REcom lists it (REcom's own row is its
    first leg; a carried row knows its legs), and only over the races it
    covers. The newer real total of the two feeds is shown (a pool can shrink
    after a scratching's refunds): on 26/9 SDL arrived hours late (Belmont's
    Pick 3 of races 3-5 reached SDL during race 6) while REcom left Pick 3 at
    0.00, so neither feed alone is enough. A pool only SDL lists appears once
    it holds money.
    """
    running: dict[tuple[str, int], dict[str, Any]] = {}
    for page in pages:
        if page.get("type") != "pools":
            continue
        for entry in page.get("entries", []):
            code = _canonical_live_pool_code(entry.get("pool_code"))
            legs = pick_legs(code)
            if not legs:
                continue
            first, last = entry.get("pick_legs") or (race, race + legs - 1)
            # A carried row has the time REcom sent it; REcom's own row, its page's.
            at = float(entry.get("received_at") or page.get("received_at") or 0)
            running[(code, first)] = {**entry, "pool_code": code, "pick_legs": [first, last], "amount_at": at}
    for row in sdl_picks:
        key = (row["pool_code"], row["pick_legs"][0])
        listed = running.get(key)
        if not listed and not row["amount"]:
            continue  # SDL lists it but no money yet, and REcom does not show it
        if (
            listed and isinstance(listed.get("amount"), int) and listed["amount"] > 0
            and (not row["amount"] or listed["amount_at"] > row["amount_at"])
        ):
            # REcom's figure is the newer one (SDL late or still 0).
            row = {**row, "amount": listed["amount"], "amount_source": "recom", "amount_at": listed["amount_at"]}
        running[key] = row
    picks = [
        # The races the pool covers, e.g. "PICK 3 (1-3)".
        {**row, "pool_label": f"{labels.get(row['pool_code'], row['pool_code'])} ({first}-{row['pick_legs'][1]})"}
        for (code, first), row in sorted(running.items(), key=lambda item: (item[0][1], item[0][0]))
        if code not in hidden
        and first <= race <= row["pick_legs"][1]
        and not (isinstance(decided_race, int) and decided_race >= row["pick_legs"][1])
    ]
    output = []
    placed = False
    for page in pages:
        if page.get("type") == "pools":
            entries = [entry for entry in page.get("entries", []) if not pick_legs(entry.get("pool_code"))]
            page["entries"] = entries + copy.deepcopy(picks)
            placed = True
            if not page["entries"]:
                continue
        output.append(page)
    # A Pool Totals page is added only into a race REcom is already cycling:
    # before its first probables (REcom waits for money), the TV must not open
    # on a page holding nothing but Pick pools.
    cycling = any(page.get("type") in {"win", "place", "feature"} for page in output)
    if not placed and picks and event and cycling:
        page = {
            "type": "pools",
            "title": "Pool Totals",
            "entries": copy.deepcopy(picks),
            "id": f"cache:{venue_key}:{race}:pools",
            "event": event,
            "event_id": event.get("id"),
            "race_number": race,
            "value_source": "sdl",
        }
        # Before the closing results, like REcom's own Pool Totals page.
        at = next((index for index, item in enumerate(output) if item.get("type") == "results"), len(output))
        output.insert(at, page)
    return output


def _complete_pool_totals(
    pages: list[dict[str, Any]],
    events: dict[str, dict[str, Any]],
    venue: str,
    meeting_date: str,
    race: int,
    labels: dict[str, str],
    hidden: set[str],
    event: dict[str, Any] | None,
    venue_key: str,
    carry_ins: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """A Pool Totals page every race, listing every pool the operator has
    ticked that has a total, whether or not REcom sends the page.

    A pool with a carry-in but no bets yet is listed too, and its carry-in
    alone puts the page on air before the race has any probables (1/10 Hk
    Local Pool: QAT carry-in RM235.57, no bets).

    REcom sends it only on some days (26/9 Belmont, Selangor, Toowoomba; none
    on 27/9). Its rows come first; otherwise REcom's totals from the Odds page
    (Win/Pla) and each probables page footer; then SDL's PT totals for pools
    REcom shows nowhere (e.g. DBL, QPS). Pick pools are added afterwards.
    """
    rows: dict[str, dict[str, Any]] = {}
    pools_page = next((page for page in pages if page.get("type") == "pools"), None)
    pools_at = float((pools_page or {}).get("received_at") or 0)
    for entry in (pools_page or {}).get("entries", []):
        code = _canonical_live_pool_code(entry.get("pool_code"))
        if code and not pick_legs(code):
            rows[code] = {**entry, "pool_code": code, "amount_at": pools_at}
    for page in pages:
        kind = page.get("type")
        if kind not in {"win", "place", "feature"}:
            continue
        code = {"win": "WIN", "place": "PLC"}.get(kind, _canonical_live_pool_code(page.get("pool_code")))
        total = page.get("pool_total")
        if not code or pick_legs(code) or not (isinstance(total, int) and total > 0):
            continue
        at = float(page.get("pool_total_at") or page.get("received_at") or 0)
        row = rows.get(code)
        if row is None:
            rows[code] = {"pool_code": code, "amount": total, "carry_in": page.get("carry_in") or 0, "amount_at": at}
        elif not (isinstance(row.get("amount"), int) and row["amount"] > 0) or at > row.get("amount_at", 0):
            # REcom's Pool Totals page reads 0.00 (26/9 Toowoomba TRF) or is
            # older than the probables page's footer. Newest, not largest: a
            # pool can shrink after a scratching's refunds.
            row["amount"], row["amount_at"] = total, at
    for code, carried in (carry_ins or {}).items():
        code = _canonical_live_pool_code(code)
        if not code or pick_legs(code):
            continue
        if code in rows:
            rows[code]["carry_in"] = rows[code].get("carry_in") or carried["carry_in"]
        else:
            total = carried.get("pool_total")
            rows[code] = {"pool_code": code, "amount": total if isinstance(total, int) else 0,
                          "carry_in": carried["carry_in"], "carry_only": True}
    sdl_event = _event_for_recom(events, venue) if venue else None
    if sdl_event and str(sdl_event.get("performance_date") or "") == str(meeting_date):
        for sdl_code, pool in (sdl_event.get("races", {}).get(str(race), {}).get("pt_pools") or {}).items():
            code = _canonical_live_pool_code(sdl_code)
            amount = pool.get("amount") if isinstance(pool, dict) else None
            listed = rows.get(code)
            if listed is not None and (newer := _newer_sdl_total(listed.get("amount"), listed.get("amount_at"), pool)) is not None:
                # REcom's figure is older than SDL's or reads 0.00 (or REcom
                # showed only a carry-in). A guarantee is left as it is.
                listed["amount"], listed["amount_at"] = newer, pool.get("received_at")
                listed["amount_source"] = "sdl"
            if code not in rows and not pick_legs(code) and isinstance(amount, int) and amount > 0:
                # Labelled by SDL's own code: SDL's DD is "DAILY DOUBLE",
                # REcom's DBL stays "DBL".
                rows[code] = {"pool_code": code, "amount": amount, "carry_in": 0, "amount_source": "sdl",
                              "label_code": str(sdl_code).strip().upper()}
    entries = [
        {**row, "pool_label": labels.get(row.get("label_code", code), labels.get(code, row.get("pool_label") or code))}
        for code, row in sorted(rows.items(), key=lambda item: _pool_total_order_key(item[0], labels))
        if code not in hidden
    ]
    if pools_page is not None:
        # REcom's own Pick rows stay for the Pick pool step that follows.
        listed_picks = [entry for entry in pools_page.get("entries", []) if pick_legs(entry.get("pool_code"))]
        pools_page["entries"] = entries + listed_picks
        return [page for page in pages if page is not pools_page or pools_page["entries"]]
    # Only into a race REcom is cycling: before its first probables the TV
    # must not open on a Pool Totals page, unless a pool has a carry-in.
    cycling = any(page.get("type") in {"win", "place", "feature"} for page in pages)
    carrying = any(entry.get("carry_in") for entry in entries)
    if not entries or not (cycling or carrying) or not event:
        return pages
    page = {
        "type": "pools",
        "title": "Pool Totals",
        "entries": entries,
        "id": f"cache:{venue_key}:{race}:pools",
        "event": event,
        "event_id": event.get("id"),
        "race_number": race,
        "value_source": "recom-cache",
    }
    at = next((index for index, item in enumerate(pages) if item.get("type") == "results"), len(pages))
    return [*pages[:at], page, *pages[at:]]


def _betting_state(events: dict[str, dict[str, Any]], venue: str, meeting_date: str, race: int | None) -> dict[str, Any]:
    """An explicit SDL closure from this exact venue, meeting day and race only."""
    result = {"betting_closed": False, "betting_status": "UNKNOWN", "betting_status_source": None}
    if not isinstance(race, int) or race < 1:
        return result
    event = _event_for_recom(events, venue)
    if not event or str(event.get("performance_date") or "") != str(meeting_date or ""):
        return result
    if _normal_venue(venue) not in {_normal_venue(event.get("meet_name", "")), _normal_venue(event.get("track_name", ""))}:
        return result  # Do not accept a loose substring venue match for closure.
    record = event.get("races", {}).get(str(race))
    if not record:
        return result
    closed = record.get("betting_closed_date") == meeting_date
    result.update(betting_closed=closed, betting_status="CLOSED" if closed else record.get("status", "UNKNOWN"),
                  betting_status_source="sdl", betting_closed_at=record.get("betting_closed_at") if closed else None)
    return result


def _venue_view(
    cache: dict[str, Any],
    state_data: dict[str, Any],
    config: dict[str, Any],
    hidden: set[str],
    gdi: int | None,
    now: float,
    fallback_accent: str,
    sdl_fallback_pool_codes: set[str] | None = None,
) -> dict[str, Any]:
    """One venue's pages (REcom cache, plus SDL for an SDL-supplied venue)."""
    assignment = cache.get("assignment", {})
    pages, event, mode = _cached_recom_pages(cache, config, hidden, gdi)
    race = cache.get("race_number")
    supplied = _sdl_supplied_pages(cache, state_data.get("events", {}), config, hidden, now)
    if supplied:
        pages, race = supplied
        event, mode = pages[0]["event"], "live"
    elif str(assignment.get("venue_key", "")) in SDL_SUPPLIED_VENUES:
        # HK Direct: REcom sends only its results and dividends, so its
        # probables and pools come from SDL alone; without SDL, results only.
        pages = [page for page in pages if page.get("type") == "results"]
    venue = assignment.get("venue", "")
    if mode != "results" and not supplied and isinstance(race, int):
        pages = _add_sdl_fallback_pages(
            pages, cache, state_data.get("events", {}), config["pool_labels"],
            {_canonical_live_pool_code(code) for code in hidden}, sdl_fallback_pool_codes or set(), event,
        )
        pages = _complete_pool_totals(
            pages, state_data.get("events", {}), venue, assignment.get("meeting_date", ""), race,
            config["pool_labels"], {_canonical_live_pool_code(code) for code in hidden},
            event, assignment.get("venue_key", ""), cache.get("carry_ins"),
        )
        # Pick pools from SDL and REcom together, each only over its legs.
        cycle = cache.get("cycle_result") or {}
        decided = cycle.get("race_number") if not cycle.get("more_to_come", True) else None
        picks = _sdl_pick_rows(state_data.get("events", {}), venue, assignment.get("meeting_date", ""), race, decided)
        pages = _apply_pick_rows(
            pages, picks or [], config["pool_labels"],
            {_canonical_live_pool_code(code) for code in hidden},
            event, assignment.get("venue_key", ""), race, decided,
        )
        totals = {_canonical_live_pool_code(row.get("pool_code")): row
                  for page in pages if page.get("type") == "pools" for row in page.get("entries", [])}
        for page in pages:
            row = totals.get(_probable_pool_code(page))
            if page.get("value_source") == "sdl-fallback" and row:
                page.update(pool_total=row.get("amount"), carry_in=row.get("carry_in", 0),
                            pool_total_at=row.get("amount_at"))
    _attach_sdl_actual_pool_totals(
        pages,
        state_data.get("events", {}),
        venue,
        assignment.get("meeting_date", ""),
        race,
    )
    accent = _venue_accent(gdi, venue, fallback_accent) if gdi else fallback_accent
    countdown = cache.get("timing", {}).get("countdown_target_at")
    for page in pages:
        # Per page, so a TV cycling two venues shows each in its own colour
        # and with its own countdown.
        page["venue_accent"] = accent
        page.update(_betting_state(state_data.get("events", {}), venue, assignment.get("meeting_date", ""), page.get("race_number")))
        if countdown and page.get("type") != "results":
            page["countdown_target_at"] = countdown
        if DISPLAY_SOURCE == "upstream":
            public_event = copy.deepcopy(page.get("event") or {})
            public_event["meet_name"] = public_event["track_name"] = upstream.display_label(venue)
            page["event"] = public_event
            if str(page.get("value_source", "")).startswith("recom"):
                page["value_source"] = "upstream" + page["value_source"][5:]
    if DISPLAY_SOURCE == "upstream" and event:
        event = {**event, "meet_name": upstream.display_label(venue), "track_name": upstream.display_label(venue)}
    return {
        "cache": cache,
        "pages": pages,
        "event": event,
        "mode": mode,
        "race": race,
        "venue": venue,
        "venue_key": assignment.get("venue_key", ""),
        "meeting_date": assignment.get("meeting_date", ""),
        "accent": accent,
    }


def _final_result(cache: dict[str, Any]) -> dict[str, Any] | None:
    """A venue's latest complete official result."""
    for key in ("result", "cycle_result"):
        result = cache.get(key)
        if isinstance(result, dict) and not result.get("more_to_come", True):
            return result
    return None


def _result_on_air(views: list[dict[str, Any]], now: float) -> dict[str, Any] | None:
    """The venue whose new result a TV cycling several venues shows now.

    Each new result gets its own override (RESULT_OVERRIDE_SECONDS per result
    page on this TV), one after another in the order they arrived: on 27/9 Hk
    Local Pool's and HK Direct's results (the same Hong Kong race) often came
    5-12 s apart, and the second would otherwise get only the rest of its time.
    """
    arrivals = []
    for view in views:
        result = _final_result(view["cache"])
        # Counted after this channel's unticked pools are removed.
        page_count = sum(1 for page in view["pages"] if page.get("type") == "results")
        if result and page_count:
            arrivals.append((float(result.get("first_received_at") or result.get("received_at") or 0), page_count, view))
    slot_end = 0.0
    for arrived, page_count, view in sorted(arrivals, key=lambda item: item[0]):
        start = max(arrived, slot_end)
        slot_end = start + RESULT_OVERRIDE_SECONDS * page_count
        if start <= now < slot_end:
            return view
    return None


@timed("display.build")
def _public_snapshot(channel_id: str) -> tuple[dict[str, Any], int]:
    channel = settings.channel(channel_id)
    gdi = _channel_gdi(channel_id)
    mix_channel = channel_id.lower() in MIX_CHANNEL_GDI
    if not channel or gdi is None:
        return {"error": "channel not found"}, 404
    config = settings.snapshot()
    now = time.time()
    hidden = set(channel.get("hidden_pool_codes", []))
    sdl_fallback = set(channel.get("sdl_fallback_pool_codes", []))
    mixed: list[dict[str, Any]] = []
    if mix_channel:
        # The venue mixed onto this TV's GDI; colours follow that GDI.
        cache = recom.secondary_snapshot(gdi)
    else:
        if channel_id.lower() in PUBLIC_CHANNEL_GDI:
            # A public screen cycles every venue the console mixes on its GDI.
            mixed = recom.mix_snapshots(gdi)
        cache = mixed[0] if mixed else recom.display_snapshot(gdi)
    state_data = _display_state_snapshot(mixed or ([cache] if cache else []), sdl_fallback)
    control = recom.page(gdi) if gdi else None  # Diagnostics only; it never selects a page.
    recom_status = recom.status()
    fallback_accent = channel.get("accent", "#17c3b2")
    views = [
        _venue_view(snapshot, state_data, config, hidden, gdi, now, fallback_accent, sdl_fallback)
        for snapshot in (mixed or ([cache] if cache else []))
    ]
    mix_mode = None
    if len(views) > 1:
        # A venue whose new official result has just come in takes the whole
        # TV for RESULT_OVERRIDE_SECONDS; otherwise one full cycle per venue
        # in turn (win > place > exotics > pool totals > results, then the
        # next venue). Each venue shows only its own result pages.
        queued = _result_on_air(views, now)
        view = queued or views[0]
        if queued:
            mix_mode = "cycle:result"
            pages = [page for page in view["pages"] if page.get("type") == "results"]
        else:
            mix_mode = "cycle"
            pages = [page for item in views for page in item["pages"]]
        rotation_key = f"{view['meeting_date']}:mix:{gdi}:" + (
            f"{view['venue_key']}:{_final_result(view['cache'])['race_number']}:results" if queued
            else "|".join(f"{item['venue_key']}:{item['race']}:{item['mode']}" for item in views)
        )
    elif views:
        view = views[0]
        pages = view["pages"]
        rotation_key = f"{view['meeting_date']}:{view['venue_key']}:{view['race']}:{view['mode']}"
    else:
        view = None
        pages = []
        rotation_key = None
    event = view["event"] if view else None
    mode = view["mode"] if view else "live"
    race = view["race"] if view else None
    cache = view["cache"] if view else cache
    assignment = cache.get("assignment", {}) if cache else {}
    venue = assignment.get("venue", "")
    stale = bool(cache.get("stale")) if cache else True
    timing = cache.get("timing", {}) if cache else {}
    coverage = [record.get("cache_key") for record in cache.get("pages", [])] if cache else []
    if cache and cache.get("result"):
        coverage.append("results")
    venue_accent = view["accent"] if view else _venue_accent(gdi, venue, fallback_accent)
    data_revision = int(cache.get("data_revision", 0) if cache else 0) + int(
        state_data.get("pool_total_revision", 0)
    ) + int(state_data.get("betting_status_revision", 0))
    if sdl_fallback:
        data_revision += int(state_data.get("revision", 0))
    if DISPLAY_SOURCE == "upstream":
        data_revision += upstream.context_revision
    payload = {
        "channel": channel,
        "venue_accent": venue_accent,
        "revision": data_revision,
        "rotation_key": rotation_key,
        "data_revision": data_revision,
        "page_duration_ms": 10_000,
        "control_source": "upstream-assignment" if DISPLAY_SOURCE == "upstream" else "recom-assignment",
        "data_source": "upstream-cache" if DISPLAY_SOURCE == "upstream" else "recom-cache",
        "display_receiver_port": upstream.port if DISPLAY_SOURCE == "upstream" else recom.port,
        "end_of_meeting_mode": mode,
        "carry_in_source": "upstream-cache" if DISPLAY_SOURCE == "upstream" else "recom-cache",
        "gdi": gdi,
        # "primary"/"secondary" while the console mixes venues on this GDI.
        "mix_role": assignment.get("mix_role"),
        # "cycle" when a public TV alternates full cycles of a mix.
        "mix_mode": mix_mode,
        "mix_venues": [item["venue"] for item in views] if mix_mode else None,
        "assigned_venue": (upstream.display_label(venue) if DISPLAY_SOURCE == "upstream" else venue) or None,
        "upstream_venue": venue or None,
        "standby": not bool(venue),
        "cache_coverage": coverage,
        "cache_page_count": len(coverage),
        # Preserve the upstream details for diagnostics and older panel/API
        # clients, but do not use them to choose the displayed page.
        "control_sequence": control.get("sequence") if control else None,
        "control_value_revision": control.get("value_revision") if control else None,
        "control_received_at": control.get("received_at") if control else None,
        "control_last_seen_at": assignment.get("last_seen_at") or (control.get("last_seen_at") if control else None),
        "control_page_type": assignment.get("upstream_page_type") or (control.get("page_type") if control else None),
        "minutes_to_race": timing.get("minutes_to_race"),
        "countdown_target_at": timing.get("countdown_target_at"),
        "control_stale": stale,
        "connected": bool(upstream.socket is not None) if DISPLAY_SOURCE == "upstream" else bool(recom_status.get("listening")),
        "replay": False,
        "sdl_stale": False,
        "stale": stale,
        "last_update": assignment.get("last_seen_at") or recom_status.get("last_packet_at"),
        "server_time": now,
        "event": event,
        "events": [event] if event else [],
        "current_race": race,
        "pages": pages,
        "loading": not bool(pages),
    }
    return payload, 200


# Every screen polls its TV once a second, and several screens can show the same
# TV (monitor, split view, open tabs). On 1/10 about 20 of them kept all 12
# waitress threads busy ("Task queue depth is 7") and starved the SDL reader,
# so each TV's payload is built at most once per this interval and shared.
DISPLAY_SHARE_SECONDS = 1.0
_shared_displays: dict[str, tuple[float, dict[str, Any], int]] = {}
_shared_display_locks: dict[str, threading.Lock] = {}


def _shared_public_snapshot(channel_id: str) -> tuple[dict[str, Any], int]:
    key = channel_id.lower()
    with _display_lock:
        lock = _shared_display_locks.setdefault(key, threading.Lock())
    # One build per TV at a time: screens asking meanwhile wait and share it.
    with lock:
        shared = _shared_displays.get(key)
        if shared and time.monotonic() - shared[0] < DISPLAY_SHARE_SECONDS:
            return shared[1], shared[2]
        payload, status = (_hkjc_pool_snapshot(key.split("/")[1]), 200) if key in {"hkjc/local", "hkjc/esi"} else _public_snapshot(channel_id)
        _shared_displays[key] = (time.monotonic(), payload, status)
        return payload, status


def _forget_shared_displays() -> None:
    _shared_displays.clear()


def _hkjc_pool_snapshot(pool):
    """Reuse tote rendering and configured filters without changing any TV."""
    key = "hongkong" if pool == "local" else "621hkdirect"
    cached = recom.venue_snapshot(key)
    config, now = settings.snapshot(), time.time()
    gdi = (cached or {}).get("assignment", {}).get("gdi")
    if not gdi and pool == "esi":
        gdi = (recom.venue_snapshot("hongkong") or {}).get("assignment", {}).get("gdi")
    channel = settings.channel(f"tv{gdi if pool == 'local' else gdi + 3}") if gdi else None
    accent = "#38bdf8" if pool == "local" else "#f05a78"
    sdl_fallback = set((channel or {}).get("sdl_fallback_pool_codes", []))
    state_data = _display_state_snapshot([cached], sdl_fallback) if cached else {"events": {}, "pool_total_revision": 0}
    view = _venue_view(cached, state_data, config, set((channel or {}).get("hidden_pool_codes", [])),
                       gdi, now, accent, sdl_fallback) if cached else None
    race = view["race"] if view else None
    last_update = (cached or {}).get("assignment", {}).get("last_seen_at")
    stale = bool((cached or {}).get("stale", True))
    if pool == "esi" and view and view["mode"] == "live" and any(
        str(page.get("value_source", "")).startswith("sdl") for page in view["pages"]
    ):
        own = _event_for_recom(state_data["events"], "RSTC HK ESI")
        if own and own.get("performance_date") == view["meeting_date"]:
            last_update = own.get("races", {}).get(str(race), {}).get("updated_at") or last_update
            stale = not last_update or now - float(last_update) > config.get("stale_seconds", 60)
    return {
        "channel": {"id": f"hkjc/{pool}", "name": "HK LOCAL" if pool == "local" else "HK ESI", "accent": accent},
        "venue_accent": accent, "assigned_venue": view["venue"] if view else None,
        "standby": not bool(cached), "current_race": race, "event": view["event"] if view else None,
        "pages": view["pages"] if view else [], "page_duration_ms": 10_000,
        "rotation_key": f"{view['meeting_date']}:{key}:{race}:{view['mode']}" if view else None,
        "data_revision": int((cached or {}).get("data_revision", 0)) + int(state_data["pool_total_revision"]) + int(state_data.get("betting_status_revision", 0)) + upstream.context_revision + (int(state_data.get("revision", 0)) if sdl_fallback else 0),
        "data_source": "upstream-cache" if DISPLAY_SOURCE == "upstream" else "recom-cache",
        "gdi": gdi, "display_receiver_port": upstream.port if DISPLAY_SOURCE == "upstream" else recom.port,
        "control_stale": stale, "stale": stale, "last_update": last_update,
        "server_time": now, "countdown_target_at": (cached or {}).get("timing", {}).get("countdown_target_at"),
        "connected": False, "replay": False,
    }


@app.get("/api/display/hkjc/<pool>")
def api_hkjc_pool(pool):
    if pool not in {"local", "esi"}:
        abort(404)
    payload, status = _shared_public_snapshot(f"hkjc/{pool}")
    response = jsonify(payload)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def _hkjc_context():
    cached = recom.venue_snapshot("hongkong")
    today = recom._meeting_day(time.time())
    assignment = (cached or {}).get("assignment", {})
    # Non-result HK LOCAL receipts alone select the race. HK ESI, an old
    # result in the rotation and the wall clock must never advance it.
    race = (cached or {}).get("race_number") if (cached or {}).get("timing") else None
    name = str(assignment.get("venue") or "").lower().replace(" ", "")
    venue = "HV" if "happyvalley" in name or "hapval" in name else "ST" if "shatin" in name else None
    if DISPLAY_SOURCE == "upstream":
        with upstream.lock:
            if upstream.context_day == today:
                venue = {"happyvalley": "HV", "shatin": "ST"}.get(upstream.track) or venue
    with _display_lock:
        for key in list(_hkjc_races):
            if key[0] != today:
                del _hkjc_races[key]
        if isinstance(race, int):
            key = (today, venue)
            # A delayed live page must not take the runner panel backward.
            race = max(race, _hkjc_races.get(key, race))
            _hkjc_races[key] = race
    return {"meeting_date": assignment.get("meeting_date") or today, "venue_code": venue,
            "venue": {"HV": "Happy Valley", "ST": "Sha Tin"}.get(venue, "Hong Kong"),
            "race_number": race, "trigger": "HK Local", "tote_stale": bool((cached or {}).get("stale", True))}


@app.get("/api/hkjc")
def api_hkjc():
    context = _hkjc_context()
    info = hkjc_runners.snapshot(context["meeting_date"], context["venue_code"], context["race_number"])
    response = jsonify({"context": context, "racing": info, "server_time": time.time()})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/display/<channel_id>")
def api_display(channel_id: str):
    payload, status = _shared_public_snapshot(channel_id)
    # The clock the screen syncs to stays this request's.
    response = jsonify({**payload, "server_time": time.time()} if status == 200 else payload)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@app.get("/api/status")
@login_required
def api_status():
    state.prune_events(datetime.now().astimezone().date().isoformat())
    data = state.diagnostics_snapshot()
    return jsonify(
        {
            "feed": feed.status(),
            "recom": _display_feed_status(),
            "display_source": DISPLAY_SOURCE,
            "upstream": upstream.status() if DISPLAY_SOURCE == "upstream" else None,
            "recom_diagnostics": recom_udp.status() if DISPLAY_SOURCE == "upstream" else None,
            "recom_results": result_archive.status(),
            "end_of_meeting": end_of_meeting.status(),
            "launcher": _launcher_status(),
            "performance": metrics.snapshot(),
            "state": {
                "revision": data["revision"],
                "last_valid_at": data["last_valid_at"],
                "parse_errors": data["parse_errors"],
                "checksum_errors": data["checksum_errors"],
                "pool_total_revision": data["pool_total_revision"],
                "message_counts": data["message_counts"],
                "unknown_message_counts": data["unknown_message_counts"],
                "unknown_pool_counts": data["unknown_pool_counts"],
                "expired_event_count": data["expired_event_count"],
            },
        }
    )


def _display_feed_status() -> dict[str, Any]:
    """Existing panel shape, but always describing the selected display feed."""
    status = recom.status()
    if DISPLAY_SOURCE == "upstream":
        bus = upstream.status()
        status.update(listening=bus["listening"], udp_host="127.0.0.1", udp_port=upstream.port,
                      source="upstream", restore=bus["restore"])
        for display in status.get("displays", {}).values():
            display["venue"] = upstream.display_label(display.get("venue", ""))
        status["mixes"] = {gdi: [upstream.display_label(venue) for venue in venues]
                           for gdi, venues in status.get("mixes", {}).items()}
        status["secondary"] = {gdi: upstream.display_label(venue)
                               for gdi, venue in status.get("secondary", {}).items()}
    return status


@app.get("/api/events")
@login_required
def api_events():
    state.prune_events(datetime.now().astimezone().date().isoformat())
    data = state.event_index()
    events = []
    for event in data["events"].values():
        current = select_current_race(event)
        events.append(
            {
                "id": event["id"],
                "meet_name": event["meet_name"],
                "track_name": event["track_name"],
                "performance_number": event["performance_number"],
                "performance_date": event["performance_date"],
                "race_count": event["race_count"],
                "current_race": current,
                "races": [
                    {"number": int(key), "status": value.get("status", "UNKNOWN")}
                    for key, value in sorted(event["races"].items(), key=lambda item: int(item[0]))
                ],
                "updated_at": event["updated_at"],
            }
        )
    return jsonify({"events": sorted(events, key=lambda item: item["updated_at"], reverse=True)})


@app.get("/api/channels")
@login_required
def api_channels():
    config = settings.snapshot()
    state.prune_events(datetime.now().astimezone().date().isoformat())
    state_data = state.event_index()
    # One checkbox per pool: SDL's DD/P03/P04 are REcom's DBL/PK3/PK4.
    pool_codes = {_canonical_live_pool_code(code) for code in config["pool_labels"]}
    for event in state_data["events"].values():
        for race in event.get("races", {}).values():
            pool_codes.update(_canonical_live_pool_code(code) for code in race.get("pools", {}))
            pool_codes.update(_canonical_live_pool_code(code) for code in race.get("guarantees", {}))
    return jsonify(
        {
            "channels": list(config["channels"].values()),
            "channel_gdis": CHANNEL_GDI,
            "mix_channel_gdis": MIX_CHANNEL_GDI,
            "public_channel_gdis": PUBLIC_CHANNEL_GDI,
            "tv_targets": list(TV_TARGETS),
            "pool_labels": config["pool_labels"],
            "pool_codes": sorted(pool_codes),
        }
    )


@app.post("/api/displays/open")
@login_required
@csrf_required
def open_display_on_tv():
    supplied = request.get_json(silent=True) or {}
    channel_id = str(supplied.get("channel_id", "")).strip().lower()
    target_tv = str(supplied.get("target_tv", "")).strip().lower()
    if not settings.channel(channel_id):
        return jsonify({"error": "channel not found"}), 404
    if target_tv not in TV_TARGETS:
        return jsonify({"error": "target TV must be tv7, tv8 or tv9"}), 400
    try:
        launched = _open_channel_on_tv(channel_id, target_tv)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({"ok": True, "channel_id": channel_id, "target_tv": target_tv, "launcher": launched})


def _validated_channel(
    channel_id: str,
    supplied: dict[str, Any],
    existing: dict[str, Any] | None = None,
    position: int = 1,
) -> dict[str, Any]:
    base = existing or {
        "id": channel_id,
        "name": channel_id.upper(),
        "accent": preset_channel_accent(channel_id, position),
        "hidden_pool_codes": [],
    }
    hidden = supplied.get("hidden_pool_codes", base.get("hidden_pool_codes", []))
    if not isinstance(hidden, list):
        raise ValueError("hidden_pool_codes must be a list")
    fallback = supplied.get("sdl_fallback_pool_codes", base.get("sdl_fallback_pool_codes", []))
    if not isinstance(fallback, list) or any(not isinstance(code, str) for code in fallback):
        raise ValueError("sdl_fallback_pool_codes must be a list of pool codes")
    return {
        "id": channel_id,
        "name": str(supplied.get("name", base["name"])).strip()[:80] or channel_id.upper(),
        "accent": preset_channel_accent(channel_id, position),
        "hidden_pool_codes": sorted(
            {
                str(code).strip().upper()[:8]
                for code in hidden
                if str(code).strip()
            }
        ),
        "sdl_fallback_pool_codes": sorted({_canonical_live_pool_code(code.strip().upper()[:8])
                                           for code in fallback if code.strip()}),
    }


@app.post("/api/channels")
@login_required
@csrf_required
def create_channel():
    return jsonify({"error": "TV1-TV3 use the fixed configured REcom GDI routing"}), 400


@app.put("/api/channels")
@login_required
@csrf_required
def update_channels():
    supplied = request.get_json(silent=True) or {}
    supplied_channels = supplied.get("channels")
    if not isinstance(supplied_channels, list):
        return jsonify({"error": "channels must be a list"}), 400

    config = settings.snapshot()
    channel_ids = list(config["channels"])
    supplied_by_id: dict[str, dict[str, Any]] = {}
    for item in supplied_channels:
        if not isinstance(item, dict):
            return jsonify({"error": "each channel must be an object"}), 400
        channel_id = str(item.get("id", ""))
        if channel_id not in config["channels"]:
            return jsonify({"error": f"unknown channel: {channel_id or '(missing id)'}"}), 400
        if channel_id in supplied_by_id:
            return jsonify({"error": f"duplicate channel: {channel_id}"}), 400
        supplied_by_id[channel_id] = item
    if set(supplied_by_id) != set(channel_ids):
        return jsonify({"error": "save must include every configured channel"}), 400

    try:
        validated = {
            channel_id: _validated_channel(
                channel_id,
                supplied_by_id[channel_id],
                config["channels"][channel_id],
                channel_ids.index(channel_id) + 1,
            )
            for channel_id in channel_ids
        }
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    saved = settings.put_channels(validated)
    with _display_lock:
        _frozen_outputs.clear()
    _forget_shared_displays()
    return jsonify({"channels": [saved[channel_id] for channel_id in channel_ids]})


@app.put("/api/channels/<channel_id>")
@login_required
@csrf_required
def update_channel(channel_id: str):
    existing = settings.channel(channel_id)
    if not existing:
        return jsonify({"error": "channel not found"}), 404
    supplied = request.get_json(silent=True) or {}
    channel_ids = list(settings.snapshot()["channels"])
    position = channel_ids.index(channel_id) + 1
    try:
        validated = _validated_channel(channel_id, supplied, existing, position)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    saved = settings.put_channel(channel_id, validated)
    with _display_lock:
        _frozen_outputs.pop(channel_id, None)
    _forget_shared_displays()
    return jsonify(saved)


@app.delete("/api/channels/<channel_id>")
@login_required
@csrf_required
def delete_channel(channel_id: str):
    return jsonify({"error": "TV1-TV3 use the fixed configured REcom GDI routing"}), 400


@app.put("/api/pool-labels")
@login_required
@csrf_required
def update_pool_labels():
    supplied = request.get_json(silent=True) or {}
    labels = supplied.get("pool_labels")
    if not isinstance(labels, dict):
        return jsonify({"error": "pool_labels must be an object"}), 400
    return jsonify({"pool_labels": settings.set_pool_labels(labels)})


@app.get("/api/captures")
@login_required
def api_captures():
    return jsonify({"captures": capture.list_files(), "replay": feed.status()["replay"]})


@app.post("/api/replay")
@login_required
@csrf_required
def api_replay():
    supplied = request.get_json(silent=True) or {}
    try:
        feed.start_replay(str(supplied.get("filename", "")), float(supplied.get("speed", 10)))
    except (ValueError, RuntimeError) as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "replay": feed.status()["replay"]})


@app.post("/api/replay/stop")
@login_required
@csrf_required
def api_replay_stop():
    feed.stop_replay()
    return jsonify({"ok": True})


def run() -> None:
    # Reconstruct today's last-good venue cache before the live REcom socket
    # opens, so a restart cannot briefly show yesterday's or an empty race.
    if DISPLAY_SOURCE == "upstream":
        upstream.restore_today()
    else:
        recom.restore_today()
    feed.start()
    if DISPLAY_SOURCE == "upstream":
        upstream.start()
        recom_udp.start()  # diagnostics only; no duplicate capture or direct cache changes
    else:
        recom.start()
    http_host = os.environ.get("TOTE_HTTP_HOST", "0.0.0.0")
    http_port = int(os.environ.get("TOTE_HTTP_PORT", "8010"))
    try:
        from waitress import serve

        serve(app, host=http_host, port=http_port, threads=12)
    except ImportError:
        app.run(host=http_host, port=http_port, debug=False, use_reloader=False, threaded=True)


def shutdown() -> None:
    # Stop both producers before closing either queue. A clean stop drains
    # captures; forced termination can lose the short in-memory tail.
    upstream.stop()
    if recom_udp is not recom:
        recom_udp.stop()
    recom.stop()
    feed.stop()
    capture.close()
    if recom_capture is not None:
        recom_capture.close()


atexit.register(shutdown)


if __name__ == "__main__":
    run()
