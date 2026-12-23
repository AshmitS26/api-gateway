import asyncio
from urllib.parse import unquote

import httpx
from redis.exceptions import RedisError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response


HOP_HEADERS = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"proxy-connection", b"te", b"trailer", b"transfer-encoding", b"upgrade",
}


def filtered_headers(headers, excluded=()):
    blocked = HOP_HEADERS.union(excluded)
    for name, value in headers:
        if name.lower() == b"connection":
            blocked.update(token.strip().lower() for token in value.split(b","))
    return [(name.lower(), value) for name, value in headers if name.lower() not in blocked]


def safe_path(path):
    while True:
        if "\\" in path or any(part in {".", ".."} for part in path.split("/")):
            return False
        if any(ord(char) < 32 or ord(char) == 127 for char in path):
            return False
        decoded = unquote(path)
        if decoded == path:
            segments = [part for part in path.split("/") if part]
            return segments[:2] != ["demo", "failure"]
        path = decoded


def error(status, message, headers=None):
    return JSONResponse({"detail": message}, status_code=status, headers=headers)


class Proxy:
    def __init__(self, client, storage, pools):
        self.client = client
        self.storage = storage
        self.pools = pools

    async def handle(self, request: Request, route) -> Response:
        request.state.cache = "BYPASS"
        request.state.upstream = None
        if route is None or not safe_path(request.scope["path"]):
            return error(404, "No matching gateway route")
        if request.method not in route.methods:
            return error(405, "Method not allowed", {"Allow": ", ".join(route.methods)})
        rate_headers = {}
        if route.capacity:
            client_ip = request.client.host if request.client else "unknown"
            try:
                allowed, remaining, retry_after = await self.storage.limit(route, client_ip)
            except RedisError:
                return error(503, "Rate limiter unavailable")
            rate_headers = {"X-RateLimit-Limit": str(route.capacity), "X-RateLimit-Remaining": str(remaining)}
            if not allowed:
                rate_headers["Retry-After"] = str(retry_after)
                return error(429, "Rate limit exceeded", rate_headers)
        response = await self._dispatch(request, route)
        response.headers.update(rate_headers)
        return response

    async def _dispatch(self, request, route):
        key = self.storage.cache_key(route, request)
        if key is not None:
            try:
                cached = await self.storage.get(key)
            except RedisError:
                key = None
            else:
                if cached is not None:
                    request.state.cache = "HIT"
                    return cached
        body = await request.body()
        pool = self.pools[route.name]
        lease = pool.acquire()
        if lease is None:
            return error(503, "No eligible upstream instance")
        request.state.upstream = lease.url
        failed = None
        try:
            async with asyncio.timeout(route.timeout):
                response = await self._forward(request, body, lease.url, route.timeout)
            failed = response.status_code >= 500
        except (httpx.TimeoutException, TimeoutError):
            failed = True
            return error(504, "Upstream timed out")
        except httpx.RequestError:
            failed = True
            return error(502, "Upstream connection failed")
        finally:
            pool.release(lease, failed)
        if key is not None:
            try:
                if await self.storage.put(key, route, response):
                    request.state.cache = "MISS"
            except RedisError:
                pass
        return response

    async def _forward(self, request, body, origin, timeout):
        raw_path = request.scope.get("raw_path") or request.url.path.encode("ascii")
        query = request.scope["query_string"]
        url = httpx.URL(origin).copy_with(raw_path=raw_path + (b"?" + query if query else b""))
        headers = filtered_headers(request.headers.raw, {b"host", b"content-length", b"expect"})
        headers = [(name, value) for name, value in headers if name != b"forwarded" and not name.startswith(b"x-forwarded-")]
        upstream_request = httpx.Request(
            request.method, url, headers=headers, content=body,
            extensions={"timeout": httpx.Timeout(timeout).as_dict()},
        )
        upstream = await self.client.send(upstream_request, stream=True, follow_redirects=False)
        try:
            if upstream.is_stream_consumed:
                content = upstream.content
            else:
                content = b"".join([chunk async for chunk in upstream.aiter_raw()])
            response = Response(content, status_code=upstream.status_code)
            response.raw_headers = filtered_headers(upstream.headers.raw, {
                b"x-cache", b"x-upstream", b"x-ratelimit-limit", b"x-ratelimit-remaining",
            })
            return response
        finally:
            await upstream.aclose()
