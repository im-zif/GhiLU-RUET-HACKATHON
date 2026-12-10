"""Asks every model in the stack to translate the Night 0 rules and compares with the published answer.

    python tests/check_models.py Night_Watch_Night_0.json

Needs the same API keys as the service. Shows, per model: OK / WRONG / ERROR and the time taken.
Put the models that are OK and fast first in NW_LLM_STACK.
"""
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nightwatch import compiler  # noqa: E402
from nightwatch.rules import validate_rule  # noqa: E402
from replay import ATO02, ATO03  # noqa: E402

EXPECTED = {"R-ATO-02": ATO02, "R-ATO-03": ATO03}


def rules_of(night):
    out = {}
    for d in night["deliveries"]:
        e = d["event"]
        rs = e.get("rules") or (e.get("config") or {}).get("rules")
        if rs:
            for r in rs["rules"]:
                out.setdefault(r["text"], r)
    # one id per text, so two wordings of the same rule can go in one request
    return [dict(r, id=f'{r["id"]}#{i}', base=r["id"]) for i, r in enumerate(out.values())]


async def main(path):
    rules = rules_of(json.loads(Path(path).read_text(encoding="utf-8")))
    await compiler.discover_models()
    for prov, ids in compiler.offered.items():
        print(f"{prov} offers: {', '.join(ids)}")
    print()
    for entry in compiler.STACK:
        if entry in compiler._dropped or not compiler._has_key(entry):
            print(f"SKIP  {entry} (no key or not offered)")
            continue
        t = time.monotonic()
        try:
            by_id = await compiler._ask(entry, rules, 30)
            elapsed = time.monotonic() - t
            bad = []
            for r in rules:
                got = validate_rule(r, by_id[r["id"]])
                want = validate_rule(r, EXPECTED[r["base"]])
                if got != want:
                    bad.append(r["id"])
            status = "OK   " if not bad else f"WRONG {bad}"
            if not bad and elapsed > compiler.ATTEMPT_S:
                status = "SLOW "  # correct, but too slow for the service's per-model limit
        except Exception as e:  # noqa: BLE001
            status = f"ERROR {type(e).__name__}: {str(e)[:120]}"
        print(f"{status}  {entry}  {time.monotonic() - t:.1f}s")


asyncio.run(main(sys.argv[1]))
