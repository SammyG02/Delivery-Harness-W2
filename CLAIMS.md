# Claims

Each claim names the file that backs it. The known gaps below are what does not hold, or has not been shown
in a real Sim Hours run. Sim Hours scores are listed in `evidence/simhours-runs.md`.

## What the harness does, and the evidence

| # | Claim | Evidence |
|---|---|---|
| 1 | The front door implements Factory contract v1 and passes Sim Hours' contract check: 11 contract-check runs scored 100, the latest on 19 Dec on paid models (01a28ef1). | `harness/frontdoor.py`, `tests/test_contract_guide.py`, `evidence/simhours-runs.md` |
| 2 | A whole Halden Trail run went from order to close on the real Sim Hours: 40 questions, a mold, a release, a change order and the shift. Best score 83 (run 01a27f0e, marked final). The app that served it was the generic runtime, not a built app (gap G1). | `conversations/halden-trail-01a27f0e-583/`, `ledger/releases.jsonl`, `deliveries/01a27f0e-583b-75e3-9d4f-ab492702da69.jsonl`, `evidence/simhours-runs.md` |
| 2b | A Larkspur Pantry run went from order to close (01a28e79, score 56): 22 questions, a mold, checks, a build (blocked by the gate), the generic runtime released, a change order live 28 s after it arrived; Sim Hours graded 0 unsafe side effects and 304 of 304 cases exactly once. Only 7 of 42 cases ended correct (gaps G13, G14). | `conversations/larkspur-pantry-01a28e79-390/`, `ledger/orders.jsonl`, `ledger/deployments.jsonl`, `ledger/gate.jsonl`, `deliveries/01a28e79-3908-7565-9858-7b2ec2ad277a.jsonl`, `deliveries/world-calls/larkspur-pantry-01a28e79-390.jsonl` (grade), `evidence/simhours-runs.md` |
| 2c | A second Larkspur run on paid models (01a28f08, score 56): 55 interview questions (all 4 people reached), release 15 minutes after the order, 13 of 42 cases correct, 0 unsafe side effects, 304 of 304 exactly once, about $1.10. Lost points are disclosed in G16-G18. | `conversations/larkspur-pantry-01a28f08-c9e/`, `ledger/stages.jsonl`, `ledger/llm-calls.jsonl`, `deliveries/world-calls/larkspur-pantry-01a28f08-c9e.jsonl` (grade), `evidence/simhours-runs.md` |
| 3 | Every delivery is recorded with its request id, the version that served it, its status and its time. On Halden run 01a27f0e: 31 deliveries served by 1.0.0 and 42 by 1.1.0. | `harness/traffic.py`, `deliveries/<run_id>.jsonl` |
| 4 | A repeated request gets the first result and repeats no side effect: 19 repeated deliveries across the runs' delivery files are marked `repeat: true` with the first answer. | `harness/traffic.py`, `deliveries/`, `tests/test_contract_guide.py` |
| 5 | A change is switched in blue-green while traffic keeps flowing. Halden run 01a27f0e: change order received 13:51:27 UTC, version 1.1.0 live at 13:52:24, the old version stopped after draining. | `harness/deploy.py`, `ledger/orders.jsonl`, `ledger/deployments.jsonl` |
| 6 | Side effects carry idempotency keys built from case ids; a key made by app code is refused. Money above the approval limit is refused in code unless an approval for at least that amount is recorded. | `harness/apphost/context.py`, `tests/test_apphost.py` |
| 7 | The checks are kept from the builders: they live in a private `<product>-checks` repository; the builder's workdir holds only its listed inputs (hashed in the ledger), it has no credentials, and its tests and the gate run in Docker without network. | `harness/factory/examiner.py`, `harness/factory/builder.py`, `harness/core/isolation.py`, `ledger/builds.jsonl`, `ledger/gate.jsonl` |
| 8 | Checks are reviewed by a second model that solves each one without its expected result; undefendable checks are dropped. | `harness/factory/review.py` |
| 9 | The gate releases only when every money check passes in all 3 of its runs and 90% of the others pass, and records every decision. Both gate decisions in real runs blocked the build (5 of 10). | `harness/factory/gate.py`, `harness/factory/checkrun.py`, `ledger/gate.jsonl` |
| 10 | Product and checks repositories and their issues are created by the harness's own GitHub App; each release commit names its issue, run and order. | `harness/forge/github.py`, `harness/factory/orders.py` (commit message), `ledger/releases.jsonl` (repository per release) |
| 11 | Every question and answer behind each mold is logged. | `conversations/<product>/<order>.jsonl` |
| 12 | Each stage's models and the reason for them are recorded, and each routing change is logged. | `routing.yaml`, `ledger/routing.jsonl`, `ledger/llm-calls.jsonl`, `RESULTS.md` |
| 13 | RELEASES.md and RESULTS.md are generated from the ledger and checked against it. | `tools/report.py` (`--check`) |
| 14 | The harness rides through Sim Hours errors: world calls retry with growing waits and honour Retry-After, the first world call keeps trying while the run has time, go-live calls are retried, and calls stop once a run has ended. | `harness/world.py`, `harness/factory/orders.py`, `tests/test_backoff.py`, `tests/test_first_view_retry.py`, `tests/test_go_live_retry.py`, `tests/test_stop_after_run.py` |
| 14b | Each routing change is logged with its reason and evidence: free to paid after Larkspur try 2, and the builder moved to Claude Haiku 5.5 after try 3's builder passed 0 of 18 checks. | `ledger/routing.jsonl`, `RESULTS.md` |
| 15 | More than 370 automated tests pass, including a replay of real Halden tickets. | `tests/`, `tools/replay_halden.py` |

