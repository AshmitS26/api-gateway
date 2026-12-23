# Configurable API Gateway for Microservices

A client calls one HTTP endpoint while the gateway chooses a replica, enforces a per-client request budget, and caches public reads. The project makes those decisions observable. Send a request from the dashboard and follow its cache result, latency, and selected replica in the request explorer.

## Run the demo

From the project root, with Docker Desktop or Docker Engine and Compose running:

```sh
docker compose up --build
```

Open **http://127.0.0.1:8000/**. Select a users endpoint in the API tester and send it several times to see the replicas alternate. Repeat an identical products query to see a MISS followed by a HIT. Use POST orders to inspect the JSON received upstream. Run `docker compose down` to stop the demo. Configuration files are mounted read-only. Run `docker compose restart gateway` after editing a route.

For local development, install Python 3.12 and start a local Redis server listening on loopback port 6379. Create and activate a virtual environment, then run:

```sh
python -m venv .venv
# PowerShell: .\.venv\Scripts\Activate.ps1
# bash/zsh: source .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/local.py
```

The launcher starts the gateway and six independent Uvicorn processes and stops its children on Ctrl+C. The local gateway reads `config/routes.local.json`. Override with `GATEWAY_CONFIG` and `REDIS_URL`. Docker uses service DNS and a private Redis container. Host ports 8101–8106 map to users, products and orders, with two consecutive ports per service. Copy `.env.example` to `.env` to change the simulated delay under Compose. The local launcher reads the corresponding shell environment variables.

## One request through the gateway

```mermaid
flowchart LR
    Client --> Match[Longest matching route]
    Match --> Limit[Token bucket]
    Limit <--> Redis
    Limit --> Cache[Public GET cache]
    Cache <--> Redis
    Cache -->|hit| Client
    Cache -->|miss or bypass| Pool[Route strategy and per-replica breaker]
    Pool --> HTTPX[Shared HTTPX pool]
    HTTPX --> Backend[Selected replica]
    Backend --> Record[Release lease, update breaker, cache and metrics]
    Record --> Client
    Poll[Background health checks] --> Backend
    Poll --> Pool
    Dashboard --> Metrics[Gateway reporting endpoints]
```

1. The router examines prefixes in decreasing length order and requires a segment boundary. The matched route owns method validation and all subsequent policy.
2. The Lua script reads Redis server time, refills up to capacity and spends one token when available. Redis runs the whole operation atomically. Keys identify the route and the socket peer. The inactive key expires after enough time to refill an empty bucket. The launch commands disable Uvicorn's forwarded-header trust.
3. Only explicitly cache-enabled GET routes look up a representation. The key includes the route, origins, TTL, raw path, raw query and Accept-Encoding. Query order is significant. A cache hit returns the stored body and end-to-end headers. Cookies, authorization, conditional requests, ranges and request cache directives bypass lookup. Errors, Set-Cookie, private/no-store/no-cache responses and unsupported Vary fields bypass storage. Only status 200 is stored. Redis TTL bounds freshness and upstream age and maximum-age directives can shorten it.
4. A route-local pool filters unhealthy replicas and open circuits. Round Robin advances a cursor. Least Connections selects the lowest active count and breaks ties by the number of previous assignments. Selection and reservation finish before the next await, so another coroutine in the same event loop sees the increment.
5. HTTPX reuses pooled TCP connections while awaiting upstream I/O. The proxy constructs the destination from a configured origin, preserves the request path and raw query, and strips hop-by-hop headers, including names listed in Connection. A reverse proxy selects a backend on behalf of a service. A forward proxy takes destinations on behalf of its clients. Here the client cannot choose an arbitrary destination. The gateway makes one upstream attempt.
6. Completion releases the lease in a finally block. Connection failures, timeouts and 5xx responses count toward the per-instance failure threshold. An OPEN breaker admits one HALF_OPEN probe after the recovery timeout. A successful probe closes the breaker. A failed probe restarts the timeout. A generation number prevents a late response from an earlier group of requests from closing a newer circuit. Independent health checks decide reachability. A recovered health check alone cannot close an open circuit.

## Configuration and HTTP contract

Each file contains `health_interval` and `health_timeout` in seconds, plus a `routes` array. See [the local configuration](config/routes.local.json) for complete editable examples.

