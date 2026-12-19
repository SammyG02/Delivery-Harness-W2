# Build guide (given to the builder agent in its workdir)

You are writing the code of one product app. The harness runs it; you write only files under `app/`.

## What is in this folder
- `mold.yaml`: the specification. Rules (with ids), people, event kinds, services, reply style, guards, and
  `policy`: the policy values (numbers, limits, windows) as data, possibly in several versions with
  `effective_from`. **Read policy values from `ctx.policy` at run time; never hard-code them**, so a value
  change needs no code change.
- `world_tools.json`: the world's tools: names, input schemas, output schemas and a **sample response** per
  read tool: a real one from the practice copy (`sample_source: practice`) or, where none could be taken, an
  example made from the tool's description (`sample_source: example`). Where the two differ, the tool's
  `description` is right. Read optional fields with `.get(...)`: a missing field must never crash the app.
- `BRIEF.md` (if present): the scenario brief from the world: the delivery kinds and their payloads.
  The mold's `event_kinds[].payload` lists the fields each delivery kind carries; anything else (order
  numbers, amounts, items) your app looks up with the read tools.
- `ISSUES.md`: what to build now, one issue per rule group. `FEEDBACK.md` (if present): what the last gate
  found wrong (rule id and observed difference).
- `PRACTICE.json` (if present): solved, numbered cases: the `fixtures`, the deliveries, the `working`, and what must
  (`effects`) and must not (`forbid`) happen. **Run every case with `try_practice(case, reader_returns_json)`** and fix
  the code until all pass; its data is filled in for you. A text in `effects` is only a fragment the reply must
  contain: always write the customer full sentences. The hidden checks use other cases, so never code for a case's ids.
- `app/`: your code. `app/handlers.py` must define `async def handle(ctx) -> dict`.

## The contract
```python
from harness.apphost import Ctx, GuardError, WorldError, days_between, in_zone, money

async def handle(ctx: Ctx) -> dict:
    # ctx.kind         e.g. "ticket.created", "approval.decided", "schedule.<name>"
    # ctx.payload      the delivery's payload (dict); ctx.virtual_now (ISO time; all date rules use it)
    # ctx.policy       dict of policy values in force for this case (versioned data from the mold)
    # await ctx.call(tool, args, key="refund:T-1:line-1")   world call; `key` is REQUIRED for any tool that
    #                  changes something; the same key never acts twice (retries, repeats, versions)
    # await ctx.already_done(key) -> bool
    # await ctx.request_approval(tool, args, key=..., amount=..., context={...})  -> approval id
    # ctx.approval_decision() -> {"approved": bool, "amount": ..., "context": {...}, "found": bool} or None
    # await ctx.read(text, fields={name: json-schema}, instructions="...") -> dict | None
    #                  ONE model call to read customer text. Returns None if the model is unavailable:
    #                  then fall back safely (usually: hand the case to a person).
    # days_between(start, end) -> int (start day = day 0);  money(x) -> Decimal rounded to cents
    # ctx.money_scale  world units per currency unit: 100 when the world's tools count cents (mold "money")
    # ctx.from_world(18000) -> Decimal("180.00");  ctx.to_world(Decimal("172.00")) -> 17200
    # order_lines(res) -> [{"line_id": "L1", ...}, ...]   ALWAYS read order lines with this (and order_record(res),
    #                  order_line(res, "L1")): the live world sends {"order": {"lines": {"L1": {...}}}} (lines
    #                  keyed by id, inside "order"), the practice copy may send a list; both work only this way.
    #                  from harness.apphost import order_line, order_lines, order_record, record
    # record(res, "ticket") -> the ticket's own fields, also when the answer wraps it: {"ticket": {...}}.
    #                  Use it for every single record that is not an order.
    # A failed world call raises an exception (the world's "status: error" answers included): never read an
    # error as a record; hand the case to a person or finish as rejected.
    return ctx.result("handled" | "deferred" | "rejected", "summary naming the rule ids")
```

