# Night Watch: real-time rule engine (Byte City AI Hackathon, Mission 01)

A FastAPI service with `GET /health` and `POST /decide`. It keeps one in-memory state per `session_id` (one simulated night),
puts events back in `seq` order, answers duplicates from storage, applies the bank pipeline and the live fraud rules, and
turns the desk's spoken English rules into exact rules with free LLM APIs used as a fallback stack (Groq first, then Google Gemini and Z.ai GLM).

## How it works

| Part | File | What it does |
|---|---|---|
| HTTP | `nightwatch/app.py` | Parses JSON, validates, checks session/accounts, hands the event to its night. |
| Validation | `nightwatch/validate.py` | `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE` (session and account checks are in `engine.Bank`). |
| Ordering | `nightwatch/engine.py` (`Night.submit`, `_drain`, `_gap_timer`) | Buffers early events, processes strictly in `seq` order under one lock per night, gives up a missing seq after `gap_timeout_ms`, answers late copies with `409 STALE_SEQ`, duplicates with the stored answer, changed payloads with `409 PAYLOAD_MISMATCH`. |
| Pipeline | `nightwatch/engine.py` (`Night.process`) | Money in, frozen, funds, rules, hold capacity per Dhaka hour, freeze, apply. Analyst verdicts release or capture holds and mark confirmed-fraud payees. |
| Facts & features | `nightwatch/features.py` | Every built-in fact and every `f.*` feature of the keyword table, computed from the night's history. |
| Rule evaluator | `nightwatch/rules.py` | `all` / `any` / `not` and the ten operators with strict typing and missing-fact semantics. |
| English compiler | `nightwatch/compiler.py` | One call per ruleset for all rules not yet cached (saves free-tier quota), through each provider's OpenAI-compatible endpoint; the JSON answer is validated rule by rule. Models are tried in the order of `NW_LLM_STACK` (see below); an error, rate limit, timeout or invalid answer moves to the next model, each attempt capped at 3.5 s and the whole ruleset at 6.5 s. Models without a key are skipped, a model that hit a rate limit or timed out is skipped for 30 s, a model that answers 4xx (for example an unknown model) is skipped for 10 minutes, and at startup the models each provider offers are logged. If all fail: `422 COMPILATION_FAILED`. |
| Sanity check | `nightwatch/sanity.py` | Rejects a translation whose numbers, quoted values, decision, reason, freeze or stop flag do not match the English text, so the next model is tried. If no model passes, the first well-formed answer is used. |

**Several matching rules** (organizers' clarification, 10 Dec): the decision is the strictest one among the matched rules
(DECLINE > HOLD > APPROVE), and `reason_codes` holds the reasons of only those matched rules whose decision is the winning one,
in evaluation order, without duplicates and without `NONE` (or `["NONE"]` if nothing else). A duplicate is the same
`session_id`, `seq` and payload; `received_at` may differ.

## Run locally

```
pip install -r requirements.txt
# put the keys in a .env file (copy .env.example) or export them:
export GROQ_API_KEY=...        # free, console.groq.com
export GEMINI_API_KEY=...      # free, aistudio.google.com
export ZAI_API_KEY=...         # free GLM Flash models, z.ai
# optional: NVIDIA_API_KEY, OPENROUTER_API_KEY. Any subset works; models without a key are skipped
uvicorn nightwatch.app:app --port 8000 --workers 1
```

Use **one worker**: all state is in memory.

Settings (environment variables): `NW_LLM_STACK` (comma-separated `provider:model[@reasoning_effort]`, providers `gemini`, `groq`, `nvidia`, `zai`, `openrouter`;
the default list is `DEFAULT_STACK` in `nightwatch/compiler.py`, starting with Groq `openai/gpt-oss-120b`),
`NW_ATTEMPT_TIMEOUT` (default `3.5`), `NW_RATE_LIMIT_COOLDOWN` (default `30`), `NW_BROKEN_COOLDOWN` (default `600`),
`NW_COMPILE_TIMEOUT` seconds for a whole ruleset (default `6.5`; the grader allows 8 s per request).

## Test

```
python tests/test_edge.py                                   # validation, ordering, ledger, freeze, capacity, verdicts (no key)
python tests/replay.py Night_Watch_Night_0.json --mock      # Night 0 with the published compiled rules (no key)
python tests/replay.py Night_Watch_Night_0.json             # Night 0 through the real LLM compiler (needs the API keys)
python tests/replay.py Night_Watch_Night_0.json --url https://<your-app>   # against the deployed service
python tests/check_models.py Night_Watch_Night_0.json       # which models translate Night 0 correctly, and how fast
```

## Deploy (Render, free)

New Web Service from this repo (or use `render.yaml`): build `pip install -r requirements.txt`, start
`uvicorn nightwatch.app:app --host 0.0.0.0 --port $PORT --workers 1`, set the API keys as environment variables (`GROQ_API_KEY`, `GEMINI_API_KEY`, `ZAI_API_KEY`; optional `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`). If the code is in a subfolder of the repo, set Render's Root Directory to it. A `Dockerfile` and
`Procfile` are included for Railway, Fly.io or Koyeb.

## Results

- Night 0 (`Night_Watch_Night_0.json`), replayed against the deployed service with real LLM translation: **7/7 deliveries match** (status and body).
- `tests/test_edge.py`: 30+ checks pass (validation codes, duplicates incl. a duplicate arriving mid-processing, payload mismatch, out-of-order waves, 1.5 s gap give-up and `STALE_SEQ`, 30 parallel withdrawals without overdraft, FREEZE, hold capacity, analyst verdicts, confirmed-fraud payees, multi-rule decisions per the organizers' clarification).
- Load: 8 nights at once, 31 concurrent events each, worst answer 0.07 s (rules engine only).
- `tests/check_models.py` on Night 0 (10 Dec): Groq `gpt-oss-120b`, `qwen3.8-27b`, `gpt-oss-20b` correct in 1-2 s, so they lead the stack.

## Design decisions

- **One lock per night, strict seq order.** Every event is applied in `seq` order under the night's lock, so balances can never race; early events wait (at most `gap_timeout_ms`) inside their own HTTP request.
- **Features computed on demand from the full history,** so a rule added mid-night sees everything that already happened.
- **LLM only for translation, never for decisions.** Decisions are deterministic code; the model just turns English into the JSON rule language, and the result is schema-validated and sanity-checked against the text (numbers, quoted values, outcome words).
- **Free-tier resilience:** one call per ruleset, translations cached by text, fallback across providers, cool-downs for rate-limited or overloaded models.

## Team

Both members designed, built, tested and deployed every part of this project together.

| Member | GitHub |
|---|---|
| Pracurjo Chowdhury (team leader) | InsanePrach12 |
| Imtiaz Asif | im-zif |

## Tech stack, AI tools and credits

- Python 3.12, FastAPI, Uvicorn, httpx.
- AI models at runtime (free tiers), translating the English rules into the rule language: Groq-hosted `openai/gpt-oss-120b`, `qwen/qwen3.8-27b` and `openai/gpt-oss-20b` first, then Google Gemini Flash models and Z.ai GLM Flash models as fallbacks.
- AI coding assistant: Claude (Anthropic) was used to help write this code.
