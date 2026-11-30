"""Ordered, bounded capture I/O with persistent handles and short batches."""

from collections import deque
import logging
import threading
import time

from performance import metrics


class CaptureBuffer:
    def __init__(self, name, max_bytes=8 * 1024 * 1024, max_records=4096,
                 batch_bytes=64 * 1024, batch_seconds=.1):
        self.name = name
        self.max_bytes = max_bytes
        self.max_records = max_records
        self.batch_bytes = batch_bytes
        self.batch_seconds = batch_seconds
        self._condition = threading.Condition()
        self._queue = deque()
        self._thread = None
        self._closing = False
        self._pending_bytes = 0
        self._pending_records = 0
        self._high_water_bytes = 0
        self._backpressure = 0
        self._persisted_bytes = 0
        self._persisted_records = 0
        self._write_errors = 0
        self._last_error = ""
        self._oldest_at = None

    def enqueue(self, path, encoded):
        if len(encoded) > self.max_bytes:
            raise ValueError("Capture record exceeds the bounded write buffer")
        started = time.perf_counter()
        with self._condition:
            pressured = False
            while (self._pending_bytes + len(encoded) > self.max_bytes
                   or self._pending_records >= self.max_records):
                if self._closing:
                    raise RuntimeError("Capture writer is closing")
                if not pressured:
                    self._backpressure += 1
                    pressured = True
                self._condition.wait(.1)
            if self._closing:
                raise RuntimeError("Capture writer is closing")
            if self._pending_records == 0:
                self._oldest_at = time.monotonic()
            self._queue.append((path, encoded, time.monotonic()))
            self._pending_bytes += len(encoded)
            self._pending_records += 1
            self._high_water_bytes = max(self._high_water_bytes, self._pending_bytes)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name=f"{self.name}-capture-writer", daemon=True)
                self._thread.start()
            self._condition.notify_all()
        metrics.record(f"capture.enqueue.{self.name}", time.perf_counter() - started)

    def _open(self, path):
        # Batches are already assembled in memory. Unbuffered writes avoid
        # another hidden buffer and make successful-write accounting exact.
        return path.open("ab", buffering=0)

    def _run(self):
        handle = None
        current_path = None
        try:
            while True:
                with self._condition:
                    while not self._queue:
                        if self._closing:
                            return
                        self._condition.wait()
                    deadline = self._queue[0][2] + self.batch_seconds
                    while (not self._closing and self._pending_bytes < self.batch_bytes
                           and time.monotonic() < deadline):
                        self._condition.wait(max(0, deadline - time.monotonic()))
                    path = self._queue[0][0]
                    chunks = []
                    size = 0
                    while self._queue and self._queue[0][0] == path:
                        if chunks and size + len(self._queue[0][1]) > self.batch_bytes:
                            break
                        _, encoded, _ = self._queue.popleft()
                        chunks.append(encoded)
                        size += len(encoded)
                encoded = b"".join(chunks)
                offset = 0
                # Keep a failed batch at the head, retry only its unwritten
                # suffix, and never allow later records to overtake it.
                while offset < len(encoded):
                    started = time.perf_counter()
                    try:
                        if handle is None or current_path != path:
                            if handle is not None:
                                handle.close()
                                handle = None
                            path.parent.mkdir(parents=True, exist_ok=True)
                            handle = self._open(path)
                            current_path = path
                        written = handle.write(memoryview(encoded)[offset:])
                        if not written:
                            raise OSError("Capture write made no progress")
                        offset += written
                    except OSError as exc:
                        with self._condition:
                            self._write_errors += 1
                            first_error = not self._last_error
                            self._last_error = str(exc)
                        if first_error:
                            logging.getLogger(__name__).error("%s capture disk error (retrying): %s", self.name, exc)
                        if handle is not None:
                            try:
                                handle.close()
                            except OSError:
                                pass
                            handle = None
                        # Timed condition wait rather than a busy retry. Errors/backlog
                        # stay visible through status even while producers wait.
                        with self._condition:
                            self._condition.wait(.25)
                    finally:
                        metrics.record(f"capture.disk.{self.name}", time.perf_counter() - started)
                with self._condition:
                    self._pending_bytes -= len(encoded)
                    self._pending_records -= len(chunks)
                    self._persisted_bytes += len(encoded)
                    self._persisted_records += len(chunks)
                    self._last_error = ""
                    self._oldest_at = self._queue[0][2] if self._queue else None
                    self._condition.notify_all()
        finally:
            if handle is not None:
                try:
                    handle.close()
                except OSError as exc:
                    with self._condition:
                        self._write_errors += 1
                        self._last_error = str(exc)
                    logging.getLogger(__name__).error("%s capture handle-close error: %s", self.name, exc)

    def flush(self, timeout=10):
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._pending_records:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
        return True

    def close(self, timeout=10):
        with self._condition:
            self._closing = True
            self._condition.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
        complete = thread is None or not thread.is_alive()
        if not complete:
            logging.getLogger(__name__).error("%s capture shutdown timed out; pending records: %s",
                                               self.name, self.status()["pending_records"])
        return complete

    def status(self):
        with self._condition:
            return {
                "enabled": True,
                "pending_records": self._pending_records,
                "pending_bytes": self._pending_bytes,
                "max_bytes": self.max_bytes,
                "max_records": self.max_records,
                "high_water_bytes": self._high_water_bytes,
                "backpressure_count": self._backpressure,
                "persisted_records": self._persisted_records,
                "persisted_bytes": self._persisted_bytes,
                "write_errors": self._write_errors,
                "last_error": self._last_error or None,
                "oldest_pending_seconds": round(time.monotonic() - self._oldest_at, 3) if self._oldest_at else 0,
                "closing": self._closing,
            }
