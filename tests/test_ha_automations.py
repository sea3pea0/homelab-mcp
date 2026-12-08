import json

import httpx
import respx

from conftest import HA, call
from homelab_mcp.actions import ActionStore, execute_approved
from homelab_mcp.server import build_registry, build_services
from test_tools import is_error, payload

CFG = f"{HA}/api/config/automation/config"
PORCH = {"alias": "Porch at sunset", "triggers": [{"trigger": "sun", "event": "sunset"}],
         "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.porch"}}]}


async def approve(cfg, aid):
    store = ActionStore(cfg.actions_db)
    async with httpx.AsyncClient() as client:
        reg = build_registry(build_services(cfg, client))
        assert store.claim(aid, "approved", "tg:1")
        return await execute_approved(reg, store, aid)


@respx.mock
async def test_create_shows_yaml_and_waits(server, cfg):
    post = respx.post(url__regex=rf"{CFG}/\d+").mock(return_value=httpx.Response(200, json={"result": "ok"}))
    out = payload(await call(server, "ha_save_automation", config=PORCH))
    assert out["status"] == "awaiting_approval" and "light.porch" in out["action"] and "Create" in out["action"]
    assert not post.called
    ok, res = await approve(cfg, out["action_id"])
    assert ok and json.loads(post.calls[0].request.content) == PORCH


async def test_dangerous_services_refused(server):
    bad = dict(PORCH, actions=[{"action": "shell_command.wipe"}, {"action": "homeassistant.restart"},
                               {"choose": [{"sequence": [{"service": "hassio.addon_stop"}]}]}])
    res = await call(server, "ha_save_automation", config=bad)
    text = str(res)
    assert is_error(res) and "shell_command.wipe" in text and "homeassistant.restart" in text and "hassio" in text


async def test_templated_service_refused(server):
    res = await call(server, "ha_save_automation", config=dict(PORCH, actions=[{"action": "{{ x }}"}]))
    assert is_error(res) and "templated" in str(res)


@respx.mock
async def test_lock_automation_is_flagged(server):
    respx.post(url__regex=rf"{CFG}/\d+").mock(return_value=httpx.Response(200, json={}))
    cfg = dict(PORCH, actions=[{"action": "lock.unlock", "target": {"entity_id": "lock.front"}}])
    out = payload(await call(server, "ha_save_automation", config=cfg))
    assert "⚠️" in out["action"] and "lock" in out["action"]


@respx.mock
async def test_package_automation_cannot_be_edited(server):
    respx.get(f"{HA}/api/states/automation.sms").mock(return_value=httpx.Response(200, json={
        "entity_id": "automation.sms", "state": "on", "attributes": {"id": "pkg1"}}))
    respx.get(f"{CFG}/pkg1").mock(return_value=httpx.Response(404, json={"message": "Resource not found"}))
    res = await call(server, "ha_save_automation", config=PORCH, entity_id="automation.sms")
    assert is_error(res) and "YAML package" in str(res)


@respx.mock
async def test_change_shows_diff(server):
    respx.get(f"{HA}/api/states/automation.porch").mock(return_value=httpx.Response(200, json={
        "entity_id": "automation.porch", "state": "on", "attributes": {"id": "123"}}))
    respx.get(f"{CFG}/123").mock(return_value=httpx.Response(200, json=dict(PORCH, id="123")))
    new = dict(PORCH, triggers=[{"trigger": "sun", "event": "sunset", "offset": "-00:15:00"}])
    out = payload(await call(server, "ha_save_automation", config=new, entity_id="automation.porch"))
    assert "Change" in out["action"] and "+  offset: -00:15:00" in out["action"]
