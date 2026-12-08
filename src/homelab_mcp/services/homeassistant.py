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


# ---------------------------------------------------------------- write actions
# Domains the agent may call services on. Anything else (hassio, shell_command, rest_command,
# homeassistant.restart, ...) is refused outright.
WRITE_DOMAINS = {
    "light", "switch", "fan", "climate", "scene", "script", "media_player", "cover", "lock",
    "alarm_control_panel", "input_boolean", "input_number", "input_select", "input_button", "button",
    "vacuum", "humidifier", "water_heater", "valve", "siren", "automation", "number", "select",
}
# Physical-security domains: always need a tap, even if listed under actions.auto.
ALWAYS_CONFIRM_DOMAINS = {"lock", "alarm_control_panel", "cover", "valve", "siren"}


async def _ha_call(ha: HomeAssistant, params: dict) -> dict:
    body = {"entity_id": params["entity_id"], **(params.get("data") or {})}
    changed = await request_json(
        ha.client, "POST", f"{ha.cfg.url}/api/services/{params['domain']}/{params['service']}",
        service="homeassistant", secrets=[ha.cfg.token],
        headers={"Authorization": f"Bearer {ha.cfg.token}"}, json=body,
    )
    return {"changed": [_slim_state(s) for s in (changed or [])][:20]}


def register_actions(registry, ha: HomeAssistant) -> None:
    from ..actions import ActionSpec

    def factory(name: str):
        parts = name.split(".")
        if len(parts) != 3 or parts[1] not in WRITE_DOMAINS:
            return None
        return ActionSpec(name, lambda p: _ha_call(ha, p), always_confirm=parts[1] in ALWAYS_CONFIRM_DOMAINS)

    registry.add_prefix("ha.", factory)


def register_writes(server, ha: HomeAssistant, actions, wr) -> None:
    @server.tool(annotations=wr)
    async def ha_call_service(domain: str, service: str, entity_id: str, data: dict | None = None) -> dict:
        """Change something in Home Assistant, e.g. domain=light service=turn_on entity_id=light.kitchen
        data={"brightness_pct": 40}; climate/set_temperature with data={"temperature": 76}; scene/turn_on.
        Locks, alarm, covers (garage), valves and sirens always need the user's tap. Returns either the
        result or 'awaiting_approval' (nothing changed yet)."""
        if domain not in WRITE_DOMAINS:
            raise UpstreamError(f"homeassistant: domain '{domain}' is not allowed for actions")
        if not service.replace("_", "").isalnum():
            raise UpstreamError("homeassistant: invalid service name")
        if entity_id.split(".", 1)[0] != domain:
            raise UpstreamError(f"homeassistant: entity {entity_id} is not in domain {domain}")
        ha._check_domain(entity_id)
        state = await ha.get_state(entity_id)  # also proves the entity exists
        extra = f" {data}" if data else ""
        summary = f"Home Assistant: {service.replace('_', ' ')} {state.get('name') or entity_id}{extra} (now: {state.get('state')})"
        return await actions.propose(f"ha.{domain}.{service}",
                                     {"domain": domain, "service": service, "entity_id": entity_id, "data": data or {}},
                                     summary)


# ---------------------------------------------------------------- automations
# Services an automation the agent writes may call. Anything else (shell_command, rest_command, hassio,
# homeassistant.restart, ...) is refused: Chris can still add those himself in the HA editor.
AUTOMATION_EXTRA_SERVICES = {"notify", "persistent_notification", "tts", "timer", "counter", "input_text",
                             "input_datetime", "logbook", "telegram_bot"}
HOMEASSISTANT_SAFE = {"turn_on", "turn_off", "toggle", "update_entity"}
MAX_PREVIEW = 2500


def _services_in(node: Any) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("action", "service") and isinstance(v, str):
                found.append(v)
            else:
                found.extend(_services_in(v))
    elif isinstance(node, list):
        for v in node:
            found.extend(_services_in(v))
    return found


