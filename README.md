# Verified Delivery Harness (TRP2 Week 2)

A delivery harness: it takes a client's order from Sim Hours through an MCP front door, asks the client's
people questions, writes a **mold** (the versioned specification), has its own agents build the app through
a stage loop, checks the app with examiner checks the builders cannot see, releases it through a gate,
runs it, and serves its live traffic, including a change order switched in blue-green with no dropped
deliveries.

Status: work in progress (Week 2). See DESIGN.md (coming) for how each part works.

## Start it

```bash
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
# .env (never committed): OPENROUTER_API_KEY=...   SIMHOURS_SECRET=whsec_... (registration secret)
.venv/bin/python -m harness.frontdoor          # front door on $PORT (default 8080), path /mcp
scripts/tunnel.sh                               # https address for Sim Hours (cloudflared quick tunnel)
```

Rehearse locally with the fake Sim Hours (test equipment, Halden Trail data from the brief; it signs calls
with Standard Webhooks like Sim Hours does):

```bash
.venv/bin/python -m fakesim.world &                                   # fake world on :8200
SIMHOURS_SECRET=whsec_ZGV2LXNlY3JldC1mb3ItbG9jYWwtcmVoZWFyc2Fscy1vbmx5 \
  HARNESS_DATA=var/rehearsal/data HARNESS_RECORDS=var/rehearsal/records .venv/bin/python -m harness.frontdoor &
.venv/bin/python -m fakesim.driver --mode full|quick|contract        # plays a shift and scores the world
.venv/bin/python -m pytest -q tests                                   # unit tests
```

Container (Sim Hours sandbox): `docker build --platform linux/amd64 -f docker/Dockerfile .`

## Layout

| Path | What it is |
|---|---|
| `harness/frontdoor.py` | MCP server, Factory contract v1 (describe, submit_order, order_status, deliver); Bearer + HMAC check on the raw body |
| `harness/traffic.py` | Traffic channel: routes each delivery to the live version, same request_id = same result, event de-duplication, `deferred` near the deadline |
| `harness/deploy.py` | Each version is its own process; health check; blue-green switch; old version drains |
| `harness/factory/` | Stage loop: `discovery` (analyse) → `planner` (plan) → `examiner` (checks) → `builder` (implement) → `gate`; `orders` runs it |
| `harness/apphost/` | Library the built apps run on (HTTP host, world calls with idempotency keys, money guard, approvals, policy versions, model reader). **Written by the harness author, not by the agents.** |
| `harness/runtime/` | Generic runtime: a model answers each delivery from the mold. Fallback only. |
| `harness/models/` | Free-only model client with fallback chain and backoff; stage routing (`routing.yaml`) |
| `harness/forge/` | Product repositories and issues (local now; GitHub App next) |
| `fakesim/` | Fake Sim Hours for rehearsal (never visible to builder agents) |
| `ledger/`, `conversations/`, `deliveries/` | Records of real Sim Hours runs |

## Models

Free OpenRouter models only (`:free`; a guard refuses others). Routing per stage is in `routing.yaml`,
chosen from a measured probe (`tools/model_probe.py`). Actual cost is $0; the ledger also records a
reference cost at the paid variant's published price.

## Credits and what is ours

- [Model Context Protocol Python SDK](https://github.com/modelcontextprotocol/python-sdk) (MCP server and client),
  Starlette, Uvicorn, HTTPX, PyYAML, pytest, cloudflared.
- Everything under `harness/`, `fakesim/`, `tools/` and `scripts/` was written for this project. In the
  product repositories, `app/` is written by the harness's builder agents; the mold is written by the
  harness's discovery stage.
