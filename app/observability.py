"""Logging, correlation ids and in-process metrics (no extra dependencies).

* LOG_FORMAT=json emits one JSON object per line (for log shippers); default is readable text.
* Third-party HTTP loggers are forced to WARNING: httpx logs full URLs at INFO and Telegram's
  bot token is part of the URL path.
* Metrics are process-local counters exposed at GET /metrics (admin token required).
"""
import contextvars
import json
import logging
import os
import threading
import time
from collections import defaultdict

trace_id: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="-")


class _TraceFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.trace_id = trace_id.get()
        return True


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        d = {"ts": self.formatTime(record), "level": record.levelname, "logger": record.name,
             "msg": record.getMessage(), "trace": getattr(record, "trace_id", "-")}
        if record.exc_info:
            d["exc"] = self.formatException(record.exc_info)
        return json.dumps(d, ensure_ascii=False)


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.addFilter(_TraceFilter())
    if os.getenv("LOG_FORMAT", "text") == "json":
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(levelname)s: %(name)s [%(trace_id)s] %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    for noisy in ("httpx", "httpcore", "hpack", "asyncpg"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class Metrics:
    def __init__(self) -> None:
        self._c: dict[tuple, float] = defaultdict(float)
        self._lock = threading.Lock()

    def inc(self, name: str, value: float = 1, **labels: str) -> None:
        with self._lock:
            self._c[(name, tuple(sorted(labels.items())))] += value

    def observe(self, name: str, seconds: float, **labels: str) -> None:
        self.inc(f"{name}_seconds_sum", seconds, **labels)
        self.inc(f"{name}_seconds_count", 1, **labels)

    def render(self) -> str:
        with self._lock:
            items = sorted(self._c.items())
        lines = []
        for (name, labels), v in items:
            lab = ",".join(f'{k}="{val}"' for k, val in labels)
            lines.append(f"mytron_{name}{{{lab}}} {v}" if lab else f"mytron_{name} {v}")
        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        with self._lock:
            self._c.clear()


metrics = Metrics()


class Timer:
    def __enter__(self):
        self.t = time.perf_counter()
        return self

    def __exit__(self, *exc):
        self.seconds = time.perf_counter() - self.t
