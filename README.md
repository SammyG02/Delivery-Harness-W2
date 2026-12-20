# Verified Delivery Harness (TRP2 Week 2)

A delivery harness: it takes a client's order from Sim Hours through an MCP front door, asks the client's
people questions, writes a **mold** (the versioned specification), has its own agents build the app through
a stage loop, checks the app with examiner checks the builders cannot see, releases it through a gate,
runs it, and serves its live traffic, including a change order switched in blue-green.

- **DESIGN.md**: how each part works, where the checks live, how a change goes live.
- **CLAIMS.md**: what the harness does with the file behind each claim, and the known gaps.
- **RELEASES.md / RESULTS.md**: generated from `ledger/` by `tools/report.py`.
- **MOLDS.md** and `molds/`: every product's mold, each rule traced to the person and interview line it came from,
  defaults marked with their reasons. **TRACE.md**: each release traced to its commit, issues, run, order, the
  models that ran its stages and the identity that made it, with every link checked. Both from `tools/trace.py`.
- **PLANTED_BUGS.md**: which bugs planted into a real build the checks caught (`tools/planted_bugs.py`).
- **evidence/**: Sim Hours' run list for this harness (`simhours-runs.md`), the grade and misses of the last
  Larkspur runs saved from Sim Hours' debrief (`debriefs/`), and the gate records of local rehearsals.

Best result: Larkspur Pantry try 7 (run 01a290f1), **96** against 46 for no app, with 0 unsafe side effects, every
delivery answered in time and exactly once, the change scored 2 of 2 and every re-sent case consistent
(`evidence/debriefs/try7-01a290f1.json`). The app that served it is the generic runtime, not a built app (CLAIMS.md, G1).

## Where the records are

All on this branch (`week2-harness`, the only branch), written by the harness during the real Sim Hours runs.
The graded Larkspur Pantry run is try 7, run `01a290f1-b535-70fa-8652-35d5d661d86a` (score 96):

| What | File |
|---|---|
| Sim Hours' grade, misses and no-app baseline | `evidence/debriefs/try7-01a290f1.json` (tries 5 and 6 beside it) |
| Each rule of the mold, who gave it and the interview line | `MOLDS.md` (molds copied in `molds/larkspur-pantry-01a290f1-b53/`) |
| The release traced to commit, issues, run, order, models and identity | `TRACE.md` |
| Every interview question and answer | `conversations/larkspur-pantry-01a290f1-b53/larkspur-order-1.jsonl` (the change order's: `larkspur-change-1.jsonl`) |
| The mold's interview plan and the world reads behind it | `conversations/larkspur-pantry-01a290f1-b53/` (`*.agenda.json`, `world-calls.jsonl`, `world-surface.jsonl`) |
| Every delivery, its status, time and serving version | `deliveries/01a290f1-b535-70fa-8652-35d5d661d86a.jsonl` |
| Every call the app made to Sim Hours | `deliveries/world-calls/larkspur-pantry-01a290f1-b53.jsonl` |
| Orders and change orders as received | `ledger/orders.jsonl` |
| Stages, checks, gate decisions, builds | `ledger/stages.jsonl`, `ledger/gate.jsonl`, `ledger/builds.jsonl` |
| Releases and version switches | `ledger/releases.jsonl`, `ledger/deployments.jsonl` (also `RELEASES.md`) |
| Every model call, its model and cost | `ledger/llm-calls.jsonl` (also `RESULTS.md`) |
| Model routing changes and why | `ledger/routing.jsonl` |
| Relay traffic (messages, replies, errors) | `ledger/relay-items.jsonl`, `ledger/relay-replies.jsonl`, `ledger/relay-errors.jsonl` |

Other runs follow the same layout: `conversations/<product>/`, `deliveries/<run id>.jsonl`; the list of all runs
and scores is `evidence/simhours-runs.md`. Some ledger files are over 1 MB, so GitHub shows "View raw" for them.

## Start it

```bash
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
# .env (git-ignored, never committed). Relay transport, as used in every graded run:
#   HARNESS_TRANSPORT=relay   SIMHOURS_RELAY_KEY=swrelay.v1....   OPENROUTER_API_KEY=...
.venv/bin/python -m harness.frontdoor          # front door; also serves /mcp and /healthz on $PORT (default 8080)
.venv/bin/python -m tools.preflight            # checks before a graded run
.venv/bin/python -m tools.report --check       # RELEASES.md / RESULTS.md still match the ledger
.venv/bin/python -m tools.trace --check        # every mold rule traced; every release linked to its commit, run, order
.venv/bin/python -m tools.planted_bugs         # plants bugs into the best build and records which checks catch them
```

HTTPS transport instead of the relay: `HARNESS_TRANSPORT=https`, `SIMHOURS_SECRET=whsec_...` (the endpoint's
signing secret) and a public address, for example from `scripts/tunnel.sh` (cloudflared quick tunnel).

Rehearse locally with the fake Sim Hours (test equipment, Halden Trail data from the brief; it signs calls
like Sim Hours does):

```bash
.venv/bin/python -m fakesim.world &                                   # fake world on :8200
HARNESS_TRANSPORT=https PORT=8090 HARNESS_PUBLIC_URL=http://127.0.0.1:8090 \
  SIMHOURS_SECRET=whsec_ZGV2LXNlY3JldC1mb3ItbG9jYWwtcmVoZWFyc2Fscy1vbmx5 \
  HARNESS_DATA=var/rehearsal/data HARNESS_RECORDS=var/rehearsal/records .venv/bin/python -m harness.frontdoor &
.venv/bin/python -m fakesim.driver --frontdoor http://127.0.0.1:8090/mcp --mode full   # plays a shift, scores it
.venv/bin/python -m pytest -q tests                                   # 414 tests (they never read .env)
.venv/bin/python -m tools.replay_halden                               # replays real Halden tickets
.venv/bin/python -m tools.replay_larkspur_money                       # replays Larkspur money calls through the guards
```

Useful settings: `HARNESS_MODEL_PROFILE` (free | paid | claude), `HARNESS_PAID_CAP_USD` (daily cap, required
for paid models), `HARNESS_RPM` (model requests a minute; 18 free, 200 paid by default), `OPENROUTER_PAID_API_KEY`
(used first for paid calls; the user's key takes over when it is spent), `HARNESS_ON_GATE_FAIL` (runtime: the generic runtime goes live when no build passes),
`HARNESS_SKIP_BUILD=1` (skip the builder; used in the Halden graded runs), `HARNESS_RELAY_WAIT_S`.

## Layout

| Path | What it is |
|---|---|
| `harness/frontdoor.py` | MCP server, Factory contract v1 (describe, submit_order, order_status, deliver); signature check on the raw body (HTTPS) |
| `harness/relay.py` | Relay transport: connects out to Sim Hours' relay inbox, acknowledges, answers |
| `harness/traffic.py` | Traffic channel: routes each delivery to the live version; same request_id = same result; events de-duplicated; `deferred` near the deadline, finished in the background |
| `harness/deploy.py` | Each version is its own process; health check; blue-green switch; the old version drains |
| `harness/factory/` | Stages: `explorer`, `discovery` → `planner` → `examiner` → `review` → `builder` → `gate` → `smoke`; `orders` runs them and the change path |
| `harness/apphost/` | Library the built apps run on (HTTP host, world calls with idempotency keys, money and approval guard, policy versions, model reader). Written by the harness author, not by the agents. |
| `harness/runtime/` | Generic runtime: a model handles each delivery from the mold, inside the apphost guards and its own money guards (over-payment, double payment, per-order claim, hidden instructions). Goes live when no build passes the gate. |
| `harness/models/` | Model client (fallback chain, backoff, request and USD caps) and stage routing (`routing.yaml`) |
| `harness/forge/` | Product and checks repositories and issues, made by the harness's GitHub App (`github.py`) or local git (`local.py`) |
| `harness/world.py` | Client for the Sim Hours world (retries, error detail, stop when a run ends) |
| `fakesim/` | Fake Sim Hours for rehearsal (never visible to builder agents) |
| `tools/` | Model probe, preflight, report, Halden replay, Larkspur money replay, stage trials |
| `ledger/`, `conversations/`, `deliveries/` | Records of the real Sim Hours runs |

## Coding harnesses and models registered

- **Builder:** our own coding-agent loop (`harness/factory/builder.py`), with file tools confined to its
  workdir and tests in Docker. No outside coding harness is used.
- **Models:** routed per stage in `routing.yaml`. Default profile: free OpenRouter models (Nvidia
  Nemotron 3 Ultra, Nemotron 3.5 Super VL and Lightning, GLM-5.3). Optional profiles: the same models' paid
  versions on OpenRouter, or Claude (Haiku 5.5, Sonnet 5.5), both only under a daily USD cap. Larkspur tries 3 to 7 used the paid profile (DeepSeek V4.1 Flash for interview, plan and tickets, gpt-oss-120b for checks, Claude Haiku 5.5 for the builder from try 4); earlier runs used the free profile. Every call is recorded in `ledger/llm-calls.jsonl`.

## Credits and what is ours

- Reused libraries: [Model Context Protocol Python SDK](https://github.com/modelcontextprotocol/python-sdk)
  (MCP server and client), Starlette, Uvicorn, HTTPX, PyYAML, pytest; cloudflared for the optional tunnel.
- Ours: everything under `harness/`, `fakesim/`, `tools/` and `scripts/` was written for this project. In the
  product repositories, `app/` is written by the harness's builder agents and the mold by its discovery stage.
