import httpx
import pytest
from mcp.client import Client

from homelab_mcp.config import ArrInstance, Config, HAConfig, OverseerrConfig, PlexConfig, PortainerConfig, ProxmoxConfig, QbitConfig, UnifiConsole
from homelab_mcp.server import build_server

HA = "http://ha.test:8123"
SONARR = "http://arr.test:8989"
RADARR = "http://arr.test:7878"
PROWLARR = "http://arr.test:9696"
QB = "http://qb.test:8080"
OV = "http://ov.test:5055"
UDM = "https://udm.test"
NVR = "https://nvr.test"
PLEX = "http://plex.test:32400"
PVE = "https://pve.test:8006"
PTR = "https://ptr.test:9443"


@pytest.fixture
def cfg(tmp_path):
    return Config(
        actions_db=str(tmp_path / "actions.db"),
        unifi=UnifiConsole(UDM, "udm-key", username="ro", password="ro-pass"),
        protect=UnifiConsole(NVR, "nvr-key", username="ro", password="ro-pass", snapshot_dir=str(tmp_path / "snaps")),
        homeassistant=HAConfig(HA, "ha-secret-token"),
        arr={
            "sonarr": ArrInstance("sonarr", "sonarr", SONARR, "sonarr-key"),
            "radarr4k": ArrInstance("radarr4k", "radarr", RADARR, "radarr-key"),
            "prowlarr": ArrInstance("prowlarr", "prowlarr", PROWLARR, "prowlarr-key"),
        },
        qbittorrent=QbitConfig(QB, "admin", "qb-pass"),
        overseerr=OverseerrConfig(OV, "ov-key"),
        plex=PlexConfig(PLEX, "plex-secret"),
        proxmox=ProxmoxConfig(PVE, "bot@pve!mcp", "pve-secret", node="peapalace"),
        portainer=PortainerConfig(PTR, "ptr-secret"),
    )


@pytest.fixture
def server(cfg):
    return build_server(cfg, httpx.AsyncClient())


# Each call goes through a real in-process MCP client, so tests see exactly what Codex would.
async def call(server, name, **args):
    async with Client(server) as client:
        return await client.call_tool(name, args)


async def list_tools(server):
    async with Client(server) as client:
        return (await client.list_tools()).tools
