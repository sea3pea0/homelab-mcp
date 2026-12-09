"""Cheap 'is it answering?' probe for every configured service. Used by /status, the self-check and a tool."""
from __future__ import annotations

import asyncio
import time
from typing import Any

PROBE_TIMEOUT = 12.0


def probes(s) -> dict[str, Any]:
    """name -> zero-arg coroutine factory. Each does one small authenticated read."""
    p: dict[str, Any] = {}
    if s.ha:
        p["homeassistant"] = lambda: s.ha._get("config")
    if s.arr:
        for name, inst in s.arr.instances.items():
            p[name] = lambda inst=inst: s.arr._get(inst, "system/status")
    if s.qb:
        p["qbittorrent"] = lambda: s.qb._get("app/version")
    if s.ov:
        p["overseerr"] = lambda: s.ov._get("status")
    if s.unifi:
        p["unifi"] = lambda: s.unifi.c.api("/proxy/network/integration/v1/info")
    if s.protect:
        p["protect"] = lambda: s.protect.c.api("/proxy/protect/integration/v1/meta/info")
    if s.plex:
        p["plex"] = lambda: s.plex._get("/identity")
    if s.proxmox:
        p["proxmox"] = lambda: s.proxmox._req("GET", "/version")
    if s.portainer:
        p["portainer"] = lambda: s.portainer._req("GET", "/endpoints")
    return p


async def _one(name: str, fn) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        await asyncio.wait_for(fn(), PROBE_TIMEOUT)
        return {"service": name, "ok": True, "ms": round(1000 * (time.monotonic() - t0))}
    except asyncio.TimeoutError:
        return {"service": name, "ok": False, "error": "timed out"}
    except Exception as e:  # noqa: BLE001 - report anything as a failed probe
        return {"service": name, "ok": False, "error": str(e)[:200] or type(e).__name__}


async def check_all(s, problems: list[str] | None = None) -> dict[str, Any]:
    results = await asyncio.gather(*(_one(n, f) for n, f in probes(s).items()))
    down = [r for r in results if not r["ok"]]
    return {"ok": not down and not problems, "down": [r["service"] for r in down], "results": list(results),
            "config_problems": problems or []}


def format_status(h: dict[str, Any]) -> str:
    lines = []
    for r in h["results"]:
        lines.append(f"{'✅' if r['ok'] else '❌'} {r['service']}" + (f" ({r['ms']} ms)" if r["ok"] else f": {r['error']}"))
    for p in h["config_problems"]:
        lines.append(f"⚠️ {p}")
    return "\n".join(lines) or "No services configured."
