"""Keyword table: features (f.*) and built-in facts, computed from a night's history.

Every definition here follows the "Keyword Table" section of the Night Watch Rule Language.
A fact that cannot be computed is returned as MISSING (sent as null in `facts`).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Optional

MISSING = object()

OUT_TYPES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
IN_TYPES = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_TYPES = OUT_TYPES + IN_TYPES


def get_path(ev: dict, path: str) -> Any:
    """Dotted path lookup. Absent or null -> MISSING. Arrays are not addressable."""
    cur: Any = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    if cur is None:
        return MISSING
    return cur


@dataclass
class HEvent:
    """One processed event in the history of a night."""
    seq: int
    type: str
    t: int  # epoch seconds of ts
    ev: dict


# --- feature key extractors ------------------------------------------------
KEYS: dict[str, str] = {
    "account": "account_id",
    "customer": "customer.id",
    "card": "card_id",
    "device": "device_id",
    "payee": "counterparty.account_id",
}


def _typed(v: Any) -> tuple:
    """Values of different JSON types differ (True != 1)."""
    if isinstance(v, bool):
        return ("bool", v)
    if isinstance(v, (int, float)):
        return ("num", v)
    if isinstance(v, str):
        return ("str", v)
    return ("other", repr(v))


@dataclass
class Feature:
    name: str
    kind: str  # count | distinct | sum | max | last_value | mins_since
    types: tuple
    key: str  # account | customer | card | device | payee
    window: Optional[int] = None  # minutes; None = whole night (latest earlier)
    include_current: bool = False
    filt: Optional[Callable[[dict], bool]] = None
    field: Optional[str] = None  # field counted / summed / maxed / returned
    desc: str = ""


def _fail(e: dict) -> bool:
    return e.get("success") is False


def _succ(e: dict) -> bool:
    return e.get("success") is True


def _big(e: dict) -> bool:
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a >= 10000


def _small(e: dict) -> bool:
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a <= 100


def _new_payee(e: dict) -> bool:
    return get_path(e, "counterparty.first_seen") is MISSING


F: list[Feature] = []


def _add(*a, **k):
    F.append(Feature(*a, **k))


_add("f.agents_90m", "distinct", ("MFS_CASHOUT",), "account", 90, True, field="agent_id",
     desc="number of different MFS agents among MFS cash-outs of the same account in the 90 minutes before this event, the current event also counts")
_add("f.bills_20m", "count", ("BILL_PAY",), "account", 20,
     desc="number of earlier bill payments of the same account in the 20 minutes before this event")
_add("f.card_30m", "count", ("CARD_TXN",), "card", 30,
     desc="number of earlier card payments with the same card in the 30 minutes before this event")
_add("f.card_cnt_5m", "count", ("CARD_TXN",), "card", 5,
     desc="number of earlier card payments with the same card in the 5 minutes before this event")
_add("f.card_count_10m", "count", ("CARD_TXN",), "card", 10,
     desc="number of earlier card payments with the same card in the 10 minutes before this event")
_add("f.card_max_120m", "max", ("CARD_TXN",), "card", 120, True, field="amount",
     desc="largest amount among card payments with the same card in the 120 minutes before this event, the current event also counts; missing if none")
_add("f.card_max_30m", "max", ("CARD_TXN",), "card", 30, field="amount",
     desc="largest amount among earlier card payments with the same card in the 30 minutes before this event (current does not count); missing if none")
_add("f.card_txn_15m", "count", ("CARD_TXN",), "card", 15,
     desc="number of earlier card payments with the same card in the 15 minutes before this event")
_add("f.cash_count_60m", "count", ("MFS_CASHOUT",), "customer", 60,
     desc="number of earlier MFS cash-outs of the same CUSTOMER in the 60 minutes before this event")
_add("f.cash_max_45m", "max", ("MFS_CASHOUT",), "account", 45, field="amount",
     desc="largest amount among earlier MFS cash-outs of the same account in the 45 minutes before this event; missing if none")
_add("f.cashouts_10m", "count", ("MFS_CASHOUT",), "account", 10,
     desc="number of earlier MFS cash-outs of the same ACCOUNT in the 10 minutes before this event")
_add("f.cp_senders_30m", "distinct", ("TRANSFER",), "payee", 30, True, field="account_id",
     desc="number of different sending accounts among transfers to the same payee account in the 30 minutes before this event, the current event also counts")
_add("f.cust_amt_60m", "sum", ("TRANSFER", "LOGIN"), "customer", 60, field="amount",
     desc="sum of amounts over earlier transfers or logins of the same customer in the 60 minutes before this event")
_add("f.dev_big_60m", "count", ("TRANSFER", "MFS_CASHOUT"), "device", 60, filt=_big,
     desc="number of earlier transfers or MFS cash-outs from the same device with amount at least 10000 in the 60 minutes before this event")
_add("f.dev_fail_30m", "count", ("LOGIN",), "device", 30, filt=_fail,
     desc="number of earlier failed logins on the same DEVICE in the 30 minutes before this event")
_add("f.dev_people_60m", "distinct", ("LOGIN", "TRANSFER"), "device", 60, field="customer.id",
     desc="number of different customers among earlier logins or transfers on the same device in the 60 minutes before this event")
_add("f.devices_60m", "distinct", ("LOGIN",), "customer", 60, field="device_id",
     desc="number of different devices among earlier logins of the same customer in the 60 minutes before this event")
_add("f.failed_25m", "count", ("LOGIN",), "customer", 25, filt=_fail,
     desc="number of earlier failed logins of the same customer in the 25 minutes before this event")
for _n in (20, 30, 45, 60):
    _add(f"f.failed_logins_{_n}m", "count", ("LOGIN",), "customer", _n, filt=_fail,
         desc=f"number of earlier failed logins of the same customer in the {_n} minutes before this event")
_add("f.last_memo", "last_value", ("TRANSFER",), "account", field="memo",
     desc="memo of the latest earlier TRANSFER of the same account; missing if none or no memo")
_add("f.last_out_memo", "last_value", ("TRANSFER", "MFS_CASHOUT"), "account", field="memo",
     desc="memo of the latest earlier transfer or MFS cash-out of the same account; missing if none or no memo")
_add("f.last_reset_method", "last_value", ("PASSWORD_RESET",), "customer", field="method",
     desc="method of the latest earlier password reset of the same customer")
_add("f.mins_since_device_change", "mins_since", ("DEVICE_CHANGE",), "customer",
     desc="whole minutes since the latest earlier device change of the same customer")
_add("f.mins_since_fail", "mins_since", ("LOGIN",), "customer", filt=_fail,
     desc="whole minutes since the latest earlier failed login of the same customer")
_add("f.mins_since_login", "mins_since", ("LOGIN",), "customer", filt=_succ,
     desc="whole minutes since the latest earlier SUCCESSFUL login of the same customer")
_add("f.mins_since_out", "mins_since", OUT_TYPES, "account",
     desc="whole minutes since the latest earlier outgoing payment (transfer, MFS cash-out, card payment or bill payment) of the same account")
_add("f.mins_since_reset", "mins_since", ("PASSWORD_RESET",), "customer",
     desc="whole minutes since the latest earlier password reset of the same customer")
_add("f.mins_since_sim_swap", "mins_since", ("SIM_SWAP",), "customer",
     desc="whole minutes since the latest earlier SIM swap of the same customer")
_add("f.new_device", "last_value", ("DEVICE_CHANGE",), "customer", field="new_device_id",
     desc="the new device id of the latest earlier device change of the same customer")
_add("f.out_cnt_60m", "count", OUT_TYPES, "account", 60,
     desc="number of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the 60 minutes before this event")
for _n in (10, 15, 20, 25, 30):
    _add(f"f.out_count_{_n}m", "count", OUT_TYPES, "account", _n,
         desc=f"number of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the {_n} minutes before this event")
_add("f.out_new_sum_90m", "sum", ("TRANSFER",), "account", 90, filt=_new_payee, field="amount",
     desc="sum of amounts of earlier transfers of the same account to payees never paid before (first_seen null) in the 90 minutes before this event")
_add("f.out_sum_30m_inc", "sum", OUT_TYPES, "account", 30, True, field="amount",
     desc="sum of amounts of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the 30 minutes before this event, INCLUDING the current one")
for _n in (15, 30, 60, 90):
    _add(f"f.out_sum_{_n}m", "sum", OUT_TYPES, "account", _n, field="amount",
         desc=f"sum of amounts of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the {_n} minutes before this event (current does not count)")
_add("f.payers_60m", "distinct", ("TRANSFER",), "payee", 60, field="account_id",
     desc="number of different sending accounts among EARLIER transfers to the same payee account in the 60 minutes before this event (current does not count)")
_add("f.senders_15m", "distinct", ("TRANSFER",), "payee", 15, True, field="account_id",
     desc="number of different sending accounts among transfers to the same payee account in the 15 minutes before this event, the current event also counts")
_add("f.senders_to_cp_60m", "distinct", ("TRANSFER",), "payee", 60, True, field="account_id",
     desc="number of different sending accounts among transfers to the same payee account in the 60 minutes before this event, the current event also counts")
_add("f.small_card_10m", "count", ("CARD_TXN",), "card", 10, filt=_small,
     desc="number of earlier card payments with the same card with amount at most 100 in the 10 minutes before this event")
_add("f.tr_max_60m", "max", ("TRANSFER",), "account", 60, field="amount",
     desc="largest amount among earlier transfers of the same account in the 60 minutes before this event; missing if none")

FEATURES: dict[str, Feature] = {f.name: f for f in F}

BUILTINS = (
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
)


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def compute_feature(feat: Feature, cur: HEvent, history: list[HEvent]) -> Any:
    key_path = KEYS[feat.key]
    kval = get_path(cur.ev, key_path)
    if kval is MISSING:
        return MISSING
    k = _typed(kval)

    def qualifies(h: HEvent) -> bool:
        if h.type not in feat.types:
            return False
        hv = get_path(h.ev, key_path)
        if hv is MISSING or _typed(hv) != k:
            return False
        if feat.filt is not None and not feat.filt(h.ev):
            return False
        return True

    if feat.kind in ("mins_since", "last_value"):
        for h in reversed(history):
            if qualifies(h):
                if feat.kind == "mins_since":
                    return max(0, (cur.t - h.t)) // 60
                v = get_path(h.ev, feat.field)
                return v
        return MISSING

    lo = cur.t - feat.window * 60
    items = [h for h in history if lo <= h.t <= cur.t and qualifies(h)]
    if feat.include_current and qualifies(cur):
        items.append(cur)

    if feat.kind == "count":
        return len(items)
    if feat.kind == "distinct":
        vals = set()
        for h in items:
            v = get_path(h.ev, feat.field)
            if v is not MISSING:
                vals.add(_typed(v))
        return len(vals)
    if feat.kind == "sum":
        s = 0
        for h in items:
            v = get_path(h.ev, feat.field)
            if _num(v):
                s += v
        return s
    if feat.kind == "max":
        best = MISSING
        for h in items:
            v = get_path(h.ev, feat.field)
            if _num(v) and (best is MISSING or v > best):
                best = v
        return best
    raise ValueError(feat.kind)


def parse_date(s: str) -> Optional[date]:
    try:
        return date.fromisoformat(s)
    except Exception:
        return None


def compute_builtin(name: str, cur: HEvent, history: list[HEvent], ctx: dict) -> Any:
    """ctx: {'balance': available balance before event, 'dt': aware datetime in Dhaka,
    'confirmed_fraud': set of payee ids}"""
    ev = cur.ev
    out = cur.type in OUT_TYPES
    is_tr = cur.type == "TRANSFER"
    if name == "account.balance":
        return ctx["balance"] if out else MISSING
    if name == "txn.hour":
        return ctx["dt"].hour if out else MISSING
    if name == "txn.geo_is_home":
        if not out:
            return MISSING
        geo = get_path(ev, "geo")
        home = get_path(ev, "customer.home_geo")
        if geo is MISSING:
            return MISSING
        return home is not MISSING and geo == home
    if name == "txn.amount_pct_of_monthly_avg":
        if not out:
            return MISSING
        amt = ev.get("amount")
        avg = get_path(ev, "customer.avg_monthly_out")
        if not _num(amt):
            return MISSING
        avg = avg if _num(avg) else 0
        return (amt * 100) // max(1, avg)
    if not is_tr:
        return MISSING
    if name == "counterparty.is_new":
        return get_path(ev, "counterparty.first_seen") is MISSING
    if name == "counterparty.first_seen_days":
        fs = get_path(ev, "counterparty.first_seen")
        if fs is MISSING:
            return MISSING
        d = parse_date(fs) if isinstance(fs, str) else None
        if d is None:
            return MISSING
        return (ctx["dt"].date() - d).days
    if name == "counterparty.confirmed_fraud":
        p = get_path(ev, "counterparty.account_id")
        return p is not MISSING and p in ctx["confirmed_fraud"]
    if name == "counterparty.mins_since_beneficiary_add":
        p = get_path(ev, "counterparty.account_id")
        cid = get_path(ev, "customer.id")
        if p is MISSING or cid is MISSING:
            return MISSING
        for h in reversed(history):
            if (h.type == "BENEFICIARY_ADD" and get_path(h.ev, "customer.id") == cid
                    and get_path(h.ev, "beneficiary.account_id") == p):
                return max(0, cur.t - h.t) // 60
        return MISSING
    return MISSING


def compute_fact(name: str, cur: HEvent, history: list[HEvent], ctx: dict) -> Any:
    if name.startswith("event."):
        return get_path(cur.ev, name[len("event."):])
    if name in FEATURES:
        return compute_feature(FEATURES[name], cur, history)
    if name in BUILTINS:
        return compute_builtin(name, cur, history, ctx)
    return MISSING  # anything the keyword table does not define
