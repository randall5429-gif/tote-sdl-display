"""Bounded, in-memory timing diagnostics; never logs one line per frame."""

from collections import deque
from functools import wraps
import threading
import time


class TimingMetrics:
    def __init__(self, sample_limit=512, key_limit=64):
        self._lock = threading.Lock()
        self._series = {}
        self.sample_limit = sample_limit
        self.key_limit = key_limit

    def record(self, name, seconds):
        milliseconds = max(0.0, seconds * 1000)
        with self._lock:
            if name not in self._series:
                if len(self._series) >= self.key_limit:
                    return
                self._series[name] = [0, 0.0, 0.0, deque(maxlen=self.sample_limit)]
            series = self._series[name]
            series[0] += 1
            series[1] += milliseconds
            series[2] = max(series[2], milliseconds)
            series[3].append(milliseconds)

    def snapshot(self):
        with self._lock:
            copied = {name: (count, total, maximum, list(recent))
                      for name, (count, total, maximum, recent) in self._series.items()}
        result = {}
        for name, (count, total, maximum, recent) in copied.items():
            recent.sort()
            result[name] = {
                "count": count,
                "average_ms": round(total / count, 3),
                "max_ms": round(maximum, 3),
                "recent_p95_ms": round(recent[min(len(recent) - 1, int(len(recent) * .95))], 3),
                "recent_samples": len(recent),
            }
        return result

    def reset(self):
        """For isolated benchmarks only; the live API never resets timings."""
        with self._lock:
            self._series.clear()


metrics = TimingMetrics()


def timed(name):
    def decorate(function):
        @wraps(function)
        def measured(*args, **kwargs):
            started = time.perf_counter()
            try:
                return function(*args, **kwargs)
            finally:
                metrics.record(name, time.perf_counter() - started)
        return measured
    return decorate
