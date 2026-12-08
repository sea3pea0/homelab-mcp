import time

import httpx
import pytest
import respx

from conftest import HA, OV, SONARR, UDM, call
from homelab_mcp.actions import ActionPolicy, ActionStore, execute_approved
from homelab_mcp.server import build_registry, build_services
from test_tools import is_error, payload

NET = f"{UDM}/proxy/network/integration/v1"


def light_state():
    respx.get(f"{HA}/api/states/light.kitchen").mock(return_value=httpx.Response(200, json={
        "entity_id": "light.kitchen", "state": "off", "attributes": {"friendly_name": "Kitchen Light"}}))


@respx.mock
async def test_ha_write_waits_for_approval_then_executes(server, cfg):
    light_state()
    svc = respx.post(f"{HA}/api/services/light/turn_on").mock(return_value=httpx.Response(200, json=[
        {"entity_id": "light.kitchen", "state": "on", "attributes": {}}]))
    out = payload(await call(server, "ha_call_service", domain="light", service="turn_on",
                             entity_id="light.kitchen", data={"brightness_pct": 40}))
    assert out["status"] == "awaiting_approval" and "Kitchen Light" in out["action"]
    assert not svc.called, "nothing may change before approval"

    store = ActionStore(cfg.actions_db)
    shown = store.unshown_pending(0)
    assert [a["id"] for a in shown] == [out["action_id"]]
    assert store.unshown_pending(0) == []  # only shown once

    # The bot's side: claim, then execute with its own services.
    async with httpx.AsyncClient() as client:
        reg = build_registry(build_services(cfg, client))
        assert store.claim(out["action_id"], "approved", "tg:1")
        assert not store.claim(out["action_id"], "approved", "tg:1"), "can't approve twice"
        ok, result = await execute_approved(reg, store, out["action_id"])
    assert ok and result["changed"][0]["state"] == "on"
    assert svc.calls[0].request.content == b'{"entity_id":"light.kitchen","brightness_pct":40}'
    assert store.get(out["action_id"])["status"] == "done"


@respx.mock
async def test_auto_policy_runs_immediately(cfg):
    from homelab_mcp.server import build_server
    from conftest import call as c
    cfg.policy = ActionPolicy(auto=["ha.light.*"])
    light_state()
    svc = respx.post(f"{HA}/api/services/light/turn_off").mock(return_value=httpx.Response(200, json=[]))
    server = build_server(cfg, httpx.AsyncClient())
    out = payload(await c(server, "ha_call_service", domain="light", service="turn_off", entity_id="light.kitchen"))
    assert out["status"] == "done" and svc.called
    assert ActionStore(cfg.actions_db).recent()[0]["status"] == "auto_done"


@respx.mock
async def test_locks_ignore_auto_policy(cfg):
    from homelab_mcp.server import build_server
    from conftest import call as c
    cfg.policy = ActionPolicy(auto=["*"])
    respx.get(f"{HA}/api/states/lock.front_door").mock(return_value=httpx.Response(200, json={
        "entity_id": "lock.front_door", "state": "locked", "attributes": {"friendly_name": "Front Door"}}))
    unlock = respx.post(f"{HA}/api/services/lock/unlock").mock(return_value=httpx.Response(200, json=[]))
    server = build_server(cfg, httpx.AsyncClient())
    out = payload(await c(server, "ha_call_service", domain="lock", service="unlock", entity_id="lock.front_door"))
    assert out["status"] == "awaiting_approval" and not unlock.called


async def test_disallowed_ha_domain(server):
    res = await call(server, "ha_call_service", domain="hassio", service="host_reboot", entity_id="hassio.x")
    assert is_error(res) and "not allowed" in res.content[0].text


@respx.mock
async def test_entity_domain_must_match(server):
    res = await call(server, "ha_call_service", domain="light", service="turn_on", entity_id="lock.front_door")
    assert is_error(res) and "not in domain" in res.content[0].text


@respx.mock
async def test_disabled_action(cfg):
    from homelab_mcp.server import build_server
    from conftest import call as c
    cfg.policy = ActionPolicy(disable=["ha.*"])
    light_state()
    server = build_server(cfg, httpx.AsyncClient())
    res = await c(server, "ha_call_service", domain="light", service="turn_on", entity_id="light.kitchen")
    assert is_error(res) and "disabled" in res.content[0].text


