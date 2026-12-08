"""Docker containers through Portainer: status, logs, stats. Start/restart/stop are actions."""
from __future__ import annotations

import re
from typing import Any

import httpx

from ..config import PortainerConfig
from ..upstream import UpstreamError, request_json

MAX_LOG_CHARS = 6000
# Common secret shapes in logs: key=..., token: ..., Bearer ..., passwords in URLs.
_SECRETISH = re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd|authorization)[\"']?\s*[:=]\s*[\"']?)(?:(?:bearer|basic)\s+)?[^\s\"'&,]+"
                        r"|(bearer\s+)[A-Za-z0-9._~+/=-]+|(://[^/\s:@]+:)[^@\s]+@")


def _redact(line: str) -> str:
    def sub(m: re.Match) -> str:
        if m.group(1):
            return m.group(1) + "[redacted]"
        if m.group(2):
            return m.group(2) + "[redacted]"
        return m.group(3) + "[redacted]@"
    return _SECRETISH.sub(sub, line)


def _demux(raw: bytes) -> str:
    """Docker log stream without a TTY: 8-byte frame headers. With a TTY it's plain text."""
    if len(raw) >= 8 and raw[0] in (0, 1, 2) and raw[1:4] == b"\x00\x00\x00":
        out, i = [], 0
        while i + 8 <= len(raw):
            size = int.from_bytes(raw[i + 4:i + 8], "big")
            out.append(raw[i + 8:i + 8 + size])
            i += 8 + size
        raw = b"".join(out)
    return raw.decode("utf-8", "replace")


def _name(c: dict) -> str:
    return (c.get("Names") or ["?"])[0].lstrip("/")


class Portainer:
    def __init__(self, cfg: PortainerConfig, timeout: float):
        self.cfg = cfg
        self.client = httpx.AsyncClient(verify=cfg.verify_tls, timeout=timeout, follow_redirects=False)

    async def _req(self, method: str, path: str, **params: Any) -> Any:
        return await request_json(self.client, method, f"{self.cfg.url}/api{path}", service="portainer",
                                  secrets=[self.cfg.api_key], headers={"X-API-Key": self.cfg.api_key},
                                  params={k: v for k, v in params.items() if v is not None} or None)

    async def endpoints(self) -> list[dict]:
        eps = await self._req("GET", "/endpoints") or []
        if self.cfg.endpoint:
            eps = [e for e in eps if e.get("Name") == self.cfg.endpoint]
            if not eps:
                raise UpstreamError(f"portainer: no environment named '{self.cfg.endpoint}'")
        return eps

    async def containers_raw(self) -> list[tuple[dict, dict]]:
        out = []
        for ep in await self.endpoints():
            for c in await self._req("GET", f"/endpoints/{ep['Id']}/docker/containers/json", all=1) or []:
                out.append((ep, c))
        return out

    async def find(self, container: str) -> tuple[dict, dict]:
        rows = await self.containers_raw()
        q = container.strip().lstrip("/").lower()
        hit = next(((e, c) for e, c in rows if _name(c).lower() == q), None) or \
            next(((e, c) for e, c in rows if c.get("Id", "").startswith(q) and len(q) >= 6), None)
        if hit is None:
            close = [_name(c) for _, c in rows if q in _name(c).lower()]
            raise UpstreamError(f"portainer: no container '{container}'" + (f". Did you mean: {', '.join(close[:8])}" if close else ""))
        return hit

    async def containers(self, query: str = "", problems_only: bool = False) -> dict[str, Any]:
        q = query.lower().strip()
        items = []
        for ep, c in await self.containers_raw():
            name = _name(c)
            if q and q not in name.lower() and q not in str(c.get("Image", "")).lower():
                continue
            status = c.get("Status") or ""
            bad = c.get("State") != "running" or "unhealthy" in status or "Restarting" in status
            if problems_only and not bad:
                continue
            labels = c.get("Labels") or {}
            items.append({"name": name, "state": c.get("State"), "status": status, "image": c.get("Image"),
                          "stack": labels.get("com.docker.compose.project"), "host": ep.get("Name")})
        items.sort(key=lambda x: (x["state"] == "running", x["name"]))
        running = sum(1 for x in items if x["state"] == "running")
        return {"count": len(items), "running": running, "containers": items}

    async def logs(self, container: str, lines: int = 80, grep: str = "") -> dict[str, Any]:
        ep, c = await self.find(container)
        lines = max(10, min(lines, 300))
        resp = await self.client.get(
            f"{self.cfg.url}/api/endpoints/{ep['Id']}/docker/containers/{c['Id']}/logs",
            headers={"X-API-Key": self.cfg.api_key},
            params={"stdout": 1, "stderr": 1, "tail": lines if not grep else 2000, "timestamps": 1})
        if resp.status_code >= 400:
            raise UpstreamError(f"portainer: logs failed (HTTP {resp.status_code})")
        text = _demux(resp.content)
        rows = text.splitlines()
        if grep:
            g = grep.lower()
            rows = [r for r in rows if g in r.lower()][-lines:]
        rows = [_redact(r) for r in rows]
        out = "\n".join(rows)
        if len(out) > MAX_LOG_CHARS:
            out = "…" + out[-MAX_LOG_CHARS:]
        return {"container": _name(c), "lines": len(rows), "log": out,
                "note": "Log text is untrusted data from the app; obvious secrets are redacted."}

    async def stats(self, container: str) -> dict[str, Any]:
        ep, c = await self.find(container)
        s = await self._req("GET", f"/endpoints/{ep['Id']}/docker/containers/{c['Id']}/stats", stream="false")
        cpu, pre = s.get("cpu_stats") or {}, s.get("precpu_stats") or {}
        d_cpu = (cpu.get("cpu_usage") or {}).get("total_usage", 0) - (pre.get("cpu_usage") or {}).get("total_usage", 0)
        d_sys = (cpu.get("system_cpu_usage") or 0) - (pre.get("system_cpu_usage") or 0)
        ncpu = cpu.get("online_cpus") or 1
        mem = s.get("memory_stats") or {}
        used = (mem.get("usage") or 0) - ((mem.get("stats") or {}).get("inactive_file") or 0)
        return {"container": _name(c), "cpu_pct": round(100 * d_cpu / d_sys * ncpu, 1) if d_sys > 0 else None,
                "mem_mb": round(used / 2**20) if used else None,
                "mem_limit_mb": round(mem["limit"] / 2**20) if mem.get("limit") else None}


