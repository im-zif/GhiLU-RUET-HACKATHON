"""Turns the desk's spoken English rules into compiled rules with xAI Grok models.

One call per enabled rule, all in parallel, cached by text. Each rule tries the models in
GROK_MODELS in order (a fallback stack): if a model errors, times out, or returns JSON that
fails rules.validate_rule, the next model is tried with the time that is left.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Optional

from .features import BUILTINS, FEATURES
from .rules import RuleShapeError, validate_rule

log = logging.getLogger("nightwatch.compiler")

import time

import httpx

XAI_URL = os.environ.get("XAI_BASE_URL", "https://api.x.ai/v1").rstrip("/") + "/chat/completions"
MODELS = [m.strip() for m in os.environ.get("GROK_MODELS", "grok-4.7,grok-4.6,grok-4.5").split(",") if m.strip()]
TIMEOUT_S = float(os.environ.get("NW_COMPILE_TIMEOUT", "6.5"))  # whole ruleset; the grader allows 8 s
RESERVE_S = float(os.environ.get("NW_FALLBACK_RESERVE", "1.5"))  # time kept back for each later model

EVENT_FIELDS = """\
event.type (event type keyword), event.amount (integer Taka), event.account_id (customer's own account),
event.customer.id, event.customer.segment (STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL),
event.customer.age_band ("18-25","26-35","36-45","46-59","60+"), event.customer.account_age_days,
event.customer.last_active_days (days since last active before tonight), event.customer.avg_monthly_out,
event.customer.home_geo, event.geo (where this event was made), event.device_id, event.rail (NPSB, BEFTN, RTGS, INTERNAL),
event.memo (customer's free text on transfer / MFS cash-out), event.counterparty.account_id (payee account),
event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen (date first paid or null),
event.agent_id (MFS agent), event.card_id, event.merchant.id, event.merchant.category, event.merchant.country,
event.entry_mode (ONLINE, POS), event.biller_category, event.source (salary payer), event.source_country (remittance origin),
event.success (login worked), event.old_device_id, event.new_device_id, event.method (password reset method),
event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict (FRAUD, LEGIT)
Event type keywords: LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT (MFS cash-out),
CARD_TXN (card payment), BILL_PAY (bill payment), SALARY_CREDIT, REMITTANCE_IN (incoming remittance), ANALYST_VERDICT."""

BUILTIN_DESC = """\
account.balance: what the customer could still spend from the account just before this event (integer)
txn.hour: hour on a Dhaka clock when the event happened, 0-23 (integer)
txn.geo_is_home: whether the event's place is exactly the customer's home place (boolean)
txn.amount_pct_of_monthly_avg: floor(amount*100/max(1, average monthly outgoing)) (integer)
counterparty.is_new: whether this is a transfer to a payee the customer has never paid before (boolean)
counterparty.first_seen_days: how many days ago (Dhaka calendar) the customer first paid this payee (integer)
counterparty.confirmed_fraud: analysts have confirmed this payee as a fraudster (boolean)
counterparty.mins_since_beneficiary_add: full minutes since this customer last added this payee as a beneficiary (integer)"""


def _feature_lines() -> str:
    return "\n".join(f"{f.name}: {f.desc}" for f in FEATURES.values())


SYSTEM = f"""You compile a bank risk desk's spoken English fraud rules into an exact JSON rule.

OUTPUT: only one JSON object, no prose, no code fences:
{{"when": <condition>, "then": {{"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": <reason>, "freeze": true|false}}, "stop": true|false}}
condition := {{"fact": <keyword>, "op": <op>, "value": <value>}} | {{"all": [condition,...]}} | {{"any": [condition,...]}} | {{"not": condition}}
reason := ACCOUNT_TAKEOVER ("as an account takeover") | MULE_ACTIVITY ("as mule activity") | SOCIAL_ENGINEERING_SCAM ("as a social engineering scam") | CARD_TESTING ("as card testing") | DORMANT_REACTIVATION ("as a dormant reactivation") | NONE ("with no fraud reason")
decision words: approve it -> APPROVE, hold it (for the analysts) -> HOLD, decline it -> DECLINE.
freeze: true only if the text says "freeze the account". stop: true for "don't check any further rules", false for "keep checking the rest".

OPERATORS (exact mapping of the desk's words):
- eq: "is", "equals", "is equal to"; neq: "is not equal to", "is something other than"
- gte: "X or more", "at least X"; lte: "X or less", "no more than X"; gt: "more than X"; lt: "less than X"
- in: "is one of ..."; not_in: "is none of ..."  (value: JSON array with every element, in order)
- contains_any: "contains any of these, ignoring case: ..." (value: array of strings)
- is_missing: "is missing or null" (value: null)
- "it is not the case that ..." -> {{"not": ...}} over exactly the group it covers.
- "both A and B", "all of these", "three things: ..." -> all ; "either A or B", "any one of these" -> any.
- An empty list said as "one of an empty list of values" -> "in" with []; "all of an empty list of conditions" -> {{"all": []}}; "any of an empty list" -> {{"any": []}}.

VALUES: numbers exactly as written (integers, may be negative). Quoted text values exactly as quoted (keep case, spacing, Bangla).
Booleans true/false, null is null. If the text names a different type ("the number 1", "the string \\"7000\\""), use that JSON type exactly
(the number 1 -> 1, the string "7000" -> "7000") even if it can never match. Enum values said in plain words map to the exact enum:
"sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+";
"a transfer" / "it's a card payment" -> event.type eq "TRANSFER" / "CARD_TXN" (but "a transfer to a payee they have never paid before" -> counterparty.is_new eq true).

FACT KEYWORDS - use exactly one keyword per phrase; match every detail (window minutes, same account vs same customer vs same card/device/payee,
whether the current event counts, which event types):
EVENT FIELDS:
{EVENT_FIELDS}
BUILT-IN FACTS:
{BUILTIN_DESC}
FEATURES:
{_feature_lines()}

IMPORTANT: If the text mentions something that no keyword above defines exactly (for example a risk score, or a count over a window not listed such as
45 minutes for outgoing payments), still write the leaf but use a fact name starting with "undefined." (e.g. "undefined.risk_score") - it will read as missing.
Never substitute a nearby window or a similar feature. Translate the text literally even if it looks like a mistake; add nothing.

EXAMPLE 1 text: "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules."
OUTPUT: {{"when": {{"all": [{{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}, {{"fact": "counterparty.is_new", "op": "eq", "value": true}}, {{"any": [{{"fact": "event.amount", "op": "gte", "value": 50000}}, {{"fact": "f.out_count_10m", "op": "gte", "value": 1}}]}}]}}, "then": {{"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true}}, "stop": true}}

EXAMPLE 2 text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
OUTPUT: {{"when": {{"all": [{{"fact": "f.failed_logins_45m", "op": "gte", "value": 2}}, {{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}]}}, "then": {{"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false}}, "stop": false}}
"""

_cache: dict[str, dict] = {}
_http: Optional[httpx.AsyncClient] = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(limits=httpx.Limits(max_connections=50))
    return _http


def _extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("no JSON in model output")
    return json.loads(text[start:end + 1])


async def _ask(model: str, text: str, timeout: float) -> dict:
    key = os.environ.get("XAI_API_KEY")
    if not key:
        raise RuntimeError("XAI_API_KEY is not set")
    r = await _client().post(
        XAI_URL,
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": model,
            "temperature": 0,
            "max_tokens": 4000,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"Rule text:\n{text}"},
            ],
        },
        timeout=timeout,
    )
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    if isinstance(content, list):  # some APIs return content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return _extract_json(content)


# Hook for tests: a function text -> body dict used instead of the models.
override: Optional[callable] = None


async def compile_rule(meta: dict, deadline: float) -> dict:
    text = meta["text"]
    if override is not None:
        return validate_rule(meta, override(text))
    if text in _cache:
        return validate_rule(meta, _cache[text])
    last: Exception = RuntimeError("no models configured")
    for i, model in enumerate(MODELS):
        left = deadline - time.monotonic()
        later = len(MODELS) - i - 1
        budget = left - RESERVE_S * later if later else left
        if budget < 0.5:
            budget = left if left > 0.5 else 0
        if budget <= 0:
            break
        try:
            body = await _ask(model, text, budget)
            compiled = validate_rule(meta, body)
            _cache[text] = body
            return compiled
        except Exception as e:  # noqa: BLE001 - any failure moves to the next model
            log.warning("rule %s: %s failed (%s: %s), trying next model",
                        meta.get("id"), model, type(e).__name__, str(e)[:200])
            last = e
    raise last


async def compile_ruleset(rs: dict) -> list[dict]:
    """Returns compiled enabled rules sorted by (priority, id). Raises on failure."""
    enabled = [r for r in rs.get("rules", []) if r.get("enabled", True)]
    deadline = time.monotonic() + TIMEOUT_S
    compiled = await asyncio.wait_for(
        asyncio.gather(*(compile_rule(r, deadline) for r in enabled)), timeout=TIMEOUT_S + 0.5
    )
    compiled.sort(key=lambda r: (r["priority"], r["id"]))
    return compiled
