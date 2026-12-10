"""Per-night state, the ordering buffer and the decision pipeline (Problem Statement §6, §10)."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from . import compiler
from .features import (IN_TYPES, MISSING, MONEY_TYPES, OUT_TYPES, HEvent, compute_fact)
from .rules import eval_cond, facts_read
from .validate import parse_ts

log = logging.getLogger("nightwatch.engine")
DHAKA = timezone(timedelta(hours=6))
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def canon(ev: dict) -> str:
    """Payload identity used to tell a duplicate from a mismatch (received_at ignored)."""
    e = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(e, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def ack() -> tuple[int, dict]:
    return 200, dict(ACK, reason_codes=["NONE"], matched_rules=[], actions=[])


class Night:
    def __init__(self, sid: str, cfg: dict):
        self.sid = sid
        self.gap_s = cfg["gap_timeout_ms"] / 1000.0
        self.capacity = cfg["hold_capacity_per_hour"]
        self.accounts = {a["account_id"]: a for a in cfg["accounts"]}
        self.balance = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}  # seq -> {account, amount, to, open}
        self.hold_used: dict[str, int] = {}
        self.confirmed_fraud: set = set()
        self.history: list[HEvent] = []
        self.by_seq: dict[int, HEvent] = {}
        self.rules: list[dict] = []
        self.default = {"decision": "APPROVE", "reason": "NONE"}
        # ordering
        self.next_seq = 1
        self.responses: dict[int, tuple[int, dict]] = {}
        self.payloads: dict[int, str] = {}
        self.pending: dict[int, tuple[dict, asyncio.Future, str]] = {}
        self.inflight: dict[int, tuple[asyncio.Future, str]] = {}  # popped from pending, being processed
        self.given_up: set[int] = set()
        self.lock = asyncio.Lock()
        self.gap_task: Optional[asyncio.Task] = None
        self.gap_for: Optional[int] = None
        self.drain_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------ ordering
    async def submit(self, ev: dict) -> tuple[int, dict]:
        seq = ev["seq"]
        c = canon(ev)
        if seq in self.responses:
            if self.payloads[seq] != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return self.responses[seq]
        if seq in self.pending:
            if self.pending[seq][2] != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(self.pending[seq][1])
        if seq in self.inflight:  # duplicate of the event being processed right now
            fut, pc = self.inflight[seq]
            if pc != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(fut)
        if seq in self.given_up or seq < self.next_seq:
            return 409, {"error": "STALE_SEQ"}
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = (ev, fut, c)
        self._kick()
        return await asyncio.shield(fut)

    def _kick(self) -> None:
        if self.drain_task is None or self.drain_task.done():
            self.drain_task = asyncio.create_task(self._drain())

    async def _drain(self) -> None:
        async with self.lock:
            while self.next_seq in self.pending:
                seq = self.next_seq
                ev, fut, c = self.pending.pop(seq)
                self.inflight[seq] = (fut, c)
                try:
                    resp = await self.process(ev)
                except Exception:  # never leave a request hanging
                    log.exception("processing failed seq=%s", seq)
                    resp = 500, {"error": "INTERNAL"}
                self.responses[seq] = resp
                self.payloads[seq] = c
                self.inflight.pop(seq, None)
                self.next_seq = seq + 1
                if not fut.done():
                    fut.set_result(resp)
            self._arm_gap()
        # new events may have arrived while we were finishing
        if self.next_seq in self.pending:
            self._kick()

    def _arm_gap(self) -> None:
        if not self.pending:
            if self.gap_task:
                self.gap_task.cancel()
            self.gap_task, self.gap_for = None, None
            return
        if self.gap_for == self.next_seq and self.gap_task and not self.gap_task.done():
            return  # already waiting for this slot
        if self.gap_task:
            self.gap_task.cancel()
        self.gap_for = self.next_seq
        self.gap_task = asyncio.create_task(self._gap_timer(self.next_seq))

    async def _gap_timer(self, waiting_for: int) -> None:
        try:
            await asyncio.sleep(self.gap_s)
        except asyncio.CancelledError:
            return
        if (self.lock.locked() or self.next_seq != waiting_for
                or waiting_for in self.pending or not self.pending):
            return  # a running drain re-arms the timer when it finishes
        nxt = min(self.pending)
        for s in range(waiting_for, nxt):
            self.given_up.add(s)
        log.info("night %s: gave up seq %s..%s", self.sid, waiting_for, nxt - 1)
        self.next_seq = nxt
        self.gap_for = None
        self._kick()

    # ------------------------------------------------------------------ pipeline
    async def process(self, ev: dict) -> tuple[int, dict]:
        t = ev["type"]
        dt = parse_ts(ev["ts"]).astimezone(DHAKA)
        h = HEvent(ev["seq"], t, int(dt.timestamp()), ev)

        if t == "SESSION_START":
            self._record(h)
            return await self._load_rules(ev["config"]["rules"], initial=True)
        if t == "RULES_UPDATE":
            self._record(h)
            return await self._load_rules(ev["rules"], initial=False)
        if t == "ANALYST_VERDICT":
            self._verdict(ev)
            self._record(h)
            return ack()
        if t not in MONEY_TYPES:
            self._record(h)
            return ack()

        acct = ev["account_id"]
        amt = ev["amount"]

        if t in IN_TYPES:  # step 1
            self.balance[acct] += amt
            self._record(h)
            return 200, self._money(ev, "APPROVE", ["NONE"], [], [], {},
                                    f"APPROVE: incoming {t} of {amt} credited.")

        if acct in self.frozen:  # step 2
            self._record(h)
            return 200, self._money(ev, "DECLINE", ["ACCOUNT_FROZEN"], [], [], {},
                                    "DECLINE: the source account is frozen.")
        if self.balance[acct] < amt:  # step 3
            self._record(h)
            return 200, self._money(ev, "DECLINE", ["INSUFFICIENT_FUNDS"], [], [], {},
                                    f"DECLINE: available balance {self.balance[acct]} is lower than {amt}.")

        # step 4: rule engine
        ctx = {"balance": self.balance[acct], "dt": dt, "confirmed_fraud": self.confirmed_fraud}
        cache: dict[str, Any] = {}

        def get(name: str) -> Any:
            if name not in cache:
                cache[name] = compute_fact(name, h, self.history, ctx)
            return cache[name]

        matched: list[dict] = []
        for r in self.rules:
            if eval_cond(r["when"], get):
                matched.append(r)
                if r["stop"]:
                    break

        if matched:
            decision = max((r["then"]["decision"] for r in matched), key=lambda d: SEVERITY[d])
            # organizers' clarification: only rules whose decision is the winning one give reasons
            reasons: list[str] = []
            for r in matched:
                if r["then"]["decision"] != decision:
                    continue
                rc = r["then"]["reason"]
                if rc != "NONE" and rc not in reasons:
                    reasons.append(rc)
            if not reasons:
                reasons = ["NONE"]
        else:
            decision = self.default["decision"]
            reasons = [self.default["reason"]]
        matched_ids = [r["id"] for r in matched]

        # facts: every non-event fact any enabled rule reads
        names: list[str] = []
        for r in self.rules:
            facts_read(r["when"], names)
        facts = {}
        for n in names:
            if n.startswith("event."):
                continue
            v = get(n)
            facts[n] = None if v is MISSING else v

        # step 5: hold capacity
        if decision == "HOLD":
            hk = dt.strftime("%Y-%m-%dT%H")
            if self.hold_used.get(hk, 0) >= self.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_used[hk] = self.hold_used.get(hk, 0) + 1

        # step 6: freeze
        actions = []
        if decision == "DECLINE" and any(
                r["then"]["decision"] == "DECLINE" and r["then"]["freeze"] for r in matched):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        # step 7: apply
        to = None
        if t == "TRANSFER" and ev.get("rail") == "INTERNAL":
            to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.balance[acct] -= amt
            if to in self.balance:
                self.balance[to] += amt
        elif decision == "HOLD":
            self.balance[acct] -= amt
            self.holds[ev["seq"]] = {"account": acct, "amount": amt, "to": to, "open": True}

        self._record(h)
        expl = self._explain(decision, reasons, matched_ids, facts)
        return 200, self._money(ev, decision, reasons, matched_ids, actions, facts, expl)

    def _record(self, h: HEvent) -> None:
        self.history.append(h)
        self.by_seq[h.seq] = h

    def _money(self, ev, decision, reasons, matched, actions, facts, expl) -> dict:
        return {
            "decision": decision,
            "reason_codes": reasons,
            "matched_rules": matched,
            "actions": actions,
            "balance_after": self.balance[ev["account_id"]],
            "facts": facts,
            "explanation": expl,
        }

    @staticmethod
    def _explain(decision, reasons, matched, facts) -> str:
        fx = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        who = f"by {', '.join(matched)}" if matched else "by default (no rule matched)"
        return f"{decision} {who} ({', '.join(reasons)}); facts: {fx or 'none'}."

    def _verdict(self, ev: dict) -> None:
        ref = ev["ref_seq"]
        verdict = ev["verdict"]
        hold = self.holds.get(ref)
        if hold and hold["open"]:
            hold["open"] = False
            if verdict == "FRAUD":
                self.balance[hold["account"]] += hold["amount"]
            else:
                if hold["to"] in self.balance:
                    self.balance[hold["to"]] += hold["amount"]
        if verdict == "FRAUD":
            past = self.by_seq.get(ref)
            if past is not None and past.type == "TRANSFER":
                payee = past.ev.get("counterparty", {}).get("account_id")
                if payee is not None:
                    self.confirmed_fraud.add(payee)

    async def _load_rules(self, rs: dict, initial: bool) -> tuple[int, dict]:
        try:
            compiled = await compiler.compile_ruleset(rs)
        except Exception as e:  # noqa: BLE001
            log.warning("ruleset %s failed to compile: %r", rs.get("version"), e)
            if initial:
                self.rules = []
                d = rs.get("default") or {}
                self.default = {"decision": d.get("decision", "APPROVE"), "reason": d.get("reason", "NONE")}
            return 422, {"error": "COMPILATION_FAILED"}
        self.rules = compiled
        d = rs["default"]
        self.default = {"decision": d["decision"], "reason": d["reason"]}
        log.info("night %s: ruleset %s live: %s", self.sid, rs.get("version"),
                 json.dumps(compiled, ensure_ascii=False))
        return ack()


class Bank:
    def __init__(self):
        self.nights: dict[str, Night] = {}

    def check_session(self, ev: dict) -> Optional[str]:
        sid = ev["session_id"]
        if ev["type"] == "SESSION_START":
            if sid not in self.nights:
                self.nights[sid] = Night(sid, ev["config"])
            return None
        night = self.nights.get(sid)
        if night is None:
            return "UNKNOWN_SESSION"
        if ev["type"] in MONEY_TYPES:
            if ev["account_id"] not in night.accounts:
                return "UNKNOWN_ACCOUNT"
            if (ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL"
                    and ev["counterparty"]["account_id"] not in night.accounts):
                return "UNKNOWN_ACCOUNT"
        return None
