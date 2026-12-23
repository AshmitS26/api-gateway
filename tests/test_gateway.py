import os
import unittest
from contextlib import AsyncExitStack
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from redis.exceptions import ConnectionError as RedisConnectionError

from gateway.config import Config, Route
from gateway.main import create_app
from gateway.metrics import Metrics
from gateway.router import RouteTable


CATALOG = Route(name="catalog", prefix="/api/items", upstreams=("http://replica",),
                methods=("GET", "POST"), algorithm="round_robin", capacity=20, refill_rate=2,
                cache_ttl=10, timeout=1, failure_threshold=2, recovery_timeout=5, health_path="/health")


class RoutingTests(unittest.TestCase):
    def test_longest_prefix_with_boundaries(self):
        nested = replace(CATALOG, name="offers", prefix="/api/items/offers")
        table = RouteTable([CATALOG, nested])
        self.assertIs(table.match("/api/items/offers/2"), nested)
        self.assertIs(table.match("/api/items/offers-extra"), CATALOG)
        self.assertIs(table.match("/api/items"), CATALOG)
        self.assertIsNone(table.match("/api/items2"))

    def test_rolling_metrics_and_lifetime_totals(self):
        now = 0
        metrics = Metrics(lambda: now)
        for status, latency, cache in [(200, 1, "MISS"), (200, 2, "HIT"), (429, 10, "BYPASS")]:
            metrics.record("GET", "/items", status, latency, cache, "catalog", "http://one" if cache == "MISS" else None)
        snapshot = metrics.snapshot()
        self.assertEqual(snapshot["p50_ms"], 2)
        self.assertEqual(snapshot["p95_ms"], 10)
        self.assertEqual(snapshot["p99_ms"], 10)
        self.assertAlmostEqual(snapshot["avg_ms"], 13 / 3)
        self.assertEqual(snapshot["hit_ratio"], .5)
        self.assertEqual(snapshot["rps"], 3 / 60)
        self.assertEqual(snapshot["by_service"], {"catalog": 1})
        now = 60
        self.assertEqual(metrics.snapshot()["rps"], 0)
        self.assertEqual(metrics.snapshot()["total"], 3)


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.status = 200
        self.failure = None

        def upstream(request):
            if request.url.path == "/health":
                return httpx.Response(200)
            self.calls.append(request)
            if self.failure:
                raise self.failure("fixture", request=request)
            return httpx.Response(self.status, content=b"from service",
                                  headers={"Connection": "X-Remove", "X-Remove": "one", "X-Instance-ID": "alpha"})

        stack = AsyncExitStack()
        self.addAsyncCleanup(stack.aclose)
        http = await stack.enter_async_context(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
        redis = self.redis = AsyncMock()
        cache_values = {}

        def store(key, value, **kwargs):
            cache_values[key] = value

        redis.get.side_effect = cache_values.get
        redis.set.side_effect = store
        redis.eval.return_value = (1, 19, 0)
        self.app = create_app(Config(10, 1, (CATALOG,)), redis, http)
        await stack.enter_async_context(self.app.router.lifespan_context(self.app))
        self.client = await stack.enter_async_context(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://gateway"))

    async def test_route_and_method_errors_are_not_forwarded(self):
        self.assertEqual((await self.client.get("/api/items-x")).status_code, 404)
        denied = await self.client.delete("/api/items")
        self.assertEqual(denied.status_code, 405)
        self.assertIn("GET", denied.headers["allow"])
        self.assertEqual(self.calls, [])
        self.redis.eval.assert_not_awaited()

    async def test_local_failure_control_is_reserved_under_catch_all(self):
        route = replace(CATALOG, prefix="/")
        self.app.state.routes = RouteTable([route])
        response = await self.client.post("/demo/failure", json={"enabled": True})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.calls, [])

    async def test_request_response_forwarding(self):
        self.status = 201
        response = await self.client.post("/api/items?q=a%20b&q=c", content=b'{"id":2}',
                                          headers={"Connection": "X-Strip", "X-Strip": "value",
                                                   "Content-Type": "application/json"})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.content, b"from service")
        self.assertNotIn("x-remove", response.headers)
        self.assertEqual(response.headers["x-instance-id"], "alpha")
        self.assertEqual(len(self.calls), 1)
        request = self.calls[0]
        self.assertEqual((request.method, str(request.url)), ("POST", "http://replica/api/items?q=a%20b&q=c"))
        self.assertEqual(request.content, b'{"id":2}')
        self.assertEqual(request.headers["content-type"], "application/json")
        self.assertNotIn("x-strip", request.headers)

    async def test_cache_outcomes_and_internal_traffic_exclusion(self):
        miss = await self.client.get("/api/items")
        hit = await self.client.get("/api/items")
        bypass = await self.client.get("/api/items", headers={"Cookie": "id=one"})
        self.assertEqual([r.headers["x-cache"] for r in (miss, hit, bypass)], ["MISS", "HIT", "BYPASS"])
        for path in ("/gateway/metrics", "/gateway/config", "/gateway/health"):
            self.assertEqual((await self.client.get(path)).status_code, 200)
        stats = (await self.client.get("/gateway/metrics")).json()
        self.assertEqual((stats["total"], stats["successful"], stats["failed"]), (3, 3, 0))
        self.assertEqual(stats["by_instance"], {"http://replica": 2})

    async def test_limiter_failure_and_rejection(self):
        self.redis.eval.return_value = (0, 0, 2)
        denied = await self.client.get("/api/items")
        self.assertEqual(denied.status_code, 429)
        self.assertEqual(denied.headers["retry-after"], "2")
        key = self.redis.eval.await_args.args[2]
        await self.client.get("/api/items", headers={"X-Forwarded-For": "203.0.113.40"})
        self.assertEqual(self.redis.eval.await_args.args[2], key)
        self.redis.eval.side_effect = RedisConnectionError()
        self.assertEqual((await self.client.get("/api/items")).status_code, 503)
        self.assertFalse(self.calls)

    async def test_cache_read_error_falls_back_to_proxy(self):
        self.redis.get.side_effect = RedisConnectionError()
        response = await self.client.get("/api/items")
        self.assertEqual((response.status_code, response.headers["x-cache"]), (200, "BYPASS"))
        self.assertEqual(len(self.calls), 1)

    async def test_timeout_connection_failure_and_open_circuit(self):
        self.failure = httpx.ReadTimeout
        self.assertEqual((await self.client.post("/api/items")).status_code, 504)
        self.failure = httpx.ConnectError
        self.assertEqual((await self.client.post("/api/items")).status_code, 502)
        self.assertEqual((await self.client.post("/api/items")).status_code, 503)
        self.assertEqual(len(self.calls), 2)
        instance = self.app.state.proxy.pools["catalog"].snapshot()[0]
        self.assertEqual((instance["active"], instance["state"]), (0, "OPEN"))

    async def test_only_server_errors_trip_breaker(self):
        self.status = 404
        for _ in range(3):
            self.assertEqual((await self.client.get("/api/items")).status_code, 404)
        self.status = 500
        for expected in [500, 500, 503]:
            self.assertEqual((await self.client.get("/api/items")).status_code, expected)


@unittest.skipUnless(os.getenv("TEST_GATEWAY_URL"), "set TEST_GATEWAY_URL for live stack tests")
class LiveStackTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_services_and_cache(self):
        async with httpx.AsyncClient(base_url=os.environ["TEST_GATEWAY_URL"], trust_env=False) as client:
            self.assertTrue((await client.get("/gateway/health")).json()["redis"])
            for path in ["/api/users/1", "/api/orders/1"]:
                response = await client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn("x-instance-id", response.headers)
            params = {"search": "demo-" + uuid4().hex}
            for outcome in ["MISS", "HIT"]:
                response = await client.get("/api/products", params=params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["x-cache"], outcome)
