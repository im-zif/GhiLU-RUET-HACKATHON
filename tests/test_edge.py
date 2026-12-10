"""Edge-case checks with hand-written rules (no API key needed): python tests/test_edge.py"""
import asyncio, copy, sys, time
from pathlib import Path
import httpx
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nightwatch import app as appmod, compiler

RULES = {
    "big": {"when": {"fact": "event.amount", "op": "gte", "value": 50000},
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True}, "stop": True},
    "hold": {"when": {"fact": "event.amount", "op": "gte", "value": 10000},
             "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM"}, "stop": False},
    "cf": {"when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
           "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}, "stop": True},
}
compiler.override = lambda text: RULES[text]

CUST = {"id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 20000, "home_geo": "Dhaka"}


def ts(m):  # minutes after 22:00
    h, mm = divmod(m, 60)
    return f"2026-12-10T{22 + h:02d}:{mm:02d}:00+06:00"


def ev(sid, seq, typ, m, **kw):
    e = {"session_id": sid, "seq": seq, "type": typ, "ts": ts(m), "received_at": ts(m)}
    e.update(kw)
    return e


def tr(sid, seq, m, amt, acct="A-1", cp="X-9", rail="NPSB", cust=None):
    return ev(sid, seq, "TRANSFER", m, customer=cust or CUST, account_id=acct, amount=amt, rail=rail,
              device_id="D-1", geo="Dhaka",
              counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": None})


def start(sid, rules, cap=5, bal=100000):
    return ev(sid, 1, "SESSION_START", 0, config={
        "night_start": ts(0), "night_end": ts(119), "hold_capacity_per_hour": cap, "gap_timeout_ms": 1500,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": bal},
                     {"account_id": "A-2", "customer_id": "C-2", "balance": 0}],
        "rules": {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"},
                  "rules": [{"id": n, "priority": i, "enabled": True, "text": n} for i, n in enumerate(rules)]}})


fails = 0
def check(name, cond, info=""):
    global fails
    fails += not cond
    print("OK  " if cond else "FAIL", name, "" if cond else info)


async def main():
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app), base_url="http://t", timeout=10)
    post = lambda e: c.post("/decide", json=e)

    # validation
    r = await c.post("/decide", content=b"{bad"); check("malformed", r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"})
    r = await post(ev("S-X", 2, "LOGIN", 1, customer=CUST, device_id="D", geo="g", success=True))
    check("unknown session", r.json() == {"error": "UNKNOWN_SESSION"})
    r = await post(start("S1", ["big", "hold"]))
    check("start ack", r.status_code == 200 and r.json()["decision"] == "ACK", r.text)
    r = await post(ev("S1", 2, "FOO", 1)); check("unknown type", r.json() == {"error": "UNKNOWN_TYPE"})
    e = tr("S1", 2, 1, 100); del e["rail"]; r = await post(e); check("missing", r.json() == {"error": "MISSING_FIELD"})
    e = tr("S1", 2, 1, -5); r = await post(e); check("invalid amount", r.json() == {"error": "INVALID_FIELD"})
    e = tr("S1", 2, 1, 5, acct="A-404"); r = await post(e); check("unknown account", r.json() == {"error": "UNKNOWN_ACCOUNT"})

    # approve, hold, freeze, frozen, duplicates
    r = await post(tr("S1", 2, 1, 5000)); b = r.json()
    check("approve", b["decision"] == "APPROVE" and b["balance_after"] == 95000, b)
    r = await post(tr("S1", 3, 2, 20000)); b = r.json()
    check("hold", b["decision"] == "HOLD" and b["balance_after"] == 75000 and b["matched_rules"] == ["hold"], b)
    r2 = await post(tr("S1", 3, 2, 20000)); check("duplicate", r2.json() == b)
    r3 = await post(tr("S1", 3, 2, 20001)); check("mismatch", r3.status_code == 409 and r3.json()["error"] == "PAYLOAD_MISMATCH")
    r = await post(tr("S1", 4, 3, 60000)); b = r.json()
    check("freeze", b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and b["balance_after"] == 75000, b)
    r = await post(tr("S1", 5, 4, 10)); b = r.json()
    check("frozen", b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == [], b)
    r = await post(ev("S1", 6, "ANALYST_VERDICT", 5, ref_seq=3, verdict="FRAUD"))
    r = await post(ev("S1", 7, "SALARY_CREDIT", 6, customer=CUST, account_id="A-1", amount=1000, source="X"))
    check("verdict FRAUD releases + credit into frozen", r.json()["balance_after"] == 96000, r.json())

    # out of order + gap timeout + stale
    await post(start("S2", ["hold"]))
    t0 = time.time()
    r4, = await asyncio.gather(post(tr("S2", 3, 3, 100)))
    check("gap given up after ~1.5s", 1.4 < time.time() - t0 < 2.5 and r4.json()["decision"] == "APPROVE", time.time() - t0)
    r = await post(tr("S2", 2, 2, 100)); check("stale", r.status_code == 409 and r.json()["error"] == "STALE_SEQ", r.json())
    # ooo fill: 5 arrives before 4
    a = asyncio.create_task(post(tr("S2", 5, 5, 100))); await asyncio.sleep(0.05)
    b4 = await post(tr("S2", 4, 4, 100)); b5 = await a
    check("ooo", b4.json()["balance_after"] == 99800 and b5.json()["balance_after"] == 99700, (b4.json(), b5.json()))

    # concurrency rush: 30 withdrawals of 10000 on 100000
    await post(start("S3", []))
    rs = await asyncio.gather(*(post(tr("S3", s, s, 10000)) for s in range(2, 32)))
    approved = sum(x.json()["decision"] == "APPROVE" for x in rs)
    check("rush", approved == 10, approved)

    # hold capacity
    await post(start("S4", ["hold"], cap=1))
    x1 = (await post(tr("S4", 2, 1, 10000))).json(); x2 = (await post(tr("S4", 3, 2, 10000))).json()
    check("capacity", x1["decision"] == "HOLD" and x2["decision"] == "APPROVE" and x2["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"] and x2["matched_rules"] == ["hold"], (x1, x2))

    # confirmed fraud payee + INTERNAL credit on LEGIT
    await post(start("S5", ["cf", "hold"]))
    h = (await post(tr("S5", 2, 1, 10000, cp="A-2", rail="INTERNAL"))).json()
    await post(ev("S5", 3, "ANALYST_VERDICT", 2, ref_seq=2, verdict="LEGIT"))
    y = (await post(ev("S5", 4, "SALARY_CREDIT", 3, customer=dict(CUST, id="C-2"), account_id="A-2", amount=1, source="s"))).json()
    check("LEGIT credits internal receiver", h["decision"] == "HOLD" and y["balance_after"] == 10001, (h, y))
    await post(ev("S5", 5, "ANALYST_VERDICT", 4, ref_seq=2, verdict="FRAUD"))
    z = (await post(tr("S5", 6, 5, 50, cp="A-2", rail="INTERNAL"))).json()
    check("confirmed fraud", z["decision"] == "DECLINE" and z["facts"]["counterparty.confirmed_fraud"] is True, z)

    print("FAILS:", fails)

asyncio.run(main())


async def dup_during_processing():
    """A duplicate that arrives while its original is still being processed (slow rule compile)."""
    import time as _t
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app), base_url="http://t", timeout=10)
    await c.post("/decide", json=start("S9", ["hold"]))
    orig = compiler.override

    def slow(text):
        _t.sleep(0)  # override is sync; simulate slowness below instead
        return RULES[text]
    compiler.override = slow
    upd = ev("S9", 2, "RULES_UPDATE", 1, rules={"version": "v2", "default": {"decision": "APPROVE", "reason": "NONE"},
                                                 "rules": [{"id": "hold", "priority": 1, "enabled": True, "text": "hold"}]})
    real = compiler.compile_ruleset

    async def slow_compile(rs):
        await asyncio.sleep(0.5)
        return await real(rs)
    compiler.compile_ruleset = slow_compile
    a = asyncio.create_task(c.post("/decide", json=upd))
    await asyncio.sleep(0.1)
    b = asyncio.create_task(c.post("/decide", json=upd))
    nxt = asyncio.create_task(c.post("/decide", json=tr("S9", 3, 2, 20000)))
    t0 = _t.monotonic()
    ra, rb, rn = await asyncio.gather(a, b, nxt)
    check("dup answered without waiting for a gap timeout", _t.monotonic() - t0 < 1.2, _t.monotonic() - t0)
    compiler.compile_ruleset, compiler.override = real, orig
    check("dup while processing", ra.json() == rb.json() and ra.status_code == rb.status_code == 200, (ra.text, rb.text))
    check("next after dup", rn.json().get("decision") == "HOLD", rn.text)
    bad = tr("S9", 4, 3, 10); bad["received_at"] = ts(1)
    r = await c.post("/decide", json=bad)
    check("received_at before ts", r.json() == {"error": "INVALID_FIELD"}, r.text)
    print("FAILS:", fails)

asyncio.run(dup_during_processing())


async def multi_match():
    RULES["d1"] = {"when": {"fact": "event.amount", "op": "gte", "value": 1},
                   "then": {"decision": "HOLD", "reason": "CARD_TESTING"}, "stop": False}
    RULES["d2"] = {"when": {"fact": "event.amount", "op": "gte", "value": 1},
                   "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}, "stop": False}
    RULES["d3"] = {"when": {"fact": "event.amount", "op": "gte", "value": 1},
                   "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER"}, "stop": False}
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app), base_url="http://t", timeout=10)
    await c.post("/decide", json=start("S10", ["d1", "d2", "d3"]))
    b = (await c.post("/decide", json=tr("S10", 2, 1, 5))).json()
    check("strictest wins, reasons from winning decision only",
          b["decision"] == "DECLINE" and b["reason_codes"] == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]
          and b["matched_rules"] == ["d1", "d2", "d3"], b)
    e = tr("S10", 3, 2, 5); await c.post("/decide", json=e)
    e2 = dict(e, received_at=ts(9)); r = await c.post("/decide", json=e2)
    check("duplicate with different received_at", r.status_code == 200, r.text)
    print("FAILS:", fails)

asyncio.run(multi_match())
