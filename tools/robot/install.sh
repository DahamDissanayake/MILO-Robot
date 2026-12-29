#!/usr/bin/env bash
# One-time setup for milo-update. Run it once on the Pi, from the repo:
#
#   sudo bash tools/robot/install.sh
#
# Running it again is safe, and is how a newer milo-update gets installed.
# The way back to the old layout is in bridge/milo_bridge/README.md.
set -euo pipefail

SERVICE_USER=dama
MILO_HOME=${MILO_HOME:-/home/$SERVICE_USER}
ETC_DIR=${ETC_DIR:-/etc}
BIN_DIR=${BIN_DIR:-/usr/local/bin}

SOURCE_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT_DIR=$MILO_HOME/milo
OLD_VENV=$MILO_HOME/.venvs/milo
DROP_IN_DIR=$ETC_DIR/systemd/system/milo-bridge.service.d

fail() {
    echo "install.sh: $*" >&2
    exit 1
}

[ "$(id -u)" = 0 ] || fail "run it with sudo"

# The service must have something to run before its ExecStart moves, so the
# first version is the venv it already uses.
if [ ! -e "$ROOT_DIR/current" ]; then
    runuser -u "$SERVICE_USER" -- "$OLD_VENV/bin/python" -I -c "import milo_bridge.main" \
        || fail "the bridge does not import from $OLD_VENV; set the robot up first (docs/SOFTWARE-SETUP.md)"
    mkdir -p "$ROOT_DIR/releases/legacy"
    ln -sfn "$OLD_VENV" "$ROOT_DIR/releases/legacy/.venv"
    echo '{"version": "legacy"}' >"$ROOT_DIR/releases/legacy/.milo-release.json"
    ln -sfn releases/legacy "$ROOT_DIR/current"
fi
# Every run, so a first run that stopped halfway is repaired. -h: the link to
# the old venv is changed itself, never what it points at.
chown -Rh "$SERVICE_USER:" "$ROOT_DIR"

install -m 755 "$SOURCE_DIR/milo_update.py" "$BIN_DIR/milo-update"

# A broken sudoers file can lock everyone out of sudo: check it before it is used.
# sudo ignores names with a dot in sudoers.d, so the draft is never read.
DRAFT=$ETC_DIR/sudoers.d/milo-update.tmp
trap 'rm -f "$DRAFT"' EXIT
echo "$SERVICE_USER ALL=(root) NOPASSWD: /usr/bin/systemctl restart milo-bridge" >"$DRAFT"
chmod 0440 "$DRAFT"
visudo -cf "$DRAFT" || fail "the sudoers rule did not validate"
mv -f "$DRAFT" "$ETC_DIR/sudoers.d/milo-update"

# Only the start command changes; the rest of milo-bridge.service, with its
# capability settings, stays as it is.
mkdir -p "$DROP_IN_DIR"
cat >"$DROP_IN_DIR/milo-update.conf" <<UNIT
[Service]
ExecStartPre=-$BIN_DIR/milo-update --recover
ExecStart=
ExecStart=$ROOT_DIR/current/.venv/bin/python -m milo_bridge.main
UNIT

# The dashboard's Update button. The bridge cannot run the updater itself, since
# updating restarts the bridge: it creates this file, and systemd runs
# milo-update in a service of its own. No new sudo rights are needed.
UPDATE_REQUEST=$MILO_HOME/.milo/update-request
cat >"$ETC_DIR/systemd/system/milo-update.service" <<UNIT
[Unit]
Description=Update Milo to the latest release

[Service]
Type=oneshot
User=$SERVICE_USER
# Removed first, so that the path unit does not start this again.
ExecStartPre=/bin/rm -f $UPDATE_REQUEST
ExecStart=$BIN_DIR/milo-update
# Stops a stalled update; the bridge leaves safe mode a little later.
TimeoutStartSec=5400
UNIT
cat >"$ETC_DIR/systemd/system/milo-update.path" <<UNIT
[Unit]
Description=Start an update asked for from the Milo dashboard

[Path]
PathExists=$UPDATE_REQUEST

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now milo-update.path

echo "Done. milo-bridge uses $ROOT_DIR/current from its next start."
echo "Try: milo-update --status"