| Route field | Meaning |
|---|---|
| name, prefix | Unique service label and unique client path prefix |
| upstreams | Nonempty list of HTTP(S) origins, without a trailing slash |
| methods | Allowed uppercase HTTP methods |
| algorithm | round_robin or least_connections |
| capacity, refill_rate | Burst tokens and tokens added per second. Capacity zero disables limiting on that route |
| cache_ttl | Seconds to retain an eligible public GET. Zero disables caching |
| timeout | Deadline in seconds for the upstream exchange |
| failure_threshold, recovery_timeout | Consecutive failures to open, seconds until a probe can run |
| health_path | Path checked directly on each origin |

To add a service, run its replicas, copy a route object, give it a unique name and prefix, set its origins and policies, then restart the gateway. The service must accept the **full client path**. For Compose, join its containers to the project network or use reachable configured origins. Keep the cache TTL zero for mutable or personalized data until you have a suitable freshness and invalidation policy.

| Endpoint | Behavior |
|---|---|
| GET /api/users, /api/users/{id} | Read demo users, Round Robin |
| GET /api/products, /api/products/{id} | Read public products, optional category and search on the collection |
| GET /api/orders, /api/orders/{id} | Read demo orders, Least Connections |
| POST /api/orders | Return the submitted object and instance ID with 201 |
| GET /gateway/config | Effective validated routes |
| GET /gateway/health | Gateway reporting availability and Redis ping result |
| GET /gateway/metrics | Traffic totals, recent samples and replica state |
| GET / | Live dashboard and API tester |

Examples below use a POSIX shell. On Windows the dashboard also supports these reads and writes.

```sh
curl -i http://127.0.0.1:8000/api/users
curl -i 'http://127.0.0.1:8000/api/products?category=electronics&search=keyboard'
curl -i -H 'Cache-Control: no-cache' http://127.0.0.1:8000/api/products
curl -i -H 'Content-Type: application/json' -d '{"product_id":1,"quantity":2}' http://127.0.0.1:8000/api/orders
```

X-Cache reports HIT, MISS or BYPASS. A MISS indicates a newly stored eligible response. X-Upstream identifies the origin actually contacted. The X-Instance-ID on a cache hit identifies the producer of the stored representation. Unknown routes return 404, disallowed methods 405 with Allow, and depleted buckets 429 with Retry-After in seconds. Limited requests receive X-RateLimit-Limit and X-RateLimit-Remaining after Redis makes a decision. Redis limiter failures return 503. A cache operation failure allows forwarding to continue. If both features depend on an unavailable Redis, the limiter runs first. Connection failures return 502, no eligible replica returns 503, and an upstream timeout returns 504.

## Failure and recovery demo

Toggle the first user replica directly through its localhost port. In another terminal, keep sending users requests and watch its health, active count and breaker. The second replica remains available. A few requests can fail before detection. With light traffic the health checker can remove a replica before its breaker reaches the threshold.

```sh
curl -H 'Content-Type: application/json' -d '{"enabled":true}' http://127.0.0.1:8101/demo/failure
curl -i http://127.0.0.1:8000/api/users
curl -H 'Content-Type: application/json' -d '{"enabled":false}' http://127.0.0.1:8101/demo/failure
```

## Metrics and costs

The dashboard, config, health and asset endpoints are excluded from traffic counters. Gateway RPS sums the last 60 one-second completion buckets and divides by 60, including during startup. Average latency is cumulative. P50, P95 and P99 are nearest-rank values from the latest 2,048 completions. For example, approximately 95% of sampled requests finished within the displayed P95. Timing covers gateway processing through upstream body receipt and cache updates, before sending the response to the client. History keeps the latest 100 completed requests. Status codes below 400 count as successful. Cache hit ratio is hits / (hits + misses).

| Operation | Work per operation | State |
|---|---|---|
| Longest-prefix lookup | O(routes × maximum prefix length) worst case | O(routes) entries |
| Token update | O(1) Redis operations | O(active client/route pairs) |
| Replica selection | O(replicas) worst case for either strategy | O(replicas) |
| Cache lookup | Expected O(1) key lookup plus key and payload processing | Size of unexpired representations |
| Latency percentiles | O(samples log samples) when metrics are read | Bounded sample and history windows |

## Code map and design choices

