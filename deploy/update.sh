#!/usr/bin/env bash
# Update homelab-mcp on the LXC from GitHub, with tests before switching and one-command rollback.
#   update.sh            deploy origin/main
#   update.sh <ref>      deploy a branch, tag or commit
#   update.sh --rollback switch back to the previous release
#   update.sh --status   show current and available releases
# Needs a read-only GitHub deploy key at /etc/homelab-mcp/deploy_key (root only). Run as root.
set -euo pipefail
BASE=/opt/homelab-mcp
REL=$BASE/releases
MIRROR=$BASE/repo.git
KEY=${DEPLOY_KEY:-/etc/homelab-mcp/deploy_key}
REPO_SSH=${REPO_SSH:-git@github.com:sea3pea0/homelab-mcp.git}
KEEP=${KEEP:-3}
export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"

say() { echo "==> $*"; }
current() { readlink -f "$BASE/current" 2>/dev/null || true; }

wait_idle() {  # don't cut off a reply the bot is writing
  for _ in $(seq 60); do pgrep -u homelab -f "codex exec" >/dev/null || return 0; sleep 5; done
  say "bot still busy after 5 min; switching anyway"
}

switch_to() {  # atomically point current (and the legacy venv/app paths) at a release
  local dir=$1
  ln -sfn "$dir" "$BASE/current.new" && mv -T "$BASE/current.new" "$BASE/current"
  for link in venv app; do
    local target=$BASE/current/$([ $link = app ] && echo src || echo venv)
    if [ -L "$BASE/$link" ] || [ ! -e "$BASE/$link" ]; then ln -sfn "$target" "$BASE/$link"; fi
  done
}

install_deploy_files() {
  local d=$1/src/deploy
  install -o homelab -g homelab -m 644 "$d/AGENTS.md" "$BASE/agent/AGENTS.md"
  install -o homelab -g homelab -m 700 "$d/read-key" "$BASE/.codex/read-key"
  install -m 644 "$d/homelab-bot.service" /etc/systemd/system/homelab-bot.service
  install -m 755 "$d/update.sh" /usr/local/sbin/homelab-update
  systemctl daemon-reload
}

restart_and_check() {
  wait_idle
  systemctl restart homelab-bot
  sleep 10
  systemctl is-active --quiet homelab-bot || return 1
  sudo -u homelab "$BASE/venv/bin/python" -c "import homelab_mcp.server, homelab_bot.bot" || return 1
}

if [ "${1:-}" = "--status" ]; then
  echo "current: $(basename "$(current)")"; ls -1t "$REL" 2>/dev/null; exit 0
fi

if [ "${1:-}" = "--rollback" ]; then
  cur=$(current)
  prev=$(ls -1dt "$REL"/*/ 2>/dev/null | sed 's:/$::' | grep -vx "$cur" | head -1 || true)
  [ -n "$prev" ] || { echo "no previous release"; exit 1; }
  say "rolling back $(basename "$cur") -> $(basename "$prev")"
  switch_to "$prev"; install_deploy_files "$prev"; touch "$prev"
  restart_and_check && say "rolled back" || { echo "bot not healthy after rollback; check journalctl -u homelab-bot"; exit 1; }
  exit 0
fi

[ -f "$KEY" ] || { echo "missing deploy key $KEY"; exit 1; }
REF=${1:-origin/main}
mkdir -p "$REL"; chown homelab:homelab "$REL"
[ -d "$MIRROR" ] || git clone -q --bare "$REPO_SSH" "$MIRROR"
git -C "$MIRROR" fetch -q --prune origin '+refs/heads/*:refs/remotes/origin/*' '+refs/tags/*:refs/tags/*'
SHA=$(git -C "$MIRROR" rev-parse --verify "$REF^{commit}")
DIR=$REL/${SHA:0:7}
[ "$(current)" = "$DIR" ] && { say "already on ${SHA:0:7}"; exit 0; }

# One-time move of a pre-releases install (plain app/ and venv/ dirs) into releases/legacy for rollback.
if [ -d "$BASE/venv" ] && [ ! -L "$BASE/venv" ]; then
  say "moving the existing install to $REL/legacy"
  mkdir -p "$REL/legacy"
  mv "$BASE/app" "$REL/legacy/src"; mv "$BASE/venv" "$REL/legacy/venv"
  chown -R homelab:homelab "$REL/legacy"
  ln -sfn "$REL/legacy" "$BASE/current"; switch_to "$REL/legacy"
fi

if [ ! -x "$DIR/venv/bin/homelab-bot" ]; then
  say "building ${SHA:0:7}"
  rm -rf "$DIR"; sudo -u homelab mkdir -p "$DIR/src"
  git -C "$MIRROR" archive "$SHA" | sudo -u homelab tar -x -C "$DIR/src"
  sudo -u homelab python3 -m venv "$DIR/venv"
  sudo -u homelab "$DIR/venv/bin/pip" install -q "$DIR/src[bot,dev]"
  say "running tests"
  if ! (cd "$DIR/src" && sudo -u homelab "$DIR/venv/bin/python" -m pytest -q -p no:cacheprovider); then
    echo "tests failed: staying on $(basename "$(current)")"; rm -rf "$DIR"; exit 1
  fi
fi

prev=$(current)
switch_to "$DIR"; install_deploy_files "$DIR"; touch "$DIR"
if restart_and_check; then
  say "now on ${SHA:0:7} (previous: $(basename "$prev"))"
else
  echo "bot unhealthy on ${SHA:0:7}: rolling back to $(basename "$prev")"
  switch_to "$prev"; install_deploy_files "$prev"; restart_and_check || true; exit 1
fi

# Keep the newest $KEEP releases (and whatever is current).
ls -1dt "$REL"/*/ | sed 's:/$::' | tail -n +$((KEEP + 1)) | while read -r old; do
  [ "$old" = "$(current)" ] || rm -rf "$old"
done
