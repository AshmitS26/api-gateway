import asyncio
import math
import time

import httpx

from workload import Samples, workload


async def read_json(client, path):
    response = await client.get(path)
    response.raise_for_status()
    return response.json()


async def refill(route):
    if route["capacity"]:
        await asyncio.sleep(route["capacity"] / route["refill_rate"] + 0.05)


async def cache_test(client, route, count, concurrency):
    path = route["prefix"]
    await refill(route)
    baseline = await workload(client, path, count, concurrency, bypass=True)
    warmup = await client.get(path)
    warmup.raise_for_status()
    await refill(route)
    cached = await workload(client, path, count, concurrency)
    comparable = (
        baseline["success_2xx"] == cached["success_2xx"] == count
        and baseline["cache"].get("BYPASS", 0) == count
        and cached["cache"].get("HIT", 0) == count
    )
    comparison = None
    if comparable:
        comparison = {
            "mean_latency_reduction_pct": 100 * (1 - cached["avg_ms"] / baseline["avg_ms"]),
            "throughput_change_pct": 100 * (cached["completed_http_rps"] / baseline["completed_http_rps"] - 1),
            "upstream_requests_avoided": sum(baseline["forwarded_by_upstream"].values())
            - sum(cached["forwarded_by_upstream"].values()),
        }
    return {"bypassed": baseline, "warm": cached, "comparable": comparable, "comparison": comparison}


async def concurrency_test(client, route, count, levels):
    runs = []
    for level in levels:
        await refill(route)
        runs.append(await workload(client, route["prefix"], count, level, bypass=True))
    return runs


async def distribution_test(client, routes, count, concurrency, alternate_url):
    if alternate_url:
        primary = routes["orders"]
        async with httpx.AsyncClient(base_url=alternate_url, trust_env=False) as other:
            other_config = await read_json(other, "/gateway/config")
            secondary = next(route for route in other_config["routes"] if route["name"] == "orders")
            if primary["algorithm"] == secondary["algorithm"]:
                raise ValueError("Comparison gateways must configure different order-route algorithms")
            for field in primary:
                if field != "algorithm" and primary[field] != secondary[field]:
                    raise ValueError(f"Comparison gateway differs in {field}")
            results = []
            for gateway, route in ((client, primary), (other, secondary)):
                await refill(route)
                accepted_count = min(count, route["capacity"]) if route["capacity"] else count
                run = await workload(gateway, route["prefix"], accepted_count, concurrency, bypass=True)
                results.append({"algorithm": route["algorithm"], "run": run})
            return {"same_route_comparison": True, "runs": results}
    runs = []
    for route in (routes["users"], routes["orders"]):
        await refill(route)
        accepted_count = min(count, route["capacity"]) if route["capacity"] else count
        run = await workload(client, route["prefix"], accepted_count, concurrency, bypass=True)
        runs.append({"algorithm": route["algorithm"], "run": run})
    return {"same_route_comparison": False, "runs": runs}


async def rate_test(client, route, count, concurrency):
    capacity, rate = route["capacity"], route["refill_rate"]
    if not capacity or not rate:
        raise ValueError("The orders route must use rate limiting")
    await refill(route)
    count = max(count, capacity * 2)
    run = await workload(client, route["prefix"], count, concurrency, bypass=True)
    upper = min(count, capacity + math.floor(rate * run["elapsed_seconds"]))
    lower = min(capacity, count)
    return {
        "assumption": "Idle client and full bucket before the burst",
        "accepted_lower_bound": lower, "accepted_upper_bound": upper,
        "observed_exhaustion": run["http_429"] > 0,
        "within_bounds": lower <= run["success_2xx"] <= upper and run["success_2xx"] + run["http_429"] == count,
        "burst": run,
    }


async def fault_test(client, route, control_url, config):
    target = route["upstreams"][0]
    path = route["prefix"]

    async def replica():
        metrics = await read_json(client, "/gateway/metrics")
        service = next(item for item in metrics["services"] if item["name"] == route["name"])
        return next(item for item in service["instances"] if item["url"] == target)

    async def toggle(enabled):
        response = await client.post(control_url, json={"enabled": enabled})
        response.raise_for_status()

    initial = await replica()
    if not initial["healthy"] or initial["state"] != "CLOSED":
        raise RuntimeError("Fault experiment needs a healthy, closed first users replica")
    samples = Samples()
    deadline = 5 + 3 * (config["health_interval"] + config["health_timeout"] + route["recovery_timeout"])
    detection = None
    started = time.perf_counter()
    try:
        await toggle(True)
        started = time.perf_counter()
        while time.perf_counter() - started < deadline:
            await samples.request(client, path, {"Cache-Control": "no-cache"})
            now = time.perf_counter() - started
            if detection is None and not (await replica())["healthy"]:
                detection = time.perf_counter() - started
            if detection is not None and now >= detection + 1:
                break
            await asyncio.sleep(0.1)
        during = samples.report(time.perf_counter() - started)
    finally:
        await toggle(False)
    recovered = None
    started = time.perf_counter()
    while time.perf_counter() - started < deadline:
        response = await client.get(path, headers={"Cache-Control": "no-cache"})
        if response.is_success and response.headers.get("X-Upstream") == target:
            recovered = time.perf_counter() - started
            break
        await asyncio.sleep(0.1)
    return {
        "target": target, "control_url": control_url, "poll_sleep_s": 0.1,
        "observation_timeout_s": deadline, "detection_s": detection,
        "first_success_from_recovered_replica_s": recovered, "during_failure": during,
    }


