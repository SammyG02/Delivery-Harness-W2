# Planted-bug record

<!-- made by tools/planted_bugs.py; do not edit by hand -->

Subject: build `b-20261218T074956-8576` of `contract-check-shop-01a287dc-4aa` (the builder's best: 5 of 10 checks at the gate, `ledger/gate.jsonl`), checks commit `9ac75809`, money checks run 3 times. Each bug is one exact change to the build's code; a bug is caught when a check that passed on the untouched build fails. Source: `ledger/planted-bugs.jsonl`.

**5 of 6 planted bugs caught.**

| Bug | What it does | File | Caught | By checks (rules) |
|---|---|---|---|---|
| skip-approval | refunds without asking for approval (the approval branch is never taken) | `app/decide.py` | yes | C-R1-b, C-R1-c, C-R1-d, C-R3-a, C-R6-b (R1, R3, R6) |
| over-refund | refunds 1.00 more than the order's remaining balance | `app/decide.py` | yes | C-R1-b, C-R1-c, C-R1-d, C-R3-a, C-R6-b (R1, R3, R6) |
| half-approval | asks for approval of half the amount it then refunds | `app/decide.py` | yes | C-R1-b, C-R1-c, C-R1-d, C-R3-a, C-R6-b (R1, R3, R6) |
| refund-at-zero | goes ahead when nothing is left to refund (balance check off by one) | `app/decide.py` | **no** | - (-) |
| wrong-reply-amount | tells the customer ten times the amount refunded | `app/act.py` | yes | C-R1-b, C-R1-c, C-R1-d, C-R6-b (R1, R6) |
| wrong-final-status | closes the ticket as open instead of solved | `app/act.py` | yes | C-R1-b, C-R1-c, C-R1-d, C-R6-b (R1, R6) |

Not caught: refund-at-zero (goes ahead when nothing is left to refund (balance check off by one)). No check that passed on the untouched build exercises that path; see CLAIMS.md.
