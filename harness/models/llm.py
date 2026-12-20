"""Model client for OpenAI-compatible chat APIs (OpenRouter, or the Sim Hours model service).

- One switch, HARNESS_MODEL_PROFILE, picks who answers: free (default), paid (OpenRouter's paid versions) or
  claude (Anthropic's API). The last two refuse to start without a money cap (HARNESS_PAID_CAP_USD).
- Free-only guard: in the free profile only model ids ending in ':free' are allowed.
- Fallback chain: on 429, 413, 5xx, timeouts or a bad body, the model is cooled down and the next one is tried.
- Backoff: when every model is cooling down, wait (honouring Retry-After / X-RateLimit-Reset) within the deadline.
- A shared request gate keeps us under the free tier's requests-per-minute limit.
- Every attempt, failed or not, is written to ledger/llm-calls.jsonl with tokens, actual cost and reference cost.
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from harness.core import config, records
from harness.models import claude

OPENROUTER_BASE = "https://openrouter.ai/api/v1"

# Order matters: first is tried first. Checked live on 2026-12-14 (see private/research-notes.md).
DEFAULT_FREE_CHAIN = [
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "z-ai/glm-5.3:free",
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3.5-super-vl:free",
]   # 18 Dec: both gemma models left out (0 of 23 calls answered since the 17th; refused in the evening probe)


class LLMError(Exception):
    pass


class BudgetStop(LLMError):
    """Spending refused (402) or kill switch: stop making model calls."""


@dataclass
class Endpoint:
    name: str
    base_url: str
    api_key: str
    free_only: bool
    rpm: int


@dataclass
class Result:
    message: dict[str, Any]
    model: str
    provider: str | None
    usage: dict[str, Any]
    cost_actual: float
    cost_reference: float
    latency_s: float
    attempts: int
    call_id: str
    finish_reason: str | None = None   # "length" means the reply was cut off at max_tokens

    @property
    def text(self) -> str:
        return self.message.get("content") or ""

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        return self.message.get("tool_calls") or []


class SharedGate:
    """One-minute request window shared by every process of the harness (the harness itself and each app
    version), kept in a small sqlite file, because the provider's per-minute limit is per account.

    Two lanes: "live" (deliveries: the app's reader and the generic runtime) may use the whole window;
    "build" (everything else) may use at most `build_rpm`, so live traffic always has room.
    """

    def __init__(self, name: str, rpm: int, build_rpm: int, path: Path | None = None):
        self.name, self.rpm, self.build_rpm = name, rpm, min(build_rpm, rpm)
        self.path = path or (config.DATA / "rate" / "window.sqlite3")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _try(self, lane: str) -> float:
        """Take a slot now (returns 0) or return how long to wait. A busy window file means: wait a moment and try
        again (try 5: 22 deliveries crashed with "database is locked" here while 300 tickets waited for slots)."""
        try:
            return self._try_once(lane)
        except sqlite3.OperationalError:
            return 0.5

    def _try_once(self, lane: str) -> float:
        now = time.time()
        con = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS sent (endpoint TEXT, lane TEXT, ts REAL)")
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM sent WHERE ts < ?", (now - 60,))
            rows = con.execute("SELECT lane, ts FROM sent WHERE endpoint=? ORDER BY ts", (self.name,)).fetchall()
            total = len(rows)
            build = sum(1 for r in rows if r[0] == "build")
            limit_ok = total < self.rpm and (lane == "live" or build < self.build_rpm)
            if limit_ok:
                con.execute("INSERT INTO sent VALUES (?,?,?)", (self.name, lane, now))
                con.execute("COMMIT")
                return 0.0
            con.execute("COMMIT")
            oldest = rows[0][1] if total >= self.rpm else next((r[1] for r in rows if r[0] == "build"), now)
            return max(0.2, 60 - (now - oldest) + 0.05)
        finally:
            con.close()

    async def acquire(self, deadline: float, lane: str = "build") -> bool:
        while True:
            wait = await asyncio.to_thread(self._try, lane)
            if wait == 0.0:
                return True
            if time.monotonic() + wait > deadline:
                return False
            await asyncio.sleep(min(wait, 5))


def lane_for(purpose: str) -> str:
    """live: the app's work on deliveries (reader, generic runtime); build: everything else. The gate and the
    builder's trials run the app's reader too, but for building: they set HARNESS_LANE=build."""
    if config.env("HARNESS_LANE") in ("build", "live"):
        return config.env("HARNESS_LANE")
    return "live" if purpose.startswith(("app.", "runtime.")) else "build"


_cooldown: dict[str, float] = {}   # model -> monotonic time it may be used again
_gates: dict[str, SharedGate] = {}
_prices: dict[str, tuple[float, float]] | None = None
_killed = False
_attempts_this_process = 0
# Hard cap on model requests per UTC day, shared by every process of this harness (the harness itself and each
# app version it starts: they share HARNESS_DATA). Protects the 1,000/day free quota from loops. Before 15 Dec
# it counted per process, so each app process could spend its own cap on top of the harness's.
REQUEST_CAP = int(config.env("HARNESS_REQUEST_CAP", "400"))
SLOW_FAILURE_S = 60.0
# The limits below were set for the free models (about 20 requests a minute, saturated providers). With paid models
# they starved the shift: Larkspur try 5 (19 Dec) sent exactly 18 requests a minute and 114 tickets ended "model
# unavailable" waiting for a slot. Paid models get their own defaults; the free profile keeps the old ones.
def _paid_profile() -> bool:
    return (config.env("HARNESS_MODEL_PROFILE") or "free").strip().lower() == "paid"


def _default(free: str, paid: str) -> str:
    return paid if _paid_profile() else free


UPSTREAM_COOLDOWN_S = float(config.env("HARNESS_UPSTREAM_COOLDOWN_S", _default("300", "60")))
SLOW_FAILURE_COOLDOWN_S = float(config.env("HARNESS_SLOW_FAILURE_COOLDOWN_S", _default("600", "120")))
# Reasoning models may spend the whole token budget thinking (rehearsal 4: the mold reply used 8000 of 8000
# tokens on reasoning and had no answer). OpenRouter's "reasoning.max_tokens" caps the thinking; the rest of
# max_tokens is left for the answer. Share of max_tokens thinking may use:
REASONING_SHARE = float(config.env("HARNESS_REASONING_SHARE", "0.5"))


def _counter_path() -> Path:
    return config.DATA / "rate" / "requests.sqlite3"


# Requests kept for live work (deliveries and the change order's shift) out of the day's cap: building stops
# before it can starve the graded shift. Builds may use at most REQUEST_CAP - LIVE_RESERVE.
LIVE_RESERVE = int(config.env("HARNESS_LIVE_RESERVE", "300"))


def take_request(cap: int | None = None, path: Path | None = None, lane: str = "live",
                 reserve: int | None = None) -> int | None:
    """Count one model request against today's shared cap. Returns today's count, or None when the cap is
    used: the whole cap for live work, the cap minus the live reserve for building."""
    cap = REQUEST_CAP if cap is None else cap
    reserve = LIVE_RESERVE if reserve is None else reserve
    path = path or _counter_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    con = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS requests (day TEXT PRIMARY KEY, n INTEGER)")
        con.execute("CREATE TABLE IF NOT EXISTS lanes (day TEXT, lane TEXT, n INTEGER, PRIMARY KEY (day, lane))")
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT n FROM requests WHERE day=?", (day,)).fetchone()
        n = row[0] if row else 0
        limit = cap if lane == "live" else max(0, cap - reserve)
        if n >= limit:
            con.execute("COMMIT")
            return None
        con.execute("INSERT INTO requests VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET n = n + 1", (day, n + 1))
        con.execute("INSERT INTO lanes VALUES (?, ?, 1) ON CONFLICT(day, lane) DO UPDATE SET n = n + 1", (day, lane))
        con.execute("COMMIT")
        return n + 1
    finally:
        con.close()


def requests_today(path: Path | None = None) -> int:
    path = path or _counter_path()
    if not path.exists():
        return 0
    con = sqlite3.connect(path, timeout=30)
    try:
        row = con.execute("SELECT n FROM requests WHERE day=?", (time.strftime("%Y-%m-%d", time.gmtime()),)).fetchone()
        return row[0] if row else 0
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def kill(reason: str = "manual") -> None:
    """Kill switch: refuse all further model calls in this process."""
    global _killed
    _killed = True
    records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "kill_switch", "reason": reason})


def profile() -> str:
    """free | paid | claude. An unknown name stops here instead of quietly spending or quietly running free."""
    p = (config.env("HARNESS_MODEL_PROFILE") or "free").strip().lower()
    if p not in ("free", "paid", "claude"):
        raise LLMError(f"HARNESS_MODEL_PROFILE={p!r} is not free, paid or claude")
    return p


def default_endpoint() -> Endpoint:
    # Inside the Sim Hours sandbox the model service is given by env vars.
    if config.env("SIMHOURS_MODEL_OPENAI_BASE_URL") and config.env("SIMHOURS_MODEL_API_KEY"):
        return Endpoint("simhours", config.env("SIMHOURS_MODEL_OPENAI_BASE_URL").rstrip("/"),
                        config.env("SIMHOURS_MODEL_API_KEY"), free_only=False,
                        rpm=int(config.env("HARNESS_RPM", "60")))
    if profile() == "claude":
        return Endpoint("anthropic", config.env("HARNESS_ANTHROPIC_BASE_URL") or "https://api.anthropic.com",
                        config.env("ANTHROPIC_API_KEY"), free_only=False, rpm=int(config.env("HARNESS_RPM", "40")))
    return Endpoint("openrouter", OPENROUTER_BASE, config.env("OPENROUTER_API_KEY"),
                    free_only=config.env("HARNESS_FREE_ONLY", "1") == "1",
                    rpm=int(config.env("HARNESS_RPM", _default("18", "200"))))


def chain() -> list[str]:
    raw = config.env("HARNESS_MODELS")
    return [m.strip() for m in raw.split(",") if m.strip()] if raw else list(DEFAULT_FREE_CHAIN)


def reference_prices() -> dict[str, tuple[float, float]]:
    """Paid-variant prices (USD per token, in/out) from OpenRouter's public model list, cached with its date."""
    global _prices
    if _prices is not None:
        return _prices
    cache = config.DATA / "prices.json"
    data: dict[str, Any] | None = None
    if cache.exists() and time.time() - cache.stat().st_mtime < 24 * 3600:
        data = json.loads(cache.read_text())
    else:
        try:
            r = httpx.get(f"{OPENROUTER_BASE}/models", timeout=60)
            r.raise_for_status()
            data = {"fetched_at": records.now_iso(),
                    "prices": {m["id"]: [float(m["pricing"]["prompt"]), float(m["pricing"]["completion"])]
                               for m in r.json()["data"] if m.get("pricing")}}
            cache.write_text(json.dumps(data))
        except Exception:  # offline: fall back to an older cache if any
            if cache.exists():
                data = json.loads(cache.read_text())
    _prices = {k: (v[0], v[1]) for k, v in (data or {}).get("prices", {}).items()}
    return _prices


def reference_cost(model: str, usage: dict[str, Any]) -> float:
    if claude.is_claude(model):
        return float(usage.get("cost") or 0.0)   # already the list price
    paid = model.removesuffix(":free").lstrip("~")
    p = reference_prices().get(paid)
    if not p:
        return 0.0
    return round(usage.get("prompt_tokens", 0) * p[0] + usage.get("completion_tokens", 0) * p[1], 8)


# Paid fallback (16 Dec, the user's own $1.50 of OpenRouter credit): when OpenRouter says the day's free requests
# are used up, every process of this harness switches to the same models' paid versions, and stops when the money
# spent reaches HARNESS_PAID_FALLBACK_USD. 0 (the default) keeps the free-only rule. Shared through HARNESS_DATA.
PAID_FALLBACK_USD = float(config.env("HARNESS_PAID_CAP_USD") or config.env("HARNESS_PAID_FALLBACK_USD", "0"))
FREE_DAY_LIMIT = re.compile(r"free-models-per-day|free model.{0,20}(daily|per day)", re.I)


def _paid_file() -> Path:
    return config.DATA / "rate" / "paid.sqlite3"


# HARNESS_PAID_FROM_START=1: paid versions from the first call (no free per-minute limit, no switch moment);
# still within HARNESS_PAID_FALLBACK_USD. The user chose this for Halden attempt 2 (16 Dec).
PAID_FROM_START = config.env("HARNESS_PAID_FROM_START", "0") == "1" or \
    config.env("HARNESS_MODEL_PROFILE").strip().lower() == "paid"
# A reply cut off while the model was still thinking holds no answer. The paid versions ignore the thinking cap the
# free ones obey: on 16 Dec both tries to plan Halden's change order used 3000 of 3000 tokens on thinking, the plan
# came back empty, and the new $150 approval limit never reached the guard. Such a reply is asked again with more room.
CUT_OFF_GROWTH, CUT_OFF_MAX = 3, 32000


def paid_mode() -> bool:
    if PAID_FALLBACK_USD <= 0:
        return False
    if PAID_FROM_START:
        return True
    try:
        con = sqlite3.connect(_paid_file(), timeout=30, isolation_level=None)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS paid (day TEXT PRIMARY KEY, on_since TEXT, spent REAL)")
            row = con.execute("SELECT on_since FROM paid WHERE day=?", (time.strftime("%Y-%m-%d", time.gmtime()),)
                              ).fetchone()
            return bool(row and row[0])
        finally:
            con.close()
    except sqlite3.Error:
        return False


def _paid_update(on: bool = False, add: float = 0.0) -> float:
    """Turn paid mode on and/or add spend; returns today's paid spend."""
    _paid_file().parent.mkdir(parents=True, exist_ok=True)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    con = sqlite3.connect(_paid_file(), timeout=30, isolation_level=None)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS paid (day TEXT PRIMARY KEY, on_since TEXT, spent REAL)")
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT OR IGNORE INTO paid VALUES (?, NULL, 0)", (day,))
        if on:
            con.execute("UPDATE paid SET on_since=COALESCE(on_since, ?) WHERE day=?", (records.now_iso(), day))
        if add:
            con.execute("UPDATE paid SET spent=spent+? WHERE day=?", (add, day))
        spent = con.execute("SELECT spent FROM paid WHERE day=?", (day,)).fetchone()[0]
        con.execute("COMMIT")
        return float(spent or 0.0)
    finally:
        con.close()


def _key_for(ep: Endpoint, paid: bool) -> str:
    """Paid OpenRouter calls go out with OPENROUTER_PAID_API_KEY when it is set (10 Academy's $3/week key, 18 Dec), so
    the old key keeps its free daily allowance for free calls. Without it, every call uses the endpoint's own key."""
    if paid and ep.name == "openrouter":
        if paid_key_spent():   # the paid key ran out (402, or 403 "key limit"): the user's own key carries on
            return ep.api_key
        return config.env("OPENROUTER_PAID_API_KEY") or ep.api_key
    return ep.api_key


_paid_key_spent = False   # set when OPENROUTER_PAID_API_KEY answers 402 (19 Dec: that key cannot be topped up)


def _spent_file() -> Path:
    return config.DATA / "rate" / "paid-key-spent"


def paid_key_spent() -> bool:
    """The paid key ran out, as seen by this process or any other (a shared file). Larkspur try 6: the harness
    switched at 00:02, but each ticket app is its own process; version 1.1.0 started at 00:17 on the spent key and
    1,224 calls failed with 403 "Key limit exceeded (weekly)"."""
    return _paid_key_spent or _spent_file().exists()


def _mark_paid_key_spent() -> None:
    globals()["_paid_key_spent"] = True
    try:
        _spent_file().parent.mkdir(parents=True, exist_ok=True)
        _spent_file().write_text(records.now_iso())
    except OSError:
        pass


def _key_limit(status: int, text: str) -> bool:
    """402 (no credit) or 403 "Key limit exceeded": the paid key itself is spent."""
    return status == 402 or (status == 403 and "limit" in (text or "").lower())


def paid_models(models: list[str]) -> list[str]:
    out: list[str] = []
    for m in models:
        p = m.removesuffix(":free")
        if p not in out:
            out.append(p)
    return out


def _retry_after(resp: httpx.Response) -> float:
    ra = resp.headers.get("retry-after")
    if ra:
        try:
            return max(1.0, float(ra))
        except ValueError:
            pass
    reset = resp.headers.get("x-ratelimit-reset")
    if reset:
        try:
            r = float(reset)
            r = r / 1000 if r > 1e11 else r  # ms epoch or s epoch
            return min(120.0, max(1.0, r - time.time()))
        except ValueError:
            pass
    return 20.0


async def chat(messages: list[dict[str, Any]], *, purpose: str, product: str | None = None,
               stage: str | None = None, tools: list[dict[str, Any]] | None = None,
               tool_choice: Any = None, max_tokens: int = 2000, temperature: float = 0.0,
               timeout_s: float = 90.0, models: list[str] | None = None,
               endpoint: Endpoint | None = None, json_mode: bool = False,
               reasoning_tokens: int | None = None) -> Result:
    if _killed or (config.DATA / "KILL").exists():   # kill switch: touch <HARNESS_DATA>/KILL
        raise BudgetStop("kill switch is on")
    ep = endpoint or default_endpoint()
    if not ep.api_key:
        raise LLMError(f"no API key for endpoint {ep.name}")
    models = models or chain()
    if ep.name in ("openrouter", "anthropic") and profile() != "free" and PAID_FALLBACK_USD <= 0:
        raise BudgetStop(f"the {profile()} profile needs a money cap: set HARNESS_PAID_CAP_USD")
    paid = ep.name == "anthropic" or (ep.name == "openrouter" and paid_mode())
    if paid:
        if _paid_update() >= PAID_FALLBACK_USD:
            raise BudgetStop(f"paid fallback budget used (${PAID_FALLBACK_USD:.2f})")
        models = paid_models(models)
    if ep.name == "anthropic" and not all(claude.is_claude(m) for m in models):
        raise LLMError(f"the claude profile got models it cannot call: {models}")
    if ep.free_only and not paid:
        bad = [m for m in models if not m.endswith(":free")]
        if bad:
            raise LLMError(f"free-only guard refused paid models: {bad}")
    gate = _gates.setdefault(ep.name, SharedGate(ep.name, ep.rpm, int(config.env("HARNESS_BUILD_RPM", _default("12", "40")))))
    lane = lane_for(purpose)
    deadline = time.monotonic() + timeout_s
    call_id = uuid.uuid4().hex[:12]
    attempts = 0
    last_err = "no attempt"
    body_base: dict[str, Any] = {"messages": messages, "max_tokens": max_tokens, "temperature": temperature}
    if tools:
        body_base["tools"] = tools
        if tool_choice is not None:
            body_base["tool_choice"] = tool_choice
    if json_mode:
        body_base["response_format"] = {"type": "json_object"}
    if paid:
        body_base["usage"] = {"include": True}   # OpenRouter then reports the cost of each call
    if reasoning_tokens:   # a stage's own cap (the builder's steps are small tool calls: 3000)
        body_base["reasoning"] = {"max_tokens": reasoning_tokens}
    elif REASONING_SHARE > 0 and max_tokens >= 1000:
        body_base["reasoning"] = {"max_tokens": max(256, int(max_tokens * REASONING_SHARE))}

    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=15)) as client:
        while time.monotonic() < deadline:
            ready = [m for m in models if _cooldown.get(m, 0) <= time.monotonic()]
            if not ready:
                wait = min(_cooldown.get(m, 0) for m in models) - time.monotonic()
                if time.monotonic() + wait >= deadline:
                    break
                await asyncio.sleep(max(0.2, wait))
                continue
            for model in ready:
                remaining = deadline - time.monotonic()
                if remaining <= 1:
                    break
                global _attempts_this_process
                if not await gate.acquire(deadline, lane):
                    last_err = "local rate gate: no slot before deadline"
                    break
                if take_request(lane=lane) is None:   # counted only when a request is really about to be sent
                    records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "request_cap_reached",
                                                           "cap": REQUEST_CAP, "lane": lane, "purpose": purpose,
                                                           "live_reserve": LIVE_RESERVE})
                    raise BudgetStop(f"request cap reached for {lane} work ({REQUEST_CAP} today, "
                                     f"{LIVE_RESERVE} kept for live deliveries)")
                _attempts_this_process += 1
                attempts += 1
                t0 = time.monotonic()
                status: int | str = "error"
                outcome = "error"
                usage: dict[str, Any] = {}
                provider = None
                finish: str | None = None
                try:
                    if ep.name == "anthropic":
                        resp: Any = await claude.send(ep.api_key, ep.base_url, body_base, model, max(1.0, remaining))
                    else:
                        resp = await client.post(
                            f"{ep.base_url}/chat/completions",
                            headers={"Authorization": f"Bearer {_key_for(ep, paid)}",
                                     "Content-Type": "application/json",
                                     "X-Title": config.NAME},
                            json={**body_base, "model": model}, timeout=max(1.0, remaining))
                    status = resp.status_code
                    if resp.status_code == 200:
                        data = resp.json()
                        if data.get("error") or not data.get("choices"):
                            last_err = f"{model}: error in body: {str(data.get('error'))[:200]}"
                            _cooldown[model] = time.monotonic() + 10
                        else:
                            msg = data["choices"][0]["message"]
                            finish = data["choices"][0].get("finish_reason")
                            usage = data.get("usage") or {}
                            provider = data.get("provider")
                            if paid:   # count the money of every answer, kept or not: reported cost, else list price
                                _paid_update(add=float(usage.get("cost") or 0.0) or reference_cost(model, usage))
                            if finish == "length" and not (msg.get("content") or "").strip() and \
                                    not msg.get("tool_calls") and body_base["max_tokens"] < CUT_OFF_MAX:
                                last_err = f"{model}: cut off at {body_base['max_tokens']} tokens while thinking"
                                outcome = "cut_off"
                                body_base["max_tokens"] = min(CUT_OFF_MAX, body_base["max_tokens"] * CUT_OFF_GROWTH)
                                break   # logged below; asked again at once, the first model first
                            if tools and tool_choice not in (None, "auto", "none") and not msg.get("tool_calls"):
                                last_err = f"{model}: no tool call when one was required"
                                outcome = "no_tool_call"
                                _cooldown[model] = time.monotonic() + 5
                            else:
                                outcome = "ok"
                                res = Result(msg, model, provider, usage, float(usage.get("cost") or 0.0),
                                             reference_cost(model, usage), time.monotonic() - t0, attempts, call_id,
                                             finish)
                                return res
                    elif _key_limit(resp.status_code, resp.text) and paid and ep.name == "openrouter" and \
                            not paid_key_spent() and config.env("OPENROUTER_PAID_API_KEY") and \
                            config.env("OPENROUTER_PAID_API_KEY") != ep.api_key:
                        # the paid key is out of credit: the same call again on the user's own key
                        _mark_paid_key_spent()
                        outcome = "paid_key_spent"
                        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "paid_key_spent",
                                                               "purpose": purpose, "detail": resp.text[:200]})
                        last_err = f"{model}: paid key out of credit; switched to the user's own key"
                        break   # the logging below still runs; the loop then starts over on the other key
                    elif resp.status_code == 402:
                        outcome = "budget"
                        raise BudgetStop(f"402 from {ep.name}: {resp.text[:200]}")
                    elif resp.status_code == 429 and not paid and PAID_FALLBACK_USD > 0 and \
                            ep.name == "openrouter" and FREE_DAY_LIMIT.search(resp.text):
                        # the day's free requests are used up: switch every process to the paid versions
                        outcome = "free_day_limit"
                        _paid_update(on=True)
                        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "paid_fallback_on",
                                                               "cap_usd": PAID_FALLBACK_USD, "purpose": purpose})
                        paid, models = True, paid_models(models)
                        body_base["usage"] = {"include": True}
                        last_err = f"{model}: free daily limit; switched to paid"
                        break   # the logging below still runs; the loop then starts over with the paid models
                    elif resp.status_code == 429:
                        outcome = "rate_limited"
                        wait = _retry_after(resp)
                        if "upstream" in resp.text.lower():
                            # the free provider itself is saturated (rehearsal 4: GLM answered this 17 times in
                            # 9 minutes, each one a counted request): leave it alone for a while
                            wait = max(wait, UPSTREAM_COOLDOWN_S)
                        _cooldown[model] = time.monotonic() + wait
                        last_err = f"{model}: 429 {resp.text[:160]}"
                    elif resp.status_code == 413:
                        outcome = "too_large"
                        _cooldown[model] = time.monotonic() + 5
                        last_err = f"{model}: 413"
                    else:
                        outcome = f"http_{resp.status_code}"
                        _cooldown[model] = time.monotonic() + (15 if resp.status_code >= 500 else 60)
                        last_err = f"{model}: {resp.status_code} {resp.text[:160]}"
                except (httpx.TimeoutException, httpx.TransportError) as e:
                    outcome = "timeout" if isinstance(e, httpx.TimeoutException) else "network"
                    _cooldown[model] = time.monotonic() + 10
                    last_err = f"{model}: {type(e).__name__}"
                except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
                    # a 200 that is not JSON, or JSON without a message: this model failed, the next one is tried
                    outcome = "bad_reply"
                    _cooldown[model] = time.monotonic() + 10
                    last_err = f"{model}: unreadable reply ({type(e).__name__}: {e})"[:300]
                finally:
                    if outcome != "ok" and time.monotonic() - t0 > SLOW_FAILURE_S:
                        # rehearsal 4: nemotron-ultra failed twice after ~300 s each; a 10 s cooldown sent the
                        # next call straight back to it. A slow failure now benches the model for a while.
                        _cooldown[model] = max(_cooldown.get(model, 0), time.monotonic() + SLOW_FAILURE_COOLDOWN_S)
                    records.append("ledger/llm-calls.jsonl", {
                        "at": records.now_iso(), "call_id": call_id, "attempt": attempts, "endpoint": ep.name,
                        "model": model, "provider": provider, "purpose": purpose, "product": product,
                        "stage": stage, "status": status, "outcome": outcome,
                        "prompt_tokens": usage.get("prompt_tokens", 0),
                        "completion_tokens": usage.get("completion_tokens", 0),
                        "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                        "finish_reason": finish,
                        "error": None if outcome == "ok" else last_err[:300],
                        "cost_actual_usd": float(usage.get("cost") or 0.0),
                        "cost_reference_usd": reference_cost(model, usage) if usage else 0.0,
                        "latency_s": round(time.monotonic() - t0, 3)})
    raise LLMError(f"all models failed within {timeout_s:.0f}s after {attempts} attempts; last: {last_err}")


