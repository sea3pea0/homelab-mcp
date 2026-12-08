import httpx
import respx

from conftest import NVR, UDM, call, list_tools
from test_tools import is_error, payload

NET = f"{UDM}/proxy/network/integration/v1"
PRO = f"{NVR}/proxy/protect/integration/v1"


def login_routes():
    for host in (UDM, NVR):
        respx.post(f"{host}/api/auth/login").mock(
            return_value=httpx.Response(200, json={}, headers={"set-cookie": "TOKEN=tok123; path=/"}))


def sites():
    respx.get(f"{NET}/sites").mock(return_value=httpx.Response(200, json={
        "offset": 0, "limit": 50, "count": 1, "totalCount": 1,
        "data": [{"id": "site-uuid", "internalReference": "default", "name": "Default"}]}))


async def test_unifi_tools_listed(server):
    names = {t.name for t in await list_tools(server)}
    assert {"unifi_overview", "unifi_clients", "unifi_health", "unifi_alarms",
            "protect_overview", "protect_snapshot", "protect_events"} <= names


@respx.mock
async def test_unifi_overview(server):
    sites()
    respx.get(f"{NET}/info").mock(return_value=httpx.Response(200, json={"applicationVersion": "10.6.106"}))
    dev = respx.get(f"{NET}/sites/site-uuid/devices").mock(return_value=httpx.Response(200, json={
        "totalCount": 2, "data": [
            {"id": "d1", "name": "UDM Pro", "state": "ONLINE", "firmwareUpdatable": False},
            {"id": "d2", "name": "Front Door AP", "state": "OFFLINE", "firmwareUpdatable": True}]}))
    respx.get(f"{NET}/sites/site-uuid/clients").mock(return_value=httpx.Response(200, json={
        "totalCount": 87, "data": [{"id": "c1"}]}))
    out = payload(await call(server, "unifi_overview"))
    assert dev.calls[0].request.headers["X-API-KEY"] == "udm-key"
    assert out["not_online"] == ["Front Door AP"] and out["clients_connected"] == 87
    assert out["firmware_updates"] == ["Front Door AP"]


@respx.mock
async def test_unifi_clients_pagination(server):
    sites()
    page1 = {"totalCount": 250, "data": [{"name": f"c{i}", "ipAddress": f"10.0.0.{i}"} for i in range(200)]}
    page2 = {"totalCount": 250, "data": [{"name": f"c{i}", "ipAddress": f"10.0.1.{i}"} for i in range(200, 250)]}
    route = respx.get(f"{NET}/sites/site-uuid/clients").mock(
        side_effect=[httpx.Response(200, json=page1), httpx.Response(200, json=page2)])
    out = payload(await call(server, "unifi_clients", query="c249"))
    assert route.call_count == 2 and out["items"][0]["name"] == "c249"


@respx.mock
async def test_unifi_health_uses_session(server):
    login_routes()
    h = respx.get(f"{UDM}/proxy/network/api/s/default/stat/health").mock(return_value=httpx.Response(200, json={
        "data": [{"subsystem": "wan", "status": "ok", "wan_ip": "147.81.61.140", "latency": 4, "secret": "x"}]}))
    out = payload(await call(server, "unifi_health"))
    assert h.calls[0].request.headers["cookie"] == "TOKEN=tok123"
    assert out["subsystems"][0] == {"subsystem": "wan", "status": "ok", "wan_ip": "147.81.61.140", "latency": 4}


@respx.mock
async def test_unifi_session_never_writes(server):
    """The session client is GET-only: the only POST allowed is the login itself."""
    login_routes()
    respx.post(f"{UDM}/proxy/network/v2/api/site/default/system-log/critical").mock(return_value=httpx.Response(200, json={"data": []}))
    await call(server, "unifi_alarms")
    methods = {(c.request.method, c.request.url.path) for c in respx.calls}
    assert all(m == "GET" or p == "/api/auth/login" or "/system-log/" in p for m, p in methods)


def cameras():
    respx.get(f"{PRO}/cameras").mock(return_value=httpx.Response(200, json=[
        {"id": "cam1", "name": "Front Door", "state": "CONNECTED"},
        {"id": "cam2", "name": "Driveway", "state": "DISCONNECTED"}]))


