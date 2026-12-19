# Design

How the harness turns a client's order into a running app. Every part names the file that implements it;
CLAIMS.md says what has and has not been shown in real Sim Hours runs.

## 1. The front door

`harness/frontdoor.py` is an MCP server for Factory contract v1: `describe`, `submit_order`, `order_status`,
`deliver`. `submit_order` stores the order (`harness/core/store.py`, SQLite) and answers at once; discovery,
building and deployment run in the background on one event loop (`harness/core/engine.py`). The same
`order_id` within a run gets the first answer again. On start-up the harness resumes every order that was
still in progress and brings back the live versions of runs whose tokens have not expired
(`frontdoor.main`, `deploy.restore`).

Two transports, chosen with `HARNESS_TRANSPORT`:
- **relay** (every graded run): the harness connects out to Sim Hours' relay and long-polls its inbox
  (`harness/relay.py`: two pollers, acknowledgement alongside the work, replies cached per message id,
  reconnects with growing waits). Each reply records the harness's own time and the reply trip
  (`handle_s`, `reply_s` in `ledger/relay-replies.jsonl`).
- **https** (local rehearsals only): Sim Hours calls the front door directly; each request's raw body is
  checked against the Standard Webhooks signature (`harness/core/sign.py`). `scripts/tunnel.sh` gives a
  public address through a cloudflared quick tunnel.

## 2. Discovery and the mold

- **Explorer** (`harness/factory/explorer.py`): reads the scenario brief from `view` and makes a few
  read-only calls on the practice copy to see real data shapes. It never calls a tool that takes an
  idempotency key, nor the world's own tools.
- **Discovery** (`harness/factory/discovery.py`): asks each person their suggested questions, asks what
  topics they cover, asks every written clause by title, then plans follow-up rounds with a model. Repeats
  and near-repeats are dropped in code; a question lost to a Sim Hours error is retried and may be asked
  again. Every question and answer goes to `conversations/<product>/<order>.jsonl`.
- **The mold** (`mold/mold.yaml` in each product repository): the rules, each with its source (who said it)
  or marked as a default with a reason; policy values kept as data with an `effective_from` per version
  (`harness/factory/planner.py`).

## 3. Stages and routing

`harness/factory/orders.py` runs the stages in order. Models are chosen per stage in `routing.yaml`
(measured with `tools/model_probe.py`); every change is logged in `ledger/routing.jsonl`; every model
call is in `ledger/llm-calls.jsonl` and every stage in `ledger/stages.jsonl`.

| Stage | Code | First models (free profile) | Why |
|---|---|---|---|
| analyse (discovery) | `factory/discovery.py` | nemotron-3-ultra, super-vl | strongest free model for long transcripts |
| plan | `factory/planner.py` | super-vl, ultra | ultra took 181-264 s per call in rehearsal 6 |
| examine (checks) | `factory/examiner.py` | super-vl, GLM-5.3, ultra | a different model from the builder |
| review | `factory/review.py` | GLM-5.3, ultra, super-vl | a family different from builder and examiner |
| implement (builder) | `factory/builder.py` | ultra, super-vl | own coding-agent loop |
| reader / runtime | `apphost/context.py`, `runtime/agent_app.py` | lightning or super-vl | one fast call per delivery |

Larkspur tries 3 and 4 ran the paid profile, set per stage with `HARNESS_MODELS_<STAGE>`: DeepSeek V4.1 Flash for interview, plan and tickets; gpt-oss-120b (another family) for writing and reviewing checks; Claude Haiku 5.5 for the builder from try 4. The reasons and the measured effect of each switch are in `ledger/routing.jsonl` and RESULTS.md.

`HARNESS_MODEL_PROFILE` switches to paid OpenRouter models or Claude, always under a daily USD cap
(`harness/models/llm.py`; the cap is `HARNESS_PAID_CAP_USD`).

## 4. Checks, review and the gate: where the checks live and how builders are kept from them