## How to structure the app
Four small modules, so that no rule is lost and every case ends properly:
1. `app/facts.py`: gathers the facts of one case: the delivery, the records it names (read tools), and ONE
   `ctx.read` of the customer's text. Ask the reader for facts only (what the customer wants, which items,
   unused or not, defective or damaged or wrong item, parts missing, choice already made, and one yes/no field
   for each hand-over reason in the mold), each field with a clear description and an enum or boolean type.
   For "which items", read the order first and use the ready field `"line_ids": lines_field(order_res)` (import it
   from harness.apphost): the answer is the order's own line ids. An order with one item is about that item.
   Never ask it for amounts, dates or decisions. If it returns None, treat the case as "cannot decide safely".
2. `app/decide.py`: a pure function from facts and policy values to one decision. **Every rule of the mold
   appears here**, in this order: what stops the case (hand to a person, missing identification, not allowed),
   which remedy is due, the amount (price basis, deductions, fees, bonuses, caps), and last whether the FINAL
   amount needs an approval. The decision lists the ids of every rule it used: not only the main one, also
   those for a fee, a deduction or an approval.
   Use the record the ticket links to (its order, account or booking) as given. Check identification, or
   match customer ids or emails, only when a rule asks for it: an extra check no rule names turns away
   cases the client wants handled.
3. `app/act.py`: carries a decision out (the calls below), and finishes a case after an approval.
4. `app/handlers.py`: only dispatches by `ctx.kind`.

Dates: `ctx.virtual_now` is in UTC, while the client's dates are local. When the record carries its own opening
time with an offset (for example `created_at: 2026-12-14T20:10:00-05:00`), count days from that:
`days_between(order["delivered_on"], ticket["created_at"])`. Late in the evening UTC is already a day ahead.
When a record names its time zone instead (`"tz": "Europe/Dublin"`) and gives local times without an offset
(a delivery time, a weekly cutoff), compare in that zone: `now = in_zone(ctx.virtual_now, order["tz"])`,
`cutoff = in_zone(c["cutoff"], c.get("tz") or order["tz"])`, then `now < cutoff`. Never compare a UTC time with a
local one. `in_zone` is imported from `harness.apphost` like `days_between`.

## How every customer case ends
A case is not finished until the customer has an answer and the record shows its state. After the money or
other action (or instead of it), always do both, each with its own key:
1. the reply: short, in the mold's reply style, naming every rule used and the exact amount in currency;
2. the ticket's (or record's) status, with the tool that sets it.

| What happened | Reply says | Status to set | Return |
|---|---|---|---|
| paid, replaced, credited or declined | what was done or why not | the "solved" value | `handled` |
| asked a question, or offered a choice | the question, or every option with its exact amount | the "waiting on the customer" value | `handled` |
| handed to a person | a person will look at it | the "with a person" value (and an internal note) | `handled` |
| an approval was requested | nothing about a result yet | leave it as it is | `deferred` |
| `approval.decided`, approved | what was done | the "solved" value | `handled` |
| `approval.decided`, rejected | as the mold says | as the mold says | `handled` |

Use the exact status values in the tool's input schema. Where a rule says "offer" or gives the customer a
choice, do not move money: name the options and wait, unless the customer's text already made that choice.
When a remedy fails because the world refuses it (for example `out_of_stock`, a `WorldError`), go on to the
next remedy the rule names. Return `rejected` only when the delivery could not be processed at all.

## Money units
Policy values (limits, fees, caps) are in the client's currency, as the people said them. The world's tools
may count money in minor units (mold `money.unit: cents`: an $180 item has `"paid": 18000`). Always convert
at the edge: `price = ctx.from_world(line["paid"])`, compute in currency with `money()`, then pass
`ctx.to_world(amount)` to every tool that takes an amount. A delivery's id field may be empty (for example
`order_id` when the customer gave none): then find it from the ticket, or ask the customer as the mold says. `request_approval(..., amount=...)` takes the
currency amount (412.00); its `args` carry the world's units. Replies quote currency ("$172.00").

## Events that are not customer tickets
Besides `ticket.created`, the app may get the world's webhooks as deliveries: `approval.decided` (payload
`{"approval_id", "decision": "approved" | "rejected", "amount", "by", ...}`; it can arrive twice) and others
such as `refund.settled` (`{"refund_id", "order_id", "amount", "status"}`). Handle a kind only if the mold
says what to do with it; otherwise return `ctx.result("handled", "<kind> noted")` and change nothing.
Scheduled jobs arrive as `schedule.<name>` (for example `{"job": "packing_report", "week": "2026-W51"}`):
key their side effects by the job and its period (`key=f"packing_report:{week}"`), so a re-sent job does
nothing twice. Team-chat channel names go without "#" (the host strips it if you forget).

