"""Backups of the whole data folder to a drive, and restoring onto a new setup."""
import json
from datetime import date

from budget import drive_backup

from conftest import account, txn


def test_backup_restores_everything_into_an_empty_folder(app, conn, tmp_path):
    data = tmp_path / "data"
    txn(conn, account(conn, "Checking"), "2026-12-01", -12.34)
    conn.commit()
    (data / "personal.toml").write_text("[household]\n")
    (data / "uploads").mkdir(exist_ok=True)
    (data / "uploads" / "a.csv").write_text("x")
    (data / ".git" / "refs" / "tags").mkdir(parents=True)  # empty folders come back too
    drive = tmp_path / "drive"
    drive.mkdir()

    ok, msg = drive_backup.backup(data, drive)
    assert ok, msg
    assert len(drive_backup.backups(drive)) == 1

    new = tmp_path / "new-data"
    ok, msg = drive_backup.restore(new, drive)
    assert ok, msg
    assert (new / "personal.toml").read_text() == "[household]\n"
    assert (new / "uploads" / "a.csv").read_text() == "x"
    assert (new / ".git" / "refs" / "tags").is_dir()
    import sqlite3
    c = sqlite3.connect(new / "budget.db")
    try:
        assert c.execute("SELECT COUNT(*) FROM transactions WHERE amount = -12.34").fetchone()[0] == 1
    finally:
        c.close()
    # A folder whose database has transactions is never restored over without --force.
    ok, msg = drive_backup.restore(new, drive)
    assert not ok and "already has transactions" in msg


def test_restores_over_the_empty_database_the_app_just_made(app, conn, tmp_path, monkeypatch):
    data, drive = tmp_path / "data", tmp_path / "drive"
    drive.mkdir()
    txn(conn, account(conn, "Checking"), "2026-12-01", -5.00)
    conn.commit()
    assert drive_backup.backup(data, drive)[0]
    new = tmp_path / "fresh"
    monkeypatch.setenv("BUDGET_DATA_DIR", str(new))
    from budget import create_app
    create_app()  # what `run.py drive-restore` does first: an empty database
    assert (new / "budget.db").exists()
    ok, msg = drive_backup.restore(new, drive)
    assert ok, msg


def test_keeps_only_the_newest(app, tmp_path, monkeypatch):
    data, drive = tmp_path / "data", tmp_path / "drive"
    drive.mkdir()
    folder = drive / drive_backup.FOLDER
    folder.mkdir()
    for d in ("2026-01-01", "2026-01-08", "2026-01-15"):
        (folder / f"{drive_backup.PREFIX}{d}_030000.tar.gz").write_bytes(b"old")
    assert drive_backup.backup(data, drive, keep=2)[0]
    names = [p.name for p in drive_backup.backups(drive)]
    assert len(names) == 2 and names[1].startswith(drive_backup.PREFIX + "2026-01-15")


def test_missing_drive_is_recorded_and_warned(app, client, tmp_path):
    data = tmp_path / "data"
    assert drive_backup.status(data) is None  # never set up: no warning anywhere
    assert b"Backup drive" not in client.get("/").data
    gone = str(tmp_path / "no-such-device")
    assert drive_backup.backup(data, tmp_path / "drive", device=gone)[0]  # never had a drive: silent
    assert drive_backup.status(data) is None
    (tmp_path / "drive").mkdir()
    assert drive_backup.backup(data, tmp_path / "drive")[0]  # one good backup: from now on a missing drive counts
    ok, msg = drive_backup.backup(data, tmp_path / "drive", device=gone)
    assert not ok and "isn't plugged in" in msg
    assert "isn't plugged in" in drive_backup.status(data)["warning"]
    assert b"Backup drive: The backup drive isn" in client.get("/").data


def test_old_backup_is_stale(app, tmp_path):
    data = tmp_path / "data"
    (data / drive_backup.STATUS_FILE).write_text(json.dumps({"ok": True, "last_ok": "2026-12-01T03:30:00"}))
    assert drive_backup.status(data, today=date(2026, 12, 5))["warning"] is None
    assert "over a week" in drive_backup.status(data, today=date(2026, 12, 20))["warning"]


def test_manage_data_shows_the_last_backup(app, client, tmp_path):
    data = tmp_path / "data"
    (data / drive_backup.STATUS_FILE).write_text(json.dumps({"ok": True, "last_ok": date.today().isoformat() + "T03:30:00"}))
    page = client.get("/manage-data").data.decode()
    assert "Backup drive" in page and "(today)" in page
