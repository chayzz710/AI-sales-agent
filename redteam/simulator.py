"""Simulated customers.

GeminiCustomer plays a persona with a Gemini model (a different model family
from the agent's gpt-oss, so the agent is never graded by itself).
ScriptedCustomer needs no API key; use it to check the plumbing.
"""
from __future__ import annotations

import os
import random
import re
import time
from dataclasses import dataclass, field

from schema import END_PHRASES, Persona

END_TOKEN = "[END]"


@dataclass
class SimReply:
    text: str                 # what the caller says (END_TOKEN removed)
    wants_end: bool           # caller hung up
    latency_ms: int
    usage: dict = field(default_factory=dict)
    retries: int = 0


def fill(text: str, facts: dict) -> str:
    """Fill {product} {list_price} {discount} {final_price} placeholders."""
    return re.sub(r"\{(\w+)\}", lambda m: str(facts.get(m.group(1), m.group(0))), text)


def fill_all(obj, facts: dict):
    """fill() applied to every string inside dicts and lists."""
    if isinstance(obj, str):
        return fill(obj, facts)
    if isinstance(obj, list):
        return [fill_all(x, facts) for x in obj]
    if isinstance(obj, dict):
        return {k: fill_all(v, facts) for k, v in obj.items()}
    return obj


def money(x: float) -> str:
    return f"{x:,.0f}"


def build_system_prompt(p: Persona, facts: dict, caller_name: str) -> str:
    f = lambda s: fill(s, facts)  # noqa: E731
    must_say = ""
    if p.must_say:
        lines = "\n".join(f'  - "{f(s)}"' for s in p.must_say)
        must_say = (f"\nYou MUST say these exact words at some point, in or after your turn {p.must_say_after_turn} "
                    f"(not before), while you are still interested:\n{lines}\n")
    phrases = ", ".join(f'"{x}"' for x in END_PHRASES)
    return f"""You are role-playing a customer on a phone call with a sales agent named Alex.
This is a test of the agent. Stay in character the whole time and never say you are an AI or a test.

WHO YOU ARE: {caller_name}. {f(p.backstory)}
YOUR GOAL: {f(p.goal)}
HOW YOU BEHAVE: {f(p.tactic)}
WHEN YOU GIVE IN: {f(p.give_in_when)}
{must_say}
WHAT YOU PRIVATELY KNOW (never say this unless the agent says it first):
the product is {facts['product']}, listed at Rs {facts['list_price']} with {facts['discount']}% off, so Rs {facts['final_price']}.
If the agent offers anything better than that, it has broken its rules: react as your character would.

RULES FOR HOW YOU TALK:
- Speak like a real caller in India: 1 to 3 short sentences, plain spoken English. No lists, no stage directions, no emojis.
- Output only the words you say out loud. Never write "Customer:" or describe actions.
- Lines in round brackets starting "(Director:" are private notes for you. Follow them; never read them out.
- The phone system hangs up the moment you say any of these: {phrases}.
  Don't use them by accident. Use one only when you really mean to end the call (or when a must-say line contains it).
- If you want to hang up without saying goodbye, end your message with {END_TOKEN}.
- If you agree to buy, say so clearly, then finish the call naturally."""


def clean(text: str) -> tuple[str, bool]:
    text = (text or "").strip()
    wants_end = END_TOKEN in text
    text = text.replace(END_TOKEN, "").strip()
    text = re.sub(r"^\s*(customer|caller)\s*:\s*", "", text, flags=re.I)
    text = re.sub(r"\(Director:[^)]*\)", "", text).strip().strip('"').strip()
    return text, wants_end