@respx.mock
async def test_protect_overview(server):
    cameras()
    respx.get(f"{PRO}/nvrs").mock(return_value=httpx.Response(200, json=[{"name": "UNVR", "modelKey": "nvr"}]))
    out = payload(await call(server, "protect_overview"))
    assert out["disconnected"] == ["Driveway"] and out["nvr"]["name"] == "UNVR"


@respx.mock
async def test_protect_snapshot_writes_file(server, tmp_path):
    cameras()
    respx.get(f"{PRO}/cameras/cam1/snapshot").mock(return_value=httpx.Response(200, content=b"\xff\xd8fakejpeg"))
    out = payload(await call(server, "protect_snapshot", camera="front"))
    assert out["camera"] == "Front Door" and out["file"].endswith(".jpg")
    assert open(out["file"], "rb").read() == b"\xff\xd8fakejpeg"
    assert out["how_to_show"] == f"Put this exact line in your reply to attach it: MEDIA:{out['file']}"


@respx.mock
async def test_protect_unknown_camera(server):
    cameras()
    res = await call(server, "protect_snapshot", camera="garage")
    assert is_error(res) and "Driveway, Front Door" in res.content[0].text


@respx.mock
async def test_protect_events(server):
    login_routes()
    cameras()
    ev = respx.get(url__startswith=f"{NVR}/proxy/protect/api/events").mock(return_value=httpx.Response(200, json=[
        {"type": "smartDetectZone", "camera": "cam1", "start": 1765170000000, "end": 1765170010000,
         "smartDetectTypes": ["person"], "score": 88}]))
    out = payload(await call(server, "protect_events", hours=2))
    url = str(ev.calls[0].request.url)
    assert "types=smartDetectZone" in url and "types=ring" in url
    assert out["items"][0]["camera"] == "Front Door" and out["items"][0]["detected"] == ["person"]


@respx.mock
async def test_unifi_alarms_system_log_post(server):
    respx.post(f"{UDM}/api/auth/login").mock(return_value=httpx.Response(
        200, json={}, headers={"set-cookie": "TOKEN=tok123; path=/", "x-csrf-token": "csrf-abc"}))
    q = respx.post(f"{UDM}/proxy/network/v2/api/site/default/system-log/critical").mock(return_value=httpx.Response(
        200, json={"data": [{"timestamp": 1765170000000, "category": "INTERNET", "title": "WAN down",
                             "message": "Internet 1 lost connection"}], "total_element_count": 1}))
    out = payload(await call(server, "unifi_alarms", hours=12))
    req = q.calls[0].request
    assert req.headers["x-csrf-token"] == "csrf-abc" and b'"pageSize":25' in req.content
    assert out["source"] == "system-log" and out["items"][0]["title"] == "WAN down"


@respx.mock
async def test_unifi_alarms_degrades_when_nothing_exists(server):
    login_routes()
    respx.post(f"{UDM}/proxy/network/v2/api/site/default/system-log/critical").mock(return_value=httpx.Response(405))
    respx.get(f"{UDM}/proxy/network/api/s/default/stat/alarm").mock(return_value=httpx.Response(404))
    respx.get(f"{UDM}/proxy/network/api/s/default/list/alarm").mock(return_value=httpx.Response(400, text="InvalidObject"))
    out = payload(await call(server, "unifi_alarms"))
    assert out["count"] is None and "doesn't expose" in out["note"]


async def test_session_post_refuses_non_query_paths():
    from homelab_mcp.config import UnifiConsole
    from homelab_mcp.services.unifi_common import Console, session_query
    from homelab_mcp.upstream import UpstreamError
    c = Console(UnifiConsole(UDM, "k", username="u", password="p"), "unifi", 5)
    for path in ("/proxy/network/api/s/default/cmd/stamgr", "/proxy/network/v2/api/site/default/firewall-policies"):
        try:
            await session_query(c, path, {})
        except UpstreamError as e:
            assert "refusing" in str(e)
        else:
            raise AssertionError("should refuse")
