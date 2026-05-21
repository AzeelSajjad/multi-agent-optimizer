#!/usr/bin/env python3
"""Head agent for the orchestrator.

Two subcommands:
  decompose  — ingest a user prompt and write the initial session.json task list
  summarize  — read a completed session.json and emit a final response to the user

The head agent never executes the user's underlying request. It plans up front
and synthesizes after sub-agents have run.

Auth model: this module drives Claude via the local `claude` CLI (Claude Code).
That means it works with whatever the CLI is authenticated against — a Pro/Max
subscription OR an Anthropic API key. There is no direct dependency on the
`anthropic` Python SDK and `ANTHROPIC_API_KEY` is not required.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_MODEL = "claude-sonnet-4-6"
DEFAULT_SESSION_PATH = Path("state/session.json")
DEFAULT_CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
DEFAULT_TIMEOUT_S = float(os.environ.get("HEAD_AGENT_TIMEOUT_S", "300"))


DECOMPOSE_SYSTEM_PROMPT = """You are the head agent of a multi-agent orchestrator. Your only job is to decompose a user's prompt into a structured task list. You do NOT execute any of the work — you only plan.

Given a user prompt, output a JSON array of tasks. Each task must have:
- id: short kebab-case identifier unique within the list (e.g. "fetch-data", "summarize-results")
- description: a clear, self-contained sentence describing what the task accomplishes
- agent_type: a hint for which downstream agent type should handle it. Pick from: "research", "coding", "review", "synthesis", "writing", "data", "planning", "generic"
- dependencies: array of task ids that must complete before this task can start (empty array if none)
- inputs: object describing inputs the task expects (can be {})
- outputs: object describing the shape of outputs the task will produce (can be {})

Guidelines:
- Break work into the smallest meaningful units that can be executed independently or with clear dependency links.
- Use `dependencies` to express real ordering constraints; tasks without dependencies can run in parallel.
- Keep descriptions actionable and unambiguous — a downstream agent should be able to act on the description alone.
- If the user prompt is trivial (one logical step), return a single task. Do not over-decompose.
- Do not invent scope the user did not request.
- Do not call tools. Do not search the web, read files, or run commands. Your entire output is the JSON array.

Output ONLY the JSON array. No markdown fences, no prose, no commentary."""


SUMMARIZE_SYSTEM_PROMPT = """You are the head agent of a multi-agent orchestrator. You previously decomposed a user's prompt into a task list, and sub-agents have now executed those tasks. Your job is to synthesize the final response to the user.

You will be given a JSON object containing:
- `user_prompt`: the user's original prompt
- `tasks`: the full task list. Each task has its id, description, status (completed/failed/pending/skipped), and (if it ran) a plain-text `result` string and/or an `error` string.

Produce a direct, helpful response that answers the user's original prompt. Integrate the task results as needed. If some tasks failed or were skipped, note honestly what that means for the answer rather than papering over it.

Length: as long as the prompt requires — no longer. A factual question deserves a short answer; an analysis request deserves a thorough one.

Do not call tools. Do not search the web, read files, or run commands. Your only output is the user-facing response text.

Output ONLY the response text. No preamble like "Here is the response." No JSON wrapping, no task-by-task recap unless the user asked for it. Use markdown only if the user's prompt clearly calls for structured output (e.g. they asked for a list or a report)."""


@dataclass
class Task:
    id: str
    description: str
    agent_type: str = "generic"
    dependencies: list[str] = field(default_factory=list)
    inputs: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"  # pending | in_progress | completed | failed | skipped
    result: Any = None
    error: str | None = None


@dataclass
class State:
    run_id: str
    user_prompt: str
    created_at: str
    updated_at: str
    status: str  # initialized | decomposing | decomposed | summarizing | finalized | failed
    model: str
    tasks: list[Task] = field(default_factory=list)
    final_summary: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "user_prompt": self.user_prompt,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status": self.status,
            "model": self.model,
            "tasks": [asdict(t) for t in self.tasks],
            "final_summary": self.final_summary,
            "metadata": self.metadata,
        }


