#!/usr/bin/env python3
"""One-time setup page for a BalancePoint Pi made without secrets (README: "A Raspberry Pi for someone else").

When the card has no Tailscale auth key, pi/setup.sh runs this (as the balancepoint-setup-page service, as
root) instead of starting the app. It answers on the home network at http://<hostname>.local, port 80, and
lets the owner:
  1. sign in to their own Tailscale account (the login link and a QR code), so no key is ever handed over;
  2. optionally join Wi-Fi, so the Ethernet cable can come out.
Once Tailscale is connected it shows "done" for a few minutes, then turns itself off for good and starts the
app in its place, which answers only over Tailscale. Standard library only; the Wi-Fi password goes straight
to NetworkManager and is never written anywhere by this script.

  setup_page.py [--port 80] [--hostname budget]
"""
import argparse
import html
import ipaddress
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

DONE_GRACE = 180  # seconds the "done" page stays up after Tailscale connects
state = {"login": None, "url": None, "wifi": "", "done_at": None}


def run(cmd, timeout=30, **kw):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))


def tailscale_status():
    """(backend state, login URL or None)."""
    r = run(["tailscale", "status", "--json"], timeout=10)
    try:
        s = json.loads(r.stdout or "{}")
    except ValueError:
        return "Unknown", None
    return s.get("BackendState") or "Unknown", s.get("AuthURL") or None


