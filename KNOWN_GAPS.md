# Known gaps

Dated as found. Each one is either fixed (with the date) or carried into CLAIMS.md.

| Found (UTC) | Gap | Status |
|---|---|---|
| 2026-12-14 | Builder tests run as code on the host and could read files outside the builder's workdir (the checks are elsewhere on the same machine). | **Fixed 2026-12-14 where Docker exists:** builder tests run in a container with only the workdir and no network; gate runs see only the staged app and the checks, read-only (proven: no checks repo, no .env, no key, no network visible). **Still open inside the Sim Hours sandbox** (no Docker there): falls back to a subprocess without keys; each run records its isolation mode in ledger/builds.jsonl and ledger/gate.jsonl. |
| 2026-12-14 | Examiner and builder use different models of the same family (Nvidia Nemotron); other free families were rate-limited or blocked in our region when probed. | Open: GLM is tried first for the examiner whenever it is available; re-probe daily. |
| 2026-12-14 | Product repositories and issues are local git (no GitHub App yet). | Open: GitHub organisation and App pending. |
| 2026-12-14 | Which models the sandbox's SIMHOURS_MODEL_* gateway serves is unknown; routing names OpenRouter model ids. | Open: question to the tutors. |
| 2026-12-14 | No per-run request/USD budget yet (only a kill switch); builds and live deliveries share one rate window. | Partly fixed 2026-12-14: per-process request cap; shared rate window with a reserved share for live deliveries. Open: USD budget for the sandbox's SIMHOURS_BUDGET_USD. |
| 2026-12-14 | Generic runtime (fallback) scored 1/5 on the fake Halden shift: wrong amounts (forgot R5 fee), slow. | Known: it is a fallback only; graded runs must use a gated built app. |
| 2026-12-14 | Builder and examiner guessed the world's data shapes differently (trial 3: gate 0/11, app rejected every case). | Fix built (world brief, explorer with real practice samples, shape check of test data). Open: verify against the real world when Sim Hours opens. |
| 2026-12-14 | Not built yet (planned): mutation-testing record (planted bugs vs checks), tools/report.py (RELEASES/RESULTS from the ledger), DESIGN.md / CLAIMS.md. | Open: planned for Thu–Sat. |
| 2026-12-14 | Sandbox not complete: product repos are not pushed to SIMHOURS_GIT_REMOTE yet; no USD budget stop for SIMHOURS_BUDGET_USD; the order's optional `model_gateway` is not used (so Sim Hours cannot measure cost per delivery from it). | Open: planned for Thursday. |
| 2026-12-14 | Money checks run 3 times for a new product but once for a change order (speed during the shift). | Known trade-off, to disclose. |
| 2026-12-15 | Contract guide: approval.decided and refund.settled arrive as signed webhooks at release.webhook_url; we sent none and had no receiver. | **Fixed 2026-12-15:** `/hooks/<product>` verifies the world's webhook secret, removes repeats (webhook-id, event id) and passes each event to the live version. The release names webhook_url and endpoints.health (HTTPS; omitted over Relay). Backup: each app asks the world's approval lookup for approvals still undecided after 90 s. |
| 2026-12-15 | Halden's world counts money in US cents; checks, guards and prompts assumed dollars. | **Fixed 2026-12-15:** the mold records `money.unit` (from the brief, else from practice samples, in code); the guards compare world units with currency limits; the examiner, runtime and build guide use the world's unit. Open: confirm on the real world's first run. |
| 2026-12-15 | Relay transport built from the guide's outline only: the exact inbox item format is not documented (Swan: "not covered by the docs"). | Open: items are read tolerantly and logged (secrets removed) in ledger/relay-items.jsonl; verify on the free contract-check run before any graded run on Relay. |
| 2026-12-15 | order_status.release was an object; the contract wants the version string. | **Fixed 2026-12-15.** |
| 2026-12-15 | A webhook-id retry whose body differed, or whose first call ran past 110 s, was answered 409. | **Fixed 2026-12-15:** every signed retry gets the first result (lead tutor, 15 Dec). |
