import httpx
import respx

from conftest import PLEX, call
from homelab_mcp.actions import ActionStore, execute_approved
from homelab_mcp.server import build_registry, build_services
from test_tools import is_error, payload

SESSIONS = {"MediaContainer": {"size": 1, "Metadata": [{
    "type": "episode", "grandparentTitle": "Severance", "parentIndex": 2, "index": 3, "title": "Who Is Alive?",
    "duration": 3000000, "viewOffset": 1500000,
    "User": {"title": "kai"}, "Player": {"title": "Living Room TV", "state": "playing", "local": True},
    "Session": {"id": "sess-1", "bandwidth": 21000},
    "Media": [{"videoResolution": "4k"}],
    "TranscodeSession": {"videoDecision": "transcode", "audioDecision": "copy", "transcodeHwFullPipeline": True},
}]}}


@respx.mock
async def test_now_playing_sends_token_header_and_reports_transcode(server):
    route = respx.get(f"{PLEX}/status/sessions").mock(return_value=httpx.Response(200, json=SESSIONS))
    out = payload(await call(server, "plex_now_playing"))
    req = route.calls[0].request
    assert req.headers["X-Plex-Token"] == "plex-secret" and "plex-secret" not in str(req.url)
    s = out["sessions"][0]
    assert out["count"] == 1 and s["title"] == "Severance S02E03 Who Is Alive?"
    assert s["video"] == "transcode" and s["hw_transcode"] is True and s["progress_pct"] == 50.0


@respx.mock
async def test_libraries_counts(server):
    respx.get(f"{PLEX}/library/sections").mock(return_value=httpx.Response(200, json={"MediaContainer": {
        "Directory": [{"key": "1", "title": "Movies", "type": "movie"}]}}))
    respx.get(f"{PLEX}/library/sections/1/all").mock(return_value=httpx.Response(200, json={
        "MediaContainer": {"totalSize": 2412, "size": 0}}))
    out = payload(await call(server, "plex_libraries"))
    assert out["libraries"] == [{"id": "1", "title": "Movies", "type": "movie", "items": 2412, "scanning": None}]


@respx.mock
async def test_bad_token_error_hides_secret(server):
    respx.get(f"{PLEX}/status/sessions").mock(return_value=httpx.Response(401, text="no plex-secret"))
    res = await call(server, "plex_now_playing")
    assert is_error(res) and "plex-secret" not in str(res)


@respx.mock
async def test_stop_stream_always_waits_for_approval(server, cfg):
    respx.get(f"{PLEX}/status/sessions").mock(return_value=httpx.Response(200, json=SESSIONS))
    stop = respx.get(f"{PLEX}/status/sessions/terminate").mock(return_value=httpx.Response(200, text=""))
    out = payload(await call(server, "plex_stop_stream", session_id="sess-1", reason="Bedtime"))
    assert out["status"] == "awaiting_approval" and "kai" in out["action"] and not stop.called

    store = ActionStore(cfg.actions_db)
    async with httpx.AsyncClient() as client:
        reg = build_registry(build_services(cfg, client))
        assert store.claim(out["action_id"], "approved", "tg:1")
        ok, _ = await execute_approved(reg, store, out["action_id"])
    assert ok and stop.calls[0].request.url.params["sessionId"] == "sess-1"
    assert stop.calls[0].request.url.params["reason"] == "Bedtime"


@respx.mock
async def test_scan_unknown_library_lists_choices(server):
    respx.get(f"{PLEX}/library/sections").mock(return_value=httpx.Response(200, json={"MediaContainer": {
        "Directory": [{"key": "1", "title": "Movies", "type": "movie"}]}}))
    respx.get(f"{PLEX}/library/sections/1/all").mock(return_value=httpx.Response(200, json={"MediaContainer": {}}))
    res = await call(server, "plex_scan_library", library_id="Music")
    assert is_error(res) and "Movies" in str(res)
