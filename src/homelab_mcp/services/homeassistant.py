"""Home Assistant REST API (long-lived access token). Read-only in this version."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..config import HAConfig
from ..upstream import UpstreamError, request_json


def _slim_state(s: dict[str, Any]) -> dict[str, Any]:
    attrs = s.get("attributes", {}) or {}
    out = {"entity_id": s.get("entity_id"), "state": s.get("state")}
    if name := attrs.get("friendly_name"):
        out["name"] = name
    if unit := attrs.get("unit_of_measurement"):
        out["unit"] = unit
    if area := attrs.get("area"):
        out["area"] = area
    out["last_changed"] = s.get("last_changed")
    return out


class HomeAssistant:
    def __init__(self, cfg: HAConfig, client: httpx.AsyncClient):
        self.cfg = cfg
        self.client = client

    async def _get(self, path: str, **params: Any) -> Any:
        return await request_json(
            self.client, "GET", f"{self.cfg.url}/api/{path}",
            service="homeassistant", secrets=[self.cfg.token],
            headers={"Authorization": f"Bearer {self.cfg.token}"},
            params={k: v for k, v in params.items() if v is not None},
        )

    def _check_domain(self, entity_id: str) -> None:
        allowed = self.cfg.allowed_domains
        domain = entity_id.split(".", 1)[0]
        if allowed and domain not in allowed:
            raise UpstreamError(f"homeassistant: domain '{domain}' is not in allowed_domains")

    async def status(self) -> dict[str, Any]:
        conf = await self._get("config")
        return {
            "version": conf.get("version"),
            "location": conf.get("location_name"),
            "time_zone": conf.get("time_zone"),
            "state": conf.get("state"),
            "safe_mode": conf.get("safe_mode"),
        }

    async def search_entities(self, query: str = "", domain: str = "", limit: int = 50) -> dict[str, Any]:
        states = await self._get("states")
        q = query.lower().strip()
        hits = []
        for s in states:
            eid = s.get("entity_id", "")
            d = eid.split(".", 1)[0]
            if domain and d != domain:
                continue
            if self.cfg.allowed_domains and d not in self.cfg.allowed_domains:
                continue
            name = (s.get("attributes") or {}).get("friendly_name", "")
            if q and q not in eid.lower() and q not in str(name).lower():
                continue
            hits.append(_slim_state(s))
        limit = max(1, min(limit, 200))
        return {"total_matches": len(hits), "returned": min(len(hits), limit), "entities": hits[:limit]}

    async def get_state(self, entity_id: str) -> dict[str, Any]:
        self._check_domain(entity_id)
        s = await self._get(f"states/{entity_id}")
        out = _slim_state(s)
        # Full attributes for a single entity, minus noisy picture blobs.
        out["attributes"] = {k: v for k, v in (s.get("attributes") or {}).items()
                             if k not in ("entity_picture",)}
        return out

    async def history(self, entity_id: str, hours: int = 24) -> dict[str, Any]:
        self._check_domain(entity_id)
        hours = max(1, min(hours, 24 * 7))
        start = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        data = await self._get(f"history/period/{start}", filter_entity_id=entity_id,
                               minimal_response="", no_attributes="")
        series = data[0] if data else []
        points = [{"state": p.get("state"), "at": p.get("last_changed")} for p in series]
        # Keep the answer small: at most 100 points, evenly sampled.
        if len(points) > 100:
            step = len(points) / 100
            points = [points[int(i * step)] for i in range(100)] + [points[-1]]
        return {"entity_id": entity_id, "hours": hours, "changes": len(series), "points": points}

    async def list_unavailable(self) -> dict[str, Any]:
        states = await self._get("states")
        bad = [_slim_state(s) for s in states
               if s.get("state") in ("unavailable", "unknown")
               and (not self.cfg.allowed_domains
                    or s.get("entity_id", "").split(".", 1)[0] in self.cfg.allowed_domains)]
        return {"count": len(bad), "entities": bad[:200]}


def register(server, ha: HomeAssistant, ro) -> None:
    @server.tool(annotations=ro)
    async def ha_status() -> dict:
        """Home Assistant version, location, time zone and run state."""
        return await ha.status()

    @server.tool(annotations=ro)
    async def ha_search_entities(query: str = "", domain: str = "", limit: int = 50) -> dict:
        """Find Home Assistant entities by text in the entity_id or friendly name.
        Optional domain filter, e.g. light, switch, sensor, climate, lock, media_player."""
        return await ha.search_entities(query, domain, limit)

    @server.tool(annotations=ro)
    async def ha_get_state(entity_id: str) -> dict:
        """Current state and all attributes of one entity, e.g. climate.living_room."""
        return await ha.get_state(entity_id)

    @server.tool(annotations=ro)
    async def ha_history(entity_id: str, hours: int = 24) -> dict:
        """State changes of one entity over the last N hours (max 168), sampled to 100 points."""
        return await ha.history(entity_id, hours)

    @server.tool(annotations=ro)
    async def ha_unavailable_entities() -> dict:
        """Entities currently 'unavailable' or 'unknown': quick way to spot dead devices."""
        return await ha.list_unavailable()
