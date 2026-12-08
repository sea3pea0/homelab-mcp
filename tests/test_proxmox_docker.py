import httpx
import respx

from conftest import PTR, PVE, call
from homelab_mcp.actions import ActionStore, execute_approved
from homelab_mcp.server import build_registry, build_services
from homelab_mcp.services.portainer import _demux, _redact
from test_tools import is_error, payload

API = f"{PVE}/api2/json"
GUESTS = {"data": [
    {"vmid": 100, "name": "pea-docker", "type": "qemu", "node": "peapalace", "status": "running",
     "cpu": 0.12, "maxcpu": 4, "mem": 20 * 2**30, "maxmem": 25 * 2**30, "uptime": 7200},
    {"vmid": 103, "name": "freepbx", "type": "qemu", "node": "peapalace", "status": "stopped"},
    {"vmid": 102, "name": "homelab-mcp", "type": "lxc", "node": "peapalace", "status": "running",
     "disk": 2 * 2**30, "maxdisk": 8 * 2**30},
]}
CONTAINERS = [
    {"Id": "abc123def456", "Names": ["/immich_server"], "State": "exited", "Status": "Exited (1) 2 hours ago",
     "Image": "immich", "Labels": {"com.docker.compose.project": "peashores"}},
    {"Id": "fff000fff000", "Names": ["/sonarr"], "State": "running", "Status": "Up 3 days (healthy)", "Image": "sonarr"},
]


async def approve(cfg, aid):
    store = ActionStore(cfg.actions_db)
    async with httpx.AsyncClient() as client:
        reg = build_registry(build_services(cfg, client))
        assert store.claim(aid, "approved", "tg:1")
        return await execute_approved(reg, store, aid)


@respx.mock
async def test_proxmox_overview_uses_token_header(server):
    st = respx.get(f"{API}/nodes/peapalace/status").mock(return_value=httpx.Response(200, json={"data": {
        "pveversion": "pve-manager/8.4.1", "cpu": 0.3, "uptime": 36000,
        "memory": {"used": 58 * 2**30, "total": 64 * 2**30}, "swap": {"used": 0, "total": 8 * 2**30},
        "rootfs": {"used": 10, "total": 100}}}))
    respx.get(f"{API}/cluster/resources").mock(return_value=httpx.Response(200, json=GUESTS))
    out = payload(await call(server, "proxmox_overview"))
    assert st.calls[0].request.headers["Authorization"] == "PVEAPIToken=bot@pve!mcp=pve-secret"
    assert out["nodes"][0]["ram_pct"] == 90.6 and out["stopped"] == ["103 freepbx"]


@respx.mock
async def test_proxmox_backups_latest_per_guest(server):
    respx.get(f"{API}/cluster/resources").mock(return_value=httpx.Response(200, json=GUESTS))
    respx.get(f"{API}/nodes/peapalace/tasks").mock(return_value=httpx.Response(200, json={"data": [
        {"starttime": 1765162800, "endtime": 1765166400, "id": "", "status": "job errors"}]}))
    respx.get(f"{API}/nodes/peapalace/storage").mock(return_value=httpx.Response(200, json={"data": [
        {"storage": "rs816", "active": 1}]}))
    respx.get(f"{API}/nodes/peapalace/storage/rs816/content").mock(return_value=httpx.Response(200, json={"data": [
        {"vmid": 100, "ctime": 1765080000, "size": 2**30}, {"vmid": 100, "ctime": 1765166000, "size": 2**30}]}))
    out = payload(await call(server, "proxmox_backups"))
    assert out["failed"][0]["status"] == "job errors"
    assert out["latest_per_guest"][0]["vmid"] == 100 and out["latest_per_guest"][0]["last_backup"].startswith("2025-12-08")
    assert set(out["no_backup_found"]) == {"103 freepbx", "102 homelab-mcp"}


@respx.mock
async def test_proxmox_reboot_always_asks_then_posts(server, cfg):
    respx.get(f"{API}/cluster/resources").mock(return_value=httpx.Response(200, json=GUESTS))
    post = respx.post(f"{API}/nodes/peapalace/qemu/100/status/reboot").mock(
        return_value=httpx.Response(200, json={"data": "UPID:peapalace:1"}))
    out = payload(await call(server, "proxmox_power", guest="pea-docker", command="reboot"))
    assert out["status"] == "awaiting_approval" and not post.called
    ok, _ = await approve(cfg, out["action_id"])
    assert ok and post.called


async def test_proxmox_no_hard_stop(server):
    res = await call(server, "proxmox_power", guest="100", command="stop")
    assert is_error(res)


@respx.mock
async def test_docker_problems_only(server):
    respx.get(f"{PTR}/api/endpoints").mock(return_value=httpx.Response(200, json=[{"Id": 2, "Name": "pea-docker"}]))
    respx.get(f"{PTR}/api/endpoints/2/docker/containers/json").mock(return_value=httpx.Response(200, json=CONTAINERS))
    out = payload(await call(server, "docker_containers", problems_only=True))
    assert [c["name"] for c in out["containers"]] == ["immich_server"]