async def test_expired_action_cannot_be_approved(cfg):
    store = ActionStore(cfg.actions_db)
    aid = store.create("ha.light.turn_on", {}, "x", "pending", ttl_s=-1)
    assert not store.claim(aid, "approved", "tg:1")
    assert store.get(aid)["status"] == "expired"


async def test_cancel(cfg):
    store = ActionStore(cfg.actions_db)
    aid = store.create("ha.light.turn_on", {}, "x", "pending", ttl_s=60)
    assert store.claim(aid, "cancelled", "tg:1")
    async with httpx.AsyncClient() as client:
        ok, msg = await execute_approved(build_registry(build_services(cfg, client)), store, aid)
    assert not ok and "not in the approved state" in msg


@respx.mock
async def test_queue_remove_always_confirms_and_executes(server, cfg):
    respx.get(f"{SONARR}/api/v3/queue").mock(return_value=httpx.Response(200, json={"totalRecords": 1, "records": [{
        "id": 7, "title": "Show.S01E02", "size": 1, "sizeleft": 1, "series": {"title": "Show"},
        "episode": {"seasonNumber": 1, "episodeNumber": 2}}]}))
    out = payload(await call(server, "arr_queue_remove", instance="sonarr", queue_id=7))
    assert out["status"] == "awaiting_approval" and "blocklist" in out["action"]
    delete = respx.delete(f"{SONARR}/api/v3/queue/7").mock(return_value=httpx.Response(200))
    store = ActionStore(cfg.actions_db)
    store.claim(out["action_id"], "approved", "tg:1")
    async with httpx.AsyncClient() as client:
        ok, _ = await execute_approved(build_registry(build_services(cfg, client)), store, out["action_id"])
    assert ok and "removeFromClient=true" in str(delete.calls[0].request.url)
    assert "blocklist=true" in str(delete.calls[0].request.url)


@respx.mock
async def test_arr_add_resolves_profile_and_rejects_duplicates(server):
    respx.get(f"{SONARR}/api/v3/qualityprofile").mock(return_value=httpx.Response(200, json=[
        {"id": 4, "name": "WEB-1080p"}, {"id": 7, "name": "WEB-2160p"}]))
    respx.get(f"{SONARR}/api/v3/rootfolder").mock(return_value=httpx.Response(200, json=[{"id": 1, "path": "/tv"}]))
    look = respx.get(f"{SONARR}/api/v3/series/lookup").mock(return_value=httpx.Response(200, json=[
        {"tvdbId": 123, "title": "Severance", "year": 2022, "seasons": [{}, {}]}]))
    out = payload(await call(server, "arr_add", instance="sonarr", external_id="123", quality_profile="WEB-1080p"))
    assert out["status"] == "awaiting_approval" and "Severance (2022), profile WEB-1080p, /tv" in out["action"]
    assert "term=tvdb%3A123" in str(look.calls[0].request.url)
    look.mock(return_value=httpx.Response(200, json=[{"tvdbId": 123, "title": "Severance", "id": 9}]))
    res = await call(server, "arr_add", instance="sonarr", external_id="123")
    assert is_error(res) and "already in the library" in res.content[0].text


@respx.mock
async def test_unifi_restart_gateway_warns(server):
    respx.get(f"{NET}/sites").mock(return_value=httpx.Response(200, json={"totalCount": 1, "data": [
        {"id": "s", "internalReference": "default"}]}))
    respx.get(f"{NET}/sites/s/devices").mock(return_value=httpx.Response(200, json={"totalCount": 1, "data": [
        {"id": "d1", "name": "Dream Machine", "model": "UDM Pro", "ipAddress": "192.168.1.1", "state": "ONLINE"}]}))
    out = payload(await call(server, "unifi_restart_device", device="Dream Machine"))
    assert out["status"] == "awaiting_approval" and "whole network drops" in out["action"]


@respx.mock
async def test_overseerr_approve_summary(server):
    respx.get(f"{OV}/api/v1/request/5").mock(return_value=httpx.Response(200, json={
        "id": 5, "type": "movie", "is4k": False, "media": {"tmdbId": 438631}, "requestedBy": {"displayName": "Kid"}}))
    respx.get(f"{OV}/api/v1/movie/438631").mock(return_value=httpx.Response(200, json={"title": "Dune"}))
    out = payload(await call(server, "overseerr_approve", request_id=5))
    assert out["action"] == "Overseerr: approve Dune (movie) requested by Kid"
