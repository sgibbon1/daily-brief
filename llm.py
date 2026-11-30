"""llm.py — provider-agnostic chat completion (Claude subscription, Anthropic API, or Gemini).

Identical copy in each project (daily_brief/, natsec_jobs/, seanipedia/). Pick the
provider with AI_PROVIDER in .env:
    "claude_cli" — Sean's claude.ai SUBSCRIPTION via headless Claude Code
                   (`claude -p`), Gemini as automatic fallback. Live default
                   in all three .env files since 2026-11-29.
    "gemini"     — Gemini REST only (the 2026-07 → 2026-11 setup).
    "anthropic"  — pay-per-token Anthropic API (the code default if unset).
Every call is logged via usage_log.log_usage, so token tracking works on any
provider (subscription rows are logged as "<model> (subscription)" at $0).

CLAUDE_CLI NOTES (load-bearing — see _call_claude_cli):
  * Uses the login from `claude auth login` (macOS Keychain). If it lapses,
    calls fail and fall back to Gemini; fix with `claude auth login` again.
  * ANTHROPIC_API_KEY is STRIPPED from the child's environment: with it set,
    Claude Code would silently bill the API instead of the subscription.
  * Runs from an empty neutral folder with tools, settings, MCP servers and
    slash commands off and our own system prompt, so nothing of Sean's (his
    CLAUDE.md, auto-memory — it DID leak when run from ai_code/) reaches the
    prompt, and each call costs only ~1k tokens of overhead.
  * Draws on the same 5-hour usage window as Sean's interactive Claude use.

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

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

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


# ── Claude via subscription (headless Claude Code) ──────────────────────────

def _default_claude_model() -> str:
    return os.environ.get("CLAUDE_MODEL", "claude-opus-5-5").strip()


def _claude_bin() -> str:
    # launchd's PATH doesn't include ~/.local/bin, where the installer puts
    # `claude`, so look there explicitly. CLAUDE_BIN overrides.
    found = (os.environ.get("CLAUDE_BIN") or shutil.which("claude")
             or str(Path.home() / ".local/bin/claude"))
    return found


# Empty working folder for every call. Claude Code loads CLAUDE.md files and
# per-project auto-memory based on the folder it runs in; run from ai_code/ and
# Sean's memory index showed up in the prompt (verified 2026-11-29).
_NEUTRAL_CWD = Path.home() / "Library/Caches/llm-claude-cli"


class _UsageLimit(RuntimeError):
    """Subscription allowance exhausted — retrying Claude is pointless."""


def _call_claude_cli(system: str, user: str, model: str, thinking_level: str,
                     response_schema: dict | None) -> tuple[str, dict]:
    """One headless `claude -p` call. Returns (text, usage dict)."""
    schema = response_schema
    wrapped = False
    if schema and schema.get("type") != "object":
        # Claude's structured output needs an OBJECT at the top level (an array
        # schema 400s: "input_schema.type: Input should be 'object'"). Wrap it
        # and unwrap the answer, so callers still get the bare array back.
        schema = {"type": "object", "properties": {"items": schema},
                  "required": ["items"]}
        wrapped = True

    cmd = [_claude_bin(), "-p", "--model", model,
           "--system-prompt", system or "You are a helpful assistant.",
           "--tools", "", "--strict-mcp-config", "--setting-sources", "",
           "--disable-slash-commands", "--no-session-persistence",
           "--output-format", "json",
           # Gemini-era "low"/"high" thinking levels map onto Claude's effort.
           "--effort", "high" if thinking_level == "high" else "low"]
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]

    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                        "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
    _NEUTRAL_CWD.mkdir(parents=True, exist_ok=True)
    try:
        # The user prompt goes on stdin: a day's email can be far bigger than
        # the OS limit on command-line arguments.
        proc = subprocess.run(cmd, input=user, capture_output=True, text=True,
                              cwd=_NEUTRAL_CWD, env=env, timeout=900)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Claude CLI timed out after 900s")
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        raise RuntimeError(f"Claude CLI gave no JSON (rc={proc.returncode}): "
                           f"{(proc.stderr or proc.stdout)[-500:]}")
    if out.get("is_error"):
        msg = str(out.get("result") or out.get("api_error_status") or "unknown error")
        if "usage limit" in msg.lower() or "limit reached" in msg.lower():
            raise _UsageLimit(f"Claude subscription limit: {msg}")
        raise RuntimeError(f"Claude CLI error: {msg}")

    if schema:
        data = out.get("structured_output")
        if data is None:
            raise RuntimeError("Claude CLI returned no structured_output")
        if wrapped:
            data = data.get("items", [])
        text = json.dumps(data)        # callers json.loads() the text, as with Gemini
    else:
        text = out.get("result") or ""
        if not text.strip():
            raise RuntimeError("Claude CLI returned an empty answer")
    return text, out.get("usage") or {}


def _log_claude_cli(usage: dict, model: str, project: str, script: str, label: str) -> None:
    class _U:
        input_tokens = int(usage.get("input_tokens", 0) or 0)
        output_tokens = int(usage.get("output_tokens", 0) or 0)
        cache_creation_input_tokens = int(usage.get("cache_creation_input_tokens", 0) or 0)
        cache_read_input_tokens = int(usage.get("cache_read_input_tokens", 0) or 0)

    class _R:
        usage = _U()

    # "(subscription)" keeps the row out of the API price table → $0, which is
    # what it costs; the token counts still show how much allowance it used.
    log_usage(_R(), project=project, script=script,
              model=f"{model} (subscription)", label=label)


def _complete_claude_cli(system, user, thinking_level, response_schema,
                         project, script, label) -> str:
    model = _default_claude_model()
    last = None
    for attempt in range(2):
        try:
            text, usage = _call_claude_cli(system, user, model, thinking_level,
                                           response_schema)
            _log_claude_cli(usage, model, project, script, label)
            return text
        except _UsageLimit:
            raise
        except Exception as exc:
            last = exc
            if attempt == 0:
                time.sleep(10)
    raise last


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
    provider = get_ai_provider()

    if provider == "claude_cli":
        try:
            return _complete_claude_cli(system, user, thinking_level,
                                        response_schema, project, script, label)
        except Exception as exc:
            # Fallback, not failure: a lapsed login, a used-up 5-hour window or
            # an outage shouldn't cost Sean his morning brief.
            if not os.environ.get("GEMINI_API_KEY"):
                raise
            print(f"[llm] Claude (subscription) failed — falling back to Gemini: "
                  f"{str(exc)[:300]}", file=sys.stderr)
            provider = "gemini"
            label = f"{label} (fallback)".strip()

    for attempt in range(max_retries):
        try:
            if provider == "gemini":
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
