import asyncio
import time
from dataclasses import dataclass
from typing import Protocol

import httpx


class CircuitBreaker:
    def __init__(self, threshold, recovery_timeout, clock=time.monotonic):
        self.threshold = threshold
        self.recovery_timeout = recovery_timeout
        self.clock = clock
        self.state = "CLOSED"
        self.failures = 0
        self.generation = 0
        self.opened_at = 0.0

    def eligible(self):
        if self.state == "OPEN":
            return self.clock() - self.opened_at >= self.recovery_timeout
        return self.state == "CLOSED"

    def reserve(self):
        if self.state == "OPEN":
            self.state = "HALF_OPEN"
        return self.generation

    def complete(self, generation, failed):
        if self.generation != generation:
            return
        if self.state == "HALF_OPEN":
            self.generation += 1
            if failed is None:
                self.state = "OPEN"
                return
        if failed is None:
            return
        if not failed:
            self.state = "CLOSED"
            self.failures = 0
            return
        self.failures += 1
        if self.state == "HALF_OPEN" or self.failures >= self.threshold:
            self.state = "OPEN"
            self.opened_at = self.clock()
            self.generation += 1


@dataclass
class Replica:
    url: str
    breaker: CircuitBreaker
    healthy: bool = True
    active: int = 0
    forwarded: int = 0

    def eligible(self):
        return self.healthy and self.breaker.eligible()


class BalancingStrategy(Protocol):
    def select(self, replicas: list[Replica]) -> Replica | None: ...


class RoundRobin:
    def __init__(self):
        self.cursor = 0

    def select(self, replicas):
        for offset in range(len(replicas)):
            index = (self.cursor + offset) % len(replicas)
            if replicas[index].eligible():
                self.cursor = (index + 1) % len(replicas)
                return replicas[index]
        return None


class LeastConnections:
    def select(self, replicas):
        eligible = (replica for replica in replicas if replica.eligible())
        return min(eligible, key=lambda r: (r.active, r.forwarded), default=None)


@dataclass(frozen=True)
class Lease:
    replica: Replica
    generation: int

    @property
    def url(self):
        return self.replica.url


class Pool:
    def __init__(self, route, clock=time.monotonic):
        self.route = route
        strategies = {"round_robin": RoundRobin, "least_connections": LeastConnections}
        self.strategy: BalancingStrategy = strategies[route.algorithm]()
        self.replicas = [
            Replica(url, CircuitBreaker(route.failure_threshold, route.recovery_timeout, clock))
            for url in route.upstreams
        ]

    def acquire(self):
        replica = self.strategy.select(self.replicas)
        if replica is None:
            return None
        generation = replica.breaker.reserve()
        replica.active += 1
        replica.forwarded += 1
        return Lease(replica, generation)

    def release(self, lease, failed):
        lease.replica.active -= 1
        lease.replica.breaker.complete(lease.generation, failed)

    def snapshot(self):
        return [
            {
                "url": r.url,
                "healthy": r.healthy,
                "active": r.active,
                "state": r.breaker.state,
                "failures": r.breaker.failures,
                "forwarded": r.forwarded,
            }
            for r in self.replicas
        ]


async def check_health(replica, path, client, timeout):
    try:
        response = await client.get(replica.url + path, timeout=timeout, follow_redirects=False)
        replica.healthy = response.is_success
    except httpx.RequestError:
        replica.healthy = False


async def monitor(pools, client, interval, timeout):
    targets = [(r, pool.route.health_path) for pool in pools for r in pool.replicas]
    while True:
        await asyncio.gather(*(check_health(r, path, client, timeout) for r, path in targets))
        await asyncio.sleep(interval)
