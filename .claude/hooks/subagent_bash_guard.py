#!/usr/bin/env python3
"""PreToolUse hook: per-subagent Bash allowlists for build-time subagents.

Registered in .claude/settings.json for every Bash call. Claude Code passes the
call as JSON on stdin; inside a subagent it includes ``agent_type`` (the agent's
``name``). Exit 2 blocks the call and stderr is shown to the agent.

* test-writer:     only ``uv run pytest`` with a small set of safe flags and tests/ paths.
* secrets-auditor: only ``gitleaks git|dir --redact ...`` and read-only ``git log|diff|show``.
* reviewer, infra-reviewer: no Bash at all (they also lack it in frontmatter).
* main session and any other agent: no decision here (normal permission rules apply).

Fails closed: any error while checking a guarded call blocks it.
Stdlib only and Python 3.9-compatible, because the hook runs on the system python3.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Callable

# Shell metacharacters: no chaining, pipes, redirects, substitution, or escapes.
_META = re.compile(r"[;&|`$<>\\\n\r()]")

_PYTEST_FLAGS = {"-q", "-qq", "-v", "-vv", "-x", "-s", "-ra", "--lf", "--ff", "--no-header"}
_PYTEST_FLAG_RE = re.compile(r"^(--tb=(short|long|line|no|native|auto)|--maxfail=[0-9]{1,3})$")
_GITLEAKS_FLAGS = {"--redact", "-v", "--verbose", "--no-banner"}
_GIT_BANNED_PREFIXES = ("--output", "--ext-diff", "-c", "--exec-path", "--git-dir", "--work-tree")


def _safe_repo_path(tok: str) -> bool:
    path = tok.split("::", 1)[0]
    return (
        not tok.startswith("-")
        and not path.startswith("/")
        and ".." not in path.split("/")
        and "~" not in path
    )


def _check_test_writer(argv: list[str]) -> str | None:
    if argv[:3] != ["uv", "run", "pytest"]:
        return "test-writer may only run `uv run pytest ...`"
    args = argv[3:]
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in _PYTEST_FLAGS or _PYTEST_FLAG_RE.match(tok):
            i += 1
        elif tok in ("-k", "-m"):
            if i + 1 >= len(args):
                return f"{tok} needs an expression"
            i += 2
        elif (tok == "tests" or tok.startswith("tests/")) and _safe_repo_path(tok):
            i += 1
        else:
            return f"pytest argument not allowed for test-writer: {tok!r}"
    return None


def _check_secrets_auditor(argv: list[str]) -> str | None:
    if argv[:1] == ["gitleaks"]:
        if len(argv) < 2 or argv[1] not in ("git", "dir"):
            return "secrets-auditor may only run `gitleaks git` or `gitleaks dir`"
        if "--redact" not in argv:
            return "gitleaks must be run with --redact"
        for tok in argv[2:]:
            if tok in _GITLEAKS_FLAGS:
                continue
            if not _safe_repo_path(tok):
                return f"gitleaks argument not allowed: {tok!r}"
        return None
    if argv[:1] == ["git"]:
        if len(argv) < 2 or argv[1] not in ("log", "diff", "show"):
            return "secrets-auditor may only run `git log`, `git diff`, or `git show`"
        for tok in argv[2:]:
            if tok.startswith(_GIT_BANNED_PREFIXES):
                return f"git option not allowed: {tok!r}"
        return None
    return "secrets-auditor may only run gitleaks or read-only git commands"


def _deny_all(_argv: list[str]) -> str | None:
    return "this subagent has no shell access"


_POLICIES: dict[str, Callable[[list[str]], str | None]] = {
    "test-writer": _check_test_writer,
    "secrets-auditor": _check_secrets_auditor,
    "reviewer": _deny_all,
    "infra-reviewer": _deny_all,
}


def decide(payload: dict[str, object]) -> str | None:
    """Return a denial reason, or None to make no decision."""
    if payload.get("tool_name") != "Bash":
        return None
    agent = payload.get("agent_type")
    if not isinstance(agent, str) or agent not in _POLICIES:
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return "missing command"
    if _META.search(command):
        return "shell metacharacters are not allowed for this subagent"
    try:
        argv = shlex.split(command)
    except ValueError:
        return "could not parse command"
    if not argv:
        return "empty command"
    return _POLICIES[agent](argv)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise TypeError("hook input is not a JSON object")
        reason = decide(payload)
    except Exception as exc:  # noqa: BLE001 - fail closed on anything unexpected
        reason = f"bash guard error ({type(exc).__name__}); blocking"
    if reason is None:
        return 0
    sys.stderr.write(f"Blocked by .claude/hooks/subagent_bash_guard.py: {reason}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
