import httpx
import pytest
from mcp.client import Client

from homelab_mcp.config import ArrInstance, Config, HAConfig, OverseerrConfig, QbitConfig
from homelab_mcp.server import build_server

HA = "http://ha.test:8123"
SONARR = "http://arr.test:8989"
RADARR = "http://arr.test:7878"
PROWLARR = "http://arr.test:9696"
QB = "http://qb.test:8080"
OV = "http://ov.test:5055"


@pytest.fixture
def cfg():
    return Config(
        homeassistant=HAConfig(HA, "ha-secret-token"),
        arr={
            "sonarr": ArrInstance("sonarr", "sonarr", SONARR, "sonarr-key"),
            "radarr4k": ArrInstance("radarr4k", "radarr", RADARR, "radarr-key"),
            "prowlarr": ArrInstance("prowlarr", "prowlarr", PROWLARR, "prowlarr-key"),
        },
        qbittorrent=QbitConfig(QB, "admin", "qb-pass"),
        overseerr=OverseerrConfig(OV, "ov-key"),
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
