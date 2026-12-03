from contextlib import contextmanager
from dataclasses import asdict, dataclass
from threading import Lock
from time import monotonic_ns


@dataclass
class Counter:
    requests: int = 0
    errors: int = 0
    total_latency_ms: int = 0
    max_latency_ms: int = 0

    def snapshot(self) -> dict[str, int]:
        values = asdict(self)
        total = values.pop("total_latency_ms")
        values["avg_latency_ms"] = total // self.requests if self.requests else 0
        return values


class Metrics:
    def __init__(self) -> None:
        self._lock = Lock()
        self._counters = {
            name: Counter() for name in ("image_bands", "sam_infer", "sam_warm")
        }

    @contextmanager
    def measure(self, name: str):
        start = monotonic_ns()
        ok = False
        try:
            yield
            ok = True
        finally:
            elapsed = (monotonic_ns() - start) // 1_000_000
            with self._lock:
                counter = self._counters[name]
                counter.requests += 1
                counter.errors += not ok
                counter.total_latency_ms += elapsed
                counter.max_latency_ms = max(counter.max_latency_ms, elapsed)

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {
                name: counter.snapshot() for name, counter in self._counters.items()
            }
