import unittest
from types import SimpleNamespace

import httpx

from gateway.reliability import Pool, check_health


def pool(algorithm="round_robin", clock=lambda: 0):
    route = SimpleNamespace(algorithm=algorithm, upstreams=("http://a", "http://b"),
                            failure_threshold=2, recovery_timeout=5, health_path="/health")
    return Pool(route, clock)


class SelectionTests(unittest.TestCase):
    def test_round_robin_and_health_filter(self):
        replicas = pool()
        for expected in ["a", "b", "a", "b"]:
            lease = replicas.acquire()
            self.assertEqual(lease.url, "http://" + expected)
            replicas.release(lease, False)
        replicas.replicas[0].healthy = False
        self.assertEqual(replicas.acquire().url, "http://b")
        replicas.replicas[1].healthy = False
        self.assertIsNone(replicas.acquire())

    def test_least_connections_uses_in_flight_requests(self):
        replicas = pool("least_connections")
        first, second = replicas.acquire(), replicas.acquire()
        self.assertNotEqual(first.url, second.url)
        replicas.release(second, False)
        third = replicas.acquire()
        self.assertEqual(third.url, second.url)
        replicas.release(third, False)
        replicas.release(first, False)
        self.assertEqual([r["active"] for r in replicas.snapshot()], [0, 0])

    def test_failure_threshold_and_exclusive_recovery_probe(self):
        now = 0
        replicas = pool(clock=lambda: now)
        replicas.replicas[1].healthy = False
        late_success = replicas.acquire()
        for _ in range(2):
            replicas.release(replicas.acquire(), True)
        replicas.release(late_success, False)
        self.assertEqual(replicas.snapshot()[0]["state"], "OPEN")
        self.assertIsNone(replicas.acquire())
        now = 5
        probe = replicas.acquire()
        self.assertEqual(replicas.snapshot()[0]["state"], "HALF_OPEN")
        self.assertIsNone(replicas.acquire())
        replicas.release(probe, True)
        self.assertIsNone(replicas.acquire())
        now = 10
        replicas.release(replicas.acquire(), False)
        snapshot = replicas.snapshot()[0]
        self.assertEqual((snapshot["state"], snapshot["failures"]), ("CLOSED", 0))


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_then_recovered_replica(self):
        replicas = pool()
        replica = replicas.replicas[0]
        status = 503

        def health(request):
            self.assertEqual(str(request.url), "http://a/health")
            return httpx.Response(status)

        async with httpx.AsyncClient(transport=httpx.MockTransport(health)) as client:
            await check_health(replica, "/health", client, 1)
            self.assertFalse(replica.healthy)
            status = 200
            await check_health(replica, "/health", client, 1)
            self.assertTrue(replica.healthy)