## Known gaps

| # | Gap | Evidence |
|---|---|---|
| G1 | **No app written by the builder has served a real run.** No recorded gate decision released a build (best 5 of 10). The Larkspur builds failed every check (0 of 18, with three different models) for one cause in our harness: the builder wrote its logic in other files but left `app/handlers.py` as the placeholder that answers "deferred: not built yet", and was allowed to finish. Fixed on 19 Dec (the builder cannot finish while the entry point is the placeholder, `tests/test_builder_entry_point.py`); not yet shown in a scored run. Every release so far has been the generic runtime; on Halden the build was skipped on purpose (`HARNESS_SKIP_BUILD=1`). | `ledger/gate.jsonl`, `evidence/gate-records/`, `ledger/releases.jsonl` (notes), `harness/factory/builder.py` |
| G2 | The generic runtime is a model per delivery inside code guards. It is close to a general agent, so its margin over Sim Hours' no-app run is not guaranteed. | `harness/runtime/agent_app.py` |
| G3 | No planted-bug record: there is no record of which deliberately planted bugs the checks catch. | none (not built) |
| G4 | Larkspur tries 2 and earlier used free models only; from try 3 the paid profile was used (DeepSeek V4.1 Flash, gpt-oss-120b, then Claude Haiku 5.5 for the builder). | `routing.yaml`, `ledger/llm-calls.jsonl` |
| G5 | Cost per delivery is not measured by Sim Hours: the order's `model_gateway` is stored but not used for model calls. The ledger records our own cost figures. | `harness/factory/orders.py`, `ledger/llm-calls.jsonl` |
| G6 | On Halden, the change order's lower approval limit ($150) did not reach the money guard in any of the four runs, and one $167.20 credit went out without approval (run 01a27f72). Fixed on 17 Dec (the limit is read from the change text in code); not yet shown in a scored run. | `KNOWN_GAPS.md`, `harness/apphost/change_rules.py` |
| G7 | A built app that reads a field under the wrong name gets nothing back quietly and can decide wrongly, instead of handing the case to the fallback. Open. | `harness/factory/BUILD_GUIDE.md` |
| G8 | A change order that needs new logic and runs out of the 14-minute cap ships the live code with only the new values, so the new rule is missing until another release. Open. | `harness/factory/orders.py` (`_change`) |
| G9 | Docker isolation applies only where Docker exists; elsewhere tests run as a subprocess, and the mode is recorded. | `harness/core/isolation.py`, `ledger/builds.jsonl` |
| G10 | The relay transport depends on Sim Hours' relay. During its service problems on 18-19 Dec, acknowledgements and health checks expired although the harness answered in under a second. | `ledger/relay-replies.jsonl` (`handle_s`, `reply_s`), `ledger/relay-errors.jsonl` |
| G11 | The product and checks repositories are private in the harness's organisation; graders need access to read them. | `harness/forge/github.py` |
| G12 | The Claude model profile has only been tested against a stand-in server. | `harness/models/claude.py`, `tests/` |
| G13 | In the Larkspur run the generic runtime sent every ticket's world calls at once: for about 19 minutes Sim Hours answered 429 "too many requests" and no ticket finished. A cap of 4 calls in flight was added and the harness restarted mid-run; after that most calls succeeded, but the free models (about 15 s per step) handled far fewer tickets than arrived. 7 of 42 cases ended correct. The cap is not yet shown in a full run. | `deliveries/world-calls/larkspur-pantry-01a28e79-390.jsonl`, `harness/world.py`, `tests/test_world_concurrency.py`, `ledger/llm-calls.jsonl` |
| G14 | Larkspur discovery found 4 of 7 hidden requirements: the interview stopped after 22 questions because people who repeat a stock answer were cut off. Fixed afterwards (`tests/test_interview_reach.py`); not yet shown in a run. | `conversations/larkspur-pantry-01a28e79-390/larkspur-order-1.jsonl`, `harness/factory/discovery.py` |
| G15 | Larkspur's tools give no subscription id for a ticket, so the generic runtime works it out from the order id's number and confirms only that the subscription exists: the record does not name its customer, so ownership is not verified. | `deliveries/world-calls/larkspur-pantry-01a28f08-c9e.jsonl` (`orders_get_subscription`), `harness/runtime/agent_app.py` |
| G16 | Larkspur try 3 got no change order: none reached the harness while Sim Hours' world and relay calls were failing (16:32-16:56 UTC). The change scored 0 of 2. Sim Hours does not resend orders; the harness cannot recover an order it never received. | `ledger/orders.jsonl`, `ledger/relay-errors.jsonl`, `evidence/simhours-runs.md` |
| G17 | Re-sent cases were answered inconsistently in Larkspur try 3 (0 of 4): the copy under a new request id was worked again and answered "deferred" while the original had finished. Fixed (a re-sent case with the same kind and payload gets the earlier final result, `tests/test_resent_case.py`); not yet shown in a scored run. | `harness/traffic.py`, `deliveries/01a28f08-c9ea-75e5-ad41-91444f4b47cb.jsonl` |
| G18 | Throughput is bounded by Sim Hours' call allowance: with at most 4 world calls in flight the app made about 95 calls a minute, and tickets queued for a call slot; 164 tickets passed the 30-minute app limit during the 16:32 connection trouble. Availability was 188 of 304. | `deliveries/world-calls/larkspur-pantry-01a28f08-c9e.jsonl`, `harness/world.py`, `harness/traffic.py` |
| G19 | Ten release commits (Larkspur try 2 and eight contract-check releases, 18-19 Dec) were made while the GitHub forge setting was off, so they stayed in the local repositories. They were pushed afterwards, unchanged, by the harness's GitHub App to a branch per run (`run-<run id>`); RELEASES.md marks them "pushed after the run". | `ledger/release-pushes.jsonl`, `RELEASES.md`, `harness/forge/github.py` |

## Note to a client

What you can rely on today: the harness takes your order, interviews your people and keeps every question and
answer; writes a specification you can read; answers every delivery once, records which version served it,
and switches versions without dropping traffic; and refuses in code to move money past your approval limit or
to repeat a payment.

What you should not rely on yet: that a purpose-built app goes live. The builder has not passed its own gate on
any job so far, so your deliveries would be handled by the generic runtime: a model following your rules
inside those code guards. Before trusting it with real money, ask for a run in which a built app passes the
gate, and for the planted-bug record that shows the checks catch real mistakes.