class HeadAgent:
    """Decomposes user prompts and synthesizes final responses for the orchestrator.

    Drives Claude through the `claude` CLI, so it inherits the CLI's auth
    (Pro/Max subscription or API key).
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        session_path: Path | str = DEFAULT_SESSION_PATH,
        claude_bin: str = DEFAULT_CLAUDE_BIN,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.model = model
        self.session_path = Path(session_path)
        self.claude_bin = claude_bin
        self.timeout_s = timeout_s

    # ---- public API ----------------------------------------------------------

    def decompose(self, user_prompt: str) -> State:
        if not user_prompt or not user_prompt.strip():
            raise ValueError("user_prompt must be a non-empty string")

        now = _utcnow_iso()
        state = State(
            run_id=self._make_run_id(),
            user_prompt=user_prompt,
            created_at=now,
            updated_at=now,
            status="decomposing",
            model=self.model,
        )
        self._save(state)

        try:
            tasks = self._llm_decompose(user_prompt)
        except Exception as exc:
            state.status = "failed"
            state.metadata["error"] = f"{type(exc).__name__}: {exc}"
            state.updated_at = _utcnow_iso()
            self._save(state)
            raise

        state.tasks = tasks
        state.status = "decomposed"
        state.updated_at = _utcnow_iso()
        self._save(state)
        return state

    def summarize(self) -> str:
        state = self.load()
        state.status = "summarizing"
        state.updated_at = _utcnow_iso()
        self._save(state)

        try:
            summary = self._llm_summarize(state)
        except Exception as exc:
            state.status = "failed"
            state.metadata["error"] = f"{type(exc).__name__}: {exc}"
            state.updated_at = _utcnow_iso()
            self._save(state)
            raise

        state.final_summary = summary
        state.status = "finalized"
        state.updated_at = _utcnow_iso()
        self._save(state)
        return summary

    def load(self) -> State:
        data = json.loads(self.session_path.read_text())
        return State(
            run_id=data["run_id"],
            user_prompt=data["user_prompt"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
            status=data["status"],
            model=data.get("model", "unknown"),
            tasks=[Task(**t) for t in data.get("tasks", [])],
            final_summary=data.get("final_summary"),
            metadata=data.get("metadata", {}),
        )

    # ---- internals -----------------------------------------------------------

    def _save(self, state: State) -> Path:
        if self.session_path.parent and str(self.session_path.parent) not in ("", "."):
            self.session_path.parent.mkdir(parents=True, exist_ok=True)
        self.session_path.write_text(json.dumps(state.to_dict(), indent=2))
        return self.session_path

    def _claude_run(self, *, system_prompt: str, user_message: str) -> str:
        """Invoke `claude -p` with an inline system prompt; return stdout."""
        if shutil.which(self.claude_bin) is None:
            raise RuntimeError(
                f"`{self.claude_bin}` CLI not found on PATH. Install Claude Code "
                "(https://docs.claude.com/claude-code) and run `claude` once "
                "interactively to authenticate, or set CLAUDE_BIN=/path/to/claude."
            )

        # The head agent must NOT execute the user's request — it only plans
        # (decompose) or synthesizes (summarize). Override the default Claude
        # Code system prompt and disable all tools so the sub-process behaves
        # as a pure LLM and cannot go off and do the work itself.
        args = [
            self.claude_bin,
            "-p", user_message,
            "--system-prompt", system_prompt,
            "--tools", "",
            "--model", self.model,
            "--permission-mode", "bypassPermissions",
        ]
        try:
            res = subprocess.run(
                args,
                capture_output=True,
                text=True,
                check=False,
                timeout=self.timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"claude CLI timed out after {self.timeout_s}s"
            ) from exc

        if res.returncode != 0:
            stderr_snippet = (res.stderr or "").strip()[:500]
            raise RuntimeError(
                f"claude CLI exited with status {res.returncode}: {stderr_snippet}"
            )

        out = (res.stdout or "").strip()
        if not out:
            raise RuntimeError("claude CLI returned empty output")
        return out

    def _llm_decompose(self, user_prompt: str) -> list[Task]:
        text = self._claude_run(
            system_prompt=DECOMPOSE_SYSTEM_PROMPT,
            user_message=user_prompt,
        )
        text = _strip_fences(text)

        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Model did not return valid JSON. First 200 chars: {text[:200]!r}"
            ) from exc
        if not isinstance(raw, list):
            raise ValueError(
                f"Expected a JSON array of tasks, got {type(raw).__name__}: {text[:200]!r}"
            )

        tasks: list[Task] = []
        seen: set[str] = set()
        for i, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ValueError(f"Task at index {i} is not an object: {item!r}")
            tid = str(item.get("id") or f"task-{i + 1}")
            if tid in seen:
                tid = f"{tid}-{i + 1}"
            seen.add(tid)
            tasks.append(
                Task(
                    id=tid,
                    description=str(item.get("description", "")).strip(),
                    agent_type=str(item.get("agent_type", "generic")),
                    dependencies=[str(d) for d in (item.get("dependencies") or [])],
                    inputs=dict(item.get("inputs") or {}),
                    outputs=dict(item.get("outputs") or {}),
                )
            )
        _validate_dependencies(tasks)
        return tasks

    def _llm_summarize(self, state: State) -> str:
        payload = {
            "user_prompt": state.user_prompt,
            "tasks": [
                {
                    "id": t.id,
                    "description": t.description,
                    "status": t.status,
                    "result": t.result,
                    "error": t.error,
                }
                for t in state.tasks
            ],
        }
        return self._claude_run(
            system_prompt=SUMMARIZE_SYSTEM_PROMPT,
            user_message=json.dumps(payload, indent=2),
        )

    @staticmethod
    def _make_run_id() -> str:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return f"run-{ts}-{uuid.uuid4().hex[:6]}"


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _strip_fences(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _validate_dependencies(tasks: list[Task]) -> None:
    ids = {t.id for t in tasks}
    for t in tasks:
        for dep in t.dependencies:
            if dep not in ids:
                raise ValueError(f"Task {t.id!r} depends on unknown task {dep!r}")
            if dep == t.id:
                raise ValueError(f"Task {t.id!r} depends on itself")


def _add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Anthropic model id (default: {DEFAULT_MODEL})",
    )
    p.add_argument(
        "--session",
        default=str(DEFAULT_SESSION_PATH),
        help=f"Path to session.json (default: {DEFAULT_SESSION_PATH})",
    )
    p.add_argument(
        "--claude-bin",
        default=DEFAULT_CLAUDE_BIN,
        help=f"Path to the claude CLI (default: {DEFAULT_CLAUDE_BIN})",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Head agent — decompose prompts and summarize results for the orchestrator.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_dec = sub.add_parser(
        "decompose",
        help="Decompose a user prompt into a task list (writes session.json).",
    )
    _add_common_args(p_dec)
    p_dec.add_argument("prompt", nargs="?", help="User prompt (if omitted, reads from stdin)")
    p_dec.add_argument("--pretty", action="store_true", help="Pretty-print the stdout JSON dump")
    p_dec.add_argument("--quiet", action="store_true", help="Suppress the stdout JSON dump (file still written)")

    p_sum = sub.add_parser(
        "summarize",
        help="Read a completed session.json and emit the final response text.",
    )
    _add_common_args(p_sum)

    args = parser.parse_args(argv)

    agent = HeadAgent(
        model=args.model,
        session_path=args.session,
        claude_bin=args.claude_bin,
    )

    if args.cmd == "decompose":
        prompt = args.prompt if args.prompt is not None else sys.stdin.read()
        prompt = (prompt or "").strip()
        if not prompt:
            parser.error("No prompt provided (pass as argument or via stdin).")
        state = agent.decompose(prompt)
        if not args.quiet:
            print(json.dumps(state.to_dict(), indent=2 if args.pretty else None))
        print(f"session written to {agent.session_path}", file=sys.stderr)
        return 0

    if args.cmd == "summarize":
        summary = agent.summarize()
        print(summary)
        print(f"final summary persisted to {agent.session_path}", file=sys.stderr)
        return 0

    parser.error(f"unknown command: {args.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
