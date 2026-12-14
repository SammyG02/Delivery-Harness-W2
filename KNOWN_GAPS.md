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
