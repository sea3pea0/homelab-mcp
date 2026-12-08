import json

import httpx
import pytest
import respx

from conftest import HA, OV, PROWLARR, QB, RADARR, SONARR, call, list_tools


def payload(res):
    """Structured content if present, else parse the first text block."""
    if getattr(res, "structured_content", None) is not None:
        sc = res.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(res.content[0].text)


def is_error(res):
    return bool(getattr(res, "is_error", False))


async def test_tool_list(server):
    listed = await list_tools(server)
    tools = {t.name for t in listed}
    assert {"ha_search_entities", "arr_queue", "qbit_overview", "overseerr_requests",
            "prowlarr_indexers", "homelab_services"} <= tools
    writes = {"ha_call_service", "arr_add", "arr_search", "arr_queue_remove", "overseerr_approve",
              "overseerr_decline", "overseerr_request", "unifi_restart_device", "unifi_power_cycle_port",
                  "plex_scan_library", "plex_stop_stream",
                  "arr_mark_failed", "arr_delete_file", "arr_redownload",
                  "ha_save_automation", "ha_delete_automation",
                  "proxmox_power", "docker_container_action",
                  "docker_pull_images", "docker_update_containers", "docker_prune_images"}
    assert writes <= tools
    for t in listed:
        assert t.annotations.read_only_hint == (t.name not in writes), t.name


@respx.mock
async def test_ha_search(server):
    route = respx.get(f"{HA}/api/states").mock(return_value=httpx.Response(200, json=[
        {"entity_id": "light.kitchen", "state": "on", "attributes": {"friendly_name": "Kitchen Light"}},
        {"entity_id": "sensor.temp", "state": "24", "attributes": {"friendly_name": "Lanai Temp", "unit_of_measurement": "°C"}},
    ]))
    out = payload(await call(server, "ha_search_entities", query="kitchen"))
    assert route.calls[0].request.headers["Authorization"] == "Bearer ha-secret-token"
    assert out["total_matches"] == 1 and out["entities"][0]["entity_id"] == "light.kitchen"


@respx.mock
async def test_auth_error_does_not_leak_secret(server):
    respx.get(f"{HA}/api/config").mock(return_value=httpx.Response(401, text="bad ha-secret-token"))
    res = await call(server, "ha_status")
    text = res.content[0].text
    assert is_error(res) and "authentication failed" in text and "ha-secret-token" not in text


@respx.mock
async def test_upstream_error_body_is_scrubbed(server):
    respx.get(f"{SONARR}/api/v3/system/status").mock(return_value=httpx.Response(500, text="boom sonarr-key boom"))
    res = await call(server, "arr_status", instance="sonarr")
    assert is_error(res) and "sonarr-key" not in res.content[0].text and "***" in res.content[0].text


@respx.mock
async def test_sonarr_queue(server):
    route = respx.get(f"{SONARR}/api/v3/queue").mock(return_value=httpx.Response(200, json={
        "totalRecords": 1, "records": [{
            "id": 7, "title": "Show.S01E02.1080p", "status": "downloading", "size": 1000, "sizeleft": 250,
            "series": {"title": "Show"}, "episode": {"seasonNumber": 1, "episodeNumber": 2},
            "quality": {"quality": {"name": "WEBDL-1080p"}}, "statusMessages": [],
        }]}))
    out = payload(await call(server, "arr_queue", instance="sonarr"))
    assert route.calls[0].request.headers["X-Api-Key"] == "sonarr-key"
    item = out["items"][0]
    assert item["title"] == "Show S01E02" and item["progress_pct"] == 75.0 and item["quality"] == "WEBDL-1080p"


