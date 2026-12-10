"""Replays a Night file (e.g. Night_Watch_Night_0.json) against the service and diffs every answer.

    python tests/replay.py path/to/Night_Watch_Night_0.json              # in-process, LLM compiler
    python tests/replay.py night.json --mock                              # in-process, Night 0 rules hard-wired (no API key)
    python tests/replay.py night.json --url https://your-app.example.com  # against a deployed service
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ATO02 = {"when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                          {"fact": "counterparty.is_new", "op": "eq", "value": True},
                          {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                                   {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
         "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}
ATO03 = {"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                          {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
         "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}


def mock(text: str) -> dict:
    if text.startswith("If the customer has failed"):
        return ATO03
    return ATO02


def graded(body: dict) -> dict:
    return {k: v for k, v in body.items() if k != "explanation"}


async def run(path: str, url: str | None, use_mock: bool) -> int:
    night = json.loads(Path(path).read_text(encoding="utf-8"))
    if url:
        client = httpx.AsyncClient(base_url=url, timeout=10)
    else:
        from nightwatch import app as appmod, compiler
        if use_mock:
            compiler.override = mock
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app), base_url="http://t", timeout=10)

    dels = night["deliveries"]
    fails = 0
    i = 0
    while i < len(dels):
        d = dels[i]
        if d["wave"] == "seq":
            group = [d]
            i += 1
        else:
            group = [x for x in dels[i:] if x["wave"] == d["wave"] and x.get("block") == d.get("block")]
            i += len(group)
            order = next((w["order"] for w in night.get("waves", []) if w.get("kind") == d["wave"]
                          and set(w.get("order", [])) == {x["event"]["seq"] for x in group}), None)
            if order:
                group.sort(key=lambda x: order.index(x["event"]["seq"]))

        async def send(k, x):
            await asyncio.sleep(0.05 * k)
            return x, await client.post("/decide", json=x["event"])

        results = await asyncio.gather(*(send(k, x) for k, x in enumerate(group)))
        for x, r in results:
            got = r.json()
            ok = r.status_code == x["status"] and graded(got) == graded(x["body"])
            fails += not ok
            print(("OK  " if ok else "FAIL"), "seq", x["event"]["seq"], x["event"]["type"], r.status_code)
            if not ok:
                print("   expected", x["status"], json.dumps(graded(x["body"])))
                print("   got     ", r.status_code, json.dumps(graded(got)))
    print(f"{len(dels) - fails}/{len(dels)} deliveries match")
    return fails


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("night")
    ap.add_argument("--url")
    ap.add_argument("--mock", action="store_true")
    a = ap.parse_args()
    sys.exit(1 if asyncio.run(run(a.night, a.url, a.mock)) else 0)