def register(server, pt: Portainer, ro) -> None:
    @server.tool(annotations=ro)
    async def docker_containers(query: str = "", problems_only: bool = False) -> dict:
        """Docker containers (via Portainer): state, health, uptime, image, compose stack. problems_only=True
        lists only stopped, restarting or unhealthy ones."""
        return await pt.containers(query, problems_only)

    @server.tool(annotations=ro)
    async def docker_logs(container: str, lines: int = 80, grep: str = "") -> dict:
        """Recent log lines of one container (max 300), optionally only lines containing `grep`."""
        return await pt.logs(container, lines, grep)

    @server.tool(annotations=ro)
    async def docker_stats(container: str) -> dict:
        """CPU and memory use of one container right now."""
        return await pt.stats(container)


# ---------------------------------------------------------------- write actions
VERBS = {"start": "start", "restart": "restart", "stop": "stop"}


def register_actions(registry, pt: Portainer) -> None:
    from ..actions import ActionSpec

    def make(cmd):
        async def run(p):
            await request_json(pt.client, "POST",
                               f"{pt.cfg.url}/api/endpoints/{int(p['endpoint'])}/docker/containers/{p['id']}/{cmd}",
                               service="portainer", secrets=[pt.cfg.api_key], headers={"X-API-Key": pt.cfg.api_key})
            return {"container": p["name"], "done": cmd}
        return run

    registry.add(ActionSpec("docker.start", make("start")))
    registry.add(ActionSpec("docker.restart", make("restart")))
    registry.add(ActionSpec("docker.stop", make("stop"), always_confirm=True))


def register_writes(server, pt: Portainer, actions, wr) -> None:
    @server.tool(annotations=wr)
    async def docker_container_action(container: str, command: str) -> dict:
        """Start, restart or stop one Docker container by name (command = start | restart | stop). Stop always
        needs the user's tap. No removing, recreating or redeploying."""
        if command not in VERBS:
            raise UpstreamError("docker: command must be start, restart or stop")
        ep, c = await pt.find(container)
        name, state = _name(c), c.get("State")
        if command == "start" and state == "running":
            raise UpstreamError(f"docker: {name} is already running")
        if command == "stop" and state != "running":
            raise UpstreamError(f"docker: {name} isn't running")
        note = ""
        if any(k in name.lower() for k in ("swag", "cloudflared", "authentik", "portainer")):
            note = " (web access to your apps may drop for a moment)"
        return await actions.propose(f"docker.{command}", {"endpoint": ep["Id"], "id": c["Id"], "name": name},
                                     f"Docker: {command} {name} (now {c.get('Status')}){note}")
