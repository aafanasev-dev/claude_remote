"""Headless Claude Code invocations for the planning and implementation phases.

Both phases use ``--json-schema`` so the runner branches on a structured field
instead of parsing prose, and ``--session-id`` / ``--resume`` so one Notion card
maps to one long-lived Claude Code conversation.
"""

from __future__ import annotations

import json
import signal
import subprocess
import uuid
from dataclasses import dataclass, field

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["plan_ready", "needs_clarification"]},
        "plan": {"type": "string"},
        "questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status"],
}

IMPL_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["completed", "failed"]},
        "summary": {"type": "string"},
        "files_changed": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "summary"],
}

PLAN_INSTRUCTIONS = """\
You are working on the project in the current directory, driven by a task from a \
Notion board. Research the existing code before planning.

Produce a concrete implementation plan for the task below. Respond using the \
required JSON schema:
- If you can plan the work without further input, set "status" to "plan_ready" \
and put the full plan in "plan" (markdown, self-contained: what changes, in \
which files, and how to verify it).
- If the task genuinely cannot be planned without a decision only the user can \
make, set "status" to "needs_clarification" and put the specific questions in \
"questions". Do not ask about things you can determine yourself from the code.

TASK:
"""

CLARIFY_INSTRUCTIONS = """\
The user replied on the Notion card with the information below. Update your plan \
accordingly and respond using the same JSON schema: "plan_ready" with the full \
revised plan, or "needs_clarification" with further questions if something is \
still genuinely undecidable.

USER INPUT:
"""

IMPL_INSTRUCTIONS = """\
The plan below was approved by the user. Implement it fully in the current \
directory: make the code changes, and run whatever build or test commands are \
appropriate to verify them.

Respond using the required JSON schema: "completed" with a short summary of what \
you changed and the list of files touched, or "failed" with an explanation of \
what blocked you.

APPROVED PLAN:
"""


@dataclass
class ClaudeResult:
    ok: bool
    session_id: str
    payload: dict = field(default_factory=dict)
    error: str = ""
    is_rate_limited: bool = False
    cost_usd: float = 0.0

    @property
    def status(self) -> str:
        return str(self.payload.get("status", ""))


# The active child, so the signal handler can shut it down gracefully.
_current_child: subprocess.Popen | None = None


def terminate_current_child() -> None:
    child = _current_child
    if child and child.poll() is None:
        child.terminate()


def new_session_id() -> str:
    return str(uuid.uuid4())


_RATE_LIMIT_PHRASES = (
    "rate limit",
    "rate_limit",
    "usage limit",
    "exceeded your",
    "limit reached",
    "upgrade to increase",
)


def _looks_rate_limited(data: dict, text: str) -> bool:
    if str(data.get("api_error_status") or "") == "429":
        return True
    haystack = f"{data.get('result', '')} {data.get('subtype', '')} {text}".lower()
    return any(phrase in haystack for phrase in _RATE_LIMIT_PHRASES)


def _run(argv: list[str], workdir: str, timeout: int, session_id: str) -> ClaudeResult:
    global _current_child
    try:
        _current_child = subprocess.Popen(
            argv,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = _current_child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _current_child.send_signal(signal.SIGTERM)
            try:
                stdout, stderr = _current_child.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                _current_child.kill()
                stdout, stderr = _current_child.communicate()
            return ClaudeResult(
                ok=False,
                session_id=session_id,
                error=f"claude timed out after {timeout}s",
            )
        returncode = _current_child.returncode
    except FileNotFoundError:
        return ClaudeResult(
            ok=False,
            session_id=session_id,
            error="`claude` executable not found on PATH",
        )
    finally:
        _current_child = None

    try:
        data = json.loads(stdout)
    except ValueError:
        tail = (stderr or stdout or "").strip()[-800:]
        return ClaudeResult(
            ok=False,
            session_id=session_id,
            error=f"claude exited {returncode} without JSON output: {tail}",
        )

    session_id = data.get("session_id") or session_id
    cost = float(data.get("total_cost_usd") or 0.0)
    limited = _looks_rate_limited(data, stderr or "")

    if data.get("is_error") or returncode != 0:
        return ClaudeResult(
            ok=False,
            session_id=session_id,
            error=str(data.get("result") or stderr or f"claude exited {returncode}")[:2000],
            is_rate_limited=limited,
            cost_usd=cost,
        )

    try:
        payload = json.loads(data.get("result") or "{}")
    except ValueError:
        return ClaudeResult(
            ok=False,
            session_id=session_id,
            error=f"claude did not return schema-conforming JSON: {str(data.get('result'))[:800]}",
            cost_usd=cost,
        )
    if not isinstance(payload, dict):
        return ClaudeResult(
            ok=False,
            session_id=session_id,
            error="claude returned JSON that is not an object",
            cost_usd=cost,
        )

    return ClaudeResult(ok=True, session_id=session_id, payload=payload, cost_usd=cost)


def _base_argv(prompt: str, schema: dict, model: str | None) -> list[str]:
    argv = ["claude", "-p", prompt, "--output-format", "json",
            "--json-schema", json.dumps(schema)]
    if model:
        argv += ["--model", model]
    return argv


def run_plan(
    workdir: str,
    prompt: str,
    session_id: str | None = None,
    resume: bool = False,
    model: str | None = None,
    timeout: int = 3600,
) -> ClaudeResult:
    """Plan a task (read-only: ``--permission-mode plan``)."""
    text = (CLARIFY_INSTRUCTIONS if resume else PLAN_INSTRUCTIONS) + prompt
    argv = _base_argv(text, PLAN_SCHEMA, model)
    argv += ["--permission-mode", "plan"]
    if resume and session_id:
        argv += ["--resume", session_id]
    else:
        session_id = session_id or new_session_id()
        argv += ["--session-id", session_id]
    return _run(argv, workdir, timeout, session_id or "")


def run_implement(
    workdir: str,
    plan: str,
    session_id: str | None = None,
    model: str | None = None,
    permission_mode: str = "bypassPermissions",
    timeout: int = 3600,
) -> ClaudeResult:
    """Apply an approved plan (writes files and runs commands)."""
    argv = _base_argv(IMPL_INSTRUCTIONS + plan, IMPL_SCHEMA, model)
    argv += ["--permission-mode", permission_mode]
    if session_id:
        argv += ["--resume", session_id]
    else:
        session_id = new_session_id()
        argv += ["--session-id", session_id]
    return _run(argv, workdir, timeout, session_id)
