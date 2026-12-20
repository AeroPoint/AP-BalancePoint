#!/bin/bash
# Weekly backups of a BalancePoint Pi's data to a USB drive labelled BPBACKUP (README: "Back up to a USB drive").
# pi/setup.sh runs this on every new card; on a Pi set up before it existed, run it once over SSH:
#   sudo bash ~budget/BalancePoint/pi/backup-drive.sh
# Safe to run again. Until a drive has been plugged in and backed up to once, nothing is shown or warned about.
set -euo pipefail
APP_USER=${APP_USER:-budget}
APP=${APP:-/home/$APP_USER/BalancePoint}
MNT=/mnt/bp-backup
DEV=/dev/disk/by-label/BPBACKUP

# Mounted only while in use (automount, unmounted after a minute idle), so it can be pulled out safely between
# backups; nofail so a missing drive never holds up the boot. FAT32 or exFAT, owned by the app's user only.
mkdir -p "$MNT"
uid=$(id -u "$APP_USER") gid=$(id -g "$APP_USER")
line="LABEL=BPBACKUP $MNT auto nofail,noauto,x-systemd.automount,x-systemd.idle-timeout=60,x-systemd.device-timeout=5s,uid=$uid,gid=$gid,umask=077 0 0"
grep -v "[[:space:]]$MNT[[:space:]]" /etc/fstab > /etc/fstab.new || true
echo "$line" >> /etc/fstab.new && mv /etc/fstab.new /etc/fstab

cat > /etc/systemd/system/balancepoint-backup.service <<EOF
[Unit]
Description=BalancePoint weekly backup to the USB drive

[Service]
Type=oneshot
User=$APP_USER
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/python run.py drive-backup --to $MNT --device $DEV
EOF
cat > /etc/systemd/system/balancepoint-backup.timer <<EOF
[Unit]
Description=BalancePoint weekly backup to the USB drive

[Timer]
OnCalendar=Sun *-*-* 02:30
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl start "$(systemd-escape -p --suffix=automount "$MNT")" 2>/dev/null || true
systemctl enable --now balancepoint-backup.timer
echo "Weekly backup set up: plug in a USB drive named BPBACKUP (FAT32 or exFAT)."
