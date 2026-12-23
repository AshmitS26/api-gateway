import argparse
import asyncio
import json
import math
import os
import platform
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from experiments import cache_test, concurrency_test, distribution_test, fault_test, rate_test, read_json
from workload import workload


EXPERIMENTS = ("cache", "concurrency", "distribution", "rate", "fault")


def arguments():
    parser = argparse.ArgumentParser(description="Measure the configurable gateway using closed-loop HTTP clients.")
    parser.add_argument("experiment", choices=("run", *EXPERIMENTS, "all"), nargs="?", default="run")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--endpoint", default="/api/users", help="Gateway-relative GET path for run")
    parser.add_argument("--count", type=int)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--levels", type=int, nargs="+", default=[1, 10, 50, 100])
    parser.add_argument("--duration", type=float, help="Run mode only, stops issuing requests after this many seconds")
    parser.add_argument("--bypass", action="store_true", help="Send Cache-Control: no-cache in run mode")
    parser.add_argument("--compare-base-url", help="Second gateway with a different strategy for the same orders replicas")
    parser.add_argument("--control-url", default="http://127.0.0.1:8101/demo/failure")
    parser.add_argument("--environment-note", default=None, help="Record server setup, simulated delay and competing traffic")
    parser.add_argument("--output", type=Path, help="Write JSON to this file instead of a timestamped results file")
    args = parser.parse_args()
    if (args.count is not None and args.count < 1) or min(args.concurrency, *args.levels) < 1:
        parser.error("request counts and concurrency levels must be positive")
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0 or args.experiment != "run"):
        parser.error("--duration requires run mode and a positive number")
    if not args.endpoint.startswith("/") or args.endpoint.startswith("//") or "\\" in args.endpoint:
        parser.error("--endpoint must be an absolute gateway-relative path")
    if args.experiment in {"all", "fault"}:
        control = urlsplit(args.control_url)
        if control.scheme != "http" or control.hostname not in {"127.0.0.1", "::1", "localhost"}:
            parser.error("the failure control must be a local HTTP endpoint")
    if args.count is None and args.duration is None:
        args.count = 120
    return args


async def benchmark(args):
    started = datetime.now(timezone.utc)
    report = {
        "started_utc": started.isoformat(), "experiment": args.experiment, "base_url": args.base_url,
        "environment": {
            "client_platform": platform.platform(), "client_python": platform.python_version(),
            "client_cpu_count": os.cpu_count(), "httpx": httpx.__version__, "operator_note": args.environment_note,
        },
        "results": {},
    }
    limit = max(args.concurrency, *args.levels)
    async with httpx.AsyncClient(
        base_url=args.base_url, trust_env=False, timeout=30,
        limits=httpx.Limits(max_connections=limit, max_keepalive_connections=limit),
    ) as client:
        config = await read_json(client, "/gateway/config")
        report["gateway_configuration"] = config
        routes = {route["name"]: route for route in config["routes"]}
        for name in EXPERIMENTS if args.experiment == "all" else [args.experiment]:
            print(f"Running {name}", flush=True)
            if name == "run":
                result = await workload(client, args.endpoint, args.count, args.concurrency,
                                        bypass=args.bypass, duration=args.duration)
            elif name == "cache":
                result = await cache_test(client, routes["products"], args.count, args.concurrency)
            elif name == "concurrency":
                result = await concurrency_test(client, routes["users"], args.count, args.levels)
            elif name == "distribution":
                result = await distribution_test(client, routes, args.count, args.concurrency, args.compare_base_url)
            elif name == "rate":
                result = await rate_test(client, routes["orders"], args.count, args.concurrency)
            else:
                result = await fault_test(client, routes["users"], args.control_url, config)
            report["results"][name] = result
    output = args.output or Path(__file__).resolve().parent / "results" / started.strftime("%Y%m%dT%H%M%S%fZ.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(report, indent=2, allow_nan=False)
    output.write_text(data + "\n", encoding="utf-8")
    print(data)
    print(f"Saved {output}")


if __name__ == "__main__":
    asyncio.run(benchmark(arguments()))