def check_automation(config: dict) -> dict:
    """Validate shape and allowed services; returns a cleaned copy (without 'id')."""
    if not isinstance(config, dict):
        raise UpstreamError("homeassistant: automation config must be an object")
    cfg = {k: v for k, v in config.items() if k != "id"}
    if not str(cfg.get("alias") or "").strip():
        raise UpstreamError("homeassistant: automation needs an alias (its name)")
    if not (cfg.get("triggers") or cfg.get("trigger")):
        raise UpstreamError("homeassistant: automation needs at least one trigger")
    if not (cfg.get("actions") or cfg.get("action")):
        raise UpstreamError("homeassistant: automation needs at least one action")
    bad = []
    for svc in _services_in({k: v for k, v in cfg.items() if k in ("actions", "action")}):
        if "{{" in svc or "{%" in svc:
            bad.append(f"{svc} (templated service names aren't allowed)")
            continue
        domain, _, name = svc.partition(".")
        if domain == "homeassistant" and name in HOMEASSISTANT_SAFE:
            continue
        if domain not in WRITE_DOMAINS and domain not in AUTOMATION_EXTRA_SERVICES:
            bad.append(svc)
    if bad:
        raise UpstreamError("homeassistant: these services can't go in an automation made from chat: "
                            + ", ".join(bad) + ". Add them in the Home Assistant editor instead.")
    return cfg


class Automations:
    def __init__(self, ha: HomeAssistant):
        self.ha = ha

    async def _req(self, method: str, path: str, body: Any = None) -> Any:
        try:
            return await request_json(
                self.ha.client, method, f"{self.ha.cfg.url}/api/config/automation/config/{path}",
                service="homeassistant", secrets=[self.ha.cfg.token],
                headers={"Authorization": f"Bearer {self.ha.cfg.token}"},
                **({"json": body} if body is not None else {}))
        except UpstreamError as e:
            if "authentication failed" in str(e):
                raise UpstreamError("homeassistant: editing automations needs the token of an admin user") from None
            raise

    async def list(self, query: str = "") -> dict[str, Any]:
        states = await self.ha._get("states")
        q = query.lower().strip()
        out = []
        for s in states:
            eid = s.get("entity_id", "")
            if not eid.startswith("automation."):
                continue
            a = s.get("attributes") or {}
            if q and q not in eid.lower() and q not in str(a.get("friendly_name", "")).lower():
                continue
            out.append({"entity_id": eid, "name": a.get("friendly_name"), "enabled": s.get("state") == "on",
                        "last_triggered": a.get("last_triggered")})
        return {"count": len(out), "automations": out[:200]}

    async def _id_for(self, entity_id: str) -> str:
        if not entity_id.startswith("automation."):
            raise UpstreamError("homeassistant: give an automation.* entity id")
        a = (await self.ha._get(f"states/{entity_id}")).get("attributes") or {}
        if not a.get("id"):
            raise UpstreamError(f"homeassistant: {entity_id} has no id, so it's defined in a YAML file and "
                                "can't be edited from here")
        return str(a["id"])

    async def config(self, aid: str, entity_id: str) -> dict:
        """Config of a UI-managed (automations.yaml) automation; package automations give 404."""
        try:
            return await self._req("GET", aid)
        except UpstreamError as e:
            if "HTTP 404" in str(e) or "HTTP 400" in str(e):
                raise UpstreamError(f"homeassistant: {entity_id} lives in a YAML package, not in the UI editor, "
                                    "so it can't be read or changed from here. It can still be turned on/off "
                                    "or run with ha_call_service (domain automation).") from None
            raise

    async def get(self, entity_id: str) -> dict[str, Any]:
        aid = await self._id_for(entity_id)
        return {"entity_id": entity_id, "id": aid, "config": await self.config(aid, entity_id)}


def _preview(cfg: dict) -> str:
    import yaml
    text = yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, default_flow_style=False).strip()
    if len(text) > MAX_PREVIEW:
        raise UpstreamError("homeassistant: that automation is too long to review in Telegram; split it up "
                            "or build it in the Home Assistant editor")
    return text


