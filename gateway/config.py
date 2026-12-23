import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Route:
    name: str
    prefix: str
    upstreams: tuple[str, ...]
    methods: tuple[str, ...]
    algorithm: str
    capacity: int
    refill_rate: float
    cache_ttl: int
    timeout: float
    failure_threshold: int
    recovery_timeout: float
    health_path: str


@dataclass(frozen=True)
class Config:
    health_interval: float
    health_timeout: float
    routes: tuple[Route, ...]


def positive(value, label, integer=False, minimum=0):
    types = (int,) if integer else (int, float)
    if type(value) not in types or not math.isfinite(value) or value <= minimum:
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def path_valid(path):
    return isinstance(path, str) and re.fullmatch(r"/(?:[A-Za-z0-9_~-]+(?:/[A-Za-z0-9_~-]+)*)?", path)


def parse_route(data):
    route = Route(**data)
    if not isinstance(route.name, str) or not route.name.strip() or not path_valid(route.prefix) or not path_valid(route.health_path):
        raise ValueError("Invalid route name, prefix or health path")
    if route.prefix.split("/")[1] in {"gateway", "dashboard"}:
        raise ValueError("Reserved prefix")
    if not isinstance(route.upstreams, list) or not route.upstreams or len(set(route.upstreams)) != len(route.upstreams):
        raise ValueError("Expected unique upstream origins")
    for origin in route.upstreams:
        parts = urlsplit(origin)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None or parts.path or parts.query or parts.fragment or parts.port == 0 or any(c.isspace() or c in "%\\?#" for c in origin):
            raise ValueError(f"Invalid upstream origin: {origin}")
    allowed = {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"}
    if not isinstance(route.methods, list) or not route.methods or set(route.methods) - allowed:
        raise ValueError("Invalid route methods")
    if route.algorithm not in {"round_robin", "least_connections"}:
        raise ValueError("Unknown balancing strategy")
    for field in ("refill_rate", "timeout", "recovery_timeout"):
        positive(getattr(route, field), field)
    positive(route.capacity, "capacity", integer=True, minimum=-1)
    positive(route.failure_threshold, "failure_threshold", integer=True)
    positive(route.cache_ttl, "cache_ttl", integer=True, minimum=-1)
    return Route(**{**data, "upstreams": tuple(route.upstreams), "methods": tuple(route.methods)})


def load_config(path=None):
    source = path or os.getenv("GATEWAY_CONFIG") or Path(__file__).resolve().parents[1] / "config/routes.local.json"
    with open(source, encoding="utf-8-sig") as file:
        data = json.load(file)
    routes = tuple(parse_route(row) for row in data["routes"])
    if not routes or len({r.prefix for r in routes}) != len(routes) or len({r.name for r in routes}) != len(routes):
        raise ValueError("Routes need unique names and prefixes")
    return Config(positive(data["health_interval"], "health_interval"),
                  positive(data["health_timeout"], "health_timeout"), routes)

