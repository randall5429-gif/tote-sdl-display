"""TCP receiver, capture rotation, and safe offline replay."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from sdl_protocol import CHECKSUM_LENGTH, HEADER_LENGTH, ETX, STX, FrameDecoder, SDLMessage, SDLParseError, parse_frame
from tote_state import ToteState
from capture_buffer import CaptureBuffer
from performance import timed


class CaptureWriter:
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
        self._last_digest: OrderedDict[tuple[Any, ...], tuple[bytes, float]] = OrderedDict()
        self._max_dedupe_keys = 8192
        self._segment: Path | None = None
        self._segment_stem = ""
        self._segment_bytes = 0
        self.written_records = 0
        self.written_bytes = 0
        self.skipped_duplicates = 0
        self.skipped_daily_limit = 0
        self._buffer = CaptureBuffer("sdl") if buffered else None

    def write(
        self,
        raw_frame: bytes,
        peer: str,
        valid: bool,
        error: str = "",
        dedupe_key: tuple[Any, ...] | None = None,
        *,
        dedupe_payload: bytes | None = None,
        heartbeat_seconds: float = 0,
    ) -> str:
        now = datetime.now().astimezone()
        tick = time.monotonic()
        digest = hashlib.blake2b(
            raw_frame if dedupe_payload is None else dedupe_payload, digest_size=16
        ).digest()
        with self._lock:
            self._sync_day_locked(now)
            previous = self._last_digest.get(dedupe_key) if dedupe_key is not None else None
            if previous is not None:
                self._last_digest.move_to_end(dedupe_key)
                if previous[0] == digest and (
                    heartbeat_seconds <= 0 or tick - previous[1] < heartbeat_seconds
                ):
                    self.skipped_duplicates += 1
                    return "duplicate"
            # Unchanged repeats never need base64/JSON encoding or a file open.
            record = {
                "received_at": now.isoformat(timespec="milliseconds"),
                "peer": peer,
                "valid": valid,
                "error": error,
                "raw_b64": base64.b64encode(bytes([STX]) + raw_frame + bytes([ETX])).decode("ascii"),
            }
            encoded = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
            if self._daily_bytes + len(encoded) > self.daily_max_bytes:
                self.skipped_daily_limit += 1
                return "daily_limit"
            path = self._segment_locked(now)
            try:
                self._append(path, encoded)
            except FileNotFoundError:
                # The captures folder was emptied while running.
                self.directory.mkdir(parents=True, exist_ok=True)
                self._segment = None
                path = self._segment_locked(now)
                self._append(path, encoded)
            self._segment_bytes += len(encoded)
            if dedupe_key is not None:
                self._last_digest[dedupe_key] = (digest, tick)
                self._last_digest.move_to_end(dedupe_key)
                if len(self._last_digest) > self._max_dedupe_keys:
                    self._last_digest.popitem(last=False)
            self._daily_bytes += len(encoded)
            self.written_records += 1
            self.written_bytes += len(encoded)
            return "written"

    @timed("capture.submit.sdl")
    def _append(self, path: Path, encoded: bytes) -> None:
        if self._buffer:
            self._buffer.enqueue(path, encoded)
        else:
            with path.open("ab") as handle:
                handle.write(encoded)

    def flush(self, timeout: float = 10) -> bool:
        return self._buffer.flush(timeout) if self._buffer else True

    def close(self, timeout: float = 10) -> bool:
        return self._buffer.close(timeout) if self._buffer else True

    def _sync_day_locked(self, now: datetime) -> None:
        stem = now.strftime("%Y-%m-%d")
        if stem == self._active_day:
            return
        self._active_day = stem
        self._last_digest.clear()
        self._daily_bytes = sum(
            path.stat().st_size for path in self.directory.glob(f"{stem}*.sdl.jsonl") if path.is_file()
        )
        self._cleanup_locked(now)

    def _segment_locked(self, now: datetime) -> Path:
        # Runs on the SDL reader thread for every frame: look the segment up
        # again only when the day changes or it is full, not by checking every
        # one of the day's segments per frame (15 by 12:51 on 1/10).
        stem = now.strftime("%Y-%m-%d")
        if self._segment is not None and self._segment_stem == stem and self._segment_bytes >= self.max_bytes:
            # Reserved bytes include queued writes, which may not yet be on
            # disk. Advance from the reserved segment, not its stat().
            name = self._segment.name.removesuffix(".sdl.jsonl")
            index = int(name[len(stem) + 1:]) + 1 if name != stem else 2
            self._segment = self.directory / f"{stem}-{index}.sdl.jsonl"
            self._segment_bytes = self._segment.stat().st_size if self._segment.exists() else 0
        if self._segment is None or self._segment_stem != stem or self._segment_bytes >= self.max_bytes:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._segment = self._current_path(now)
            self._segment_stem = stem
            self._segment_bytes = self._segment.stat().st_size if self._segment.exists() else 0
        return self._segment

    def _current_path(self, now: datetime | None = None) -> Path:
        stem = (now or datetime.now()).strftime("%Y-%m-%d")
        base = self.directory / f"{stem}.sdl.jsonl"
        if not base.exists() or base.stat().st_size < self.max_bytes:
            return base
        index = 2
        while True:
            candidate = self.directory / f"{stem}-{index}.sdl.jsonl"
            if not candidate.exists() or candidate.stat().st_size < self.max_bytes:
                return candidate
            index += 1

    def cleanup(self) -> None:
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            now = datetime.now().astimezone()
            self._sync_day_locked(now)
            self._cleanup_locked(now)

    def _cleanup_locked(self, now: datetime) -> None:
        cutoff = now - timedelta(days=self.retention_days)
        for path in self.directory.glob("*.sdl.jsonl"):
            try:
                if datetime.fromtimestamp(path.stat().st_mtime).astimezone() < cutoff:
                    path.unlink()
            except OSError:
                continue

    def status(self) -> dict[str, Any]:
        # Approximate counters are safe to read without the producer lock.
        # In particular, diagnostics must work during disk back-pressure.
        return {
            "directory": str(self.directory),
            "retention_days": self.retention_days,
            "segment_max_bytes": self.max_bytes,
            "daily_max_bytes": self.daily_max_bytes,
            "today_bytes": self._daily_bytes if self._active_day == datetime.now().astimezone().strftime("%Y-%m-%d") else 0,
            "written_records": self.written_records,
            "written_bytes": self.written_bytes,
            "skipped_duplicates": self.skipped_duplicates,
            "skipped_daily_limit": self.skipped_daily_limit,
            "buffer": self._buffer.status() if self._buffer else {"enabled": False},
        }

    def list_files(self) -> list[dict[str, Any]]:
        self.directory.mkdir(parents=True, exist_ok=True)
        result = []
        for path in sorted(self.directory.glob("*.sdl.jsonl"), reverse=True):
            stat = path.stat()
            result.append(
                {
                    "name": path.name,
                    "bytes": stat.st_size,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(),
                }
            )
        return result


class FeedService:
    CAPTURE_DISCOVERY_TYPES = {"BI", "RI"}
    CAPTURE_DETAIL_TYPES = {"CI", "SP", "PB", "TF", "PT", "CC", "FN", "RS", "PY", "PG", "CO"}

    def __init__(
        self,
        state: ToteState,
        capture: CaptureWriter,
        host: str = "0.0.0.0",
        port: int = 7001,
        assigned_event_ids: Callable[[], set[str]] | None = None,
        mode: str = "listen",
        remote_host: str = "",
        remote_port: int = 0,
    ) -> None:
        self.state = state
        self.capture = capture
        self.host = host
        self.port = port
        self.mode = "client" if str(mode).lower() == "client" else "listen"
        self.remote_host = remote_host
        self.remote_port = int(remote_port)
        self.assigned_event_ids = assigned_event_ids
        self.connected = False
        self.peer = ""
        self.started_at: float | None = None
        self.last_connect_at: float | None = None
        self.last_disconnect_at: float | None = None
        self.received_bytes = 0
        self.received_frames = 0
        self.valid_frames = 0
        self.frame_processing_errors = 0
        self.capture_skipped_irrelevant = 0
        self.capture_skipped_unassigned = 0
        self.capture_skipped_errors = 0
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._active: socket.socket | None = None
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._client_threads: set[threading.Thread] = set()
        self._ready = threading.Event()
        self.listener_error = ""
        self.connection_error = ""
        self.connect_attempts = 0
        self.replay_status: dict[str, Any] = {"active": False, "file": "", "processed": 0}
        self._replay_stop = threading.Event()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._ready.clear()
        self.listener_error = ""
        self.started_at = time.time()
        self.capture.cleanup()
        target = self._connect_loop if self.mode == "client" else self._serve
        self._thread = threading.Thread(target=target, name="sdl-tcp-receiver", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=3):
            raise RuntimeError("SDL receiver did not start within three seconds")
        if self.listener_error:
            raise RuntimeError(self.listener_error)

    def _connect_loop(self) -> None:
        if not self.remote_host or not self.remote_port:
            self.listener_error = "SDL client mode requires a remote host and port"
            self._ready.set()
            return
        self._ready.set()
        while not self._stop.is_set():
            client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client.settimeout(5.0)
            self.connect_attempts += 1
            try:
                client.connect((self.remote_host, self.remote_port))
                client.settimeout(2.0)
                peer = f"{self.remote_host}:{self.remote_port}"
                with self._lock:
                    self._active = client
                    self.connected = True
                    self.peer = peer
                    self.last_connect_at = time.time()
                    self.connection_error = ""
                self._read_client(client, peer)
            except OSError as exc:
                with self._lock:
                    self.connection_error = str(exc)
                try:
                    client.close()
                except OSError:
                    pass
            if not self._stop.wait(2.0):
                continue

    def stop(self) -> None:
        self._stop.set()
        self.stop_replay()
        with self._lock:
            for sock in (self._active, self._listener):
                if sock:
                    try:
                        sock.close()
                    except OSError:
                        pass
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        with self._lock:
            clients = list(self._client_threads)
        for thread in clients:
            if thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2)

    def _serve(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.host, self.port))
            self.port = int(listener.getsockname()[1])
            listener.listen(5)
            listener.settimeout(1.0)
            with self._lock:
                self._listener = listener
            self._ready.set()
            while not self._stop.is_set():
                try:
                    client, address = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
                client.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client.settimeout(2.0)
                peer = f"{address[0]}:{address[1]}"
                with self._lock:
                    previous = self._active
                    self._active = client
                    self.connected = True
                    self.peer = peer
                    self.last_connect_at = time.time()
                    if previous and previous is not client:
                        try:
                            previous.close()
                        except OSError:
                            pass
                thread = threading.Thread(
                    target=self._read_client, args=(client, peer), name=f"sdl-client-{peer}", daemon=True
                )
                with self._lock:
                    self._client_threads.add(thread)
                thread.start()
        except OSError as exc:
            self.listener_error = f"Could not listen on {self.host}:{self.port}: {exc}"
            self._ready.set()
        finally:
            try:
                listener.close()
            except OSError:
                pass
            with self._lock:
                if self._listener is listener:
                    self._listener = None

    def _read_client(self, client: socket.socket, peer: str) -> None:
        decoder = FrameDecoder()
        try:
            while not self._stop.is_set():
                try:
                    chunk = client.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                self.received_bytes += len(chunk)
                for frame in decoder.feed(chunk):
                    try:
                        self.process_frame(frame, peer)
                    except Exception as exc:
                        # A malformed-but-parseable message, transient capture
                        # failure or future message variant must not terminate
                        # the TCP reader and apply back-pressure to TCP2TCP.
                        self.frame_processing_errors += 1
                        self.connection_error = f"SDL frame processing error: {exc}"
                        self.state.note_error(self.connection_error)
        except OSError as exc:
            with self._lock:
                if self._active is client:
                    self.connection_error = str(exc)
        finally:
            try:
                client.close()
            except OSError:
                pass
            with self._lock:
                if self._active is client:
                    self._active = None
                    self.connected = False
                    self.peer = ""
                    self.last_disconnect_at = time.time()
                self._client_threads.discard(threading.current_thread())

    @timed("feed.frame")
    def process_frame(self, frame: bytes, peer: str = "replay", record_capture: bool = True) -> bool:
        self.received_frames += 1
        try:
            message = parse_frame(frame)
        except SDLParseError as exc:
            self.state.note_error(str(exc))
            if record_capture:
                # Retain raw diagnostic samples marked invalid. Replay
                # validates them again against the current parser.
                self.capture_skipped_errors += 1
                # Keep distinct failures and periodic samples; repeated bad
                # frames still increment the parser/diagnostic counters.
                error_key = ("invalid", hashlib.blake2b(frame, digest_size=16).digest())
                self.capture.write(
                    frame, peer, False, error=str(exc),
                    dedupe_key=error_key, heartbeat_seconds=300,
                )
            return False
        self.state.apply(message)
        self.valid_frames += 1
        if record_capture:
            self._capture_message(message, frame, peer)
        return True

    def _capture_message(self, message: SDLMessage, frame: bytes, peer: str) -> None:
        # Keep every type/meeting and every change, with one key per card
        # race rather than the header race used to transmit the whole card.
        message_type = message.header.message_type
        pool_code = str(message.data.get("pool_code", ""))
        race_number = 0 if message_type in {"BI", "CC", "CO", "PG"} else message.header.race_number
        if message_type == "CI":
            race_number = message.data["race"]["race_number"]
        key = (
            "valid", message.header.event_id, message.header.version,
            message_type, race_number, pool_code,
            message.data.get("performance_date"),
        )
        payload = frame[HEADER_LENGTH:-CHECKSUM_LENGTH]
        heartbeat_seconds = 0
        if message_type == "RI":
            # Only the feed clock is redundant. Date, post time, track,
            # condition and betting status must still trigger a capture.
            payload = payload[:8] + payload[14:]
            heartbeat_seconds = 60
        self.capture.write(
            frame, peer, True, dedupe_key=key,
            dedupe_payload=payload, heartbeat_seconds=heartbeat_seconds,
        )

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "tcp_host": self.host,
                "tcp_port": self.port,
                "mode": self.mode,
                "remote_host": self.remote_host,
                "remote_port": self.remote_port,
                "connected": self.connected,
                "peer": self.peer,
                "started_at": self.started_at,
                "last_connect_at": self.last_connect_at,
                "last_disconnect_at": self.last_disconnect_at,
                "received_bytes": self.received_bytes,
                "received_frames": self.received_frames,
                "valid_frames": self.valid_frames,
                "frame_processing_errors": self.frame_processing_errors,
                "listener_error": self.listener_error,
                "connection_error": self.connection_error,
                "connect_attempts": self.connect_attempts,
                "capture": {
                    **self.capture.status(),
                    "skipped_irrelevant": self.capture_skipped_irrelevant,
                    "skipped_unassigned": self.capture_skipped_unassigned,
                    "skipped_errors": self.capture_skipped_errors,
                    "discovery_types": sorted(self.CAPTURE_DISCOVERY_TYPES),
                    "detail_types": sorted(self.CAPTURE_DETAIL_TYPES),
                },
                "replay": dict(self.replay_status),
            }

    def start_replay(self, filename: str, speed: float = 10.0) -> None:
        if self.connected:
            raise RuntimeError("disconnect the live TCP feed before starting replay")
        path = (self.capture.directory / filename).resolve()
        if path.parent != self.capture.directory.resolve() or not path.is_file():
            raise ValueError("capture file not found")
        if self.replay_status["active"]:
            raise RuntimeError("a replay is already active")
        self._replay_stop.clear()
        self.replay_status = {"active": True, "file": path.name, "processed": 0}
        threading.Thread(
            target=self._run_replay, args=(path, max(0.1, min(float(speed), 100.0))), daemon=True
        ).start()

    def stop_replay(self) -> None:
        self._replay_stop.set()

    def _run_replay(self, path: Path, speed: float) -> None:
        previous_at: datetime | None = None
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if self._replay_stop.is_set():
                        break
                    try:
                        record = json.loads(line)
                        # Historical validity reflects the parser in use at
                        # capture time. Revalidate so fixed layouts can be
                        # recovered, while bad checksums remain rejected.
                        received_at = datetime.fromisoformat(record["received_at"])
                        if previous_at:
                            delay = min(max((received_at - previous_at).total_seconds() / speed, 0), 2)
                            if self._replay_stop.wait(delay):
                                break
                        previous_at = received_at
                        raw = base64.b64decode(record["raw_b64"])
                        if raw[:1] == bytes([STX]) and raw[-1:] == bytes([ETX]):
                            if self.process_frame(raw[1:-1], "replay", record_capture=False):
                                self.replay_status["processed"] += 1
                    except (KeyError, ValueError, json.JSONDecodeError):
                        continue
        finally:
            self.replay_status["active"] = False