- **Where:** the examiner writes checks as data (`checks.json`: fixtures, deliveries, expected effects and
  forbidden effects) into a separate repository, `<product repository>-checks`, in the harness's
  GitHub organisation `trp2-harness-samuel` (`harness/factory/examiner.py`, `checks_repo` and
  `CHECKS_FORGE`; `harness/forge/github.py`). It was private during every build and was made public on
  19 Dec only for grading. The working copy is under `var/checks-repos/`, outside this repository.
- **Review:** a second model gets only the situations and the rules, works out what the app must do, and
  code compares it with each check; a check that cannot be defended is dropped (`harness/factory/review.py`).
- **Kept from the builders:** the builder's workdir holds only `mold.yaml`, `world_tools.json`,
  `ISSUES.md`, `FEEDBACK.md`, `BUILD_GUIDE.md` and `app/`; its file tools are confined to it and it holds no
  credentials (`harness/factory/builder.py`). The input files and their hashes are written to
  `ledger/builds.jsonl`. It cannot finish while `app/handlers.py` is still the placeholder. Its own tests run in a Docker container with no network
  (`harness/core/isolation.py`). Gate feedback names rule ids and what the app did, never the checks or their
  expected values (`harness/factory/gate.py`).
- **The gate** (`harness/factory/gate.py`, `harness/factory/checkrun.py`): each check runs against a fresh
  replay world in its own process, read-only in Docker. A version is released only if every money check
  passes in all 3 of its runs and at least 90% of the other checks pass. Every decision is in
  `ledger/gate.jsonl`. A build that passes is also run on the practice world before release
  (`harness/factory/smoke.py`).
- **When no build passes:** a build that passed at least 80% with no wrong money may ship (`SHIP_BEST_MIN`);
  otherwise the generic runtime goes live (`harness/runtime/agent_app.py`: a model handles each delivery from
  the mold, inside the same code guards). This is disclosed in each release's notes. So far every release
  has taken this path: see CLAIMS.md.

## 5. Deployment and the traffic channel

- **Versions** (`harness/deploy.py`): each released version is its own process on its own port with a health
  check. A switch is blue-green: traffic moves to the new version, and the old one keeps serving what it
  already has until nothing is in flight (at most `DRAIN_MAX_S`, 31 minutes, longer than one delivery may run).
- **Traffic** (`harness/traffic.py`): each delivery goes to the live version; the same `request_id` gets the
  first result (stored, or the same in-flight task); events and webhooks are de-duplicated by id
  (`harness/hooks.py`); a delivery not finished before its deadline is answered `deferred` and finished in the
  background. Every delivery is recorded with the version that served it in `deliveries/<run_id>.jsonl`.
- **Guards in code, shared by built apps and the runtime** (`harness/apphost/context.py`): idempotency keys
  built from case ids (a hand-made key is refused), the money and approval guard, and the world's money unit.
  The runtime adds guards against acting on another case (`harness/runtime/agent_app.py`).
- **World calls** (`harness/world.py`): temporary errors are retried with growing waits and a little
  randomness, honouring Retry-After; a 401 or `run_ended` stops all use of that token; the real reason of a
  failure (HTTP status, server text) is recorded.

## 6. How a change goes live

1. `submit_order(kind="change")` is acknowledged at once. Running versions see the change notice
   immediately (`orders.post_change_notice`), and an approval limit or "also do Y after X" stated in the text is
   turned into code rules (`orders.compile_change_rules`, `harness/apphost/change_rules.py`).
2. `orders._change` plans a structured diff (`planner.plan_change`): new policy values only, or new logic. The
   mold gets a new policy version, the product repository a new issue, and the examiner checks for the changed
   rules.
3. Values only: the live code with the new values goes through the gate. New logic: a rebuild and the gate,
   within `CHANGE_CAP_S` (14 minutes). When the generic runtime is live it reads the new mold directly.
4. The new version is switched in (section 5), and `report_change_live` is retried through Sim Hours errors
   (`orders._go_live`).

On Halden run 01a27f0e the change order arrived at 13:51:27 UTC (`ledger/orders.jsonl`) and version 1.1.0
took over at 13:52:24 (`ledger/deployments.jsonl`).
