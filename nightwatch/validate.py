"""Request validation (Problem Statement §7 and §8.4). Returns an error code or None."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
    "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT",
    "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

MISSING = "MISSING_FIELD"
INVALID = "INVALID_FIELD"


class Bad(Exception):
    def __init__(self, code: str):
        self.code = code


def is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def parse_ts(v: Any) -> Optional[datetime]:
    if not isinstance(v, str) or not TS_RE.match(v):
        return None
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


# field spec kinds: str, int, int>=0, int>0, ts, bool, enum:<set>, date_or_null, customer, cp, ben, merchant, config, rules
def _check(obj: dict, name: str, kind: Any, optional: bool = False, nullable: bool = False) -> None:
    if name not in obj or (obj[name] is None and not nullable):
        if optional:
            return
        raise Bad(MISSING)
    v = obj[name]
    if v is None:
        return
    ok = True
    if kind == "str":
        ok = isinstance(v, str)
    elif kind == "int":
        ok = is_int(v)
    elif kind == "nonneg":
        ok = is_int(v) and v >= 0
    elif kind == "pos":
        ok = is_int(v) and v > 0
    elif kind == "ts":
        ok = parse_ts(v) is not None
    elif kind == "bool":
        ok = isinstance(v, bool)
    elif kind == "date":
        ok = isinstance(v, str) and bool(DATE_RE.match(v))
        if ok:
            try:
                datetime.strptime(v, "%Y-%m-%d")
            except ValueError:
                ok = False
    elif isinstance(kind, set):
        ok = isinstance(v, str) and v in kind
    elif isinstance(kind, dict):
        if not isinstance(v, dict):
            raise Bad(INVALID)
        for sub, spec in kind.items():
            if isinstance(spec, tuple):
                _check(v, sub, spec[0], nullable=spec[1] == "nullable")
            else:
                _check(v, sub, spec)
        return
    if not ok:
        raise Bad(INVALID)


CUSTOMER = {
    "id": "str", "segment": SEGMENTS, "age_band": AGE_BANDS, "account_age_days": "nonneg",
    "last_active_days": "nonneg", "avg_monthly_out": "nonneg", "home_geo": "str",
}
COUNTERPARTY = {"account_id": "str", "bank": "str", "name": "str", "first_seen": ("date", "nullable")}
BENEFICIARY = {"account_id": "str", "bank": "str", "name": "str"}
MERCHANT = {"id": "str", "category": "str", "country": "str"}

FIELDS: dict[str, list] = {
    "ANALYST_VERDICT": [("ref_seq", "pos"), ("verdict", VERDICTS)],
    "BENEFICIARY_ADD": [("customer", CUSTOMER), ("beneficiary", BENEFICIARY)],
    "BILL_PAY": [("customer", CUSTOMER), ("account_id", "str"), ("amount", "pos"), ("biller_category", "str")],
    "CARD_TXN": [("customer", CUSTOMER), ("account_id", "str"), ("amount", "pos"), ("card_id", "str"),
                 ("merchant", MERCHANT), ("entry_mode", ENTRY)],
    "DEVICE_CHANGE": [("customer", CUSTOMER), ("old_device_id", "str"), ("new_device_id", "str")],
    "LOGIN": [("customer", CUSTOMER), ("device_id", "str"), ("geo", "str"), ("success", "bool")],
    "MFS_CASHOUT": [("customer", CUSTOMER), ("account_id", "str"), ("amount", "pos"), ("agent_id", "str"),
                    ("geo", "str"), ("memo", "str", "optional")],
    "PASSWORD_RESET": [("customer", CUSTOMER), ("device_id", "str"), ("method", "str")],
    "REMITTANCE_IN": [("customer", CUSTOMER), ("account_id", "str"), ("amount", "pos"), ("source_country", "str")],
    "RULES_UPDATE": [("rules", "rules")],
    "SALARY_CREDIT": [("customer", CUSTOMER), ("account_id", "str"), ("amount", "pos"), ("source", "str")],
    "SESSION_END": [],
    "SESSION_START": [("config", "config")],
    "SIM_SWAP": [("customer", CUSTOMER)],
    "TRANSFER": [("customer", CUSTOMER), ("account_id", "str"), ("amount", "pos"), ("rail", RAILS),
                 ("device_id", "str"), ("geo", "str"), ("counterparty", COUNTERPARTY), ("memo", "str", "optional")],
}


def _check_rules(obj: dict, name: str) -> None:
    if name not in obj or obj[name] is None:
        raise Bad(MISSING)
    rs = obj[name]
    if not isinstance(rs, dict) or not isinstance(rs.get("rules"), list) or not isinstance(rs.get("default"), dict):
        raise Bad(INVALID)


def _check_config(ev: dict) -> None:
    if "config" not in ev or ev["config"] is None:
        raise Bad(MISSING)
    c = ev["config"]
    if not isinstance(c, dict):
        raise Bad(INVALID)
    for n, k in (("night_start", "ts"), ("night_end", "ts"), ("hold_capacity_per_hour", "nonneg"),
                 ("gap_timeout_ms", "pos")):
        _check(c, n, k)
    if "accounts" not in c or c["accounts"] is None:
        raise Bad(MISSING)
    if not isinstance(c["accounts"], list):
        raise Bad(INVALID)
    for a in c["accounts"]:
        if not isinstance(a, dict):
            raise Bad(INVALID)
        _check(a, "account_id", "str")
        _check(a, "customer_id", "str")
        _check(a, "balance", "int")
    _check_rules(c, "rules")


def validate(ev: Any) -> None:
    """Raises Bad(code) for an invalid event (structure only, no session checks)."""
    if not isinstance(ev, dict):
        raise Bad("MALFORMED_JSON")
    for n in ("session_id", "seq", "type", "ts", "received_at"):
        if n not in ev or ev[n] is None:
            raise Bad(MISSING)
    if not isinstance(ev["type"], str):
        raise Bad(INVALID)
    if ev["type"] not in TYPES:
        raise Bad("UNKNOWN_TYPE")
    t = ev["type"]
    # all missing-field checks of the type first, then value checks
    for spec in FIELDS[t]:
        n = spec[0]
        optional = len(spec) > 2
        if n == "config":
            if "config" not in ev or ev["config"] is None:
                raise Bad(MISSING)
            continue
        if not optional and (n not in ev or ev[n] is None):
            raise Bad(MISSING)
    if not isinstance(ev["session_id"], str):
        raise Bad(INVALID)
    if not is_int(ev["seq"]) or ev["seq"] < 1:
        raise Bad(INVALID)
    ts, rcv = parse_ts(ev["ts"]), parse_ts(ev["received_at"])
    if ts is None or rcv is None or rcv < ts:  # received_at is never earlier than ts
        raise Bad(INVALID)
    for spec in FIELDS[t]:
        n, kind = spec[0], spec[1]
        if kind == "config":
            _check_config(ev)
        elif kind == "rules":
            _check_rules(ev, n)
        else:
            _check(ev, n, kind, optional=len(spec) > 2, nullable=len(spec) > 2)
