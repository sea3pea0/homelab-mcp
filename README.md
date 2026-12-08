# homelab-mcp

An [MCP](https://modelcontextprotocol.io) server for the home network: Home Assistant, the *arr stack
(Sonarr, Radarr, Lidarr, Prowlarr, 1080p and 4K instances), qBittorrent, Overseerr, UniFi Network and
UniFi Protect.

Planned front end: **Telegram bot → Codex CLI (`codex exec`) → this server**. It also works from
Claude Desktop / Claude Code or any MCP client.

**Version 0.1 is read-only.** Write actions come next, each opt-in, with a two-step approval that only
a human tap in Telegram can complete (the agent can never approve its own action).

## Tools

| Tool | What it does |
|---|---|
| `homelab_services` | Which services are connected, and any skipped because of config problems |
| `ha_status` | HA version, location, run state |
| `ha_search_entities` | Find entities by name/id, optional domain filter |
| `ha_get_state` | One entity's state and attributes |
| `ha_history` | One entity's changes over the last N hours |
| `ha_unavailable_entities` | Everything `unavailable`/`unknown` |
| `arr_instances` | Configured *arr instances |
| `arr_status` | Version, health warnings, disk space |
| `arr_queue` | Downloads with progress, ETA, import problems |
| `arr_calendar` | Upcoming episodes / movies / albums |
| `arr_missing` | Monitored items without files |
| `arr_search_library` | Search what's already in a library |
| `arr_history` | Recent grabs, imports, failures |
| `prowlarr_indexers` | Indexers and which are failing |
| `qbit_overview` | Speeds, alt-speed mode, counts by state |
| `qbit_list_torrents` | Torrents by filter/category/name |
| `overseerr_requests` | Requests by status |
| `overseerr_search` | Search TMDB with availability in 1080p and 4K |
| `unifi_overview` | Device states, devices not online, firmware updates, client count |
| `unifi_devices` / `unifi_device_stats` | Gateway, switches, APs; live CPU/mem/uptime/uplink |
| `unifi_clients` | Connected clients by name/IP/MAC |
| `unifi_health` \* | WAN/ISP, LAN, WLAN, VPN health |
| `unifi_alarms` \* | Active alarms |
| `protect_overview` | Cameras and connection state |
| `protect_sensors` | Sensors and floodlights |
| `protect_snapshot` | Current still from a camera (saved file; the bot sends it as a photo) |
| `protect_events` \* | Recent smart detections, rings, motion |

\* Needs an optional **View Only local admin** on that console (the official API-key APIs don't expose
these). UniFi tools never send anything but GETs, apart from that login.

## Security model

- Runs on the LAN only (a Proxmox LXC), never on the DMZ Docker host, never exposed to the internet.
  Default transport is stdio, so nothing listens on a port at all.
- Secrets live only in `.env` (chmod 600). `services.yaml` holds URLs and the *names* of env vars.
  Error messages are scrubbed of keys; httpx URL logging is off.
- A service with a missing key is skipped and reported by `homelab_services`; it doesn't stop the server.
- Results are trimmed to the fields that matter, to keep agent context small.
- The server instructions tell the agent that torrent names, release titles etc. are untrusted data.
- Use **dedicated** credentials where the app allows it (e.g. a HA user just for this, a qBittorrent
  account that isn't your main admin login).

## Install (Debian 12 LXC)

```bash
apt install -y python3-venv git
useradd -r -m -d /opt/homelab-mcp -s /usr/sbin/nologin homelab
sudo -u homelab git clone https://github.com/sea3pea0/homelab-mcp /opt/homelab-mcp/app
sudo -u homelab python3 -m venv /opt/homelab-mcp/venv
sudo -u homelab /opt/homelab-mcp/venv/bin/pip install /opt/homelab-mcp/app

install -d -o homelab -g homelab -m 700 /etc/homelab-mcp
install -o homelab -g homelab -m 600 /opt/homelab-mcp/app/services.example.yaml /etc/homelab-mcp/services.yaml
install -o homelab -g homelab -m 600 /opt/homelab-mcp/app/.env.example /etc/homelab-mcp/.env
# edit both: check every URL/port, then paste keys into .env
```

Check it:

```bash
sudo -u homelab /opt/homelab-mcp/venv/bin/homelab-mcp \
  --config /etc/homelab-mcp/services.yaml --env-file /etc/homelab-mcp/.env < /dev/null
# prints any skipped services on stderr, then exits when stdin closes
```

## Connect an MCP client

**Codex CLI** (`~/.codex/config.toml` of the user the bot runs as):

```toml
[mcp_servers.homelab]
command = "/opt/homelab-mcp/venv/bin/homelab-mcp"
args = ["--config", "/etc/homelab-mcp/services.yaml", "--env-file", "/etc/homelab-mcp/.env"]
```

**Claude Desktop / Claude Code on another machine:** run the HTTP transport bound to the LXC's LAN IP
(`--transport streamable-http --host <lxc-ip> --port 8765`), firewall it to the PC, and add
`http://<lxc-ip>:8765/mcp` as a server. (Adds no auth yet: LAN-only, single-user.)

## Develop

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
```

Tests mock every upstream API and talk to the server through a real in-process MCP client.

## Adding a service

Add `src/homelab_mcp/services/<name>.py` with a class that does the HTTP calls and a
`register(server, obj, ro)` function that declares the tools; add its config block in `config.py`
and `services.example.yaml`; wire it in `server.py`; add tests.
