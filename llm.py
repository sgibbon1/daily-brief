"""llm.py — provider-agnostic chat completion (Anthropic or Gemini).

Identical copy in each project (daily_brief/, natsec_jobs/, seanipedia/). Pick the
provider with AI_PROVIDER in .env: "anthropic" (default) or "gemini". Every call is
logged via usage_log.log_usage, so token/cost tracking works on either provider.

    from llm import complete
    text = complete(system="You are…", user="Summarize X",
                    max_tokens=700, anthropic_model="claude-sonnet-4-6",
                    project="natsec_jobs", script="score_jobs.py", label="cover")

Gemini setup (free tier): get a key at aistudio.google.com, then in .env set:
    AI_PROVIDER=gemini
    GEMINI_API_KEY=AQ...
    GEMINI_MODEL=gemini-2.5-flash       # optional; this is the default

Gemini calls go straight to the REST "Interactions API" (generativelanguage.
googleapis.com/v1beta/interactions) via `requests` — NOT the `google-generativeai`
SDK, which Google has fully deprecated ("no longer receiving updates or bug
fixes"). No extra package needed; every caller here already depends on `requests`.

IMPORTANT: unlike Claude, Gemini's "thinking" tokens are deducted from the SAME
max_output_tokens budget as the actual answer — a long system prompt (e.g. a
full resume) can burn most or all of a tight max_tokens on thinking alone,
truncating the real output mid-JSON with no error, just a short/malformed
string. Leave generous max_tokens headroom for trivial single-judgment calls
(a score, a classification) — 200 was not enough for one real case (190 of
200 tokens went to thinking).

thinking_level: only "low" and "high" are accepted as of 2026-08 — the
Interactions API used to also take "minimal"/"medium" but now rejects them
with a 400 ("not a supported thinking level for this model"), which is what
broke every caller passing "minimal" (daily_brief_v2.py's routing/events
calls, natsec_jobs/score_jobs.py's scoring call) until this was caught.
"low" (the default) is fine for both trivial judgment calls and genuine
synthesis work (validated against real weekly-report generation).
"""
from __future__ import annotations

import os
import re
import time

import requests

try:
    from usage_log import log_usage
except Exception:  # pragma: no cover
    def log_usage(*a, **k):
        pass

_GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"


def get_ai_provider() -> str:
    """Read AI_PROVIDER fresh on every call — NOT a module-level constant.

    `from llm import AI_PROVIDER` would bind a snapshot of os.environ at
    IMPORT time. Every caller in this codebase imports llm before calling
    load_dotenv() (or, in natsec_jobs, never calls load_dotenv() in Python
    at all — env vars arrive via the shell wrapper sourcing .env first), so
    a frozen constant silently stuck on the "anthropic" default regardless
    of .env. Call this function instead of importing a constant.
    """
    return os.environ.get("AI_PROVIDER", "anthropic").strip().lower()


def _default_gemini_model() -> str:
    return os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()

# Lazily-initialised, cached Anthropic client (so importing this module never
# requires a key for the provider you're NOT using).
_anthropic_client = None


def _get_anthropic():
    global _anthropic_client
    if _anthropic_client is None:
        import anthropic
        _anthropic_client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    return _anthropic_client


def _gemini_output_text(resp_json: dict) -> str:
    """Walk an Interactions API response for its model_output text."""
    chunks: list[str] = []
    for step in resp_json.get("steps", []):
        if step.get("type") != "model_output":
            continue
        for part in step.get("content", []):
            if part.get("type") == "text" and part.get("text"):
                chunks.append(part["text"])
    if not chunks:
        raise RuntimeError(f"Gemini response had no model_output text: {resp_json}")
    return "\n".join(chunks)


def _log_gemini(resp_json: dict, model: str, project: str, script: str, label: str) -> None:
    """Adapt the Interactions API's usage block to the usage_log row shape."""
    usage = resp_json.get("usage", {}) or {}

    class _U:
        input_tokens = int(usage.get("total_input_tokens", 0) or 0)
        output_tokens = int(usage.get("total_output_tokens", 0) or 0)
        cache_creation_input_tokens = 0
        cache_read_input_tokens = int(usage.get("total_cached_tokens", 0) or 0)

    class _R:
        usage = _U()

    log_usage(_R(), project=project, script=script, model=model, label=label)


