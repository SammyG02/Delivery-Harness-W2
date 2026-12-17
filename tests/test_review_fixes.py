"""17 Dec: the 18 findings of the code review. One test per finding; each failed before its fix."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from test_build_path import _built_app_live
from test_bug_sweep import SCHEMAS, app, script, ticket  # noqa: F401 (app is a fixture)

from harness.apphost import change_rules
from harness.apphost.context import Ctx
from harness.apphost.replay import ReplayWorld
from harness.apphost.state import State
from harness.apphost.testing import make_ctx
from harness.core import config, records
from harness.world import WorldError

POST = {"teamchat_post": {"properties": {"channel": {}, "text": {}, "idempotency_key": {}}}}
POST_RULE = {"id": "chg-0", "order_id": "chg", "when_tool": "payments_refund", "then_tool": "teamchat_post",
             "then_args": {"channel": "approvals", "text": "Refund of {amount}"}}


@pytest.mark.parametrize("text,limit", [
    ("The approval limit was $250 and is now $150.", 150),
    ("The approval limit of $250 is now $150", 150),
    ("The approval limit (currently $250) becomes $150", 150),
    ("The approval limit drops from $250, and goes to $150", 150),
    ("The approval limit is $150, not $250.", 150),
    ("The approval limit is now $150 (was $250).", 150),
    ("Approval limit: $250 -> $150", 150),
    ("The approval limit for refunds and credits drops to $150.", 150),
    ("The approval limit drops to $150 and a $10 label fee applies.", 150),
    ("The approval limit drops to $150 and store credit is capped at $20.", 150),
    ("We raise the approval limit from $150 to $300.", 300),
    ("Approval limit $250 / $150 from Monday.", 150),             # unclear: the lower one is the safe one
    ("The approval limit goes down by $100.", None)])
def test_the_new_limit_is_found_in_more_wordings(text, limit):
    assert change_rules.stated_approval_limit(text) == limit
