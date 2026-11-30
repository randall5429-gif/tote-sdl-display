"""Persistent configuration with atomic JSON writes and password hashing."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from pathlib import Path
from typing import Any


# Display label per pool code, all in capitals. REcom's codes first; then
# SDL's own codes for the same pools (DD = DBL, P03/P04 = PK3/PK4), labelled
# alike; then the multi-race pools the SDL specification lists but no capture
# has shown yet.
DEFAULT_POOL_LABELS = {
    "EX": "EXA",
    "QU": "FCT",
    "TRI": "TRF",
    "SPR": "QAT",
    "OMN": "QPS",
    "TRO": "TRIO",
    "WIN": "WIN",
    "PLC": "PLA",
    "SHW": "SHOW",
    "DBL": "DBL",
    "PK3": "PICK 3",
    "PK4": "PICK 4",
    "PK6": "PICK 6",
    "DD": "DAILY DOUBLE",
    "P03": "PICK 3",
    "P04": "PICK 4",
    "P06": "PICK 6",
    "JP": "JACKPOT",
    "PP": "PLACEPOT",
    "SC6": "SCOOP 6",
    "S6S": "SCOOP 6 SOCCER",
    "6UP": "SIX UP",
    "SV6": "SURVIVOR 6",
}
# Earlier default labels, replaced once when an install upgrades to
# POOL_LABELS_VERSION. A label the operator sets afterwards is kept.
SUPERSEDED_POOL_LABELS = {"DD": {"DD", "DBL"}, "P04": {"PK4"}}
POOL_LABELS_VERSION = 2

# High-contrast accents selected for the dark public display: one per GDI
# (blue, rose, green), used by all three of its screens. They avoid the red
# reserved for scratches and the yellow/gold reserved for tote values and
# favourites.
CHANNEL_ACCENTS = ("#38bdf8", "#f05a78", "#4ade80", "#c084fc")
# Per GDI 1-3: tv1-tv3 its main venue, tv4-tv6 the venue the console mixes in
# beside it, tv7-tv9 its public screen (the GDI as the console sends it).
REQUIRED_DISPLAY_CHANNELS = ("tv1", "tv2", "tv3", "tv4", "tv5", "tv6", "tv7", "tv8", "tv9")
# Daily capture allowance per capture (SDL and REcom each), in MB.
CAPTURE_DAILY_DEFAULT_MB = 4000
CAPTURE_DAILY_MAX_MB = 10000
# A new channel first takes its pool selection from this one: a public screen
# from its GDI's main TV, a new mixed-venue screen from TV4 (the first one).
PUBLIC_CHANNEL_SOURCES = {"tv7": "tv1", "tv8": "tv2", "tv9": "tv3", "tv5": "tv4", "tv6": "tv4"}
# Channel layout 2 (1/10): TV4-TV6 mixed venues, TV7-TV9 public. Layout 1
# (29/9) had TV4 as the only mixed screen and TV5-TV7 as the public screens,
# whose settings move to TV7-TV9.
CHANNEL_LAYOUT_VERSION = 2
LAYOUT_1_PUBLIC_MOVES = {"tv7": "tv9", "tv6": "tv8", "tv5": "tv7"}


def preset_channel_accent(channel_id: str, position: int = 1) -> str:
    """Return the fixed palette colour for a numbered channel.

    A trailing channel number wins: each GDI keeps one colour across its
    three screens (tv1, tv4 and tv7 for GDI 1, and so on). The insertion
    position is used for custom IDs that do not end in a number.
    """
    match = re.search(r"(\d+)$", str(channel_id))
    number = int(match.group(1)) if match and int(match.group(1)) > 0 else max(1, int(position))
    return CHANNEL_ACCENTS[(number - 1) % 3]


def default_settings() -> dict[str, Any]:
    return {
        "secret_key": secrets.token_urlsafe(48),
        "password_hash": "",
        "pool_labels": dict(DEFAULT_POOL_LABELS),
        "stale_seconds": 60,
        "capture_retention_days": 3,
        "capture_max_mb": 50,
        "capture_daily_max_mb": CAPTURE_DAILY_DEFAULT_MB,
        "channels": {
            "tv1": {
                "id": "tv1",
                "name": "TV 1",
                "accent": CHANNEL_ACCENTS[0],
                "hidden_pool_codes": [],
                "sdl_fallback_pool_codes": [],
            }
        },
    }


class SettingsStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._data = self._load()

    def _load(self) -> dict[str, Any]:
        data = default_settings()
        if self.path.exists():
            try:
                supplied = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(supplied, dict):
                    data.update({k: v for k, v in supplied.items() if k != "channels"})
                    if isinstance(supplied.get("channels"), dict):
                        data["channels"] = supplied["channels"]
            except (OSError, json.JSONDecodeError):
                pass
        self._normalize(data)
        return data

    def _normalize(self, data: dict[str, Any]) -> None:
        data.setdefault("secret_key", secrets.token_urlsafe(48))
        data.setdefault("password_hash", "")
        data.pop("logwatch_enabled", None)
        data.pop("logwatch_directory", None)
        data.pop("result_interrupt_seconds", None)
        # Capture policy v2 deliberately caps legacy installations that used
        # the original 14-day default and had no overall daily limit.
        data["capture_retention_days"] = max(
            1, min(int(data.get("capture_retention_days", 3)), 3)
        )
        data["capture_max_mb"] = max(1, min(int(data.get("capture_max_mb", 50)), 100))
        # Capture policy v4: captures keep every REcom datagram and every SDL
        # message type. Since 28/9 SDL arrives directly over Tcp2Tcp at about
        # 54 KB/s (29/9), which could fill 1000 MB in a few hours, so
        # installations still on an earlier default (250 or 1000 MB) get the
        # 4000 MB daily allowance per capture (SDL and REcom each).
        daily_mb = int(data.get("capture_daily_max_mb", CAPTURE_DAILY_DEFAULT_MB))
        if daily_mb in (250, 1000):
            daily_mb = CAPTURE_DAILY_DEFAULT_MB
        data["capture_daily_max_mb"] = max(25, min(daily_mb, CAPTURE_DAILY_MAX_MB))
        labels = data.setdefault("pool_labels", {})
        if int(data.get("pool_labels_version", 1)) < POOL_LABELS_VERSION:
            for code, old_labels in SUPERSEDED_POOL_LABELS.items():
                if labels.get(code) in old_labels:
                    labels[code] = DEFAULT_POOL_LABELS[code]
            data["pool_labels_version"] = POOL_LABELS_VERSION
        for code, label in list(labels.items()):
            # Labels are always capitals ("Daily Double" -> "DAILY DOUBLE").
            labels[code] = re.sub(r"\s+", " ", str(label).strip()).upper()[:16]
        for code, label in DEFAULT_POOL_LABELS.items():
            labels.setdefault(code, label)
        channels = data.setdefault("channels", {})
        if int(data.get("channel_layout_version", 1)) < CHANNEL_LAYOUT_VERSION:
            # Layout 1's public TV5-TV7 become TV7-TV9 (highest first, so
            # nothing is overwritten); TV5/TV6 are then new mixed screens.
            if "tv5" in channels:
                for old, new in LAYOUT_1_PUBLIC_MOVES.items():
                    moved = channels.pop(old, None)
                    if moved is not None:
                        default_name = f"TV {old[2:]}"
                        moved.update(id=new, name=f"TV {new[2:]}" if moved.get("name") in (None, default_name) else moved["name"])
                        channels[new] = moved
            data["channel_layout_version"] = CHANNEL_LAYOUT_VERSION
        for channel_id in list(channels):
            if channel_id not in REQUIRED_DISPLAY_CHANNELS:
                del channels[channel_id]
        # Keep the fixed channels' stable URLs present on both new and
        # upgraded installations.
        for number, channel_id in enumerate(REQUIRED_DISPLAY_CHANNELS, start=1):
            source = channels.get(PUBLIC_CHANNEL_SOURCES.get(channel_id, ""), {})
            channels.setdefault(
                channel_id,
                {
                    "id": channel_id,
                    "name": f"TV {number}",
                    "accent": preset_channel_accent(channel_id, number),
                    "hidden_pool_codes": list(source.get("hidden_pool_codes", [])),
                },
            )
        # TV1-TV9 in order, however they were stored.
        channels = data["channels"] = {channel_id: channels[channel_id] for channel_id in REQUIRED_DISPLAY_CHANNELS}
        for position, (channel_id, channel) in enumerate(channels.items(), start=1):
            channel.setdefault("id", channel_id)
            channel.setdefault("name", channel_id.upper())
            # Palette colours are intentionally not operator-editable. This
            # also migrates installations that have older custom colours.
            channel["accent"] = preset_channel_accent(channel_id, position)
            hidden = channel.get("hidden_pool_codes", [])
            if not isinstance(hidden, list):
                hidden = []
            channel["hidden_pool_codes"] = sorted(
                {
                    str(code).strip().upper()[:8]
                    for code in hidden
                    if str(code).strip()
                }
            )
            fallback = channel.get("sdl_fallback_pool_codes", [])
            channel["sdl_fallback_pool_codes"] = sorted({
                str(code).strip().upper()[:8] for code in fallback if str(code).strip()
            }) if isinstance(fallback, list) else []
            for obsolete in ("event_id", "event_ids", "race_override", "pinned_page", "playlist", "durations"):
                channel.pop(obsolete, None)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            temporary.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(temporary, self.path)

    def has_password(self) -> bool:
        with self._lock:
            return bool(self._data.get("password_hash"))

    def set_password(self, password: str) -> None:
        salt = secrets.token_bytes(16)
        derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310_000)
        value = "pbkdf2_sha256$310000${}${}".format(
            base64.b64encode(salt).decode("ascii"), base64.b64encode(derived).decode("ascii")
        )
        with self._lock:
            self._data["password_hash"] = value
            self.save()

    def verify_password(self, password: str) -> bool:
        with self._lock:
            value = self._data.get("password_hash", "")
        try:
            algorithm, rounds, salt_text, digest_text = value.split("$", 3)
            if algorithm != "pbkdf2_sha256":
                return False
            salt = base64.b64decode(salt_text)
            expected = base64.b64decode(digest_text)
            supplied = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(rounds))
            return hmac.compare_digest(supplied, expected)
        except (ValueError, TypeError):
            return False

    def channel(self, channel_id: str) -> dict[str, Any] | None:
        with self._lock:
            channel = self._data["channels"].get(channel_id)
            return copy.deepcopy(channel) if channel else None

    def put_channel(self, channel_id: str, value: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._data["channels"][channel_id] = copy.deepcopy(value)
            self._normalize(self._data)
            self.save()
            return copy.deepcopy(self._data["channels"][channel_id])

    def put_channels(self, values: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Replace several validated channels in one atomic settings write."""
        with self._lock:
            for channel_id, value in values.items():
                self._data["channels"][channel_id] = copy.deepcopy(value)
            self._normalize(self._data)
            self.save()
            return {
                channel_id: copy.deepcopy(self._data["channels"][channel_id])
                for channel_id in values
            }

    def delete_channel(self, channel_id: str) -> bool:
        with self._lock:
            if channel_id not in self._data["channels"]:
                return False
            del self._data["channels"][channel_id]
            self.save()
            return True

    def set_pool_labels(self, labels: dict[str, str]) -> dict[str, str]:
        cleaned = {}
        for code, label in labels.items():
            code = str(code).strip().upper()[:8]
            label = re.sub(r"\s+", " ", str(label).strip()).upper()[:16]
            if code and label:
                cleaned[code] = label
        with self._lock:
            self._data["pool_labels"] = cleaned
            self.save()
            return dict(cleaned)
