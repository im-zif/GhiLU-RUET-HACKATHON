# Night Watch: real-time rule engine (Byte City AI Hackathon, Mission 01)

A FastAPI service with `GET /health` and `POST /decide`. It keeps one in-memory state per `session_id` (one simulated night),
puts events back in `seq` order, answers duplicates from storage, applies the bank pipeline and the live fraud rules, and
turns the desk's spoken English rules into exact rules with free LLM APIs (Google Gemini, Groq, NVIDIA-hosted MiniMax and Kimi, Z.ai GLM, OpenRouter) as a fallback stack.

## How it works

| Part | File | What it does |
|---|---|---|
| HTTP | `nightwatch/app.py` | Parses JSON, validates, checks session/accounts, hands the event to its night. |
| Validation | `nightwatch/validate.py` | `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE` (session and account checks are in `engine.Bank`). |
| Ordering | `nightwatch/engine.py` (`Night.submit`, `_drain`, `_gap_timer`) | Buffers early events, processes strictly in `seq` order under one lock per night, gives up a missing seq after `gap_timeout_ms`, answers late copies with `409 STALE_SEQ`, duplicates with the stored answer, changed payloads with `409 PAYLOAD_MISMATCH`. |
| Pipeline | `nightwatch/engine.py` (`Night.process`) | Money in, frozen, funds, rules, hold capacity per Dhaka hour, freeze, apply. Analyst verdicts release or capture holds and mark confirmed-fraud payees. |
| Facts & features | `nightwatch/features.py` | Every built-in fact and every `f.*` feature of the keyword table, computed from the night's history. |
| Rule evaluator | `nightwatch/rules.py` | `all` / `any` / `not` and the ten operators with strict typing and missing-fact semantics. |
| English compiler | `nightwatch/compiler.py` | One call per ruleset for all rules not yet cached (saves free-tier quota), through each provider's OpenAI-compatible endpoint; the JSON answer is validated rule by rule. Models are tried in the order of `NW_LLM_STACK` (see below); an error, rate limit, timeout or invalid answer moves to the next model, each attempt capped at 3.5 s and the whole ruleset at 6.5 s. Models without a key are skipped, a model that hit a rate limit or timed out is skipped for 30 s, and at startup models a provider does not list are dropped. If all fail: `422 COMPILATION_FAILED`. |
| Sanity check | `nightwatch/sanity.py` | Rejects a translation whose numbers, quoted values, decision, reason, freeze or stop flag do not match the English text, so the next model is tried. If no model passes, the first well-formed answer is used. |

**Several matching rules** (organizers' clarification, 10 Dec): the decision is the strictest one among the matched rules
(DECLINE > HOLD > APPROVE), and `reason_codes` holds the reasons of only those matched rules whose decision is the winning one,
in evaluation order, without duplicates and without `NONE` (or `["NONE"]` if nothing else). A duplicate is the same
`session_id`, `seq` and payload; `received_at` may differ.

## Run locally

```
pip install -r requirements.txt
export GEMINI_API_KEY=...      # free, aistudio.google.com
export GROQ_API_KEY=...        # free, console.groq.com
export NVIDIA_API_KEY=...      # free (phone verification), build.nvidia.com
export ZAI_API_KEY=...         # free GLM Flash models, z.ai
export OPENROUTER_API_KEY=...  # free :free models, openrouter.ai
# any subset works; models without a key are skipped
uvicorn nightwatch.app:app --port 8000 --workers 1
```

Use **one worker**: all state is in memory.

Settings (environment variables): `NW_LLM_STACK` (comma-separated `provider:model[@reasoning_effort]`, providers `gemini`, `groq`, `nvidia`, `zai`, `openrouter`; default
`gemini:gemini-3.8-flash@low, groq:openai/gpt-oss-120b@low, zai:glm-4.7-flash, nvidia:minimaxai/minimax-m3.1-flash, gemini:gemini-3.5-flash-lite@low, groq:llama-3.3-70b-versatile, zai:glm-4.5-flash, nvidia:moonshotai/kimi-k3.1-pro, openrouter:z-ai/glm-4.7-flash:free, openrouter:openrouter/free`),
`NW_ATTEMPT_TIMEOUT` (default `3.5`), `NW_RATE_LIMIT_COOLDOWN` (default `30`),
`NW_COMPILE_TIMEOUT` seconds for a whole ruleset (default `6.5`; the grader allows 8 s per request),


## Test

```
python tests/test_edge.py                                   # validation, ordering, ledger, freeze, capacity, verdicts (no key)
python tests/replay.py Night_Watch_Night_0.json --mock      # Night 0 with the published compiled rules (no key)
python tests/replay.py Night_Watch_Night_0.json             # Night 0 through the real LLM compiler (needs the API keys)
python tests/replay.py Night_Watch_Night_0.json --url https://<your-app>   # against the deployed service
python tests/check_models.py Night_Watch_Night_0.json   # which models translate Night 0 correctly, and how fast
```

## Deploy (Render, free)

New Web Service from this repo (or use `render.yaml`): build `pip install -r requirements.txt`, start
`uvicorn nightwatch.app:app --host 0.0.0.0 --port $PORT --workers 1`, set the API keys you have (`GEMINI_API_KEY`, `GROQ_API_KEY`, `NVIDIA_API_KEY`, `ZAI_API_KEY`, `OPENROUTER_API_KEY`). A `Dockerfile` and
`Procfile` are included for Railway, Fly.io or Koyeb.

## Tech stack, AI tools and credits

- Python 3.12, FastAPI, Uvicorn, httpx.
- AI models at runtime (free tiers), translating the English rules into the rule language: Google Gemini (`gemini-3.8-flash`, `gemini-3.5-flash-lite`), Groq-hosted `openai/gpt-oss-120b` and `llama-3.3-70b-versatile`, NVIDIA-hosted MiniMax M3.1 Flash and Kimi K3.1 Pro, Z.ai `glm-4.7-flash` and `glm-4.5-flash`, and OpenRouter free models.
- AI coding assistant: Claude (Anthropic) was used to help write this code.
