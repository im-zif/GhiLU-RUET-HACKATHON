"""Cheap checks that a translated rule says what its English text says.

The desk's conventions (Rule Language §1.7) make these safe: numbers are always written in digits
exactly as in the rule, open text values are always in double quotes, and the outcome is always
said with fixed words. A translation that fails a check is treated like a failed model answer.
"""
from __future__ import annotations

import re

QUOTED = re.compile(r'"([^"]*)"|“([^”]*)”')
NUMBER = re.compile(r"(?<![\w.])-?\d+(?![\w.]*\d)")
WINDOW = re.compile(r"_(\d+)m(?:_|$)")

# numbers that are part of a feature's own definition (said in the text, not a rule value)
IMPLIED = {
    "f.dev_big_60m": {10000},
    "f.small_card_10m": {100},
    "txn.amount_pct_of_monthly_avg": {100},
}

DECISION_WORDS = {"DECLINE": r"\bdecline", "HOLD": r"\bhold\b", "APPROVE": r"\bapprove"}
REASON_WORDS = {
    "ACCOUNT_TAKEOVER": "account takeover",
    "MULE_ACTIVITY": "mule activity",
    "SOCIAL_ENGINEERING_SCAM": "social engineering scam",
    "CARD_TESTING": "card testing",
    "DORMANT_REACTIVATION": "dormant reactivation",
    "NONE": "no fraud reason",
}


def _walk(c: dict, leaves: list) -> None:
    for g in ("all", "any"):
        if g in c:
            for x in c[g]:
                _walk(x, leaves)
            return
    if "not" in c:
        _walk(c["not"], leaves)
        return
    leaves.append(c)


def _is_num(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def problems(text: str, rule: dict) -> list[str]:
    """rule: a compiled rule from rules.validate_rule. Returns what looks wrong (empty if fine)."""
    out: list[str] = []
    quoted = [a or b for a, b in QUOTED.findall(text)]
    bare = QUOTED.sub(" ", text)
    text_nums = {int(n) for n in NUMBER.findall(bare)}

    leaves: list[dict] = []
    _walk(rule["when"], leaves)
    rule_nums: set[int] = set()
    covered: set[int] = set()
    strings: list[str] = []
    for leaf in leaves:
        vals = leaf["value"] if isinstance(leaf["value"], list) else [leaf["value"]]
        for v in vals:
            if _is_num(v):
                rule_nums.add(v)
            elif isinstance(v, str):
                strings.append(v)
                covered |= {int(n) for n in re.findall(r"\d+", v)}  # "60+", "18-25", "7000"
        covered |= {int(n) for n in WINDOW.findall(leaf["fact"])}
        covered |= IMPLIED.get(leaf["fact"], set())
    covered |= rule_nums

    for n in sorted(text_nums - covered):
        out.append(f"number {n} in the text is not in the rule")
    for n in sorted(rule_nums - text_nums):
        out.append(f"number {n} in the rule is not in the text")
    for q in quoted:
        if q not in strings:
            out.append(f'quoted value "{q}" is not in the rule')

    low = text.lower()
    then = rule["then"]
    said = [d for d, rx in DECISION_WORDS.items() if re.search(rx, low)]
    if len(said) == 1 and said[0] != then["decision"]:
        out.append(f"text says {said[0]}, rule says {then['decision']}")
    reasons = [r for r, w in REASON_WORDS.items() if w in low]
    if len(reasons) == 1 and reasons[0] != then["reason"]:
        out.append(f"text says reason {reasons[0]}, rule says {then['reason']}")
    if ("freeze the account" in low) != bool(then["freeze"]) and then["decision"] == "DECLINE":
        out.append("freeze does not match the text")
    stop_said = "further rules" in low
    cont_said = "keep checking" in low
    if stop_said != cont_said and rule["stop"] != stop_said:
        out.append("stop does not match the text")
    return out