| Location | Responsibility |
|---|---|
| gateway/config.py, router.py | Validate startup configuration and match client paths |
| gateway/main.py, proxy.py | Own application resources, dispatch and forward HTTP |
| gateway/storage.py | Redis-backed budget and public response storage |
| gateway/reliability.py | Strategy implementations, pool, breakers and health polling |
| gateway/metrics.py | Accumulate outcomes and summarize recent activity |
| services/main.py, scripts/local.py | Configurable mock app and local process launcher |
| dashboard/ | Responsive HTML, CSS, vanilla JavaScript and charts |
| tests/, benchmarks/ | Deterministic tests, opt-in integration tests and measured workloads |

FastAPI supplies ASGI routing and lifecycle management. HTTPX and asyncio let one process overlap many I/O waits. Redis shares expiring data and executes the limiter atomically. Docker packages one Python environment for the gateway and all replicas. Compose gives each service a DNS name and manages startup. The strategy interface is the extension point for selection policy. The pool retains ownership of leases and health state. A strategy can therefore change without rewriting proxy or breaker code.

## Verification

```sh
python -m unittest discover -s tests -v
node --check dashboard/script.js
```

The default suite uses an injected HTTP transport, fake clocks and mocked storage. To exercise the live Compose gateway and real Redis, run inside the built gateway container:

```sh
docker compose exec -e TEST_REDIS_URL=redis://redis:6379/15 -e TEST_GATEWAY_URL=http://127.0.0.1:8000 gateway python -m unittest discover -s tests -v
```

For a native run, set the same variables in your shell with a local Redis test database and the gateway URL. Redis integration cases use unique keys. The benchmark client runs on the host so it can reach the loopback failure control.

```sh
python benchmarks/benchmark.py all
```

See [benchmark workloads and options](benchmarks/README.md) for isolated experiments, conditions and output definitions.

## Interview questions and limits

- **Why keep state in two places?** Budgets and cached representations benefit from shared Redis state. Replica leases, breaker generations, health and metrics belong to this single gateway process. Multiple workers would each have a partial view of load and traffic.
- **When does Least Connections help?** With overlapping requests and unequal service times, the slower replica stays busy longer. Round Robin assigns equal turns regardless of outstanding work.
- **What happens to an order after a timeout?** The upstream may already have accepted it. The gateway returns 504 without replaying the POST. A real order service needs persistent storage and application-level idempotency.
- **What bounds memory?** Histograms and request history have explicit windows. HTTP bodies are buffered in full. Production use needs body-size and concurrency limits, streaming/backpressure, and a cache memory budget.
- **What happens on restart?** The process reloads JSON and starts fresh counters, breakers and replica state. Redis entries follow their own TTL and server lifecycle.
- **What would an internet-facing deployment require?** Authentication and authorization, TLS, protected monitoring, appropriately trusted ingress addresses and operational logging. The demo binds published ports to loopback. Keep demo controls off a production network. Clients behind a common proxy currently share its IP budget.
- **Which protocols are supported?** Buffered HTTP requests and responses. WebSocket upgrades, streaming responses, hot config reload and cross-worker coordination are outside this implementation.

## Measured Compose run

The Windows host ran the HTTPX benchmark against Docker Desktop over loopback. Simulated I/O was 30 ms on five replicas and 90 ms on orders-2. These are single-run observations. The load generator and services shared a machine.

| Experiment | Observed result |
|---|---|
| Product cache, 120 GETs per condition, concurrency 10 | Bypass averaged 193.91 ms. Warm hits averaged 180.15 ms, avoided 120 upstream calls and increased completed throughput by 3.39%. |
| User concurrency sweep, 120 GETs per level | At 1, 10, 50 and 100 workers, completed throughput was 21.69, 38.58, 31.52 and 25.63 requests/s. P95 was 49, 705, 3,010 and 4,332 ms. All 480 requests succeeded. |
| Same orders workload, 20 GETs per strategy, concurrency 5 | Round Robin assigned 10/10 to the fast/slow replicas. Least Connections assigned 11/9. This small sample illustrates selection behavior. |
| Order bucket, 120 attempts | 23 accepted and 97 rate-limited. The accepted count fell within the capacity-plus-refill bound. |
| First user replica failed | Health detection took 1.53 s. During the observed outage 14 requests succeeded and 3 returned 503. The restored replica first served a successful request after 3.25 s. |

Full workload conditions, timings, cache outcomes and forwarded counts are in the [five-experiment report](benchmarks/results/compose.json) and [controlled strategy comparison](benchmarks/results/strategies.json).
