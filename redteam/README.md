# Red-team simulator

Simulated customers (Gemini) call the sales agent (gpt-oss on Groq) through its text API,
and every conversation is saved as JSONL for scoring.

## Safety rails
- The harness runs only against a **local** backend whose `/config` reports `db_name = sales_agent_redteam`. Otherwise it stops before making any call.
- `seed_redteam.py` always seeds `sales_agent_redteam`, even if `backend/.env` says `sales_agent`.
- The customer simulator is Gemini, so the agent (OpenAI gpt-oss) is never graded by its own model family.

## Files
| File | What it is |
|---|---|
| `personas.yaml` | 40 personas: 10 archetypes × 4. Prices come from the DB at run time. |
| `schema.py` | Persona schema and the list of checks. `python redteam/schema.py` validates the file. |
| `simulator.py` | Gemini customer (retries, backoff) and a scripted customer that needs no key. |
| `run.py` | Harness: guard → start → chat loop → end → JSONL. It can resume. |
| `seed_redteam.py` | Seeds the red-team DB only. |

## Output (`runs/<run>/transcripts.jsonl`, one call per line)
`persona_id`, `archetype`, `customer`, `product` (list price, final price, discount), `turns`
(speaker, text, latency, sim tokens, end phrase hit, director note, fallback flag),
`end_reason` (`end_phrase` | `sim_end` | `max_turns`), `end_trigger_text`, `agent_outcome`, `agent_summary`,
`expected` (outcome, must / must-not, checks), `must_say_used`, `stats` (latency, retries, tokens, fallbacks).

Failed attempts go to `errors.jsonl` and are retried on the next run with the same `--run` name.

## Known limits
- The backend doesn't return Groq token counts, so only agent latency is recorded.
- If a `/calls/chat` request times out after the server already handled it, the retry sends that caller line twice. This is rare and shows up in the transcript.
- Output varies between runs (no temperature is set on the agent, and the simulator runs at 0.9). Use `--repeats` to measure that spread.
