import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from redis.asyncio import Redis
from starlette.requests import Request
from starlette.responses import Response

from gateway.storage import Storage


def get_request(query=b"", method="GET", headers=()):
    return Request({"type": "http", "method": method, "scheme": "http", "path": "/sample",
                    "server": ("localhost", 80), "query_string": query, "headers": list(headers)})


def sample_route():
    return SimpleNamespace(name=uuid4().hex, upstreams=["http://example"], prefix="/sample",
                           cache_ttl=10, capacity=3, refill_rate=0.01)


class CacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_cache_key_boundaries_and_bypass(self):
        storage = Storage(AsyncMock())
        route = sample_route()
        key = storage.cache_key(route, get_request())
        self.assertIsNotNone(key)
        self.assertNotEqual(key, storage.cache_key(route, get_request(b"q=a")))
        self.assertNotEqual(key, storage.cache_key(sample_route(), get_request()))
        for name, value in [(b"authorization", b"Bearer a"), (b"cookie", b"user=a"),
                            (b"cache-control", b"no-cache"), (b"cache-control", b"no-store")]:
            with self.subTest(name=name, value=value):
                self.assertIsNone(storage.cache_key(route, get_request(headers=[(name, value)])))
        self.assertIsNone(storage.cache_key(route, get_request(method="POST")))
        route.cache_ttl = 0
        self.assertIsNone(storage.cache_key(route, get_request()))

    async def test_rejects_uncacheable_responses(self):
        redis = AsyncMock()
        storage = Storage(redis)
        for headers in [{"Cache-Control": "private"}, {"Set-Cookie": "user=a"}, {"Vary": "*"},
                        {"Cache-Control": "no-store"}, {"Cache-Control": "no-cache"}]:
            with self.subTest(headers=headers):
                self.assertFalse(await storage.put("key", sample_route(), Response(headers=headers)))
        self.assertFalse(await storage.put("key", sample_route(), Response(status_code=404)))
        redis.set.assert_not_awaited()

    async def test_cache_round_trip_with_binary_body(self):
        redis = AsyncMock()
        redis.get.return_value = None
        storage = Storage(redis)
        self.assertIsNone(await storage.get("key"))
        response = Response(b"\xff\x03", headers={"X-Instance-ID": "one"})
        self.assertTrue(await storage.put("key", sample_route(), response))
        redis.get.return_value = redis.set.await_args.args[1]
        restored = await storage.get("key")
        self.assertEqual(restored.body, response.body)
        self.assertEqual(restored.headers.raw, response.headers.raw)


@unittest.skipUnless(os.getenv("TEST_REDIS_URL"), "set TEST_REDIS_URL for real Redis tests")
class RedisIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.redis = Redis.from_url(os.environ["TEST_REDIS_URL"])
        self.addAsyncCleanup(self.redis.aclose)
        self.storage = Storage(self.redis)
        self.route = sample_route()

    async def test_concurrent_consumers_do_not_overspend(self):
        results = await asyncio.gather(*(self.storage.limit(self.route, "one") for _ in range(24)))
        self.assertEqual(sum(allowed for allowed, _, _ in results), 3)
        self.assertTrue(all(retry > 0 for allowed, _, retry in results if not allowed))
        self.assertTrue((await self.storage.limit(self.route, "two"))[0])

    async def test_token_refill_and_cache_expiry(self):
        self.route.capacity = 1
        self.route.refill_rate = 1
        self.route.cache_ttl = 1
        self.assertTrue((await self.storage.limit(self.route, "one"))[0])
        self.assertFalse((await self.storage.limit(self.route, "one"))[0])
        key = self.storage.cache_key(self.route, get_request())
        await self.storage.put(key, self.route, Response(b"hello"))
        self.assertEqual((await self.storage.get(key)).body, b"hello")
        await asyncio.sleep(1.1)
        self.assertIsNone(await self.storage.get(key))
        self.assertTrue((await self.storage.limit(self.route, "one"))[0])
