#!/usr/bin/env bash
# Run as root inside a fresh Debian 13 LXC (unprivileged, nesting=1). Idempotent: re-run to update.
set -euo pipefail
REPO=${REPO:-https://github.com/sea3pea0/homelab-mcp}
BASE=/opt/homelab-mcp

CODEX_VERSION=${CODEX_VERSION:-0.174.0}   # pinned: Codex updates have changed tool-approval behaviour before

apt-get update -qq
apt-get install -y -qq python3-venv git curl ca-certificates gnupg sudo
# Node 22 LTS from NodeSource's signed repo (Debian's Node 20 is out of support). Skipped if already >= 22.
if ! node --version 2>/dev/null | grep -qE '^v(2[2-9]|[3-9][0-9])\.'; then
  install -d -m 755 /etc/apt/keyrings
  curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor --yes -o /etc/apt/keyrings/nodesource.gpg
  echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" \
    > /etc/apt/sources.list.d/nodesource.list
  apt-get update -qq
  apt-get install -y -qq nodejs
fi
# NodeSource's npm installs globals under /usr; keep them in /usr/local so they don't clash with packages.
npm config set prefix /usr/local --location=global
echo "node $(node --version)"
if [ "$(codex --version 2>/dev/null | awk '{print $NF}')" != "$CODEX_VERSION" ]; then
  npm install -g "@openai/codex@$CODEX_VERSION" >/dev/null
fi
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
install -m 755 "$D/update.sh" /usr/local/sbin/homelab-update
systemctl daemon-reload

cat <<MSG
Installed. Next:
  1. Edit /etc/homelab-mcp/services.yaml (URLs/ports) and /etc/homelab-mcp/.env (API keys).
  2. Edit /etc/homelab-mcp/bot.env (bot token, your Telegram user ID).
  3. Put a codex-lb API key in $BASE/.codex/lb-api-key (nano keeps owner/mode)
  4. systemctl enable --now homelab-bot && journalctl -u homelab-bot -f
MSG
