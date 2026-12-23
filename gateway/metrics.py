import math
import time
from collections import Counter, deque
from datetime import datetime, timezone


class Metrics:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.started = clock()
        self.samples = deque(maxlen=2048)
        self.history = deque(maxlen=100)
        self.seconds = Counter()
        self.statuses = Counter()
        self.cache = Counter({"HIT": 0, "MISS": 0, "BYPASS": 0})
        self.by_service = Counter()
        self.by_instance = Counter()
        self.total_ms = 0.0

    def _window(self):
        now = int(self.clock())
        for second in list(self.seconds):
            if second <= now - 60:
                del self.seconds[second]
        return now

    def record(self, method, path, status, elapsed_ms, cache, service, upstream):
        self.seconds[self._window()] += 1
        self.statuses[status] += 1
        if cache in self.cache:
            self.cache[cache] += 1
        if upstream:
            self.by_service[service] += 1
            self.by_instance[upstream] += 1
        self.total_ms += elapsed_ms
        self.samples.append(elapsed_ms)
        self.history.appendleft(dict(timestamp=datetime.now(timezone.utc).isoformat(), method=method,
                                     path=path, status=status, ms=round(elapsed_ms, 2), cache=cache, upstream=upstream))

    def snapshot(self):
        self._window()
        values = sorted(self.samples)
        def percentile(p):
            return round(values[math.ceil(p * len(values)) - 1], 2) if values else 0
        total = sum(self.statuses.values())
        success = sum(count for status, count in self.statuses.items() if status < 400)
        lookups = self.cache["HIT"] + self.cache["MISS"]
        return dict(total=total, successful=success, failed=total-success, rate_limited=self.statuses[429],
                    rps=sum(self.seconds.values()) / 60, avg_ms=self.total_ms / total if total else 0,
                    p50_ms=percentile(.50), p95_ms=percentile(.95), p99_ms=percentile(.99),
                    statuses=dict(self.statuses), cache=dict(self.cache),
                    hit_ratio=self.cache["HIT"] / lookups if lookups else 0,
                    by_service=dict(self.by_service), by_instance=dict(self.by_instance),
                    history=list(self.history), uptime=self.clock()-self.started)