@respx.mock
async def test_radarr_library_search(server):
    respx.get(f"{RADARR}/api/v3/movie").mock(return_value=httpx.Response(200, json=[
        {"id": 1, "title": "Dune", "year": 2021, "hasFile": True, "sizeOnDisk": 60e9, "monitored": True},
        {"id": 2, "title": "Heat", "year": 1995, "hasFile": False, "sizeOnDisk": 0, "monitored": True},
    ]))
    out = payload(await call(server, "arr_search_library", instance="radarr4k", query="dune"))
    assert out["total_matches"] == 1 and out["items"][0]["size_gb"] == 60.0


async def test_unknown_instance(server):
    res = await call(server, "arr_queue", instance="nope")
    assert is_error(res) and "Configured: sonarr, radarr4k, prowlarr" in res.content[0].text


async def test_wrong_kind(server):
    res = await call(server, "arr_queue", instance="prowlarr")
    assert is_error(res) and "is a prowlarr" in res.content[0].text


@respx.mock
async def test_prowlarr_indexers(server):
    respx.get(f"{PROWLARR}/api/v1/indexer").mock(return_value=httpx.Response(200, json=[
        {"id": 1, "name": "IdxA", "enable": True, "protocol": "torrent"},
        {"id": 2, "name": "IdxB", "enable": True, "protocol": "torrent"}]))
    respx.get(f"{PROWLARR}/api/v1/indexerstatus").mock(return_value=httpx.Response(200, json=[
        {"indexerId": 2, "disabledTill": "2026-12-08T05:00:00Z"}]))
    out = payload(await call(server, "prowlarr_indexers"))
    assert out["failing"] == ["IdxB"]


@respx.mock
async def test_qbit_login_and_list(server):
    login = respx.post(f"{QB}/api/v2/auth/login").mock(
        return_value=httpx.Response(200, text="Ok.", headers={"set-cookie": "SID=abc; path=/"}))
    info = respx.get(f"{QB}/api/v2/torrents/info").mock(return_value=httpx.Response(200, json=[
        {"hash": "h1", "name": "Some.Linux.ISO", "state": "downloading", "progress": 0.5,
         "size": 2e9, "dlspeed": 5e6, "upspeed": 0, "eta": 400, "ratio": 0.1}]))
    out = payload(await call(server, "qbit_list_torrents", filter="downloading"))
    assert login.called and info.calls[0].request.headers["cookie"] == "SID=abc"
    assert out["items"][0]["progress_pct"] == 50.0 and out["items"][0]["down_mb_s"] == 5.0


@respx.mock
async def test_qbit_relogin_on_403(server):
    login = respx.post(f"{QB}/api/v2/auth/login").mock(
        return_value=httpx.Response(200, text="Ok.", headers={"set-cookie": "SID=abc; path=/"}))
    respx.get(f"{QB}/api/v2/torrents/info").mock(side_effect=[
        httpx.Response(403), httpx.Response(200, json=[])])
    out = payload(await call(server, "qbit_list_torrents", filter="all"))
    assert login.call_count == 2 and out["total_matches"] == 0


@respx.mock
async def test_qbit_bad_login(server):
    respx.post(f"{QB}/api/v2/auth/login").mock(return_value=httpx.Response(200, text="Fails."))
    res = await call(server, "qbit_overview")
    assert is_error(res) and "login failed" in res.content[0].text and "qb-pass" not in res.content[0].text


@respx.mock
async def test_overseerr_search_encodes_spaces(server):
    route = respx.get(url__startswith=f"{OV}/api/v1/search").mock(return_value=httpx.Response(200, json={
        "results": [{"id": 438631, "mediaType": "movie", "title": "Dune", "releaseDate": "2021-09-15",
                     "mediaInfo": {"status": 5, "status4k": 1}}]}))
    out = payload(await call(server, "overseerr_search", query="dune part two"))
    assert "query=dune%20part%20two" in str(route.calls[0].request.url)
    assert out["items"][0]["status"] == "available"


async def test_services_tool(server):
    out = payload(await call(server, "homelab_services"))
    assert "homeassistant" in out["enabled"] and "sonarr" in out["enabled"]
