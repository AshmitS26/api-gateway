import base64
import hashlib
import json

from starlette.requests import Request
from starlette.responses import Response


TOKEN_BUCKET = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local state = redis.call('HMGET', KEYS[1], 'tokens', 'updated')
local tokens = tonumber(state[1]) or capacity
local updated = tonumber(state[2]) or now
now = math.max(now, updated)
tokens = math.min(capacity, tokens + (now - updated) * rate)
local allowed = 0
local retry = 0
if tokens >= 1 then
    allowed = 1
    tokens = tokens - 1
else
    retry = math.ceil((1 - tokens) / rate)
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'updated', now)
redis.call('EXPIRE', KEYS[1], math.max(1, math.ceil(capacity / rate)))
return {allowed, math.floor(tokens), retry}
"""


def redis_key(namespace, parts):
    encoded = json.dumps(parts, separators=(",", ":")).encode()
    return f"gateway:v1:{namespace}:{hashlib.sha256(encoded).hexdigest()}"


def cache_directives(headers):
    return {
        directive.strip().lower().partition("=")[0]
        for value in headers.getlist("cache-control")
        for directive in value.split(",")
    }


def freshness_lifetime(headers, ttl):
    limits = {}
    for value in headers.getlist("cache-control"):
        for item in value.lower().split(","):
            name, _, seconds = item.strip().partition("=")
            if name in {"s-maxage", "max-age"}:
                seconds = seconds.strip('"')
                if not seconds.isascii() or not seconds.isdecimal() or len(seconds) > 12:
                    return 0
                limits[name] = min(limits.get(name, ttl), int(seconds))
    age = headers.get("age", "0")
    if not age.isascii() or not age.isdecimal() or len(age) > 12:
        return 0
    return min(ttl, limits.get("s-maxage", limits.get("max-age", ttl)) - int(age))


class Storage:
    def __init__(self, redis_client):
        self.redis = redis_client

    async def limit(self, route, client_ip):
        key = redis_key("bucket", [route.name, route.prefix, client_ip])
        allowed, remaining, retry = await self.redis.eval(
            TOKEN_BUCKET, 1, key, route.capacity, route.refill_rate
        )
        return bool(allowed), remaining, retry

    def cache_key(self, route, request: Request):
        if request.method != "GET" or route.cache_ttl <= 0:
            return None
        headers = request.headers
        if headers.get("content-length", "0") != "0" or "transfer-encoding" in headers:
            return None
        if any(name in headers for name in ("authorization", "cookie", "range", "proxy-authorization")):
            return None
        if any(name.startswith("if-") for name in headers):
            return None
        if cache_directives(headers) or "no-cache" in headers.get("pragma", "").lower():
            return None
        raw_path = request.scope.get("raw_path", request.url.path.encode())
        return redis_key("response", [
            route.name, route.prefix, route.upstreams, route.cache_ttl,
            raw_path.hex(), request.scope["query_string"].hex(), headers.getlist("accept-encoding"),
        ])

    async def get(self, key):
        payload = await self.redis.get(key)
        if payload is None:
            return None
        data = json.loads(payload)
        response = Response(base64.b64decode(data["body"]), status_code=200)
        response.raw_headers = [
            (name.encode("latin-1"), value.encode("latin-1"))
            for name, value in data["headers"]
        ]
        return response

    async def put(self, key, route, response: Response):
        headers = response.headers
        if response.status_code != 200 or "set-cookie" in headers:
            return False
        if cache_directives(headers) & {"private", "no-store", "no-cache"}:
            return False
        if "no-cache" in headers.get("pragma", "").lower() or "expires" in headers:
            return False
        vary = {
            name.strip().lower()
            for value in headers.getlist("vary")
            for name in value.split(",") if name.strip()
        }
        if vary - {"accept-encoding"}:
            return False
        ttl = freshness_lifetime(headers, route.cache_ttl)
        if ttl <= 0:
            return False
        payload = json.dumps({
            "headers": [(k.decode("latin-1"), v.decode("latin-1")) for k, v in response.raw_headers],
            "body": base64.b64encode(response.body).decode("ascii"),
        })
        await self.redis.set(key, payload, px=max(1, int(ttl * 1000)))
        return True
