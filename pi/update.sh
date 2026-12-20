#!/bin/bash
# Weekly and after each start-up on a BalancePoint Raspberry Pi (/usr/local/sbin/balancepoint-update): move to
# the newest release tag, if there's one, and go back to the old one if the app won't start on it. Then apply
# that release's Pi settings (pi/system.sh, which also installs the newest copy of this script), so fixes to
# the Pi itself arrive with releases too.
# Only release tags are followed, never unreleased work. data/ is committed first, so the data can be rolled
# back too. Runs as root (to restart the app); git and pip run as the app's user. Log: journalctl -u balancepoint-update
set -uo pipefail
: "${APP_USER:?}" "${APP:?}" "${PORT:=80}"
as_app() { runuser -u "$APP_USER" -- "$@"; }
cd "$APP" || exit 1
system() { [ ! -f "$APP/pi/system.sh" ] || APP_USER=$APP_USER APP=$APP PORT=$PORT bash "$APP/pi/system.sh"; }

as_app git fetch -q --tags origin || { echo "Couldn't reach GitHub; trying next time."; system; exit 0; }
new=$(as_app git tag -l 'v*' --sort=-v:refname | head -1)
old=$(as_app git describe --tags --exact-match 2>/dev/null || as_app git rev-parse HEAD)
[ -n "$new" ] && [ "$new" != "$old" ] || { echo "Up to date ($old)."; system; exit 0; }

# Still on the setup page (Tailscale not signed in yet): the app isn't running, so just move to the release.
if ! systemctl is-enabled -q balancepoint; then
  as_app git checkout -q "$new" && as_app .venv/bin/python -m pip install -q -r requirements.txt && echo "Now on $new."
  system
  exit 0
fi

if [ -d data/.git ] && [ -n "$(as_app git -C data status --porcelain)" ]; then
  as_app git -C data add -A && as_app git -C data commit -q -m "Before updating to $new"
fi

switch_to() {
  as_app git checkout -q "$1" && as_app .venv/bin/python -m pip install -q -r requirements.txt \
    && systemctl restart balancepoint && for _ in $(seq 30); do
      curl -fsS -o /dev/null "http://127.0.0.1:$PORT/" && return 0; sleep 2; done
  return 1
}

echo "Updating $old -> $new"
if switch_to "$new"; then
  echo "Now on $new."
else
  echo "The app didn't start on $new; going back to $old."
  switch_to "$old" || echo "It doesn't start on $old either; needs a look."
  system
  exit 1
fi
system
