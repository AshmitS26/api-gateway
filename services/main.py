import asyncio
import math
import os

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool


DATA = {
    "users": [
        {"id": 1, "name": "Meera Kapoor"},
        {"id": 2, "name": "Dev Shah"},
        {"id": 3, "name": "Anaya Bose"},
    ],
    "products": [
        {"id": 1, "name": "Mechanical keyboard", "category": "electronics"},
        {"id": 2, "name": "Reading lamp", "category": "lighting"},
        {"id": 3, "name": "USB microphone", "category": "electronics"},
    ],
    "orders": [
        {"id": 1, "product_id": 1, "quantity": 2},
        {"id": 2, "product_id": 3, "quantity": 1},
        {"id": 3, "product_id": 2, "quantity": 2},
    ],
}


class FailureSwitch(BaseModel):
    enabled: StrictBool


class DemoService:
    def __init__(self, name, instance, delay_ms):
        if name not in DATA or not math.isfinite(delay_ms) or delay_ms < 0:
            raise ValueError("Invalid service name or demo delay")
        self.name = name
        self.instance = instance
        self.delay = delay_ms / 1000
        self.failed = False

    def response(self, data, status=200):
        headers = {"X-Instance-ID": self.instance}
        if self.name == "products" and status == 200:
            headers["Cache-Control"] = "public"
        return JSONResponse({"instance": self.instance, **data}, status, headers)

    async def ready(self):
        await asyncio.sleep(self.delay)
        if self.failed:
            raise HTTPException(503, "Simulated instance failure", headers={"X-Instance-ID": self.instance})


def create_app(name, instance, delay_ms):
    service = DemoService(name, instance, delay_ms)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    prefix = f"/api/{name}"

    @app.get("/health")
    async def health():
        return service.response({"healthy": not service.failed}, 503 if service.failed else 200)

    @app.post("/demo/failure")
    async def failure(control: FailureSwitch, request: Request):
        if request.url.hostname not in {"localhost", "127.0.0.1", "::1"} or "origin" in request.headers:
            raise HTTPException(403, "Use a local command-line client")
        service.failed = control.enabled
        return service.response({"failure_enabled": service.failed})

    @app.get(prefix)
    async def collection(category: str = "", search: str = ""):
        await service.ready()
        rows = DATA[name]
        if name == "products":
            rows = [row for row in rows if (not category or row["category"] == category.casefold())
                    and search.casefold() in row["name"].casefold()]
        return service.response({name: rows})

    @app.get(prefix + "/{item_id}")
    async def detail(item_id: int):
        await service.ready()
        for row in DATA[name]:
            if row["id"] == item_id:
                return service.response({"item": row})
        return service.response({"detail": "Item not found"}, 404)

    if name == "orders":
        @app.post(prefix)
        async def place_order(order: dict):
            await service.ready()
            return service.response({"received": order}, 201)

    return app


app = create_app(os.getenv("SERVICE_NAME", "users"), os.getenv("INSTANCE_ID", "users-1"),
                 float(os.getenv("DEMO_DELAY_MS", "30")))