def _call_gemini(system: str, user: str, max_tokens: int, model: str,
                 thinking_level: str, response_schema: dict | None) -> dict:
    body = {
        "model": model,
        "system_instruction": system or None,
        "input": user,
        "generation_config": {
            "max_output_tokens": max_tokens,
            "thinking_level": thinking_level,
        },
    }
    if response_schema:
        # Server-side enforced JSON output. NOTE the shape: the Interactions
        # API takes the JSON schema DIRECTLY as response_format (top-level
        # "type": "array"/"object"), NOT wrapped in {"type": "json_schema"}.
        body["response_format"] = response_schema
    resp = requests.post(
        _GEMINI_URL,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": os.environ["GEMINI_API_KEY"],
        },
        json=body,
        # (connect, read) seconds. A long synthesis or a busy Gemini can take
        # well over two minutes to answer; 120s read timeouts crashed the brief
        # five mornings running (2026-11-25 → 11-29) before a single retry.
        timeout=(15, 300),
    )
    if resp.status_code >= 400:
        # Keep "rate"/429/503-shaped errors recognizable to the retry loop below.
        raise RuntimeError(f"Gemini API error {resp.status_code}: {resp.text}")
    return resp.json()


def complete(*, system: str, user: str, max_tokens: int, anthropic_model: str,
             gemini_model: str | None = None, project: str, script: str,
             label: str = "", max_retries: int = 8, thinking_level: str = "low",
             response_schema: dict | None = None) -> str:
    """Run one completion on the active provider; log usage; return the text.

    `anthropic_model` is used when AI_PROVIDER=anthropic; `gemini_model`
    (defaulting to GEMINI_MODEL) is used when AI_PROVIDER=gemini.

    `thinking_level` (Gemini only): "low" (default) or "high" — see the module
    docstring for why generous max_tokens headroom matters on Gemini specifically.

    `response_schema` (Gemini only): a JSON schema dict (top-level "type":
    "array"/"object"). When set, Gemini ENFORCES valid JSON matching the
    schema server-side — added after the 2026-07-22 brief run crashed on
    malformed JSON (an unescaped quote in a long summary string). On the
    Anthropic path this is ignored: prompt instructions handle format there,
    and callers should keep their fence-stripping/parse guards for it.
    """
    gem_model = gemini_model or _default_gemini_model()

    for attempt in range(max_retries):
        try:
            if get_ai_provider() == "gemini":
                resp_json = _call_gemini(system, user, max_tokens, gem_model,
                                         thinking_level, response_schema)
                _log_gemini(resp_json, gem_model, project, script, label)
                return _gemini_output_text(resp_json)

            client = _get_anthropic()
            resp = client.messages.create(
                model=anthropic_model,
                max_tokens=max_tokens,
                # Cache the (stable) system prompt to cut input cost on Anthropic.
                system=[{"type": "text", "text": system,
                         "cache_control": {"type": "ephemeral"}}] if system else [],
                messages=[{"role": "user", "content": user}],
            )
            log_usage(resp, project=project, script=script,
                      model=anthropic_model, label=label)
            return resp.content[0].text

        except Exception as exc:  # retry transient rate/availability errors
            err = str(exc).lower()
            # "error 500"/"high demand": Gemini returns capacity spikes as a
            # plain 500 ("gemini-2.5-flash is currently experiencing high
            # demand ... try again later") — crashed the 2026-07-22 brief run
            # because none of the original markers matched a 500. Matching
            # "error 500" (our own message prefix) not bare "500" so token
            # counts etc. inside an error body can't false-positive.
            # "timed out"/connection errors: a slow or dropped response is as
            # transient as a 503 — retry it instead of crashing the whole run.
            transient = any(s in err for s in
                            ("rate", "429", "quota", "overloaded", "529", "503",
                             "error 500", "high demand", "internal server error",
                             "timed out", "timeout", "connection aborted",
                             "connection reset", "remotedisconnected"))
            if transient and attempt < max_retries - 1:
                # Cap at 60s per wait: 2,4,8,16,32,60,60 ≈ 3 minutes of total
                # patience across 8 attempts — these are unattended nightly
                # jobs, so waiting out a capacity spike beats crashing the run.
                wait = min(60, 2 ** (attempt + 1))
                # Gemini free-tier 429s include an explicit cooldown ("Please
                # retry in 39.3s"). Honor it when it's longer than our backoff
                # — retrying earlier just burns quota on a doomed attempt.
                m = re.search(r"retry in ([0-9.]+)\s*s", err)
                if m:
                    wait = max(wait, min(90.0, float(m.group(1)) + 1.0))
                time.sleep(wait)
                continue
            raise

    raise RuntimeError("LLM call exceeded max retries")
