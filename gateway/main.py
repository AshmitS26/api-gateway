import asyncio
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import asdict
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.requests import Request
from starlette.routing import Route as HTTPRoute
from starlette.staticfiles import StaticFiles

from .config import load_config
from .metrics import Metrics
from .proxy import Proxy, error
from .reliability import Pool, monitor
from .router import RouteTable
from .storage import Storage


DASHBOARD = Path(__file__).resolve().parent.parent / "dashboard"


class RejectCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


class GatewayEndpoint:
    async def __call__(self, scope, receive, send):
        request = Request(scope, receive)
        state = request.app.state
        path = scope["path"]
        if path == "/" or path == "/gateway" or path.startswith("/gateway/"):
            response = error(404, "Unknown gateway endpoint")
        else:
            started = time.perf_counter()
            route = state.routes.match(path)
            response = await state.proxy.handle(request, route)
            elapsed_ms = (time.perf_counter() - started) * 1000
            response.headers["X-Cache"] = request.state.cache
            if request.state.upstream is not None:
                response.headers["X-Upstream"] = request.state.upstream
            state.metrics.record(
                request.method, path, response.status_code, elapsed_ms, request.state.cache,
                route.name if route else None, request.state.upstream,
            )
        await response(scope, receive, send)


def create_app(config=None, redis_client=None, http_client=None):
    @asynccontextmanager
    async def lifespan(app):
        settings = config if config is not None else load_config()
        state = app.state
        state.config = settings
        state.routes = RouteTable(settings.routes)
        state.metrics = Metrics()
        pools = {route.name: Pool(route) for route in settings.routes}
        async with AsyncExitStack() as resources:
            redis = redis_client
            if redis is None:
                redis = Redis.from_url(
                    os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
                    socket_connect_timeout=1, socket_timeout=1,
                )
                resources.push_async_callback(redis.aclose)
            client = http_client
            if client is None:
                client = await resources.enter_async_context(httpx.AsyncClient(
                    trust_env=False, cookies=CookieJar(policy=RejectCookies())
                ))
            state.redis = redis
            state.proxy = Proxy(client, Storage(redis), pools)
            task = asyncio.create_task(monitor(pools.values(), client, settings.health_interval, settings.health_timeout))
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="Configurable API Gateway", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/")
    async def dashboard():
        return FileResponse(DASHBOARD / "index.html")

    @app.get("/gateway/config")
    async def configuration():
        return asdict(app.state.config)

    @app.get("/gateway/health")
    async def health():
        try:
            available = bool(await app.state.redis.ping())
        except RedisError:
            available = False
        return {"status": "healthy" if available else "degraded", "redis": available}

    @app.get("/gateway/metrics")
    async def metrics():
        state = app.state
        data = state.metrics.snapshot()
        data["services"] = [
            {"name": route.name, "algorithm": route.algorithm, "instances": state.proxy.pools[route.name].snapshot()}
            for route in state.config.routes
        ]
        return data

    app.mount("/dashboard", StaticFiles(directory=DASHBOARD, check_dir=False), name="dashboard")
    app.router.routes.append(HTTPRoute("/{path:path}", GatewayEndpoint(), name="proxy"))
    return app


app = create_app()