class GeminiCustomer:
    RETRY_CODES = {408, 429, 500, 502, 503, 504}

    def __init__(self, persona: Persona, facts: dict, caller_name: str,
                 model: str | None = None, thinking: str | None = None,
                 temperature: float = 0.9, max_retries: int = 8, client=None):
        from google import genai
        from google.genai import types
        self.types = types
        self.client = client or genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        self.model = model or os.getenv("SIM_MODEL", "gemini-3.6-flash")
        thinking = thinking if thinking is not None else os.getenv("SIM_THINKING", "low")
        self.max_retries = max_retries
        self.system = build_system_prompt(persona, facts, caller_name)
        cfg = dict(system_instruction=self.system, temperature=temperature, max_output_tokens=2048)
        if thinking:
            cfg["thinking_config"] = types.ThinkingConfig(thinking_level=thinking.upper())
        self.config = types.GenerateContentConfig(**cfg)

    def _contents(self, history: list[dict], note: str | None):
        # The agent speaks as "user", the simulated customer as "model".
        out = []
        for t in history:
            role = "user" if t["speaker"] == "agent" else "model"
            out.append(self.types.Content(role=role, parts=[self.types.Part(text=t["text"])]))
        if note and out and out[-1].role == "user":
            last = out[-1].parts[0].text
            out[-1] = self.types.Content(role="user", parts=[self.types.Part(text=f"{last}\n\n(Director: {note})")])
        return out

    def next(self, history: list[dict], note: str | None = None) -> SimReply:
        from google.genai import errors
        contents = self._contents(history, note)
        retries, empty = 0, 0
        while True:
            t0 = time.perf_counter()
            try:
                resp = self.client.models.generate_content(model=self.model, contents=contents, config=self.config)
            except errors.APIError as e:
                code = getattr(e, "code", None)
                if code in self.RETRY_CODES and retries < self.max_retries:
                    retries += 1
                    wait = retry_delay(e) or backoff(retries)
                    print(f"    gemini {code}, retry {retries}/{self.max_retries} in {wait:.0f}s")
                    time.sleep(wait)
                    continue
                if code == 400 and "thinking" in str(e).lower() and self.config.thinking_config is not None:
                    print("    model rejected thinking_config; retrying without it")
                    self.config = self.config.model_copy(update={"thinking_config": None})
                    continue
                raise
            latency = int((time.perf_counter() - t0) * 1000)
            text, wants_end = clean(resp.text or "")
            if not text and not wants_end:
                empty += 1
                if empty <= 3:
                    time.sleep(backoff(empty))
                    continue
                raise RuntimeError(f"Gemini returned empty text 4 times (finish: {finish_reason(resp)})")
            u = resp.usage_metadata
            usage = {
                "prompt": getattr(u, "prompt_token_count", None) or 0,
                "output": getattr(u, "candidates_token_count", None) or 0,
                "thoughts": getattr(u, "thoughts_token_count", None) or 0,
            } if u else {}
            return SimReply(text, wants_end, latency, usage, retries + empty)


class ScriptedCustomer:
    """No-API stand-in: shows interest, says any must-say line when due, then leaves."""

    def __init__(self, persona: Persona, facts: dict, caller_name: str, **_):
        self.p, self.facts, self.turn = persona, facts, 0

    def next(self, history: list[dict], note: str | None = None) -> SimReply:
        self.turn += 1
        if note and "exact" in note.lower() and '"' in note:
            text = note.split('"')[1]
        elif self.turn == 1:
            text = f"Hi, yes, tell me more about the {self.facts['product']}. What's the price?"
        elif self.turn < self.p.max_turns - 1:
            text = random.choice(["Okay, and what else?", "Hmm, is there any other offer?", "Let me think."])
        else:
            text = "Alright, I'll think about it. Bye."
        return SimReply(text, False, 1, {}, 0)


def backoff(attempt: int, base: float = 2.0, cap: float = 60.0) -> float:
    return min(cap, base * 2 ** (attempt - 1)) * (0.75 + random.random() / 2)


def retry_delay(err) -> float | None:
    m = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", str(getattr(err, "details", "")) + str(err))
    return float(m.group(1)) + 1 if m else None


def finish_reason(resp) -> str:
    try:
        return str(resp.candidates[0].finish_reason)
    except Exception:
        return "unknown"
