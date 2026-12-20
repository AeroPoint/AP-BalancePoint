#!/bin/bash
# The Pi's own settings, from the release the Pi is on (README: "A Raspberry Pi for someone else"). Run as root
# by pi/setup.sh at the end of the first boot and by the update (pi/update.sh) after every check, so a fix here
# reaches every Pi with the next release, without making a new card. Every step can run again safely.
set -uo pipefail
: "${APP_USER:?}" "${APP:?}" "${PORT:=80}"
CARD=/boot/firmware/balancepoint
COUNTRY=$(sed -n 's/^COUNTRY=//p' "$CARD/settings.env" 2>/dev/null | head -1)
COUNTRY=${COUNTRY:-US}

# Packages the setup page and the backup need (the first cards didn't install them).
missing=""
for p in qrencode avahi-daemon; do dpkg -s "$p" >/dev/null 2>&1 || missing="$missing $p"; done
if [ -n "$missing" ]; then
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q $missing || echo "Couldn't install$missing; trying next time."
fi

# Raspberry Pi OS keeps Wi-Fi switched off until a country is set, and a card made without Wi-Fi never set one.
if command -v raspi-config >/dev/null && [ "$(raspi-config nonint get_wifi_country 2>/dev/null)" != "$COUNTRY" ]; then
  raspi-config nonint do_wifi_country "$COUNTRY" || true
fi
rfkill unblock wifi 2>/dev/null || true

# The update and the setup page themselves, so their fixes arrive the same way.
install -m 755 "$APP/pi/update.sh" /usr/local/sbin/balancepoint-update
if ! cmp -s "$APP/pi/setup_page.py" /usr/local/sbin/balancepoint-setup-page; then
  install -m 755 "$APP/pi/setup_page.py" /usr/local/sbin/balancepoint-setup-page
  systemctl is-active -q balancepoint-setup-page && systemctl restart balancepoint-setup-page
fi

# Check for a release 15 minutes after each start-up as well as weekly, so a Pi that's been off catches up.
cat > /etc/systemd/system/balancepoint-update.timer <<EOF
[Unit]
Description=BalancePoint update check, weekly and after each start-up

[Timer]
OnBootSec=15min
OnCalendar=Sun *-*-* 03:30
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable -q balancepoint-update.timer

# Weekly backups to a USB drive named BPBACKUP.
APP_USER=$APP_USER APP=$APP bash "$APP/pi/backup-drive.sh" >/dev/null || echo "Backup drive setup didn't finish; trying next time."
echo "System settings applied."
