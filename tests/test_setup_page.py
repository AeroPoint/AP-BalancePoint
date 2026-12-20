"""pi/setup_page.py: the one-time Tailscale sign-in and Wi-Fi page on a Pi made without secrets."""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("setup_page", Path(__file__).parent.parent / "pi" / "setup_page.py")
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)


@pytest.fixture
def fake(monkeypatch):
    calls, status = [], {"BackendState": "NeedsLogin", "AuthURL": "https://login.tailscale.com/a/x<y"}

    def run(cmd, timeout=30, **kw):
        calls.append(cmd)
        out = ""
        if cmd[:2] == ["tailscale", "status"]:
            out = json.dumps(status)
        elif cmd[0] == "nmcli" and "list" in cmd:
            out = "Home\\:Net\n\nHome\\:Net\nOther\n"
        elif cmd[0] == "qrencode":
            out = "<svg></svg>"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(sp, "run", run)
    monkeypatch.setitem(sp.state, "wifi", "")
    monkeypatch.setitem(sp.state, "url", None)
    return calls, status


def test_waiting_page_offers_the_login_link_escaped_and_wifi(fake):
    body, waiting = sp.page_body("budget")
    assert waiting
    assert 'href="https://login.tailscale.com/a/x&lt;y"' in body
    assert "<option>Home:Net</option><option>Other</option>" in body
    assert "<svg>" in body


def test_connected_page_says_what_next_and_stops_refreshing(fake):
    fake[1]["BackendState"] = "Running"
    body, waiting = sp.page_body("budget")
    assert not waiting
    assert "http://budget" in body and "Disable key expiry" in body


def test_join_wifi_passes_the_password_as_one_argument(fake):
    calls, _ = fake
    assert sp.join_wifi("Home Net", "p ss;rm").startswith("Joined")
    assert calls[-1] == ["nmcli", "device", "wifi", "connect", "Home Net", "password", "p ss;rm"]
