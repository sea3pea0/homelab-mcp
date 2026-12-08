"""Proxmox VE: node load, guests, storage, ZFS health, backups. Start/shutdown/reboot are actions."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from ..config import ProxmoxConfig
from ..upstream import UpstreamError, request_json


def _gb(n: Any) -> float | None:
    return round(n / 2**30, 1) if isinstance(n, (int, float)) else None


def _pct(used: Any, total: Any) -> float | None:
    return round(100 * used / total, 1) if isinstance(used, (int, float)) and total else None


def _when(ts: Any) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if isinstance(ts, (int, float)) and ts else None


class Proxmox:
    def __init__(self, cfg: ProxmoxConfig, timeout: float):
        self.cfg = cfg
        # Own client: Proxmox uses a self-signed cert by default.
        self.client = httpx.AsyncClient(verify=cfg.verify_tls, timeout=timeout, follow_redirects=False)

    @property
    def _auth(self) -> dict:
        return {"Authorization": f"PVEAPIToken={self.cfg.token_id}={self.cfg.token_secret}"}

    async def _req(self, method: str, path: str, **params: Any) -> Any:
        res = await request_json(
            self.client, method, f"{self.cfg.url}/api2/json{path}", service="proxmox",
            secrets=[self.cfg.token_secret], headers=self._auth,
            **({"params": {k: v for k, v in params.items() if v is not None}} if method == "GET" else {"data": params}),
        )
        return (res or {}).get("data") if isinstance(res, dict) else res

    async def nodes(self) -> list[str]:
        if self.cfg.node:
            return [self.cfg.node]
        return [n["node"] for n in await self._req("GET", "/nodes") or []]

    async def guests_raw(self) -> list[dict]:
        rows = await self._req("GET", "/cluster/resources", type="vm") or []
        return [r for r in rows if not r.get("template")]

    async def find_guest(self, guest: str) -> dict:
        rows = await self.guests_raw()
        g = str(guest).strip().lower()
        hit = next((r for r in rows if str(r.get("vmid")) == g), None) or \
            next((r for r in rows if str(r.get("name", "")).lower() == g), None)
        if hit is None:
            opts = ", ".join(f"{r.get('vmid')} {r.get('name')}" for r in rows)
            raise UpstreamError(f"proxmox: no guest '{guest}'. Guests: {opts}")
        return hit

    async def overview(self) -> dict[str, Any]:
        out = []
        for node in await self.nodes():
            st = await self._req("GET", f"/nodes/{node}/status") or {}
            mem, swap, root = st.get("memory") or {}, st.get("swap") or {}, st.get("rootfs") or {}
            out.append({"node": node, "version": st.get("pveversion"), "uptime_h": round((st.get("uptime") or 0) / 3600, 1),
                        "cpu_pct": round(100 * (st.get("cpu") or 0), 1), "load": st.get("loadavg"),
                        "ram_used_gb": _gb(mem.get("used")), "ram_total_gb": _gb(mem.get("total")),
                        "ram_pct": _pct(mem.get("used"), mem.get("total")),
                        "swap_pct": _pct(swap.get("used"), swap.get("total")),
                        "root_disk_pct": _pct(root.get("used"), root.get("total"))})
        guests = await self.guests_raw()
        running = sum(1 for g in guests if g.get("status") == "running")
        return {"nodes": out, "guests_running": running, "guests_total": len(guests),
                "stopped": [f"{g.get('vmid')} {g.get('name')}" for g in guests if g.get("status") != "running"]}

    async def guests(self) -> dict[str, Any]:
        out = []
        for g in sorted(await self.guests_raw(), key=lambda r: r.get("vmid", 0)):
            out.append({"vmid": g.get("vmid"), "name": g.get("name"), "type": g.get("type"), "node": g.get("node"),
                        "status": g.get("status"), "cpu_pct": round(100 * (g.get("cpu") or 0), 1),
                        "cpus": g.get("maxcpu"), "ram_used_gb": _gb(g.get("mem")), "ram_max_gb": _gb(g.get("maxmem")),
                        "ram_pct": _pct(g.get("mem"), g.get("maxmem")),
                        "disk_pct": _pct(g.get("disk"), g.get("maxdisk")) if g.get("type") == "lxc" else None,
                        "uptime_h": round((g.get("uptime") or 0) / 3600, 1)})
        return {"guests": out, "note": "VM disk use isn't visible from Proxmox (only containers')."}

    async def storage(self) -> dict[str, Any]:
        out, pools = [], []
        for node in await self.nodes():
            for s in await self._req("GET", f"/nodes/{node}/storage") or []:
                out.append({"node": node, "storage": s.get("storage"), "type": s.get("type"),
                            "active": bool(s.get("active")), "content": s.get("content"),
                            "used_gb": _gb(s.get("used")), "total_gb": _gb(s.get("total")),
                            "used_pct": _pct(s.get("used"), s.get("total"))})
            try:
                for z in await self._req("GET", f"/nodes/{node}/disks/zfs") or []:
                    pools.append({"node": node, "pool": z.get("name"), "health": z.get("health"),
                                  "used_pct": _pct(z.get("alloc"), z.get("size")), "size_gb": _gb(z.get("size"))})
            except UpstreamError:
                pass
        return {"storage": out, "zfs_pools": pools}

    async def backups(self, days: int = 7) -> dict[str, Any]:
        days = max(1, min(days, 60))
        since = datetime.now(timezone.utc).timestamp() - days * 86400
        tasks, last = [], {}
        for node in await self.nodes():
            for t in await self._req("GET", f"/nodes/{node}/tasks", typefilter="vzdump", limit=50, since=int(since)) or []:
                tasks.append({"node": node, "started": _when(t.get("starttime")), "ended": _when(t.get("endtime")),
                              "guest": t.get("id") or "job", "status": t.get("status") or "running"})
            for s in await self._req("GET", f"/nodes/{node}/storage", content="backup") or []:
                if not s.get("active"):
                    continue
                try:
                    items = await self._req("GET", f"/nodes/{node}/storage/{s['storage']}/content", content="backup")
                except UpstreamError:
                    continue
                for it in items or []:
                    vmid = it.get("vmid")
                    if vmid is not None and (it.get("ctime") or 0) > (last.get(vmid, {}).get("_ts") or 0):
                        last[vmid] = {"_ts": it.get("ctime"), "storage": s["storage"], "size_gb": _gb(it.get("size"))}
        names = {g.get("vmid"): g.get("name") for g in await self.guests_raw()}
        latest = [{"vmid": v, "name": names.get(v), "last_backup": _when(d["_ts"]), "storage": d["storage"],
                   "size_gb": d["size_gb"]} for v, d in sorted(last.items())]
        never = [f"{v} {n}" for v, n in names.items() if v not in last]
        failed = [t for t in tasks if t["status"] not in ("OK", "running")]
        return {"days": days, "jobs": tasks[:20], "failed": failed, "latest_per_guest": latest,
                "no_backup_found": never}


def register(server, pm: Proxmox, ro) -> None:
    @server.tool(annotations=ro)
    async def proxmox_overview() -> dict:
        """Proxmox host health: CPU, RAM, swap, root disk, uptime, version, and which guests are stopped."""
        return await pm.overview()

    @server.tool(annotations=ro)
    async def proxmox_guests() -> dict:
        """Every VM and container with status, CPU, RAM use and uptime."""
        return await pm.guests()

    @server.tool(annotations=ro)
    async def proxmox_storage() -> dict:
        """Proxmox storages (used/free) and ZFS pool health."""
        return await pm.storage()

    @server.tool(annotations=ro)
    async def proxmox_backups(days: int = 7) -> dict:
        """Backup (vzdump) jobs in the last N days, failures, and the newest backup of each guest."""
        return await pm.backups(days)


# ---------------------------------------------------------------- write actions
POWER = {"start": "start", "shutdown": "shut down", "reboot": "reboot"}


def register_actions(registry, pm: Proxmox) -> None:
    from ..actions import ActionSpec

    def make(cmd):
        async def run(p):
            upid = await pm._req("POST", f"/nodes/{p['node']}/{p['type']}/{int(p['vmid'])}/status/{cmd}")
            return {"guest": p["label"], "command": cmd, "task": str(upid)[:80] if upid else None}
        return run

    registry.add(ActionSpec("proxmox.start", make("start")))
    # Shutting down or rebooting a guest takes services offline: always ask.
    registry.add(ActionSpec("proxmox.shutdown", make("shutdown"), always_confirm=True))
    registry.add(ActionSpec("proxmox.reboot", make("reboot"), always_confirm=True))


def register_writes(server, pm: Proxmox, actions, wr) -> None:
    @server.tool(annotations=wr)
    async def proxmox_power(guest: str, command: str) -> dict:
        """Start, cleanly shut down, or reboot a Proxmox VM/container (guest = vmid or name from proxmox_guests;
        command = start | shutdown | reboot). Shutdown and reboot always need the user's tap. No hard stop."""
        if command not in POWER:
            raise UpstreamError("proxmox: command must be start, shutdown or reboot")
        g = await pm.find_guest(guest)
        state = g.get("status")
        if command == "start" and state == "running":
            raise UpstreamError(f"proxmox: {g.get('name')} is already running")
        if command != "start" and state != "running":
            raise UpstreamError(f"proxmox: {g.get('name')} isn't running")
        label = f"{g.get('vmid')} {g.get('name')}"
        warn = ""
        if str(g.get("name", "")).lower() in ("homelab-mcp",):
            warn = " (this is the bot's own container: it will go quiet until it's back)"
        return await actions.propose(f"proxmox.{command}",
                                     {"node": g.get("node"), "type": g.get("type"), "vmid": g.get("vmid"), "label": label},
                                     f"Proxmox: {POWER[command]} {g.get('type')} {label}{warn}")
