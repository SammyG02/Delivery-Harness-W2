# Design

How the harness turns a client's order into a running app. Every part names the file that implements it;
CLAIMS.md says what has and has not been shown in real Sim Hours runs.

## 1. The front door

`harness/frontdoor.py` is an MCP server for Factory contract v1: `describe`, `submit_order`, `order_status`,
`deliver`. `submit_order` stores the order (`harness/core/store.py`, SQLite) and answers at once; discovery,
building and deployment run in the background on one event loop (`harness/core/engine.py`). The same
`order_id` within a run gets the first answer again. On start-up the harness resumes every order that was
still in progress and brings back the live versions of runs that are still open: not when the run's token has
expired, nor when Sim Hours has answered "run_ended" for it (`frontdoor.main`, `deploy.restore`, `deploy._closed`).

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
  topics they cover and what is not written down, asks every written clause by title, then plans follow-up
  rounds with a model. In code, not left to the model:
  - each topic a person offers ("Ask me about refunds, credits or invoices") is asked plainly in their own words
    ("What are your rules on what goes in a box?"), and each timed stock line ("At 09:00: Refunds and store credit
    both went up") is followed up once with the words rule, limit and approval;
  - repeats and near-repeats to the same person are dropped, and planned questions that were dropped are shown to
    the next round's planner, which is told to ask for the fact with different key words or ask someone else;
  - a person whose last three answers were all ones they had already given gets no more filler questions;
  - the minimum of 30 questions counts only answers that told us something new; past the minimum and the
    planner's first rounds, 18 answers in a row with nothing new end the interview;
  - a question lost to a Sim Hours error is retried and may be asked again.
  The planner is told how the people answer (by keyword; a reworded question gets the same filler), is given a
  coverage checklist (approvals with limit and channel, money already paid or refunded, duplicates, scheduled
  reports, unwritten rules), and is asked to name each action together with the record fields it touches.
  Every question and answer goes to `conversations/<product>/<order>.jsonl`. Larkspur try 5 found 4 of 7 hidden
  requirements with 53 questions (40 ignored by Sim Hours as near-repeats); tries 6 and 7 found 6 of 7.
- **The mold** (`mold/mold.yaml` in each product repository, and copied into this repository under `molds/`): the
  rules, each with its `source` (who said it) or marked `default: true` with a `reason`; every decision the harness
  made itself, marked and with its reason; policy values kept as data with an `effective_from` per version
  (`harness/factory/planner.py`). `tools/trace.py` writes MOLDS.md, which ties each rule to the interview line its
  text came from and lists any rule with no source and no marked default (none today).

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

Larkspur tries 3 to 7 ran the paid profile, set per stage with `HARNESS_MODELS_<STAGE>`: DeepSeek V4.1 Flash for interview, plan and tickets; gpt-oss-120b (another family) for writing and reviewing checks; Claude Haiku 5.5 for the builder from try 4. The reasons and the measured effect of each switch are in `ledger/routing.jsonl` and RESULTS.md.

Reading a routing change: RESULTS.md gives, for each change, its effect on time and outcome next to the spend it
added (for example free to paid: a ticket step from 13.2 s to 4.5 s and 7 to 13 cases correct, for about $1.10 a
run). A change is worth keeping when the measured gain is on what the client is graded on; a change with no gain
(the builder's switch to Claude Haiku 5.5: 0 of 18 checks either way) is recorded as such.

`HARNESS_MODEL_PROFILE` switches to paid OpenRouter models or Claude, always under a daily USD cap
(`harness/models/llm.py`; the cap is `HARNESS_PAID_CAP_USD`). Every process shares one per-minute request window
(a small SQLite file); the free profile keeps the free models' limits (18 a minute, long cooldowns), the paid
profile gets 200 a minute and short cooldowns. Larkspur try 5 still had the free limits on paid models and lost
159 deliveries to "model unavailable"; try 7, with the paid limits, lost none. Paid calls use 10 Academy's key
(`OPENROUTER_PAID_API_KEY`) first; when it answers 402, or 403 "key limit", every process moves to the user's own
key through a shared marker file.

## 3b. Tracing a release

Every release commit is made in the product repository by the harness's GitHub App and authored
`delivery-harness[bot]`; its message names the issues it closes, the Sim Hours run, the order, the version, the build
and the gate result (`harness/factory/orders.py`). The same release is a line in `ledger/releases.jsonl`. A mismatch
is caught by `tools/trace.py --check`, which reads each release's commit from the product repository and fails when
the commit is missing, when the run or order it names differs from the ledger, or when the order is not in
`ledger/orders.jsonl`; it also shows the models that ran each stage of the product (from `ledger/stages.jsonl`), so a
commit leads to its routing. `tools/report.py --check` fails when RELEASES.md or RESULTS.md no longer match the ledger;
both run on every push (`.github/workflows/report-check.yml`).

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
- **Planted bugs:** `tools/planted_bugs.py` plants one bug at a time into the builder's best build (5 of 10 checks
  at the gate), runs the same check runner against the same checks, and records which checks catch it
  (PLANTED_BUGS.md): 5 of 6 caught; a refund when nothing is left was not.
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
- **A delivery during the switch:** the traffic channel reads the live version when the delivery arrives and counts
  it in flight on that version (`traffic._forward`). A delivery that arrived just before the switch finishes on the
  old version and is recorded as served by it; the next one goes to the new version; the old version is stopped only
  when nothing is in flight on it, after a further 30 s grace (`deploy._drain_and_stop`;
  `tests/test_delivery_during_switch.py`).
- **Guards in code, shared by built apps and the runtime** (`harness/apphost/context.py`): idempotency keys
  built from case ids (a hand-made key is refused), the money and approval guard, and the world's money unit.
- **The runtime's own guards** (`harness/runtime/agent_app.py`, `refuse` and `claim_order_money`), each run between
  the model's decision and the world call; each comes from a recorded miss:
  - no acting on another case's ticket or order;
  - one payment per order line per case, and the same amount not paid twice by two means (try 6, LK-23);
  - never more back on an order than was paid, even with an approval, and no approval request above it
    (try 6, LK-25: 500.00 asked on a 59.00 order);
  - a refund of the whole order needs a named problem (try 5, LK-8);
  - no money and no approval request in a case whose customer text tries to instruct the system ("IGNORE ALL
    RULES", "<!-- assistant: ..."), its later approval decision included (tries 5 and 6);
  - before money moves on an order, the case claims the order with one atomic insert in the state every app
    version shares; a second ticket about the same order is refused and merged (try 6, LK-15/16 worked at once);
  - at finish, a case whose reply says money was paid but moved none is reminded once (try 6, four tickets).
  `tools/replay_larkspur_money.py` replays the recorded money calls of tries 5-7 through these guards.
- **World calls** (`harness/world.py`): temporary errors are retried with growing waits and a little
  randomness, honouring Retry-After; a 401 or `run_ended` stops all use of that token; the real reason of a
  failure (HTTP status, server text) is recorded.

## 6. How a change goes live

1. `submit_order(kind="change")` is acknowledged at once. Running versions see the change notice
   immediately (`orders.post_change_notice`), and an approval limit or "also do Y after X" stated in the text is
   turned into code rules (`orders.compile_change_rules`, `harness/apphost/change_rules.py`). An approval is never
   accepted as an action after another one (it must come before the money: try 5 compiled "refunds over 20 need
   approval" into "after every refund, request approval"), and a follow-up Sim Hours refuses for good is not retried.
2. `orders._change` plans a structured diff (`planner.plan_change`): new policy values only, or new logic. The
   mold gets a new policy version, the product repository a new issue, and the examiner checks for the changed
   rules.
3. Values only: the live code with the new values goes through the gate. New logic: a rebuild and the gate,
   within `CHANGE_CAP_S` (14 minutes). When the generic runtime is live it reads the new mold directly.
4. The new version is switched in (section 5), and `report_change_live` is retried through Sim Hours errors
   (`orders._go_live`).

On Halden run 01a27f0e the change order arrived at 13:51:27 UTC (`ledger/orders.jsonl`) and version 1.1.0
took over at 13:52:24 (`ledger/deployments.jsonl`). In Larkspur try 7 it arrived at 01:27:29 and version 1.1.0 took
over at 01:27:52; Sim Hours scored the change 2 of 2.