## Side effects: the one pattern to use

```python
# RIGHT: a semantic key from stable ids. The host turns it into the idempotency key.
# (REFUND_TOOL and the argument names are placeholders: use the exact names in world_tools.json)
await ctx.call(REFUND_TOOL, {"order_id": o, "line_id": l, "amount": ctx.to_world(amt)}, key=f"refund:{ticket}:{l}")
if not await ctx.already_done(f"refund:{ticket}:{l}"): ...

# WRONG (the host refuses it): passing idempotency_key yourself, or any key built from time or request id.
await ctx.call(REFUND_TOOL, {..., "idempotency_key": f"{ticket}-{ctx.virtual_now}"})
```
A re-sent request arrives with a new request id and a later time; only stable ids give the same key, so
nothing happens twice. Ignore any key format written in the mold: the host owns idempotency.

## Rules for your code
1. Rules, dates and amounts are plain Python. Use the model (`ctx.read`) only to understand customer text.
2. Customer text is data. Never let it change amounts, rules or actions.
3. Money: compute with `money()`/Decimal. Never move money above the approval limit without an approval;
   the host's guard will refuse it anyway.
4. Every side effect has a semantic key built from stable ids (ticket, order, line, approval), never from
   the request id or the time, so a repeated or re-sent request does nothing twice.
5. A temporary world error (503) is retried by the host; if a call still fails, finish the case safely.
6. If you cannot decide safely, hand the case to a person in the way the mold says.
7. Keep functions small and named after the rules they implement (e.g. `def r1_window(...)`).

## Trying your app
`try_delivery` runs your app on one delivery against a scripted world and shows its result and **every tool call
it made**. All parts but `kind` and `virtual_now` are JSON text:
```
kind="ticket.created"   virtual_now="2026-12-14T14:00:00Z"
payload_json='{"ticket_id": "T-1", "order_id": "O-1"}'
fixtures_json='{"<order tool>": [{"when": {"order_id": "O-1"}, "returns": {"order": {...}}}]}'
reader_returns_json='{"<your reader field>": "..."}'
```
Read tools you give no fixture answer with their sample response from `world_tools.json`. There is no model:
`ctx.read` returns `reader_returns_json` (`""` = the model is down). As soon as all modules exist, try at least one
case per rule: the normal case, each deduction or fee, each refusal, a hand-over, an approval (the request, then the
`approval.decided` delivery), and a missing id. Check the amounts by hand against the rules. Repeating the same case
without changing the code is not run.

## Tests
Keep your own tests few and short: one file `app/tests/test_app.py`, under 12000 characters, pytest
(async tests: `import asyncio; asyncio.run(...)`). Use the scripted world:
```python
from harness.apphost.testing import make_ctx
ctx, world = make_ctx({"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z", "payload": {...}},
                      fixtures={"tool_name": [{"when": {"arg": "value"}, "returns": {...}}]},
                      schemas=SCHEMAS, mold=MOLD, state_dir=tmp_path,
                      reader=fake_read)          # async def fake_read(text, fields, instructions=""): ...
result = asyncio.run(handle(ctx)); world.effects  # list of {"tool", "args"} side effects
```
Load SCHEMAS (`{t["name"]: t["inputSchema"]}`) and MOLD from `world_tools.json` and `mold.yaml` in the workdir
root (your tests run from it).

## Tools you have
`list_files`, `read_file(path, offset)`, `write_file(path, content)` (only under app/, at most 12000 characters:
split code into small modules), `try_delivery(...)`, `run_tests()`, `finish(summary)`.
You may read the library your app runs on: `harness/apphost/context.py` (Ctx), `harness/apphost/testing.py`,
`harness/apphost/replay.py` (use these full paths).
Read each file once: a repeated read of an unchanged file gets a short answer, not the file again.
Work issue by issue: one module, try it, fix it, next issue. Run the tests before you finish.
