import asyncio
import math
import time
from collections import Counter

import httpx


class Samples:
    def __init__(self):
        self.latencies = []
        self.statuses = Counter()
        self.errors = Counter()
        self.cache = Counter()
        self.upstreams = Counter()

    async def request(self, client, path, headers):
        start = time.perf_counter()
        try:
            response = await client.get(path, headers=headers)
        except httpx.RequestError as exc:
            self.errors[type(exc).__name__] += 1
        else:
            self.statuses[response.status_code] += 1
            self.cache[response.headers.get("X-Cache", "UNKNOWN")] += 1
            if "X-Upstream" in response.headers:
                self.upstreams[response.headers["X-Upstream"]] += 1
        finally:
            self.latencies.append(1000 * (time.perf_counter() - start))

    def report(self, elapsed):
        latencies = sorted(self.latencies)
        completed = sum(self.statuses.values())
        success = sum(value for status, value in self.statuses.items() if 200 <= status < 300)
        lookups = self.cache["HIT"] + self.cache["MISS"]
        percentiles = {
            f"p{p}_ms": latencies[math.ceil(len(latencies) * p / 100) - 1] if latencies else None
            for p in (50, 95, 99)
        }
        return {
            "attempts": len(latencies), "completed_http": completed, "success_2xx": success,
            "http_failure": completed - success, "http_429": self.statuses[429],
            "transport_errors": dict(self.errors), "statuses": dict(self.statuses),
            "elapsed_seconds": elapsed, "completed_http_rps": completed / elapsed,
            "avg_ms": sum(latencies) / len(latencies) if latencies else None,
            **percentiles, "cache": dict(self.cache),
            "hit_ratio": self.cache["HIT"] / lookups if lookups else None,
            "forwarded_by_upstream": dict(self.upstreams),
        }


async def workload(client, path, count, concurrency, *, bypass=False, duration=None):
    samples = Samples()
    started = time.perf_counter()
    issued = 0
    headers = {"Cache-Control": "no-cache"} if bypass else {}

    async def worker():
        nonlocal issued
        while count is None or issued < count:
            if duration is not None and time.perf_counter() - started >= duration:
                return
            issued += 1
            await samples.request(client, path, headers)

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return {
        "path": path, "request_limit": count, "concurrency": concurrency,
        "duration_limit_s": duration, "request_cache_bypass": bypass,
        **samples.report(time.perf_counter() - started),
    }
