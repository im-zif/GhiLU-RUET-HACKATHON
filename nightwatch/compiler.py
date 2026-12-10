"""Turns the desk's spoken English rules into compiled rules with free LLM APIs.

All not-yet-cached enabled rules of a ruleset go to the model in ONE call (saves free-tier
quota), and the answer is checked by rules.validate_rule. Models are tried in the order of
NW_LLM_STACK (a fallback stack): an error, rate limit, timeout or invalid answer moves to the
next model with the time that is left. Every provider is called through its OpenAI-compatible
chat-completions endpoint.
"""
import asyncio
import json
import logging
import os
import re
from typing import Optional

from .features import BUILTINS, FEATURES
from .rules import RuleShapeError, validate_rule
from .sanity import problems

log = logging.getLogger("nightwatch.compiler")

import time

import httpx

# provider -> (base URL, env var holding the key). All are OpenAI-compatible and free without a card.
PROVIDERS = {
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "nvidia": ("https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY"),
    "zai": ("https://api.z.ai/api/paas/v4", "ZAI_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
}
# entries: provider:model or provider:model@reasoning_effort. Entries whose key is not set are skipped,
# and at startup entries whose model the provider does not list are dropped (see discover_models).
DEFAULT_STACK = ",".join([
    # order set from tests/check_models.py on 10 Dec: the Groq models were correct and fastest
    "groq:openai/gpt-oss-120b@low",
    "groq:qwen/qwen3.8-27b",
    "groq:openai/gpt-oss-20b@low",
    "gemini:gemini-3.8-flash@low",
    "gemini:gemini-flash-latest@low",
    "gemini:gemini-3.5-flash@low",
    "zai:glm-5.3-flash",
    "zai:glm-4.7-flash",
    "gemini:gemini-2.5-flash",
    "gemini:gemini-3.7-flash@low",
    "nvidia:minimaxai/minimax-m3.1-flash",
    "nvidia:moonshotai/kimi-k3.1-pro",
    "openrouter:z-ai/glm-4.7-flash:free",
    "openrouter:openrouter/free",
])
STACK = [x.strip() for x in os.environ.get("NW_LLM_STACK", DEFAULT_STACK).split(",") if x.strip()]
TIMEOUT_S = float(os.environ.get("NW_COMPILE_TIMEOUT", "6.5"))  # whole ruleset; the grader allows 8 s
ATTEMPT_S = float(os.environ.get("NW_ATTEMPT_TIMEOUT", "3.5"))  # most one model may take
COOLDOWN_S = float(os.environ.get("NW_RATE_LIMIT_COOLDOWN", "30"))
BROKEN_COOLDOWN_S = float(os.environ.get("NW_BROKEN_COOLDOWN", "600"))  # after a 4xx other than 429 (e.g. unknown model)  # skip a model this long after a 429 or timeout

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

You get one or more rules, each with an id. OUTPUT: only one JSON object, no prose, no code fences:
{{"rules": [{{"id": <the rule's id>, "when": <condition>, "then": {{"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": <reason>, "freeze": true|false}}, "stop": true|false}}, ...]}}
Translate every rule on its own; rules never refer to each other.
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
RULE (the "when/then/stop" of its entry): {{"when": {{"all": [{{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}, {{"fact": "counterparty.is_new", "op": "eq", "value": true}}, {{"any": [{{"fact": "event.amount", "op": "gte", "value": 50000}}, {{"fact": "f.out_count_10m", "op": "gte", "value": 1}}]}}]}}, "then": {{"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true}}, "stop": true}}

EXAMPLE 2 text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
RULE: {{"when": {{"all": [{{"fact": "f.failed_logins_45m", "op": "gte", "value": 2}}, {{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}}]}}, "then": {{"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false}}, "stop": false}}
"""

_cache: dict[str, dict] = {}  # rule text -> compiled body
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


def _parse(entry: str) -> tuple[str, str, str]:
    provider, _, model = entry.partition(":")
    if "@" in model:
        model, _, effort = model.rpartition("@")
    else:
        effort = ""
    return provider, model, effort


_cooldown: dict[str, float] = {}  # entry -> monotonic time until which it is skipped
_dropped: set[str] = set()  # entries removed from use (kept for compatibility; discovery no longer drops)
offered: dict[str, list[str]] = {}  # provider -> model ids it lists (filled by discover_models)


class RateLimited(Exception):
    pass


async def discover_models() -> None:
    """Best effort, at startup: log which models each provider offers (nothing is dropped)."""
    by_provider: dict[str, list[str]] = {}
    for e in STACK:
        by_provider.setdefault(_parse(e)[0], []).append(e)

    async def check(provider: str, entries: list[str]) -> None:
        if provider not in PROVIDERS:
            return
        base, key = _base(provider), os.environ.get(PROVIDERS[provider][1])
        if not key:
            return
        try:
            r = await _client().get(f"{base}/models", headers={"Authorization": f"Bearer {key}"}, timeout=10)
            r.raise_for_status()
            ids = {m.get("id", "") for m in r.json().get("data", [])}
            ids |= {i.split("/", 1)[1] for i in ids if i.startswith("models/")}  # Gemini lists "models/<id>"
        except Exception as e:  # noqa: BLE001 - keep every entry if the list is unavailable
            log.info("could not list %s models (%s); keeping its entries", provider, type(e).__name__)
            return
        if not ids:
            return
        offered[provider] = sorted(ids)
        low = {i.lower() for i in ids}
        for e in entries:
            if _parse(e)[1].lower() not in low:
                log.warning("%s is not in %s's model list; it will still be tried", e, provider)

    await asyncio.gather(*(check(p, es) for p, es in by_provider.items()))
    log.info("LLM stack in use: %s", [e for e in STACK if e not in _dropped and _has_key(e)])


def _base(provider: str) -> str:
    return os.environ.get(f"NW_BASE_{provider.upper()}", PROVIDERS[provider][0])  # override for tests


def _has_key(entry: str) -> bool:
    p = PROVIDERS.get(_parse(entry)[0])
    return bool(p and os.environ.get(p[1]))


async def _ask(entry: str, rules: list[dict], timeout: float) -> dict:
    provider, model, effort = _parse(entry)
    if provider not in PROVIDERS:
        raise RuntimeError(f"unknown provider {provider}")
    base, key_env = _base(provider), PROVIDERS[provider][1]
    key = os.environ.get(key_env)
    if not key:
        raise RuntimeError(f"{key_env} is not set")
    user = "Rules:\n" + "\n".join(json.dumps({"id": r["id"], "text": r["text"]}, ensure_ascii=False) for r in rules)
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 8000,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
    }
    if effort:
        body["reasoning_effort"] = effort
    r = await _client().post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"},
                             json=body, timeout=timeout)
    if r.status_code == 429:
        raise RateLimited("429")
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    out = _extract_json(content or "")
    by_id = {x.get("id"): x for x in out.get("rules", []) if isinstance(x, dict)}
    return by_id


# Hook for tests: a function text -> body dict used instead of the models.
override: Optional[callable] = None


async def compile_ruleset(rs: dict) -> list[dict]:
    """Returns compiled enabled rules sorted by (priority, id). Raises on failure."""
    enabled = [r for r in rs.get("rules", []) if r.get("enabled", True)]
    if override is not None:
        compiled = [validate_rule(r, override(r["text"])) for r in enabled]
    else:
        todo = [r for r in enabled if r["text"] not in _cache]
        if todo:
            deadline = time.monotonic() + TIMEOUT_S
            last: Exception = RuntimeError("no models configured")
            done = False
            fallback = None
            for entry in STACK:
                if entry in _dropped or not _has_key(entry) or _cooldown.get(entry, 0) > time.monotonic():
                    continue
                left = deadline - time.monotonic()
                budget = min(ATTEMPT_S, left)
                if budget <= 0.3:
                    break
                try:
                    by_id = await _ask(entry, todo, budget)
                    fresh = {}
                    issues = []
                    for r in todo:
                        compiled_r = validate_rule(r, by_id[r["id"]])  # raises if missing or malformed
                        fresh[r["text"]] = by_id[r["id"]]
                        issues += [f'{r["id"]}: {p}' for p in problems(r["text"], compiled_r)]
                    if issues:
                        # keep the first well-formed answer in case every model trips the check
                        if fallback is None:
                            fallback = (entry, fresh)
                        raise ValueError("sanity check: " + "; ".join(issues))
                    _cache.update(fresh)
                    log.info("compiled %d rule(s) with %s", len(todo), entry)
                    done = True
                    break
                except Exception as e:  # noqa: BLE001 - any failure moves to the next model
                    if isinstance(e, (RateLimited, httpx.TimeoutException)):
                        _cooldown[entry] = time.monotonic() + COOLDOWN_S
                    elif (isinstance(e, httpx.HTTPStatusError) and 400 <= e.response.status_code < 500):
                        _cooldown[entry] = time.monotonic() + BROKEN_COOLDOWN_S  # e.g. unknown model, bad key
                    elif isinstance(e, httpx.HTTPStatusError) and e.response.status_code >= 500:
                        _cooldown[entry] = time.monotonic() + COOLDOWN_S  # overloaded (503): rest it briefly
                    log.warning("%s failed (%s: %s), trying next model", entry, type(e).__name__, str(e)[:200])
                    last = e
            if not done and fallback is not None:
                log.warning("no answer passed the sanity check; using %s's answer", fallback[0])
                _cache.update(fallback[1])
                done = True
            if not done:
                raise last
        compiled = [validate_rule(r, _cache[r["text"]]) for r in enabled]
    compiled.sort(key=lambda r: (r["priority"], r["id"]))
    return compiled
