import time

import httpx
import respx

from conftest import HA, PLEX, SONARR, call
from homelab_bot.bot import Watcher
from homelab_mcp.actions import ActionStore
from homelab_mcp.health import check_all, format_status
from homelab_mcp.server import build_server, build_services
from test_tools import payload


@respx.mock
async def test_check_all_reports_down_services(cfg):
    cfg.qbittorrent = None  # its cookie login is covered elsewhere
    respx.get(f"{HA}/api/config").mock(return_value=httpx.Response(200, json={}))
    respx.get(f"{SONARR}/api/v3/system/status").mock(return_value=httpx.Response(401))
    respx.get(f"{PLEX}/identity").mock(side_effect=httpx.ConnectError("boom"))
    respx.route().mock(return_value=httpx.Response(200, json={}))
    async with httpx.AsyncClient() as client:
        h = await check_all(build_services(cfg, client), ["qbittorrent: env var QBIT_PASSWORD is empty"])
    assert not h["ok"] and set(h["down"]) == {"sonarr", "plex"}
    text = format_status(h)
    assert "✅ homeassistant" in text and "❌ sonarr: sonarr: authentication failed" in text and "⚠️ qbittorrent" in text


@respx.mock
async def test_health_tool(cfg):
    cfg.qbittorrent = None
    server = build_server(cfg, httpx.AsyncClient())
    respx.route().mock(return_value=httpx.Response(200, json={}))
    out = payload(await call(server, "homelab_health"))
    assert out["ok"] and len(out["results"]) >= 8


def test_watcher_needs_two_failures_and_reports_recovery():
    w = Watcher(bot=None, chat_id=1, topic=None, interval_s=60)
    down = {"results": [{"service": "plex", "ok": False, "error": "timed out"}]}
    up = {"results": [{"service": "plex", "ok": True}]}
    assert w.diff(down) == ([], [])
    assert w.diff(down) == (["plex: timed out"], [])
    assert w.diff(down) == ([], [])          # not repeated
    assert w.diff(up) == ([], ["plex"])
    assert w.diff(down) == ([], [])          # one blip after recovery: quiet


def test_expire_old(tmp_path):
    st = ActionStore(tmp_path / "a.db")
    aid = st.create("x", {}, "s", "pending", -1)
    assert st.expire_old() == 1 and st.get(aid)["status"] == "expired"
