"""Run a CLI agent for one message and return its reply. Agent-neutral: Codex CLI or Claude Code."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

# Codex built-in tools the bot never needs. The MCP server is the agent's only way to act.
CODEX_DISABLED_FEATURES = (
    "shell_tool", "unified_exec", "browser_use", "browser_use_external", "in_app_browser",
    "computer_use", "apps", "skill_mcp_dependency_install",
)


@dataclass
class AgentResult:
    text: str
    session_id: str | None
    error: str | None = None
    usage: dict = field(default_factory=dict)


@dataclass
class AgentConfig:
    kind: str = "codex"                    # codex | claude
    binary: str = "codex"
    workdir: str = "/opt/homelab-mcp/agent"
    timeout: float = 240.0
    model: str | None = None
    reasoning_effort: str | None = None    # minimal | low | medium | high
    extra_env: dict[str, str] = field(default_factory=dict)


def codex_command(cfg: AgentConfig, session_id: str | None) -> list[str]:
    cmd = [cfg.binary, "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only",
           "--cd", cfg.workdir, "--color", "never", "-c", 'approval_policy="never"']
    for feat in CODEX_DISABLED_FEATURES:
        cmd += ["--disable", feat]
    if cfg.model:
        cmd += ["--model", cfg.model]
    if cfg.reasoning_effort:
        cmd += ["-c", f'model_reasoning_effort="{cfg.reasoning_effort}"']
    if session_id:
        cmd += ["resume", session_id, "-"]
    else:
        cmd += ["-"]
    return cmd


def claude_command(cfg: AgentConfig, session_id: str | None) -> list[str]:
    cmd = [cfg.binary, "-p", "--output-format", "json",
           # Only the homelab MCP tools; no shell, file edits or web.
           "--allowedTools", "mcp__homelab__*", "--disallowedTools", "Bash,Edit,Write,WebFetch,WebSearch"]
    if cfg.model:
        cmd += ["--model", cfg.model]
    if session_id:
        cmd += ["--resume", session_id]
    return cmd


def parse_codex_events(stdout: str) -> AgentResult:
    session_id = None
    messages: list[str] = []
    error = None
    usage: dict = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        if t == "thread.started":
            session_id = ev.get("thread_id") or session_id
        elif t == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                messages.append(item["text"])
        elif t == "turn.completed":
            usage = ev.get("usage") or {}
        elif t in ("turn.failed", "error"):
            err = ev.get("error") or {}
            error = (err.get("message") if isinstance(err, dict) else str(err)) or ev.get("message") or t
    # The last agent message is the answer; earlier ones are progress notes.
    return AgentResult(messages[-1] if messages else "", session_id, error, usage)


def parse_claude_output(stdout: str) -> AgentResult:
    try:
        data = json.loads(stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return AgentResult("", None, "could not parse Claude output")
    err = data.get("result") if data.get("is_error") else None
    return AgentResult("" if err else (data.get("result") or ""), data.get("session_id"), err,
                       data.get("usage") or {})


async def run_agent(cfg: AgentConfig, prompt: str, session_id: str | None) -> AgentResult:
    if cfg.kind == "codex":
        cmd, parse = codex_command(cfg, session_id), parse_codex_events
    elif cfg.kind == "claude":
        cmd, parse = claude_command(cfg, session_id), parse_claude_output
    else:
        return AgentResult("", session_id, f"unknown agent kind {cfg.kind!r}")

    env = {**os.environ, **cfg.extra_env}
    # The bot's Telegram token must never reach the agent or the MCP server it spawns.
    env.pop("TELEGRAM_BOT_TOKEN", None)
    log.info("running %s (resume=%s)", cfg.kind, bool(session_id))
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=cfg.workdir, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError:
        return AgentResult("", session_id, f"agent binary not found: {cfg.binary}")
    try:
        out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), cfg.timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return AgentResult("", session_id, f"timed out after {int(cfg.timeout)} s")
    result = parse(out.decode(errors="replace"))
    if result.session_id is None:
        result.session_id = session_id
    if proc.returncode != 0 and not result.text and not result.error:
        lines = err.decode(errors="replace").strip().splitlines()
        # Prefer the CLI's own "Error: ..." line over a stack backtrace.
        picked = [l for l in lines if l.startswith("Error")][:2] or lines[-3:]
        result.error = f"{cfg.kind} exited with code {proc.returncode}: " + " | ".join(picked)
    return result
