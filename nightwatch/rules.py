"""Compiled-rule representation and the condition evaluator (Rule Language §1.3-1.4)."""
from __future__ import annotations

import unicodedata
from typing import Any, Callable

from .features import MISSING

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}


class RuleShapeError(ValueError):
    pass


def _kind(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "list"
    return "obj"


def _same(a: Any, b: Any) -> bool:
    ka, kb = _kind(a), _kind(b)
    return ka == kb and ka in ("bool", "num", "str") and a == b


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(op: str, fact: Any, value: Any) -> bool:
    if op == "is_missing":
        return fact is MISSING or fact is None
    if fact is MISSING or fact is None:
        return False
    fk = _kind(fact)
    if op in ("eq", "neq"):
        if _kind(value) != fk or fk not in ("bool", "num", "str"):
            return False
        return (fact == value) if op == "eq" else (fact != value)
    if op in ("gt", "gte", "lt", "lte"):
        if fk != "num" or _kind(value) != "num":
            return False
        return {"gt": fact > value, "gte": fact >= value,
                "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or fk not in ("bool", "num", "str"):
            return False
        hit = any(_same(fact, x) for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if fk != "str" or not isinstance(value, list):
            return False
        f = _norm(fact)
        return any(isinstance(x, str) and _norm(x) in f for x in value)
    return False


def eval_cond(c: dict, get: Callable[[str], Any]) -> bool:
    if "all" in c:
        return all(eval_cond(x, get) for x in c["all"])
    if "any" in c:
        return any(eval_cond(x, get) for x in c["any"])
    if "not" in c:
        return not eval_cond(c["not"], get)
    return eval_leaf(c["op"], get(c["fact"]), c.get("value"))


def facts_read(c: dict, out: list) -> None:
    if "all" in c:
        for x in c["all"]:
            facts_read(x, out)
    elif "any" in c:
        for x in c["any"]:
            facts_read(x, out)
    elif "not" in c:
        facts_read(c["not"], out)
    else:
        if c["fact"] not in out:
            out.append(c["fact"])


def validate_cond(c: Any, depth: int = 0) -> dict:
    """Checks a condition produced by the compiler and returns a clean copy."""
    if depth > 12 or not isinstance(c, dict):
        raise RuleShapeError("bad condition")
    for g in ("all", "any"):
        if g in c:
            if not isinstance(c[g], list):
                raise RuleShapeError(f"{g} must be a list")
            return {g: [validate_cond(x, depth + 1) for x in c[g]]}
    if "not" in c:
        return {"not": validate_cond(c["not"], depth + 1)}
    fact, op = c.get("fact"), c.get("op")
    if not isinstance(fact, str) or op not in OPS:
        raise RuleShapeError(f"bad leaf {c!r}")
    value = c.get("value")
    if op in ("in", "not_in", "contains_any") and not isinstance(value, list):
        raise RuleShapeError(f"{op} needs a list")
    return {"fact": fact, "op": op, "value": value}


def validate_rule(meta: dict, body: dict) -> dict:
    """meta: the JSON rule {id, priority, enabled, text}; body: compiler output."""
    when = validate_cond(body.get("when"))
    then = body.get("then") or {}
    dec = then.get("decision")
    reason = then.get("reason")
    if dec not in DECISIONS or reason not in REASONS:
        raise RuleShapeError("bad outcome")
    freeze = bool(then.get("freeze", False)) and dec == "DECLINE"
    stop = body.get("stop")
    if not isinstance(stop, bool):
        raise RuleShapeError("stop must be boolean")
    return {
        "id": meta["id"],
        "priority": meta["priority"],
        "when": when,
        "then": {"decision": dec, "reason": reason, "freeze": freeze},
        "stop": stop,
    }
