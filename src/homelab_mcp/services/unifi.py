"""UniFi Network on the UDM. Strictly read-only."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from ..upstream import UpstreamError
from .unifi_common import Console, paged, session_query

BASE = "/proxy/network/integration/v1"


class UnifiNetwork:
    def __init__(self, console: Console):
        self.c = console
        self._site_id: str | None = None

    async def site_id(self) -> str:
        if self._site_id is None:
            sites, _ = await paged(self.c, f"{BASE}/sites", 50)
            want = self.c.cfg.site
            match = next((s for s in sites if s.get("internalReference") == want or s.get("name") == want), None)
            self._site_id = (match or sites[0])["id"]
        return self._site_id

    async def overview(self) -> dict[str, Any]:
        info = await self.c.api(f"{BASE}/info")
        sid = await self.site_id()
        devices, dtotal = await paged(self.c, f"{BASE}/sites/{sid}/devices", 500)
        _, ctotal = await paged(self.c, f"{BASE}/sites/{sid}/clients", 1)
        states: dict[str, int] = {}
        for d in devices:
            states[d.get("state", "?")] = states.get(d.get("state", "?"), 0) + 1
        offline = [d.get("name") for d in devices if d.get("state") not in ("ONLINE", None)]
        updatable = [d.get("name") for d in devices if d.get("firmwareUpdatable")]
        return {"network_app_version": info.get("applicationVersion"), "devices": dtotal,
                "device_states": states, "not_online": offline, "firmware_updates": updatable,
                "clients_connected": ctotal}

    async def devices(self, query: str = "") -> dict[str, Any]:
        sid = await self.site_id()
        devices, total = await paged(self.c, f"{BASE}/sites/{sid}/devices", 500)
        q = query.lower()
        out = [{"id": d.get("id"), "name": d.get("name"), "model": d.get("model"), "ip": d.get("ipAddress"),
                "mac": d.get("macAddress"), "state": d.get("state"), "firmware": d.get("firmwareVersion"),
                "update_available": d.get("firmwareUpdatable")}
               for d in devices if not q or q in f"{d.get('name')} {d.get('model')} {d.get('ipAddress')}".lower()]
        return {"total": total, "items": out}

    async def device_stats(self, device_id: str) -> dict[str, Any]:
        sid = await self.site_id()
        s = await self.c.api(f"{BASE}/sites/{sid}/devices/{device_id}/statistics/latest")
        return {"uptime_h": round((s.get("uptimeSec") or 0) / 3600, 1), "cpu_pct": s.get("cpuUtilizationPct"),
                "mem_pct": s.get("memoryUtilizationPct"), "load_1m": s.get("loadAverage1Min"),
                "last_heartbeat": s.get("lastHeartbeatAt"), "uplink": s.get("uplink"),
                "interfaces": s.get("interfaces")}

    async def clients(self, query: str = "", limit: int = 50) -> dict[str, Any]:
        sid = await self.site_id()
        clients, total = await paged(self.c, f"{BASE}/sites/{sid}/clients", 1000)
        q = query.lower()
        out = []
        for c in clients:
            if q and q not in f"{c.get('name')} {c.get('ipAddress')} {c.get('macAddress')}".lower():
                continue
            out.append({"name": c.get("name"), "type": c.get("type"), "ip": c.get("ipAddress"),
                        "mac": c.get("macAddress"), "connected_at": c.get("connectedAt"),
                        "uplink_device": c.get("uplinkDeviceId"), "access": (c.get("access") or {}).get("type")})
        limit = max(1, min(limit, 200))
        return {"connected": total, "total_matches": len(out), "items": out[:limit]}

    async def health(self) -> dict[str, Any]:
        data = await self.c.session(f"/proxy/network/api/s/{self.c.cfg.site}/stat/health")
        out = []
        for sub in data.get("data", []):
            item = {"subsystem": sub.get("subsystem"), "status": sub.get("status")}
            for k in ("wan_ip", "isp_name", "latency", "uptime", "xput_up", "xput_down", "speedtest_ping",
                      "num_user", "num_guest", "num_ap", "num_sw", "num_disconnected", "drops"):
                if k in sub:
                    item[k] = sub[k]
            if "uptime_stats" in sub:
                item["wan_uptime_stats"] = sub["uptime_stats"]
            out.append(item)
        return {"subsystems": out}

    async def alarms(self, limit: int = 25, hours: int = 24) -> dict[str, Any]:
        """Recent critical events. Network 8+ keeps these in the System Log (searched with POST);
        older versions have stat/alarm. Try the System Log first."""
        site = self.c.cfg.site
        hours = max(1, min(hours, 168))
        now = int(time.time() * 1000)
        body = {"timestampFrom": now - hours * 3600_000, "timestampTo": now,
                "pageSize": max(1, min(limit, 100)), "pageNumber": 0}
        try:
            data = await session_query(self.c, f"/proxy/network/v2/api/site/{site}/system-log/critical", body)
            rows = data.get("data", []) if isinstance(data, dict) else (data or [])
            out = []
            for r in rows[:limit]:
                if not isinstance(r, dict):
                    continue
                ts = r.get("timestamp") or r.get("time")
                out.append({
                    "time": datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat() if isinstance(ts, (int, float)) else ts,
                    "category": r.get("category"), "severity": r.get("severity"),
                    "title": r.get("title") or r.get("key") or r.get("event"),
                    "message": r.get("message") or r.get("msg") or r.get("description"),
                    # Device/client names etc. live in "parameters"; keep just their display values.
                    "details": {k: (v.get("name") or v.get("target_id") or v.get("id")) if isinstance(v, dict) else v
                                for k, v in (r.get("parameters") or {}).items()} or None,
                })
            total = data.get("total_element_count") if isinstance(data, dict) else None
            return {"source": "system-log", "hours": hours, "count": total if total is not None else len(out), "items": out}
        except UpstreamError as e:
            if not any(code in str(e) for code in ("HTTP 404", "HTTP 405", "HTTP 400")):
                raise
        for path in (f"/proxy/network/api/s/{site}/stat/alarm", f"/proxy/network/api/s/{site}/list/alarm"):
            try:
                data = await self.c.session(path, archived="false")
            except UpstreamError as e:
                if any(code in str(e) for code in ("HTTP 404", "HTTP 400")):
                    continue
                raise
            rows = sorted([a for a in data.get("data", []) if isinstance(a, dict)],
                          key=lambda a: a.get("time", 0), reverse=True)
            return {"source": "alarms", "count": len(rows),
                    "items": [{"time": a.get("datetime"), "title": a.get("key"), "message": a.get("msg")} for a in rows[:limit]]}
        return {"count": None, "items": [], "note": "this UniFi Network version doesn't expose alarms on any known endpoint"}


def register(server, net: UnifiNetwork, ro) -> None:
    @server.tool(annotations=ro)
    async def unifi_overview() -> dict:
        """UniFi network summary: device counts by state, devices not online, pending firmware, client count."""
        return await net.overview()

    @server.tool(annotations=ro)
    async def unifi_devices(query: str = "") -> dict:
        """UniFi devices (gateway, switches, APs) with model, IP, state and firmware. Optional text filter."""
        return await net.devices(query)

    @server.tool(annotations=ro)
    async def unifi_device_stats(device_id: str) -> dict:
        """Live CPU, memory, uptime and uplink of one UniFi device (id from unifi_devices)."""
        return await net.device_stats(device_id)

    @server.tool(annotations=ro)
    async def unifi_clients(query: str = "", limit: int = 50) -> dict:
        """Connected clients with IP, MAC and connection type. Filter by name, IP or MAC."""
        return await net.clients(query, limit)

    if net.c.has_login:
        @server.tool(annotations=ro)
        async def unifi_health() -> dict:
            """WAN/ISP, LAN, WLAN and VPN health: status, WAN IP, latency, throughput, uptime."""
            return await net.health()

        @server.tool(annotations=ro)
        async def unifi_alarms(limit: int = 25, hours: int = 24) -> dict:
            """Recent critical UniFi events (System Log: internet drops, devices offline, power, security), newest first."""
            return await net.alarms(limit, hours)


# ---------------------------------------------------------------- write actions
def register_actions(registry, net: UnifiNetwork) -> None:
    from ..actions import ActionSpec

    async def restart(p):
        sid = await net.site_id()
        await net.c.api_post(f"{BASE}/sites/{sid}/devices/{p['device_id']}/actions", {"action": "RESTART"})
        return {"restarting": p["name"]}

    async def power_cycle(p):
        sid = await net.site_id()
        await net.c.api_post(f"{BASE}/sites/{sid}/devices/{p['device_id']}/interfaces/ports/{int(p['port'])}/actions",
                             {"action": "POWER_CYCLE"})
        return {"power_cycled": f"{p['name']} port {p['port']}"}

    # Restarting network gear can cut everyone off, so these always need a tap.
    registry.add(ActionSpec("unifi.restart_device", restart, always_confirm=True))
    registry.add(ActionSpec("unifi.power_cycle_port", power_cycle, always_confirm=True))


def register_writes(server, net: UnifiNetwork, actions, wr) -> None:
    async def _device(device_id: str) -> dict:
        devices = (await net.devices())["items"]
        d = next((x for x in devices if device_id in (x["id"], x["name"])), None)
        if d is None:
            raise UpstreamError(f"unifi: no device '{device_id}'. Devices: {', '.join(str(x['name']) for x in devices)}")
        return d

    @server.tool(annotations=wr)
    async def unifi_restart_device(device: str) -> dict:
        """Restart a UniFi device (name or id from unifi_devices). Always needs the user's tap."""
        d = await _device(device)
        warn = " (this is the gateway: the whole network drops for a few minutes)" if str(d.get("model", "")).upper().startswith(("UDM", "UDR", "UXG", "UCG")) else ""
        return await actions.propose("unifi.restart_device", {"device_id": d["id"], "name": d["name"]},
                                     f"UniFi: restart {d['name']} ({d['model']}, {d['ip']}){warn}")

    @server.tool(annotations=wr)
    async def unifi_power_cycle_port(device: str, port: int) -> dict:
        """Power-cycle PoE on one switch port (reboots whatever it powers, e.g. a camera or AP). Always needs a tap."""
        d = await _device(device)
        return await actions.propose("unifi.power_cycle_port", {"device_id": d["id"], "name": d["name"], "port": port},
                                     f"UniFi: power-cycle PoE on {d['name']} port {port}")
