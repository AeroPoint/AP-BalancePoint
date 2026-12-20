"""Backups of the whole data folder to a drive (README: "Back up to a USB drive").

backup() writes data/ as one dated .tar.gz in <drive>/BalancePoint-backups/: the database as a consistent
snapshot (sqlite's backup, so a sync running at the same time can't tear it), everything else as it is
(settings, the bank sync connection, uploads, restore points, data/'s own git history). The newest few are
kept. Each run's outcome goes to data/drive-backup.json, which the app reads to show the last backup and to
warn when the drive is missing or the backup is old.

restore() puts the newest backup back into an empty data folder, e.g. on a new boot drive. The backups are
not encrypted: they hold what the data folder holds, in the same house.
"""
import json
import os
import sqlite3
import tarfile
import tempfile
from datetime import date, datetime
from pathlib import Path

FOLDER = "BalancePoint-backups"
STATUS_FILE = "drive-backup.json"
PREFIX = "balancepoint-backup-"
KEEP = 6           # weekly copies kept on the drive
STALE_DAYS = 9     # weekly, plus a couple of days' slack
SKIP = {"budget.db", "budget.db-wal", "budget.db-shm", "budget.db-journal", STATUS_FILE}


def _status_path(data_dir):
    return Path(data_dir) / STATUS_FILE


def _record(data_dir, **fields):
    path = _status_path(data_dir)
    try:
        old = json.loads(path.read_text())
    except (OSError, ValueError):
        old = {}
    old.update(fields, attempt=datetime.now().isoformat(timespec="seconds"))
    path.write_text(json.dumps(old, indent=1) + "\n")


def backups(drive):
    folder = Path(drive) / FOLDER
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.glob(PREFIX + "*.tar.gz") if p.is_file()), reverse=True)


def backup(data_dir, drive, keep=KEEP, device=None):
    """Write one backup to the drive. Returns (ok, message); the outcome is also recorded for the app."""
    data_dir = Path(data_dir)
    if (device and not os.path.exists(device)) or not os.path.isdir(drive):
        if not _status_path(data_dir).exists():  # never had a drive: nothing to back up to, nothing to warn about
            return True, "No backup drive plugged in (none ever was); nothing to do."
        msg = "The backup drive isn't plugged in."
        _record(data_dir, ok=False, error=msg)
        return False, msg
    folder = Path(drive) / FOLDER
    name = f"{PREFIX}{datetime.now():%Y-%m-%d_%H%M%S}.tar.gz"
    partial = folder / (name + ".partial")
    try:
        folder.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "budget.db"
            src = data_dir / "budget.db"
            if src.exists():  # closed explicitly: `with` on a connection only commits, and Windows can't
                source, target = sqlite3.connect(src), sqlite3.connect(snap)  # delete or read a file left open
                try:
                    source.backup(target)
                finally:
                    source.close()
                    target.close()
            with tarfile.open(partial, "w:gz") as tar:
                if snap.exists():
                    tar.add(snap, arcname="data/budget.db")
                for root, dirs, files in os.walk(data_dir):
                    dirs.sort()
                    rel = Path(root).relative_to(data_dir)
                    if rel != Path("."):  # folders too, even empty ones (git needs its empty refs/ folders)
                        tar.add(root, arcname=str(Path("data") / rel), recursive=False)
                    for f in sorted(files):
                        if rel == Path(".") and f in SKIP:
                            continue
                        tar.add(Path(root) / f, arcname=str(Path("data") / rel / f), recursive=False)
            with open(partial, "ab") as fh:  # fsync needs a writable handle on Windows
                os.fsync(fh.fileno())
        os.replace(partial, folder / name)
        for old in backups(drive)[keep:]:
            old.unlink(missing_ok=True)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        msg = f"The backup couldn't be written to the drive ({exc.strerror or exc})."
        _record(data_dir, ok=False, error=msg)
        return False, msg
    size = (folder / name).stat().st_size
    _record(data_dir, ok=True, error=None, last_ok=datetime.now().isoformat(timespec="seconds"), file=name, size=size)
    return True, f"Backed up to {name} ({size / 1048576:,.1f} MB); {len(backups(drive))} kept on the drive."


def status(data_dir, today=None):
    """None if backups to a drive were never set up here; else what the app shows (and whether to warn)."""
    try:
        s = json.loads(_status_path(data_dir).read_text())
    except (OSError, ValueError):
        return None
    today = today or date.today()
    last = s.get("last_ok")
    age = (today - date.fromisoformat(last[:10])).days if last else None
    if not s.get("ok", True):
        warning = s.get("error") or "The last backup didn't work."
    elif age is None or age > STALE_DAYS:
        warning = "No backup to the drive in over a week."
    else:
        warning = None
    return {"last_ok": last[:10] if last else None, "age": age, "warning": warning}


def restore(data_dir, drive, force=False):
    """Put the newest backup back into data_dir. Refuses a data folder whose database has transactions (the
    app makes an empty one as soon as it starts, so an empty one is fine to replace)."""
    data_dir = Path(data_dir)
    found = backups(drive)
    if not found:
        return False, f"No backups in {Path(drive) / FOLDER}."
    from .manage_data import _transactions_in
    if (data_dir / "budget.db").exists() and _transactions_in(data_dir / "budget.db") and not force:
        return False, "This data folder already has transactions; nothing was restored."
    newest = found[0]
    data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=data_dir.parent) as tmp:
        with tarfile.open(newest, "r:gz") as tar:
            members = [m for m in tar.getmembers() if m.name.startswith("data/") and (m.isfile() or m.isdir())]
            tar.extractall(tmp, members=members, filter="data")
        unpacked = Path(tmp) / "data"
        for leftover in ("budget.db-wal", "budget.db-shm"):  # the empty database's, never the restored one's
            (data_dir / leftover).unlink(missing_ok=True)
        for root, _, files in os.walk(unpacked):
            rel = Path(root).relative_to(unpacked)
            (data_dir / rel).mkdir(parents=True, exist_ok=True)
            for f in files:
                os.replace(Path(root) / f, data_dir / rel / f)
    return True, f"Restored {newest.name}."
