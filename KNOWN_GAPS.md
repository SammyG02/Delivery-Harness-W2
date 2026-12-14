# Known gaps

Dated as found. Each one is either fixed (with the date) or carried into CLAIMS.md.

| Found (UTC) | Gap | Status |
|---|---|---|
| 2026-12-14 | Builder tests run as code on the host and could read files outside the builder's workdir (the checks are elsewhere on the same machine). | Open: move builder tests and gate runs into Docker (workdir only; no network for builder tests). |
| 2026-12-14 | Examiner and builder use different models of the same family (Nvidia Nemotron); other free families were rate-limited or blocked in our region when probed. | Open: GLM is tried first for the examiner whenever it is available; re-probe daily. |
| 2026-12-14 | Product repositories and issues are local git (no GitHub App yet). | Open: GitHub organisation and App pending. |
| 2026-12-14 | Which models the sandbox's SIMHOURS_MODEL_* gateway serves is unknown; routing names OpenRouter model ids. | Open: question to the tutors. |
| 2026-12-14 | No per-run request/USD budget yet (only a kill switch); builds and live deliveries share one rate window. | Open: per-run budget and delivery-first priority. |
| 2026-12-14 | Generic runtime (fallback) scored 1/5 on the fake Halden shift: wrong amounts (forgot R5 fee), slow. | Known: it is a fallback only; graded runs must use a gated built app. |
