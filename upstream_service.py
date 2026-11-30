"""Receive the capture proxy's loopback bus; never connect to the tote.

Verified drawing pages reuse the venue/race cache. Other upstream messages
are bounded diagnostics, not guessed financial fields. SDL supplements keep
their existing explicit source labels and pool-boundary checks.
"""
from __future__ import annotations

import base64
from collections import Counter, OrderedDict
import copy
from datetime import datetime
import json
from pathlib import Path
import re
import socket
import threading
import time

from recom_service import KUALA_LUMPUR_TZ, RecomUdpService
from upstream_wire import FrameStream, drawing_datagram, unpack_frame


class UpstreamService:
    def __init__(self, cache: RecomUdpService, port=1237, directories=(), max_replay_mb=200):
        self.cache, self.port = cache, int(port)
        self.directories = [Path(path) for path in directories]
        self.max_replay_bytes = int(max_replay_mb) * 1024 ** 2
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.socket = None
        self.thread = None
        self.counters = Counter()
        self.markets = OrderedDict()
        self.track = None
        self.context_day = None
        self.context_revision = 0
        self.last_frame_at = None
        self.last_drawing_at = None
        self.last_error = None
        self.session_sequences = OrderedDict()
        self.restore_info = {"complete": False, "files": 0, "records": 0, "limited": False}

    def start(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
            sock.bind(("127.0.0.1", self.port))
            sock.settimeout(0.25)
        except Exception:
            sock.close()
            raise
        self.port = sock.getsockname()[1]
        self.socket = sock
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="upstream-display", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.socket:
            self.socket.close()
        if self.thread:
            self.thread.join(2)
        self.socket = None

    def _run(self):
        while not self.stop_event.is_set():
            try:
                packet, address = self.socket.recvfrom(65535)
                self.process_packet(packet, address[0])
            except socket.timeout:
                continue
            except OSError as exc:
                if not self.stop_event.is_set():
                    self.last_error = str(exc)
                break

    def _clear_assembly(self):
        with self.cache._lock:
            self.cache._assemblies.clear()

    def process_packet(self, packet: bytes, sender="127.0.0.1") -> bool:
        if sender != "127.0.0.1":
            self.counters["rejected_senders"] += 1
            return False
        try:
            session, sequence, stamp, frame, gap = unpack_frame(packet)
            now = time.time()
            if not 0 < stamp <= now + 30 or self.cache._meeting_day(stamp) != self.cache._meeting_day(now):
                raise ValueError("Upstream packet is not from today's meeting")
            with self.lock:
                previous = self.session_sequences.get(session)
                if previous is not None and sequence <= previous:
                    self.counters["duplicates"] += 1
                    return False
                if gap or (previous is not None and sequence != previous + 1):
                    self.counters["bus_gaps"] += 1
                    self._clear_assembly()
                if previous is None:
                    self._clear_assembly()
                self.session_sequences[session] = sequence
                self.session_sequences.move_to_end(session)
                while len(self.session_sequences) > 32:
                    self.session_sequences.popitem(last=False)
                return self.process_frame(frame, stamp)
        except (ValueError, TypeError, OverflowError):
            self.counters["malformed_packets"] += 1
            self._clear_assembly()
            return False

    def process_frame(self, frame: bytes, stamp: float, restoring=False) -> bool:
        if len(frame) < 10 or int.from_bytes(frame[:2], "little") != len(frame) or frame[7:9] != b"\rS":
            self.counters["malformed_frames"] += 1
            self._clear_assembly()
            return False
        with self.lock:
            day = self.cache._meeting_day(stamp)
            if day != self.context_day:
                self.context_day, self.track = day, None
                self.context_revision += 1
                self.markets.clear()
                self._clear_assembly()
            self.last_frame_at = stamp
            kind = frame[2:4]
            self.counters[f"type_{kind.hex()}"] += 1
            try:
                datagram = drawing_datagram(frame)
            except ValueError:
                self.counters["malformed_drawings"] += 1
                self._clear_assembly()
                return False
            if datagram:
                self.last_drawing_at = stamp
                return self.cache.process_datagram(
                    datagram, "upstream-tote", record_capture=False,
                    invoke_callback=not restoring, received_at=stamp, bypass_sender_filter=True,
                )
            body = frame[10:]
            # The HK Direct meeting setup in the supplied capture embeds HKH
            # as its underlying track. Never infer a pool's values from it.
            if kind == b"\x04\x20" and len(body) >= 8 and int.from_bytes(body[:2], "little") == 108:
                if body[6] == 14 and b"HK DIRECT" in body:
                    if re.search(rb"\bHKH\b", body):
                        self._set_track("happyvalley")
                    elif re.search(rb"\bHKS\b|SHA[ ]?TIN", body):
                        self._set_track("shatin")
            if kind == b"\x31\x22" and len(body) >= 4 and body[0] in (0x79, 0x7e):
                market = body[1]
                key = (market, "status" if body[0] == 0x79 else f"odds:{body[2]}")
                if body[0] == 0x79:
                    name = re.search(rb"(?:BETTING|OFFICIAL)\s+(\S+)", body[2:])
                    if self.track is None and name and name[1] == b"HKH":
                        self._set_track("happyvalley")
                    elif self.track is None and name and name[1] == b"HKS":
                        self._set_track("shatin")
                self.markets[key] = {
                    "market_id": market, "kind": key[1], "received_at": stamp,
                    "raw_text": body[2:].decode("ascii", errors="replace")[:256],
                    "display_eligible": False,
                }
                self.markets.move_to_end(key)
                while len(self.markets) > 256:
                    self.markets.popitem(last=False)
            return False

    def _set_track(self, track):
        if self.track != track:
            self.track = track
            self.context_revision += 1

    def display_label(self, venue: str) -> str:
        with self.lock:
            today = self.cache._meeting_day(time.time())
            track = self.track if self.context_day == today else None
        compact = re.sub(r"[^a-z0-9]", "", venue.lower())
        if compact in {"hklocalpool", "hongkonglocalpool", "hk"}:
            return {"happyvalley": "RSTC HK Hap val", "shatin": "RSTC HK sha Tin"}.get(track, venue)
        return "RSTC HK ESI" if compact == "621hkdirect" else venue

    def probable_source(self, fallback: str | None) -> str | None:
        """Select a track name only, never its pool totals/carry-ins."""
        with self.lock:
            if self.context_day != self.cache._meeting_day(time.time()):
                return None  # unknown track: do not silently assume Sha Tin
            return {"happyvalley": "HAPPY VALLEY ( HK)", "shatin": "SHA TIN ( HK)"}.get(self.track)

    def restore_today(self, day=None):
        day = day or datetime.now(KUALA_LUMPUR_TZ).date().isoformat()
        paths = []
        for directory in self.directories:
            if directory.is_dir():
                paths.extend(directory.glob("*.upstream.jsonl"))
                paths.extend(directory.glob("*/*.upstream.jsonl"))
        def order(path):
            try:
                with path.open("r", encoding="utf-8-sig") as handle:
                    record = json.loads(handle.readline(200_000))
                    stamp = datetime.fromisoformat(record["received_at"]).timestamp()
                    return stamp, str(path)
            except (OSError, ValueError, KeyError, TypeError):
                try:
                    return path.stat().st_mtime, str(path)
                except OSError:
                    return 0, str(path)
        paths = sorted(set(paths), key=order)[-128:]
        # Fixed byte/file bounds even if a capture folder has been left running
        # for weeks. Read once at startup, never on a browser request.
        selected, total = [], 0
        for path in reversed(paths):
            try:
                size = path.stat().st_size
            except OSError as exc:
                self.last_error = str(exc)
                continue
            if total + size > self.max_replay_bytes:
                self.restore_info["limited"] = True
                continue
            selected.append(path)
            total += size
        streams = OrderedDict()
        self.restore_info.update(complete=False, files=0, records=0)
        for path in reversed(selected):
            self.restore_info["files"] += 1
            try:
                with path.open("r", encoding="utf-8-sig") as handle:
                    while True:
                        line = handle.readline(200_001)
                        if not line:
                            break
                        if len(line) > 200_000:
                            # Bound memory even for a damaged multi-megabyte line.
                            while line and not line.endswith("\n"):
                                line = handle.readline(200_001)
                            self.counters["restore_malformed"] += 1
                            self._clear_assembly()
                            continue
                        try:
                            record = json.loads(line)
                            if not isinstance(record, dict):
                                raise ValueError("Capture record is not an object")
                            if record.get("schema") != "recom-upstream-v1" or record.get("kind") != "bytes" or record.get("direction") != "tote_to_recom":
                                continue
                            stamp = datetime.fromisoformat(record["received_at"]).timestamp()
                            if self.cache._meeting_day(stamp) != day:
                                continue
                            raw = base64.b64decode(record["raw_b64"], validate=True)
                            offset = record["offset"]
                            if len(raw) != record["byte_count"] or not isinstance(offset, int) or offset < 0:
                                raise ValueError("Invalid capture byte count")
                            key = record["session_id"]
                            if not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", key):
                                raise ValueError("Invalid capture session")
                            stream = streams.setdefault(key, FrameStream())
                            streams.move_to_end(key)
                            while len(streams) > 32:
                                streams.popitem(last=False)
                            before = stream.gaps, stream.discarded
                            frames = stream.feed(raw, offset)
                            if before != (stream.gaps, stream.discarded):
                                self._clear_assembly()
                            for frame in frames:
                                self.process_frame(frame, stamp, restoring=True)
                            self.restore_info["records"] += 1
                        except (ValueError, TypeError, KeyError, OverflowError):
                            self.counters["restore_malformed"] += 1
                            self._clear_assembly()
            except OSError as exc:
                self.last_error = str(exc)
        self._clear_assembly()
        self.restore_info["complete"] = True
        return copy.deepcopy(self.restore_info)

    def status(self):
        with self.lock:
            return {
                "listening": self.socket is not None, "udp_host": "127.0.0.1", "udp_port": self.port,
                "last_frame_at": self.last_frame_at, "last_drawing_at": self.last_drawing_at,
                "stale": not self.last_drawing_at or time.time() - self.last_drawing_at > self.cache.stale_seconds,
                "track": self.track if self.context_day == self.cache._meeting_day(time.time()) else None,
                "counters": dict(self.counters), "last_error": self.last_error,
                "restore": copy.deepcopy(self.restore_info), "markets": copy.deepcopy(list(self.markets.values())),
                "limitations": ["Raw market odds and binary financial records are diagnostic-only until validated."],
            }