def start_login(hostname):
    """Start `tailscale up` once. It waits for the sign-in and prints the login link (also in its status)."""
    if state["login"] is None or state["login"].poll() is not None:
        proc = subprocess.Popen(["tailscale", "up", f"--hostname={hostname}"], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        state["login"] = proc

        def read():
            for line in proc.stdout:
                for word in line.split():
                    if word.startswith("https://login.tailscale.com/"):
                        state["url"] = word
        threading.Thread(target=read, daemon=True).start()


def qr_svg(text):
    r = run(["qrencode", "-t", "SVG", "-m", "2", "-o", "-", text], timeout=10)
    return r.stdout if r.returncode == 0 and r.stdout.lstrip().startswith(("<?xml", "<svg")) else ""


def wifi_networks():
    run(["rfkill", "unblock", "wifi"], timeout=10)  # off until a country is set; setup.sh sets one
    r = run(["nmcli", "-t", "-f", "SSID", "device", "wifi", "list", "--rescan", "auto"], timeout=20)
    names = []
    for line in r.stdout.splitlines():
        name = line.replace("\\:", ":").strip()
        if name and name not in names:
            names.append(name)
    return names


def join_wifi(ssid, password):
    cmd = ["nmcli", "device", "wifi", "connect", ssid] + (["password", password] if password else [])
    r = run(cmd, timeout=60)
    if r.returncode == 0:
        return f"Joined “{ssid}”. The Ethernet cable can come out whenever you like."
    return f"Couldn't join “{ssid}”: check the name and password and try again."


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">{refresh}<title>BalancePoint setup</title>
<style>
:root{{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--ink:#1b1f24;--muted:#5b6470;--line:#d9dde3;--accent:#1f6feb;--ok:#1a7f37}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0f1216;--card:#171b21;--ink:#e6e9ee;--muted:#9aa4b2;--line:#2a3039;--accent:#4c8dff;--ok:#3fb950}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,sans-serif}}
main{{max-width:34rem;margin:0 auto;padding:24px 16px 48px}}
h1{{font-size:1.5rem;margin:0 0 4px}} h2{{font-size:1.1rem;margin:0 0 8px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin:16px 0}}
.muted{{color:var(--muted)}} .ok{{color:var(--ok);font-weight:600}}
a.btn,button{{display:inline-block;background:var(--accent);color:#fff;border:0;border-radius:8px;padding:10px 16px;
font:inherit;font-weight:600;text-decoration:none;cursor:pointer}}
input,select{{font:inherit;width:100%;box-sizing:border-box;padding:8px;border:1px solid var(--line);border-radius:8px;
background:var(--bg);color:var(--ink);margin:4px 0 12px}}
.qr svg{{width:200px;height:200px;background:#fff;border-radius:8px}} .note{{font-size:.9rem}}
</style></head><body><main>
<h1>BalancePoint setup</h1>
<p class="muted">This page is only here until your budget box is connected to your own Tailscale account.</p>
{body}
</main></body></html>"""


def page_body(hostname):
    backend, url = tailscale_status()
    url = url or state["url"]
    if backend == "Running":
        return (f'<div class="card"><h2 class="ok">Tailscale is connected.</h2>'
                f'<p>This setup page turns itself off in a few minutes. Next:</p><ol>'
                f'<li>Install the Tailscale app on your phone and sign in to the <b>same</b> account.</li>'
                f'<li>Open <b>http://{html.escape(hostname)}</b> on the phone (add it to the home screen).</li>'
                f'<li>Connect your bank on <b>Bank sync</b> with your own SimpleFIN setup token.</li>'
                f'<li>So it never drops off: in Tailscale\'s admin page (login.tailscale.com), Machines, '
                f'<b>{html.escape(hostname)}</b>, the ⋯ menu, <b>Disable key expiry</b>.</li></ol></div>'), False
    if url:
        safe = html.escape(url, quote=True)
        qr = qr_svg(url)
        step1 = (f'<p>Sign in with your own Tailscale account (make a free one if you need to). '
                 f'This adds the budget box to your private network.</p>'
                 f'<p><a class="btn" href="{safe}" target="_blank" rel="noopener">Sign in to Tailscale</a></p>'
                 + (f'<p class="muted note">Or scan this with your phone:</p><div class="qr">{qr}</div>' if qr else '')
                 + '<p class="muted note">After signing in, come back here; this page updates by itself.</p>')
    else:
        step1 = '<p class="muted">Getting a sign-in link from Tailscale… this page updates by itself.</p>'
    nets = wifi_networks()
    options = "".join(f'<option>{html.escape(n)}</option>' for n in nets)
    ssid_field = (f'<select name="ssid">{options}</select>' if nets
                  else '<input name="ssid" autocomplete="off" placeholder="Wi-Fi name, exactly">')
    msg = f'<p class="ok">{html.escape(state["wifi"])}</p>' if state["wifi"] else ""
    step2 = (f'<div class="card"><h2>2. Wi-Fi (optional)</h2>{msg}'
             f'<p class="muted note">Skip this to keep using the Ethernet cable. The password goes only to the box.</p>'
             f'<form method="post" action="/wifi"><label>Network{ssid_field}</label>'
             f'<label>Password<input name="password" type="password" autocomplete="off"></label>'
             f'<button type="submit">Join Wi-Fi</button></form></div>')
    return f'<div class="card"><h2>1. Tailscale</h2>{step1}</div>{step2}', True


def make_handler(hostname):
    class Handler(BaseHTTPRequestHandler):
        server_version = "BalancePointSetup"

        def log_message(self, *args):  # nothing about visitors in the journal
            pass

        def local_only(self):
            ip = ipaddress.ip_address(self.client_address[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local:
                return True
            self.send_error(403)
            return False

        def send_page(self):
            body, waiting = page_body(hostname)
            out = PAGE.format(refresh='<meta http-equiv="refresh" content="10">' if waiting else "",
                              body=body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self):
            if self.local_only():
                self.send_page()

        def do_POST(self):
            if not self.local_only():
                return
            origin = self.headers.get("Origin")
            if self.path != "/wifi" or (origin and origin.split("//", 1)[-1] != self.headers.get("Host", "")):
                self.send_error(403)  # only this page's own form, never another site's
                return
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
            form = parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
            ssid = (form.get("ssid") or [""])[0].strip()
            if ssid:
                state["wifi"] = join_wifi(ssid, (form.get("password") or [""])[0])
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

    return Handler


def watch(server, hostname, handover):
    """Keep a login going until Tailscale connects; then, after the grace period, hand port 80 to the app."""
    while True:
        backend, _ = tailscale_status()
        if backend == "Running":
            state["done_at"] = state["done_at"] or time.time()
            if time.time() - state["done_at"] >= DONE_GRACE:
                server.shutdown()
                if handover:
                    run(["systemctl", "disable", "balancepoint-setup-page.service"])
                    run(["systemctl", "enable", "--now", "balancepoint.service"])
                return
        elif backend in ("NeedsLogin", "Stopped", "NoState"):
            start_login(hostname)
        time.sleep(3)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=80)
    p.add_argument("--hostname", default="budget")
    p.add_argument("--no-handover", action="store_true", help="for testing: don't touch systemd when done")
    a = p.parse_args()
    server = ThreadingHTTPServer(("", a.port), make_handler(a.hostname))
    threading.Thread(target=watch, args=(server, a.hostname, not a.no_handover), daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
