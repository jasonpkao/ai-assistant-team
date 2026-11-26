#!/bin/sh
# 在 bot 主機上以 sudo 執行：安裝或更新 hh-gate。可重複執行。
set -eu
# 需先把 policy.example.json 複製為 policy.json 並填入自己的值（policy.json 已被 .gitignore 排除）。
test -f "$(dirname "$0")/policy.json" || { echo "missing policy.json (copy from policy.example.json)"; exit 1; }
SRC=$(cd "$(dirname "$0")" && pwd)
DEST=/srv/hermes/control/gatekeeper
HOOKS=/srv/hermes/control/gateway-hooks
getent passwd hh-gate >/dev/null || useradd --system --home-dir /var/lib/hh-gate --create-home --shell /usr/sbin/nologin hh-gate
install -d -o hh-gate -g hh-gate -m 700 /var/lib/hh-gate /var/lib/hh-gate/secrets
install -d -o root -g root -m 755 "$DEST"
install -o root -g root -m 644 "$SRC/hh_gate.py" "$SRC/policy.json" "$DEST/"
install -o root -g root -m 644 "$SRC/hermes_github_mcp.py" "$HOOKS/"
install -o root -g root -m 644 "$SRC/hh-gate.socket" "$SRC/hh-gate.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now hh-gate.socket
systemctl restart hh-gate.service
systemctl --no-pager --lines=0 status hh-gate.socket hh-gate.service