def parse_json(text: str) -> Any:
    """Parse JSON from a model reply that may wrap it in prose or ``` fences."""
    t = text.strip()
    if "```" in t:
        seg = t.split("```")[1]
        t = seg.split("\n", 1)[1] if seg.lstrip().lower().startswith(("json", "yaml")) else seg
    start = min([i for i in (t.find("{"), t.find("[")) if i >= 0], default=0)
    end = max(t.rfind("}"), t.rfind("]"))
    try:
        return json.loads(t[start:end + 1])
    except json.JSONDecodeError as e:
        if "Extra data" in str(e):
            return json.JSONDecoder().raw_decode(t, start)[0]   # a complete object followed by stray text
        fixed = _arithmetic_to_numbers(t[start:end + 1])
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            repaired = _repair_brackets(fixed)
            if repaired is None:
                raise e from None
            return repaired


def _repair_brackets(text: str, max_edits: int = 8, window: int = 60) -> Any:
    """Free models misplace a closing bracket in deeply nested JSON (rehearsal 4: 8 examiner replies broke as
    `...}]}]}]}, "steps"`). At each parse error, try deleting one closing bracket just before the error or
    inserting one at it, keep the edit that lets parsing get furthest, and repeat. None if that never works.
    Repaired checks still go through every format and shape check, so a wrong repair is rejected there."""
    def attempt(t: str) -> tuple[Any, int]:
        try:
            return json.loads(t), -1
        except json.JSONDecodeError as err:
            return None, err.pos
    cur = text
    for _ in range(max_edits):
        val, pos = attempt(cur)
        if pos < 0:
            return val
        best: tuple[int, str] | None = None
        cands = [cur[:i] + cur[i + 1:] for i in range(max(0, pos - window), min(pos + 1, len(cur))) if cur[i] in "}]"]
        cands += [cur[:pos] + c + cur[pos:] for c in "}]"]
        for c in cands:
            v, p2 = attempt(c)
            if p2 < 0:
                return v
            if p2 > pos and (best is None or p2 > best[0]):
                best = (p2, c)
        if best is None:
            return None
        cur = best[1]
    return None


# a value that is plain arithmetic, e.g. "amount": 12000 * 6000 / 14000 - 800 (not JSON)
_ARITH = re.compile(r"(?<=[:\[,])(\s*)(\(?\s*-?\d+(?:\.\d+)?(?:\s*[-+*/]\s*\(?\s*-?\d+(?:\.\d+)?\s*\)?)+\s*\)?)"
                    r"(?=\s*[,}\]])")


def _arithmetic_to_numbers(text: str) -> str:
    """Models sometimes write a formula where JSON needs a number (rehearsal 4: rule R12's kit price,
    "12000 * 6000 / 14000"). Only digits, + - * / and brackets are evaluated; anything else is left alone."""
    def ev(m: re.Match[str]) -> str:
        expr = m.group(2)
        if not re.fullmatch(r"[\d\s.+\-*/()]+", expr) or not re.search(r"\d\s*[-+*/]", expr):
            return m.group(0)
        try:
            v = eval(expr, {"__builtins__": {}}, {})   # noqa: S307 (digits and operators only, checked above)
        except Exception:
            return m.group(0)
        return m.group(1) + (str(int(v)) if float(v).is_integer() else str(round(v, 6)))
    return _ARITH.sub(ev, text)
