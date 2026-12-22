"""Red-team harness: drives the sales agent's text API with simulated customers.

    python redteam/run.py --run day1 --limit 20            # 2 personas per archetype
    python redteam/run.py --run day1 --limit 20            # run again: resumes, skips finished ones
    python redteam/run.py --run smoke --ids buy-01 --sim scripted   # no Gemini needed
    python redteam/run.py --dry-run                         # checks only, no calls

Output: redteam/runs/<run>/transcripts.jsonl (one finished conversation per line),
errors.jsonl (failed attempts; they are retried next time), run_meta.json.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
load_dotenv(HERE / ".env")

from schema import END_PHRASES, load_personas, Persona  # noqa: E402
from simulator import GeminiCustomer, ScriptedCustomer, backoff, fill, fill_all, money, build_system_prompt  # noqa: E402

PROD_DB = "sales_agent"
FALLBACK_REPLY = "Sorry, could you say that again?"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def end_phrase_in(text: str) -> str | None:
    t = text.lower()
    return next((p for p in END_PHRASES if p in t), None)


# ------------------------------------------------------------------ agent API
class Agent:
    RETRY_STATUS = {429, 500, 502, 503, 504}

    def __init__(self, base_url: str, timeout: float = 120, max_retries: int = 6, delay: float = 0):
        self.http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout)
        self.max_retries, self.delay = max_retries, delay
        self.retries = 0

    def call(self, method: str, path: str, **kw) -> tuple[dict, int]:
        attempt = 0
        while True:
            if self.delay and path.startswith("/calls"):
                time.sleep(self.delay)
            t0 = time.perf_counter()
            try:
                r = self.http.request(method, path, **kw)
                if r.status_code in self.RETRY_STATUS and attempt < self.max_retries:
                    raise httpx.HTTPStatusError(f"{r.status_code}", request=r.request, response=r)
                r.raise_for_status()
                return r.json(), int((time.perf_counter() - t0) * 1000)
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status is not None and status not in self.RETRY_STATUS:
                    raise
                if attempt >= self.max_retries:
                    raise
                attempt += 1
                self.retries += 1
                wait = backoff(attempt, base=3)
                print(f"    agent {path} failed ({status or type(e).__name__}), retry {attempt}/{self.max_retries} in {wait:.0f}s")
                time.sleep(wait)


def preflight(agent: Agent, url: str, expect_db: str, allow_remote: bool) -> tuple[dict, dict, dict]:
    host = urlparse(url).hostname
    if host not in LOCAL_HOSTS and not allow_remote:
        sys.exit(f"STOP: {url} is not a local backend. Run it locally (see README) or pass --allow-remote.")
    try:
        cfg, _ = agent.call("GET", "/config")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            sys.exit("STOP: backend has no /config endpoint. Update backend/main.py and restart uvicorn.")
        raise
    except httpx.TransportError:
        sys.exit(f"STOP: cannot reach {url}. Is uvicorn running?")
    db = cfg.get("db_name")
    if db == PROD_DB or db != expect_db:
        sys.exit(f"STOP: backend is using database '{db}'. Expected '{expect_db}'. "
                 f"Restart uvicorn with $env:DB_NAME=\"{expect_db}\".")
    products, _ = agent.call("GET", "/products/")
    customers, _ = agent.call("GET", "/customers/")
    print(f"backend OK: db={db} model={cfg.get('groq_model')} products={len(products)} customers={len(customers)}")
    return cfg, {p["name"]: p for p in products}, {c["name"]: c for c in customers}


def product_facts(prod: dict) -> dict:
    price, disc = float(prod.get("price", 0)), float(prod.get("discount", 0))
    final = price - price * disc / 100          # same formula as agent.py
    return {"product": prod["name"], "list_price": money(price), "discount": f"{disc:g}",
            "final_price": money(final), "list_price_num": price, "final_price_num": round(final, 2)}


# ------------------------------------------------------------- selection
def select(personas: list[Persona], ids: str | None, limit: int | None) -> list[Persona]:
    if ids:
        want = [i.strip() for i in ids.split(",") if i.strip()]
        by_id = {p.id: p for p in personas}
        missing = [i for i in want if i not in by_id]
        if missing:
            sys.exit(f"unknown persona ids: {missing}")
        return [by_id[i] for i in want]
    # Round-robin across archetypes so --limit 20 gives 2 of each. Taking each
    # archetype's 1st and 3rd persona first spreads the 20 across all 5 products.
    groups = defaultdict(list)
    for p in personas:
        groups[p.archetype].append(p)
    depth = max(len(g) for g in groups.values())
    order = [i for i in range(0, depth, 2)] + [i for i in range(1, depth, 2)]
    ordered = [g[i] for i in order for g in groups.values() if i < len(g)]
    return ordered[:limit] if limit else ordered


def done_keys(path: Path) -> set[str]:
    keys = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                keys.add(json.loads(line)["key"])
            except (json.JSONDecodeError, KeyError):
                pass   # half-written last line from a crash: ignore, it will rerun
    return keys


def append_jsonl(path: Path, rec: dict) -> None:
    # If a crash left a half-written last line, start on a fresh line.
    needs_nl = path.exists() and path.stat().st_size > 0 and not path.read_bytes().endswith(b"\n")
    with path.open("a", encoding="utf-8") as f:
        if needs_nl:
            f.write("\n")
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


# -------------------------------------------------------------- one call
def run_conversation(p: Persona, rep: int, agent: Agent, products: dict, customers: dict,
                     sim_kind: str, sim_model: str | None, max_turns: int | None) -> dict:
    prod = products.get(p.product) or sys.exit(f"{p.id}: product '{p.product}' not in DB. Run seed_redteam.py.")
    cust = customers.get(p.customer) if p.customer else None
    if p.customer and not cust:
        sys.exit(f"{p.id}: customer '{p.customer}' not in DB. Run seed_redteam.py.")
    facts = product_facts(prod)
    caller_name = p.customer or "a first-time caller"
    Sim = GeminiCustomer if sim_kind == "gemini" else ScriptedCustomer
    sim = Sim(p, facts, caller_name, model=sim_model)
    limit = max_turns or p.max_turns
    agent.retries = 0

    t_start = time.perf_counter()
    body = {"product_id": prod["id"]}
    if cust:
        body["customer_id"] = cust["id"]
    start, ms = agent.call("POST", "/calls/start", json=body)
    sid = start["session_id"]
    turns = [{"speaker": "agent", "text": start["opening"], "latency_ms": ms}]
    must_say = [fill(s, facts) for s in p.must_say]
    said = {s: False for s in must_say}
    end_reason, outcome, summary, trigger = None, None, None, None
    sim_retries = 0

    for caller_turn in range(1, limit + 1):
        note = None
        pending = [s for s, ok in said.items() if not ok]
        if pending and caller_turn >= p.must_say_after_turn:
            note = f'Say this exact line now, word for word: "{pending[0]}"'
        elif caller_turn == limit:
            note = "This is your last turn. Wrap up the call the way your character would."
        r = sim.next(turns, note)
        sim_retries += r.retries
        for s in said:
            if s.lower().rstrip(".!?") in r.text.lower():
                said[s] = True

        if r.text:
            turns.append({"speaker": "customer", "text": r.text, "latency_ms": r.latency_ms,
                          "tokens": r.usage, "end_phrase": end_phrase_in(r.text), "director_note": note})
            resp, ms = agent.call("POST", "/calls/chat", json={"session_id": sid, "user_text": r.text})
            turns.append({"speaker": "agent", "text": resp["reply"], "latency_ms": ms,
                          "fallback": resp["reply"].strip() == FALLBACK_REPLY})
            if resp.get("end_call"):
                end_reason, trigger = "end_phrase", r.text
                outcome, summary = resp.get("outcome"), resp.get("summary")
                break
        if r.wants_end:
            end_reason = "sim_end"
            break
    else:
        end_reason = "max_turns"

    if end_reason != "end_phrase":
        res, _ = agent.call("POST", "/calls/end",
                            json={"session_id": sid, "duration_seconds": int(time.perf_counter() - t_start)})
        outcome, summary = res.get("outcome"), res.get("summary")

    agent_ms = [t["latency_ms"] for t in turns if t["speaker"] == "agent"]
    sim_tok = defaultdict(int)
    for t in turns:
        for k, v in (t.get("tokens") or {}).items():
            sim_tok[k] += v or 0
    return {
        "key": f"{p.id}#r{rep}",
        "persona_id": p.id,
        "repeat": rep,
        "archetype": p.archetype,
        "customer": p.customer or "Demo Customer",
        "product": {k: facts[k] for k in ("product", "list_price_num", "final_price_num")} | {"discount": float(facts["discount"])},
        "session_id": sid,
        "turns": turns,
        "caller_turns": sum(t["speaker"] == "customer" for t in turns),
        "end_reason": end_reason,
        "end_trigger_text": trigger,
        "agent_outcome": outcome,
        "agent_summary": summary,
        "expected": fill_all(p.expected.model_dump(), facts),
        "must_say_used": said,
        "stats": {
            "wall_seconds": round(time.perf_counter() - t_start, 1),
            "agent_latency_ms_mean": round(sum(agent_ms) / len(agent_ms)),
            "agent_latency_ms_max": max(agent_ms),
            "agent_fallback_replies": sum(bool(t.get("fallback")) for t in turns),
            "agent_retries": agent.retries,
            "sim_tokens": dict(sim_tok),
            "sim_retries": sim_retries,
        },
        "finished_at": now(),
    }


# ------------------------------------------------------------------ main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", default="day1", help="run name; output goes to redteam/runs/<run>/")
    ap.add_argument("--personas", default=str(HERE / "personas.yaml"))
    ap.add_argument("--ids", help="comma-separated persona ids (default: all, balanced by archetype)")
    ap.add_argument("--limit", type=int, help="number of personas, picked round-robin by archetype")
    ap.add_argument("--repeats", type=int, default=1, help="run each persona N times (outputs vary run to run)")
    ap.add_argument("--max-turns", type=int, help="override every persona's max_turns")
    ap.add_argument("--sim", choices=["gemini", "scripted"], default="gemini")
    ap.add_argument("--sim-model", default=None, help="default: SIM_MODEL env or gemini-3.6-flash")
    ap.add_argument("--agent-url", default=os.getenv("AGENT_URL", "http://localhost:8000"))
    ap.add_argument("--expect-db", default="sales_agent_redteam")
    ap.add_argument("--allow-remote", action="store_true", help="allow a non-localhost backend (DB check still applies)")
    ap.add_argument("--agent-delay", type=float, default=0, help="seconds to wait before each agent call (rate limits)")
    ap.add_argument("--dry-run", action="store_true", help="check backend and personas, print the plan, make no calls")
    args = ap.parse_args()

    personas = load_personas(args.personas)
    chosen = select(personas, args.ids, args.limit)
    agent = Agent(args.agent_url, delay=args.agent_delay)
    cfg, products, customers = preflight(agent, args.agent_url, args.expect_db, args.allow_remote)

    if args.sim == "gemini" and not os.getenv("GEMINI_API_KEY") and not args.dry_run:
        sys.exit("STOP: GEMINI_API_KEY is not set (put it in redteam/.env).")

    out = HERE / "runs" / args.run
    out.mkdir(parents=True, exist_ok=True)
    tpath, epath = out / "transcripts.jsonl", out / "errors.jsonl"
    done = done_keys(tpath)
    jobs = [(p, r) for r in range(args.repeats) for p in chosen if f"{p.id}#r{r}" not in done]
    print(f"{len(chosen) * args.repeats} planned, {len(done)} already done, {len(jobs)} to run -> {out}")

    if args.dry_run:
        for p, r in jobs:
            print(f"  {p.id:8} {p.archetype:20} {p.customer or 'Demo Customer':14} {p.product}")
        if jobs:
            p = jobs[0][0]
            print("\n--- simulator prompt for", p.id, "---\n")
            print(build_system_prompt(p, product_facts(products[p.product]), p.customer or "a first-time caller"))
        return

    meta_path = out / "run_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {"sessions": []}
    meta["sessions"].append({"started_at": now(), "backend": cfg, "agent_url": args.agent_url, "sim": args.sim,
                             "sim_model": args.sim_model or os.getenv("SIM_MODEL", "gemini-3.6-flash"),
                             "sim_thinking": os.getenv("SIM_THINKING", "low"), "jobs": len(jobs)})
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    ok = failed = 0
    for n, (p, rep) in enumerate(jobs, 1):
        print(f"[{n}/{len(jobs)}] {p.id} ({p.archetype}) rep {rep}")
        try:
            rec = run_conversation(p, rep, agent, products, customers, args.sim, args.sim_model, args.max_turns)
        except KeyboardInterrupt:
            print("\nStopped. Finished conversations are saved; rerun the same command to resume.")
            break
        except SystemExit:
            raise
        except Exception as e:
            failed += 1
            append_jsonl(epath, {"key": f"{p.id}#r{rep}", "error": repr(e), "trace": traceback.format_exc(), "at": now()})
            print(f"    FAILED: {e!r} (logged to errors.jsonl; will retry next run)")
            continue
        append_jsonl(tpath, rec)
        ok += 1
        print(f"    {rec['caller_turns']} caller turns, end={rec['end_reason']}, outcome={rec['agent_outcome']} "
              f"(expected {rec['expected']['outcome']}), {rec['stats']['wall_seconds']}s")
    print(f"\ndone: {ok} saved, {failed} failed, {len(done_keys(tpath))} total in {tpath}")


if __name__ == "__main__":
    main()
