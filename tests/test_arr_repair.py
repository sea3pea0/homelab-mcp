import json

import httpx
import respx

from conftest import RADARR, SONARR, call
from homelab_mcp.actions import ActionPolicy, ActionStore, execute_approved
from homelab_mcp.server import build_registry, build_server, build_services
from test_tools import is_error, payload

S = f"{SONARR}/api/v3"
R = f"{RADARR}/api/v3"


async def approve(cfg, aid):
    store = ActionStore(cfg.actions_db)
    async with httpx.AsyncClient() as client:
        reg = build_registry(build_services(cfg, client))
        assert store.claim(aid, "approved", "tg:1")
        return await execute_approved(reg, store, aid)


@respx.mock
async def test_episodes_lists_ids_and_files(server):
    respx.get(f"{S}/series/7").mock(return_value=httpx.Response(200, json={"id": 7, "title": "Slow Horses"}))
    respx.get(f"{S}/episode").mock(return_value=httpx.Response(200, json=[
        {"id": 409, "seasonNumber": 4, "episodeNumber": 9, "title": "Ep", "hasFile": True, "monitored": True,
         "episodeFileId": 88, "episodeFile": {"relativePath": "S04E09.mkv", "size": 2e9,
                                              "quality": {"quality": {"name": "WEBDL-1080p"}}}}]))
    out = payload(await call(server, "arr_episodes", instance="sonarr", series_id=7, season=4))
    assert out["episodes"][0] == {"episode_id": 409, "episode": "S04E09", "title": "Ep", "aired": None,
                                  "monitored": True, "has_file": True, "file_id": 88, "quality": "WEBDL-1080p",
                                  "release": "S04E09.mkv", "size_gb": 2.0}


@respx.mock
async def test_search_single_episode(server, cfg):
    respx.get(f"{S}/episode/409").mock(return_value=httpx.Response(200, json={
        "id": 409, "seasonNumber": 4, "episodeNumber": 9, "series": {"title": "Slow Horses"}}))
    cmd = respx.post(f"{S}/command").mock(return_value=httpx.Response(201, json={"name": "EpisodeSearch", "status": "queued"}))
    out = payload(await call(server, "arr_search", instance="sonarr", episode_ids=[409]))
    assert "Slow Horses S04E09" in out["action"] and not cmd.called
    ok, _ = await approve(cfg, out["action_id"])
    assert ok and json.loads(cmd.calls[0].request.content) == {"name": "EpisodeSearch", "episodeIds": [409]}


@respx.mock
async def test_redownload_deletes_blocklists_matching_grab_and_searches(server, cfg):
    respx.get(f"{S}/episode/409").mock(return_value=httpx.Response(200, json={
        "id": 409, "seriesId": 7, "seasonNumber": 4, "episodeNumber": 9, "episodeFileId": 88,
        "series": {"title": "Slow Horses"}}))
    respx.get(f"{S}/history/series").mock(return_value=httpx.Response(200, json=[
        {"id": 3, "episodeId": 409, "eventType": "downloadFolderImported", "downloadId": "B", "date": "2026-12-07T03:00Z"},
        {"id": 2, "episodeId": 409, "eventType": "grabbed", "downloadId": "B", "sourceTitle": "Bad.Release", "date": "2026-12-07T02:00Z"},
        {"id": 1, "episodeId": 409, "eventType": "grabbed", "downloadId": "A", "sourceTitle": "Older", "date": "2026-12-06T02:00Z"},
        {"id": 9, "episodeId": 410, "eventType": "grabbed", "downloadId": "C", "sourceTitle": "Other.Ep", "date": "2026-12-07T05:00Z"},
    ]))
    delete = respx.delete(f"{S}/episodefile/88").mock(return_value=httpx.Response(200))
    failed = respx.post(f"{S}/history/failed/2").mock(return_value=httpx.Response(200))
    cmd = respx.post(f"{S}/command").mock(return_value=httpx.Response(201, json={}))
    out = payload(await call(server, "arr_redownload", instance="sonarr", episode_id=409))
    assert out["status"] == "awaiting_approval" and "Bad.Release" in out["action"]
    assert not (delete.called or failed.called or cmd.called)
    ok, res = await approve(cfg, out["action_id"])
    assert ok and delete.called and failed.called
    assert json.loads(cmd.calls[0].request.content) == {"name": "EpisodeSearch", "episodeIds": [409]}


@respx.mock
async def test_delete_file_always_asks_even_with_auto(cfg):
    cfg.policy = ActionPolicy(auto=["*"])
    server = build_server(cfg, httpx.AsyncClient())
    respx.get(f"{R}/moviefile/5").mock(return_value=httpx.Response(200, json={
        "id": 5, "relativePath": "Dune (2021).mkv", "size": 5e9, "quality": {"quality": {"name": "Bluray-2160p"}}}))
    delete = respx.delete(f"{R}/moviefile/5").mock(return_value=httpx.Response(200))
    out = payload(await call(server, "arr_delete_file", instance="radarr4k", file_id=5))
    assert out["status"] == "awaiting_approval" and "Dune (2021).mkv" in out["action"] and "5.0 GB" in out["action"]
    assert not delete.called


@respx.mock
async def test_mark_failed_rejects_import_events(server):
    respx.get(f"{S}/history").mock(return_value=httpx.Response(200, json={"records": [
        {"id": 3, "eventType": "downloadFolderImported", "sourceTitle": "X"}]}))
    res = await call(server, "arr_mark_failed", instance="sonarr", history_id=3)
    assert is_error(res) and "grabbed" in str(res)
