# Night Watch: real-time rule engine (Byte City AI Hackathon, Mission 01)

A FastAPI service with `GET /health` and `POST /decide`. It keeps one in-memory state per `session_id` (one simulated night),
puts events back in `seq` order, answers duplicates from storage, applies the bank pipeline and the live fraud rules, and
turns the desk's spoken English rules into exact rules with xAI Grok models (a three-model fallback stack).

## How it works

| Part | File | What it does |
|---|---|---|
| HTTP | `nightwatch/app.py` | Parses JSON, validates, checks session/accounts, hands the event to its night. |
| Validation | `nightwatch/validate.py` | `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE` (session and account checks are in `engine.Bank`). |
| Ordering | `nightwatch/engine.py` (`Night.submit`, `_drain`, `_gap_timer`) | Buffers early events, processes strictly in `seq` order under one lock per night, gives up a missing seq after `gap_timeout_ms`, answers late copies with `409 STALE_SEQ`, duplicates with the stored answer, changed payloads with `409 PAYLOAD_MISMATCH`. |
| Pipeline | `nightwatch/engine.py` (`Night.process`) | Money in, frozen, funds, rules, hold capacity per Dhaka hour, freeze, apply. Analyst verdicts release or capture holds and mark confirmed-fraud payees. |
| Facts & features | `nightwatch/features.py` | Every built-in fact and every `f.*` feature of the keyword table, computed from the night's history. |
| Rule evaluator | `nightwatch/rules.py` | `all` / `any` / `not` and the ten operators with strict typing and missing-fact semantics. |
| English compiler | `nightwatch/compiler.py` | One Grok call per enabled rule (in parallel, cached by text) that returns the compiled rule as JSON, then validated. Models are tried in order (`grok-4.7`, then `grok-4.6`, then `grok-4.5`): an error, timeout or invalid answer moves to the next model with the time that is left. If all fail: `422 COMPILATION_FAILED`. |

**Assumption.** When several rules match without a stop, the decision is the most severe one (DECLINE > HOLD > APPROVE),
and `reason_codes` are the matched rules' reasons in evaluation order, without duplicates and without `NONE` (or `["NONE"]` if
nothing else). The statement does not spell this out. Change it in `Night.process` if the organizers clarify.

## Run locally

```
pip install -r requirements.txt
export XAI_API_KEY=...              # needed to compile English rules
uvicorn nightwatch.app:app --port 8000 --workers 1
```

Use **one worker**: all state is in memory.

Settings (environment variables): `GROK_MODELS` (comma-separated fallback order, default `grok-4.7,grok-4.6,grok-4.5`),
`NW_COMPILE_TIMEOUT` seconds for a whole ruleset (default `6.5`; the grader allows 8 s per request),
`NW_FALLBACK_RESERVE` seconds kept back for each later model (default `1.5`), `XAI_BASE_URL` (default `https://api.x.ai/v1`).

## Test

```
python tests/test_edge.py                                   # validation, ordering, ledger, freeze, capacity, verdicts (no key)
python tests/replay.py Night_Watch_Night_0.json --mock      # Night 0 with the published compiled rules (no key)
python tests/replay.py Night_Watch_Night_0.json             # Night 0 through the real Grok compiler (needs XAI_API_KEY)
python tests/replay.py Night_Watch_Night_0.json --url https://<your-app>   # against the deployed service
```

## Deploy (Render, free)

New Web Service from this repo (or use `render.yaml`): build `pip install -r requirements.txt`, start
`uvicorn nightwatch.app:app --host 0.0.0.0 --port $PORT --workers 1`, set `XAI_API_KEY`. A `Dockerfile` and
`Procfile` are included for Railway, Fly.io or Koyeb.

## Tech stack, AI tools and credits

- Python 3.12, FastAPI, Uvicorn, httpx.
- AI models at runtime: xAI Grok (`grok-4.7`, `grok-4.6`, `grok-4.5` via the xAI API) translate the English rules into the rule language.
- AI coding assistant: Claude (Anthropic) was used to help write this code.