def _security_flag(cfg: dict) -> str:
    hits = sorted({svc.split(".", 1)[0] for svc in _services_in(cfg.get("actions") or cfg.get("action"))
                   if svc.split(".", 1)[0] in ALWAYS_CONFIRM_DOMAINS})
    return f"\n⚠️ Controls {', '.join(hits)} automatically, with no tap each time." if hits else ""


def _diff(old: dict, new: dict) -> str:
    import difflib

    import yaml
    a = yaml.safe_dump({k: v for k, v in (old or {}).items() if k != "id"}, sort_keys=False).splitlines()
    b = yaml.safe_dump(new, sort_keys=False).splitlines()
    text = "\n".join(l for l in difflib.unified_diff(a, b, "before", "after", lineterm="", n=1)
                     if not l.startswith(("---", "+++")))
    if not text:
        raise UpstreamError("homeassistant: that's the same as the current automation; nothing to change")
    if len(text) > MAX_PREVIEW:
        raise UpstreamError("homeassistant: that change is too big to review in Telegram; edit it in the "
                            "Home Assistant editor")
    return text


def register_automations(server, ha: HomeAssistant, actions, ro, wr) -> None:
    auto = Automations(ha)

    @server.tool(annotations=ro)
    async def ha_list_automations(query: str = "") -> dict:
        """Home Assistant automations: name, enabled, last triggered, and whether it can be edited from here
        (only automations made in the UI can be)."""
        return await auto.list(query)

    @server.tool(annotations=ro)
    async def ha_get_automation(entity_id: str) -> dict:
        """Full config of one UI-made automation (triggers, conditions, actions), e.g. automation.porch_lights."""
        return await auto.get(entity_id)

    @server.tool(annotations=wr)
    async def ha_save_automation(config: dict, entity_id: str = "") -> dict:
        """Create a Home Assistant automation, or replace an existing UI-made one (pass its entity_id; read it
        first with ha_get_automation and send the whole edited config). config uses HA's automation format:
        {"alias": "...", "description": "...", "mode": "single",
         "triggers": [{"trigger": "state", "entity_id": "binary_sensor.front_door", "to": "on"}],
         "conditions": [{"condition": "sun", "after": "sunset"}],
         "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.porch"}}]}.
        Check entity ids with ha_search_entities first. Only device-control and notify services are allowed.
        Always needs the user's tap; the full YAML is shown to them."""
        cfg = check_automation(config)
        if entity_id:
            aid = await auto._id_for(entity_id)
            old = await auto.config(aid, entity_id)
            body = _diff(old, cfg)
            verb = "Change automation"
        else:
            import time
            aid, verb, body = str(int(time.time() * 1000)), "Create automation", _preview(cfg)
        flag = _security_flag(cfg)
        return await actions.propose("ha.automation_save", {"id": aid, "config": cfg},
                                     f"Home Assistant: {verb} \"{cfg['alias']}\"{flag}\n\n{body}")

    @server.tool(annotations=wr)
    async def ha_delete_automation(entity_id: str) -> dict:
        """Delete a UI-made Home Assistant automation. To pause one instead, use ha_call_service
        automation/turn_off. Always needs the user's tap."""
        aid = await auto._id_for(entity_id)
        name = (await ha.get_state(entity_id)).get("name") or entity_id
        return await actions.propose("ha.automation_delete", {"id": aid, "name": name},
                                     f"Home Assistant: delete automation \"{name}\"")


def register_automation_actions(registry, ha: HomeAssistant) -> None:
    from ..actions import ActionSpec
    auto = Automations(ha)

    async def save(p):
        cfg = check_automation(p["config"])  # re-check at execution time
        await auto._req("POST", p["id"], cfg)
        return {"saved": cfg["alias"], "id": p["id"]}

    async def delete(p):
        await auto._req("DELETE", p["id"])
        return {"deleted": p["name"]}

    registry.add(ActionSpec("ha.automation_save", save, always_confirm=True))
    registry.add(ActionSpec("ha.automation_delete", delete, always_confirm=True))
