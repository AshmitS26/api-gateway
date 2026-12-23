# Benchmarking the gateway

Start the stack, install requirements on the load-generator machine, then run the commands from the repository root. Use an otherwise idle demo instance. Each experiment takes its routing configuration directly from the running gateway. Record the server hardware, deployment type and actual delay settings in the environment note.

```sh
python benchmarks/benchmark.py all --count 120 --concurrency 10 --environment-note "Stock local Compose deployment, 30 ms per replica except orders-2 at 90 ms, no competing gateway traffic"
python benchmarks/benchmark.py run --endpoint "/api/products?category=electronics" --duration 5 --concurrency 8
python benchmarks/benchmark.py concurrency --levels 1 10 50 100 --count 200
python benchmarks/benchmark.py rate --count 100 --output benchmarks/results/rate.json
```

Use the example environment note only when it describes your deployment. The CLI accepts `run`, `cache`, `concurrency`, `distribution`, `rate`, `fault`, and `all`. Each invocation writes indented JSON under `benchmarks/results/` by default. The file captures the gateway configuration, client platform, Python and HTTPX versions, UTC start time, workload and observed metrics.

## Experiments

| Command | Procedure | Interpretation |
| --- | --- | --- |
| cache | Send the same number of product GETs with the same concurrency, first with a cache bypass, then after warming the same URL. | Percentage changes are emitted only when every baseline request succeeds with BYPASS and every warm request succeeds with HIT. Backend requests avoided come from observed forwarding headers. The warm-up is excluded. |
| concurrency | Send uncached user GETs at each requested concurrency level. | Inspect completed HTTP requests/second, percentiles and errors together. A high throughput with many errors can be misleading. |
| distribution | Count forwarded requests for round-robin users and least-connections orders. The stock orders replicas have different simulated delays. | Each route gets at most its bucket capacity per run. Compare the two algorithms on exactly the same backend workload with the optional second gateway described below. |
| rate | Leave the orders bucket idle long enough to refill completely. Send at least twice its capacity. | With no other traffic sharing the bucket, accepted requests lie between capacity and capacity plus the tokens refilled during the burst, capped at the number sent. The report checks these bounds, verifies the remaining responses are 429s and reports whether exhaustion occurred. |
| fault | Toggle the first users replica through its loopback-only control. Send real requests while polling health. Continue sampling for one second after unhealthy status appears, restore the replica in a finally block, then look for a successful response forwarded to it. | Detection and recovery are observed elapsed times from the corresponding control acknowledgement. Polling granularity includes a 100 ms pause and network latency. A null time means the event was never observed before the deadline. |

The default control URL is `http://127.0.0.1:8101/demo/failure`. If the first configured users replica has a different local port, pass its control URL with `--control-url`. Run this experiment against a dedicated demo deployment. If the benchmark process is forcibly terminated during the fault, restore the first users instance with the failure-recovery command in the project README.

## Controlled strategy comparison

Keep the stock stack running. Generate an additional gateway configuration with the opposite orders strategy. The second gateway shares the six services and Redis. Run it in a second terminal on port 8001 using the existing image and Compose network.

```sh
python -c "import json,pathlib; p=pathlib.Path('config'); c=json.loads((p/'routes.json').read_text(encoding='utf-8-sig')); route=next(r for r in c['routes'] if r['name']=='orders'); route['algorithm']='round_robin' if route['algorithm']=='least_connections' else 'least_connections'; (p/'routes.compare.json').write_text(json.dumps(c,indent=2),encoding='utf-8')"
docker compose run --rm --no-deps -p 127.0.0.1:8001:8000 -e GATEWAY_CONFIG=/app/config/routes.compare.json gateway
```

```sh
python benchmarks/benchmark.py distribution --compare-base-url http://127.0.0.1:8001 --concurrency 5 --count 20
```

The client checks both orders configurations, runs the same uncached workload against each gateway, and allows time for the bucket to refill between runs. Inspect forwarded counts for the fast and slow replicas. For larger samples, increase the orders capacity in both configurations and restart both gateways. Stop the extra gateway with Ctrl+C. The generated comparison JSON can then be removed.

## Reading the results

The client uses a shared connection pool and a fixed number of asynchronous workers. Each worker waits for its response before issuing the next request. Count limits cap total attempts. Duration limits stop new requests at the deadline and allow outstanding requests to finish. Client latency includes connection-pool wait and reading the entire body. Percentiles use nearest rank across all attempts, including transport errors. Latency samples consume memory proportional to attempts, so use bounded runs.

`completed_http` counts received responses. `http_failure` includes all non-2xx responses, with 429 also reported separately. Transport errors are grouped by exception type. Throughput divides completed HTTP responses by wall-clock time. Hit ratio divides HIT by HIT plus MISS and is null when no lookup qualifies. Distribution counts only responses carrying the gateway's X-Upstream header. Cache hits can retain the original producer's X-Instance-ID, which does not represent a fresh backend request.

Run several repetitions and retain individual JSON files when comparing performance. Single-machine synthetic workloads depend on the client, operating system, Redis latency, simulated delays and configured limits.