@respx.mock
async def test_docker_logs_demuxed_and_redacted(server):
    respx.get(f"{PTR}/api/endpoints").mock(return_value=httpx.Response(200, json=[{"Id": 2, "Name": "pea-docker"}]))
    respx.get(f"{PTR}/api/endpoints/2/docker/containers/json").mock(return_value=httpx.Response(200, json=CONTAINERS))
    line = b"2026-12-08T01:00:00Z error: DB_PASSWORD=hunter2 refused\n"
    frame = b"\x02\x00\x00\x00" + len(line).to_bytes(4, "big") + line
    respx.get(f"{PTR}/api/endpoints/2/docker/containers/abc123def456/logs").mock(return_value=httpx.Response(200, content=frame))
    out = payload(await call(server, "docker_logs", container="immich_server"))
    assert "refused" in out["log"] and "hunter2" not in out["log"]


@respx.mock
async def test_docker_restart_waits_for_tap(server, cfg):
    respx.get(f"{PTR}/api/endpoints").mock(return_value=httpx.Response(200, json=[{"Id": 2, "Name": "pea-docker"}]))
    respx.get(f"{PTR}/api/endpoints/2/docker/containers/json").mock(return_value=httpx.Response(200, json=CONTAINERS))
    post = respx.post(f"{PTR}/api/endpoints/2/docker/containers/abc123def456/start").mock(return_value=httpx.Response(204))
    out = payload(await call(server, "docker_container_action", container="immich_server", command="start"))
    assert out["status"] == "awaiting_approval" and not post.called
    ok, _ = await approve(cfg, out["action_id"])
    assert ok and post.called


def test_redact_and_demux_plain():
    assert "s3cr3t" not in _redact("connecting to postgres://app:s3cr3t@db/x")
    assert "abc.def" not in _redact("Authorization: Bearer abc.def")
    assert _demux(b"plain tty text") == "plain tty text"


@respx.mock
async def test_pull_skips_careful_then_update_checks_health(server, cfg, monkeypatch):
    import homelab_mcp.services.portainer as ptm

    async def nosleep(_):
        return None
    monkeypatch.setattr("asyncio.sleep", nosleep)
    conts = [
        {"Id": "a1a1a1a1a1a1", "Names": ["/sonarr"], "State": "running", "Image": "lscr.io/linuxserver/sonarr:develop", "ImageID": "sha256:old"},
        {"Id": "b2b2b2b2b2b2", "Names": ["/swag"], "State": "running", "Image": "lscr.io/linuxserver/swag", "ImageID": "sha256:s"},
    ]
    respx.get(f"{PTR}/api/endpoints").mock(return_value=httpx.Response(200, json=[{"Id": 2, "Name": "pea-docker"}]))
    respx.get(f"{PTR}/api/endpoints/2/docker/containers/json").mock(return_value=httpx.Response(200, json=conts))
    pull = respx.post(f"{PTR}/api/endpoints/2/docker/images/create").mock(
        return_value=httpx.Response(200, text='{"status":"Status: Downloaded newer image for lscr.io/linuxserver/sonarr:develop"}'))
    respx.get(f"{PTR}/api/endpoints/2/docker/images/json").mock(return_value=httpx.Response(200, json=[
        {"Id": "sha256:new", "RepoTags": ["lscr.io/linuxserver/sonarr:develop"]}]))
    out = payload(await call(server, "docker_pull_images"))
    assert "skipping swag" in out["action"] and not pull.called
    ok, res = await approve(cfg, out["action_id"])
    assert ok and pull.calls[0].request.url.params["tag"] == "develop"
    assert res["containers_ready_to_update"] == ["sonarr"]

    rec = respx.post(f"{PTR}/api/docker/2/containers/a1a1a1a1a1a1/recreate").mock(
        return_value=httpx.Response(200, json={"Id": "c3c3c3c3c3c3"}))
    respx.get(f"{PTR}/api/endpoints/2/docker/containers/c3c3c3c3c3c3/json").mock(
        return_value=httpx.Response(200, json={"State": {"Status": "running", "Health": {"Status": "healthy"}}}))
    out = payload(await call(server, "docker_update_containers", containers=["sonarr"]))
    assert out["status"] == "awaiting_approval" and not rec.called
    ok, res = await approve(cfg, out["action_id"])
    assert ok and res["updated"] == ["sonarr"] and res["failed"] == []


@respx.mock
async def test_prune_defaults_to_dangling(server, cfg):
    respx.get(f"{PTR}/api/endpoints").mock(return_value=httpx.Response(200, json=[{"Id": 2, "Name": "pea-docker"}]))
    respx.get(f"{PTR}/api/endpoints/2/docker/system/df").mock(return_value=httpx.Response(200, json={"Images": [
        {"Containers": 0, "Size": 2e9, "RepoTags": []}, {"Containers": 0, "Size": 1e9, "RepoTags": ["x:1"]}]}))
    prune = respx.post(f"{PTR}/api/endpoints/2/docker/images/prune").mock(
        return_value=httpx.Response(200, json={"SpaceReclaimed": 2e9, "ImagesDeleted": [{"Deleted": "a"}]}))
    out = payload(await call(server, "docker_prune_images"))
    assert "1 dangling images (~2.0 GB)" in out["action"] and not prune.called
    ok, res = await approve(cfg, out["action_id"])
    assert ok and res["freed_gb"] == 2.0
    assert prune.calls[0].request.url.params["filters"] == '{"dangling": ["true"]}'
