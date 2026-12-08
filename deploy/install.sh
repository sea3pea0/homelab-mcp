#!/usr/bin/env bash
# Run as root inside a fresh Debian 13 LXC (unprivileged, nesting=1). Idempotent: re-run to update.
set -euo pipefail
REPO=${REPO:-https://github.com/sea3pea0/homelab-mcp}
BASE=/opt/homelab-mcp

apt-get update -qq
apt-get install -y -qq python3-venv git curl ca-certificates nodejs npm sudo
echo "node $(node --version)"
npm install -g @openai/codex >/dev/null
echo "codex $(codex --version)"

id homelab >/dev/null 2>&1 || useradd -r -m -d "$BASE" -s /usr/sbin/nologin homelab
install -d -o homelab -g homelab -m 750 "$BASE" "$BASE/agent" "$BASE/.codex"
install -d -o homelab -g homelab -m 700 /var/lib/homelab-mcp /var/lib/homelab-mcp/snapshots
install -d -o homelab -g homelab -m 700 /etc/homelab-mcp

# A git checkout is updated; an unpacked release tarball in $BASE/app is used as is.
if [ -d "$BASE/app/.git" ]; then sudo -u homelab git -C "$BASE/app" pull -q --ff-only
elif [ ! -f "$BASE/app/pyproject.toml" ]; then sudo -u homelab git clone -q "$REPO" "$BASE/app"; fi
chown -R homelab:homelab "$BASE/app"
[ -x "$BASE/venv/bin/pip" ] || sudo -u homelab python3 -m venv "$BASE/venv"
sudo -u homelab "$BASE/venv/bin/pip" install -q --upgrade "$BASE/app[bot]"

D="$BASE/app/deploy"
install -o homelab -g homelab -m 644 "$D/AGENTS.md" "$BASE/agent/AGENTS.md"
[ -f "$BASE/.codex/config.toml" ] || install -o homelab -g homelab -m 600 "$D/codex-config.toml" "$BASE/.codex/config.toml"
install -o homelab -g homelab -m 700 "$D/read-key" "$BASE/.codex/read-key"
[ -f "$BASE/.codex/lb-api-key" ] || install -o homelab -g homelab -m 600 /dev/null "$BASE/.codex/lb-api-key"
[ -f /etc/homelab-mcp/services.yaml ] || install -o homelab -g homelab -m 600 "$BASE/app/services.example.yaml" /etc/homelab-mcp/services.yaml
[ -f /etc/homelab-mcp/.env ] || install -o homelab -g homelab -m 600 "$BASE/app/.env.example" /etc/homelab-mcp/.env
[ -f /etc/homelab-mcp/bot.env ] || install -o homelab -g homelab -m 600 "$D/bot.env.example" /etc/homelab-mcp/bot.env
grep -q '^# homelab-mcp:' /etc/hosts || cat "$D/hosts.txt" >> /etc/hosts
install -m 644 "$D/homelab-bot.service" /etc/systemd/system/homelab-bot.service
systemctl daemon-reload

cat <<MSG
Installed. Next:
  1. Edit /etc/homelab-mcp/services.yaml (URLs/ports) and /etc/homelab-mcp/.env (API keys).
  2. Edit /etc/homelab-mcp/bot.env (bot token, your Telegram user ID).
  3. Put a codex-lb API key in $BASE/.codex/lb-api-key (nano keeps owner/mode)
  4. systemctl enable --now homelab-bot && journalctl -u homelab-bot -f
MSG
