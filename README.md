# homelab-mcp

An [MCP](https://modelcontextprotocol.io) server for the home network: Home Assistant, the *arr stack
(Sonarr, Radarr, Lidarr, Prowlarr, 1080p and 4K instances), qBittorrent, Overseerr, UniFi Network,
UniFi Protect, Plex,
Proxmox and Docker (via Portainer).

Planned front end: **Telegram bot → Codex CLI (`codex exec`) → this server**. It also works from
Claude Desktop / Claude Code or any MCP client.

**Changes need a human tap.** Write tools only *propose* a change: it's stored in a small SQLite
database and the Telegram bot shows it with Approve / Cancel buttons. Only an allow-listed Telegram user
can approve, and the bot then executes the stored action itself. No MCP tool approves anything, so the
agent can't approve its own action. Low-risk actions can be marked `auto` in `services.yaml`; locks,
alarm, covers, queue removals and UniFi restarts always ask. Proposals expire after 15 minutes, and every
action is logged (`homelab_recent_actions`).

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
| `ha_list_automations` / `ha_get_automation` | Automations, last triggered, config of UI-made ones |
| `arr_episodes` / `arr_movie_file` | Episode and file ids, quality and release on disk |
| `protect_overview` | Cameras and connection state |
| `protect_sensors` | Sensors and floodlights |
| `protect_snapshot` | Current still from a camera (saved file; the bot sends it as a photo) |
| `protect_events` \* | Recent smart detections, rings, motion |
| `plex_status` / `plex_libraries` | Version, update available, library item counts |
| `plex_now_playing` | Who's watching what, direct play vs transcode, bandwidth |
| `plex_recently_added` / `plex_search` | New additions; do we have it, is it watched |
| `proxmox_overview` / `proxmox_guests` | Host CPU/RAM/swap, guests and their resource use |
| `proxmox_storage` / `proxmox_backups` | Storage use, ZFS health, vzdump failures, newest backup per guest |
| `docker_containers` | Containers (via Portainer); `problems_only` for stopped/unhealthy |
| `docker_pending_updates` / `docker_disk_reclaimable` | Containers with a newer image downloaded; space old images use |
| `docker_logs` / `docker_stats` | Recent logs (secrets redacted), CPU/memory of one container |
| `homelab_recent_actions` | Audit log of proposed/approved/done changes |

### Change tools (approval unless `auto`)

| Tool | What it does |
|---|---|
| `ha_call_service` | Lights, switches, climate, scenes, scripts, media, vacuums… (locks/alarm/covers always ask) |
| `ha_save_automation` / `ha_delete_automation` | Create or change a UI automation (full YAML or diff shown; only device-control and notify services; always asks) |
| `arr_lookup` / `arr_profiles` | Find a show/movie/artist to add; list profiles and root folders (read-only) |
| `arr_add` | Add to Sonarr/Radarr/Lidarr and search |
| `arr_search` | Search one item, one season, specific episodes, or everything missing |
| `arr_mark_failed` | Blocklist a grabbed release (always asks) |
| `arr_delete_file` | Delete an imported episode/movie file; recycle bin if set (always asks) |
| `arr_redownload` | Delete the file, blocklist its release, search again, in one tap (always asks) |
| `arr_queue_remove` | Remove a stuck download from queue and client, optionally blocklist (always asks) |
| `overseerr_approve` / `overseerr_decline` / `overseerr_request` | Manage requests |
| `unifi_restart_device` / `unifi_power_cycle_port` | Restart a device, power-cycle a PoE port (always ask) |
| `proxmox_power` | Start, clean shutdown or reboot a guest (shutdown/reboot always ask; no hard stop) |
| `docker_pull_images` | Download newest images (DBs, Immich, Authentik, SWAG, tunnel, Portainer, codex-lb skipped unless named) |
| `docker_update_containers` | Recreate on the new image, one at a time with a health check (always asks) |
| `docker_prune_images` | Delete dangling (or all unused) images (always asks) |
| `docker_container_action` | Start, restart or stop a container (stop always asks; no remove/redeploy) |
| `plex_scan_library` / `plex_stop_stream` | Scan a library; stop a stream with a message (stop always asks) |

\* Needs an optional **View Only local admin** on that console (the official API-key APIs don't expose
these). UniFi tools never send anything but GETs, apart from that login and the guarded system-log query.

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

## Telegram bot

`homelab-bot` long-polls Telegram (no inbound ports), answers only the user IDs in
`TELEGRAM_ALLOWED_USER_IDS`, and runs `codex exec` for each message, resuming the chat's Codex session
(`/new` starts over). Codex runs with a read-only sandbox and its shell, browser, computer-use and apps
features disabled, so the homelab MCP tools are its only way to act. The bot's own token is removed
from the environment before Codex starts. Camera snapshots come back as `MEDIA:` lines, and the bot
sends only files that resolve inside `MEDIA_DIR`. `AGENT_KIND=claude` swaps in Claude Code (`claude -p`).

Agent instructions live in [`deploy/AGENTS.md`](deploy/AGENTS.md), copied to the agent's working folder.

## Install (Proxmox LXC)

Create an unprivileged Debian 13 container (2 cores, 2 GB RAM, 8 GB disk, `nesting=1`) on the LAN
bridge, then inside it as root:

```bash
curl -fsSL https://raw.githubusercontent.com/sea3pea0/homelab-mcp/main/deploy/install.sh | bash
# private repo: clone it first and run deploy/install.sh instead
```

It creates a `homelab` system user, installs into `/opt/homelab-mcp`, puts config in `/etc/homelab-mcp`
(all chmod 600) and installs the `homelab-bot` systemd unit. Then fill in `services.yaml`, `.env` and
`bot.env`, put a codex-lb API key in `/opt/homelab-mcp/.codex/lb-api-key` (Codex reaches models through
codex-lb, so no `codex login`), and start the service. Re-run the script to
update.

Check the MCP server on its own:

```bash
sudo -u homelab /opt/homelab-mcp/venv/bin/homelab-mcp \
  --config /etc/homelab-mcp/services.yaml --env-file /etc/homelab-mcp/.env < /dev/null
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

## Updating the LXC

`homelab-update` (installed from `deploy/update.sh`) fetches from GitHub with a read-only deploy key
(`/etc/homelab-mcp/deploy_key`), builds the release in its own venv under `/opt/homelab-mcp/releases/`,
runs the test suite, and only then switches `current` and restarts the bot (waiting until no reply is in
progress). If the bot isn't healthy afterwards it switches back by itself.

    homelab-update              # deploy origin/main
    homelab-update <ref>        # a branch, tag or commit
    homelab-update --rollback   # previous release
    homelab-update --status

Tests also run on GitHub for every push (`.github/workflows/tests.yml`).

## Telegram commands

`/status` checks every service directly (no AI involved, so it works when codex-lb is down), `/actions`
lists recent changes. A background watcher posts in the alert topic when a service stops answering twice
in a row, and again when it's back. `TELEGRAM_APPROVER_IDS` limits who can press Approve. The bot sets the
`input_datetime.homelab_bot_heartbeat` helper in Home Assistant every 5 minutes, so an HA automation can
tell you if the bot itself dies. (A helper, not a posted state: posted states vanish when HA restarts.)
