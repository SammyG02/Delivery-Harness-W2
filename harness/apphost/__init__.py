"""apphost: the harness library every built app runs on. Written by the harness author, not by agents.

The agents write only the product's code (app/handlers.py and the modules next to it) against the small API below:

    async def handle(ctx: Ctx) -> dict:        # in app/handlers.py, written by the builder agent
        ...
        return ctx.result("handled", "Refunded $172 under R1, R5")

Ctx gives the delivery, the effective policy values, world calls with idempotency keys and the money guard,
approval tracking across versions, a one-call model "reader" for customer text, and exact date/money helpers.
"""
from harness.apphost.context import Ctx, GuardError
from harness.apphost.money import days_between, in_zone, money
from harness.world import WorldError
from harness.apphost.shapes import lines_field, order_line, order_lines, order_record, record

__all__ = ["Ctx", "GuardError", "WorldError", "days_between", "in_zone", "money", "lines_field", "order_line", "order_lines", "order_record", "record"]
