import httpx
import respx

from conftest import HA
import json
import os
import stat
import sys

from homelab_bot.agent import AgentConfig, codex_command, parse_codex_events, run_agent
from homelab_bot.media import chunk, extract_media

EVENTS = "\n".join(json.dumps(e) for e in [
    {"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "Checking Sonarr..."}},
    {"type": "item.completed", "item": {"id": "i2", "type": "mcp_tool_call", "tool": "arr_queue"}},
    {"type": "item.completed", "item": {"id": "i3", "type": "agent_message", "text": "2 episodes downloading."}},
    {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}},
])


def test_parse_codex_events_takes_last_message():
    r = parse_codex_events("some log line\n" + EVENTS)
    assert r.text == "2 episodes downloading." and r.session_id.startswith("0199a213") and r.error is None
    assert r.usage["output_tokens"] == 5


def test_parse_codex_failure():
    r = parse_codex_events(json.dumps({"type": "turn.failed", "error": {"message": "usage limit reached"}}))
    assert r.error == "usage limit reached" and r.text == ""


def test_codex_command_is_locked_down():
    cmd = codex_command(AgentConfig(workdir="/w"), None)
    assert cmd[:2] == ["codex", "exec"] and cmd[-1] == "-"
    assert ["--sandbox", "read-only"] == cmd[cmd.index("--sandbox"):cmd.index("--sandbox") + 2]
    disabled = {cmd[i + 1] for i, x in enumerate(cmd) if x == "--disable"}
    assert {"shell_tool", "unified_exec", "computer_use", "browser_use"} <= disabled
    assert "--dangerously-bypass-approvals-and-sandbox" not in cmd


def test_codex_resume_command():
    cmd = codex_command(AgentConfig(), "abc")
    assert cmd[-3:] == ["resume", "abc", "-"]


def test_extract_media_only_inside_dir(tmp_path):
    media = tmp_path / "snaps"
    media.mkdir()
    good = media / "front-door-1.jpg"
    good.write_bytes(b"\xff\xd8")
    outside = tmp_path / "secret.jpg"
    outside.write_bytes(b"x")
    link = media / "link.jpg"
    link.symlink_to(outside)
    text = (f"Here you go.\nMEDIA:{good}\nMEDIA:{outside}\nMEDIA:{link}\n"
            f"MEDIA:{media}/../secret.jpg\nMEDIA:/etc/passwd\nDone.")
    clean, files = extract_media(text, str(media))
    assert files == [good]
    assert "MEDIA:" not in clean and clean.startswith("Here you go.") and clean.endswith("Done.")


def test_chunk():
    parts = chunk("a" * 3000 + "\n\n" + "b" * 3000, 4000)
    assert parts == ["a" * 3000, "b" * 3000]
    assert all(len(p) <= 4000 for p in chunk("x" * 9000))


async def test_run_agent_with_fake_codex(tmp_path, monkeypatch):
    """End to end through a subprocess: prompt goes on stdin, the bot token never reaches the agent."""
    fake = tmp_path / "codex"
    fake.write_text(f"""#!{sys.executable}
import json, os, sys
prompt = sys.stdin.read()
leak = "TELEGRAM_BOT_TOKEN" in os.environ
print(json.dumps({{"type": "thread.started", "thread_id": "t-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message",
      "text": f"got: {{prompt}} leak={{leak}} resume={{'resume' in sys.argv}}"}}}}))
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    cfg = AgentConfig(binary=str(fake), workdir=str(tmp_path))
    r = await run_agent(cfg, "what's downloading?", None)
    assert r.text == "got: what's downloading? leak=False resume=False" and r.session_id == "t-1"
    r = await run_agent(cfg, "and now?", "t-1")
    assert r.text.endswith("resume=True")


async def test_run_agent_timeout(tmp_path):
    fake = tmp_path / "codex"
    fake.write_text(f"#!{sys.executable}\nimport time; time.sleep(5)\n")
    fake.chmod(0o755)
    r = await run_agent(AgentConfig(binary=str(fake), workdir=str(tmp_path), timeout=0.5), "hi", "keep")
    assert r.error.startswith("timed out") and r.session_id == "keep"


async def test_run_agent_missing_binary(tmp_path):
    r = await run_agent(AgentConfig(binary="/nope/codex", workdir=str(tmp_path)), "hi", None)
    assert "not found" in r.error


def test_addressed_text_in_groups():
    from homelab_bot.bot import addressed_text

    class U:
        def __init__(self, i): self.id = i

    class R:
        def __init__(self, i): self.from_user = U(i)

    assert addressed_text("@PeaOpsBot what's downloading?", "PeaOpsBot", 7, None) == "what's downloading?"
    assert addressed_text("hey @peaopsbot lights off", "PeaOpsBot", 7, None) == "hey  lights off"
    assert addressed_text("and the 4K one?", "PeaOpsBot", 7, R(7)) == "and the 4K one?"
    assert addressed_text("dinner at 6", "PeaOpsBot", 7, None) is None
    assert addressed_text("dinner at 6", "PeaOpsBot", 7, R(99)) is None


def test_reasoning_effort_flag():
    cmd = codex_command(AgentConfig(reasoning_effort="low"), None)
    assert 'model_reasoning_effort="low"' in cmd


@respx.mock
async def test_heartbeat_sets_input_datetime_and_reports_missing_helper(cfg):
    import json as _json

    from homelab_bot.bot import beat_once
    from homelab_mcp.server import build_services
    route = respx.post(f"{HA}/api/services/input_datetime/set_datetime").mock(
        side_effect=[httpx.Response(200, json=[{"entity_id": "input_datetime.homelab_bot_heartbeat", "state": "x"}]),
                     httpx.Response(200, json=[])])
    async with httpx.AsyncClient() as client:
        ha = build_services(cfg, client).ha
        assert await beat_once(ha, "input_datetime.homelab_bot_heartbeat") is None
        body = _json.loads(route.calls[0].request.content)
        assert body["entity_id"] == "input_datetime.homelab_bot_heartbeat" and isinstance(body["timestamp"], int)
        assert "doesn't exist" in await beat_once(ha, "input_datetime.homelab_bot_heartbeat")
