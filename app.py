#!/usr/bin/env python3
"""
app.py - entry point for the Pterodactyl Python egg.

The panel runs `python /home/container/app.py` and expects the process to stay
alive; if it exits, the panel marks the server crashed and restart-loops it.

This file does three things:
  1. binds the allocated port (if the egg gives you one) with a 200 endpoint,
  2. starts the tunnel from Create/remote-shell.sh, so the panel console shows
     either an `ssh ...` command or an sshx URL,
  3. hands the panel console an interactive bash, so the console is usable
     without waiting for the tunnel.

Startup variables understood here:
  MODE=tmate|sshx   forwarded to remote-shell.sh
  PANEL_SHELL=1|0   hand the console a bash (default 1)
"""
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = os.environ.get("SERVER_PORT") or os.environ.get("PORT") or ""


def log(msg):
    print(f"[app] {msg}", flush=True)


def serve_health():
    if not PORT:
        log("no SERVER_PORT/PORT allocated, skipping health endpoint")
        return

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    try:
        httpd = ThreadingHTTPServer(("0.0.0.0", int(PORT)), Handler)
    except OSError as exc:
        log(f"could not bind port {PORT}: {exc}")
        return
    log(f"health endpoint on 0.0.0.0:{PORT}")
    httpd.serve_forever()


def start_tunnel():
    script = os.path.join(ROOT, "Create", "remote-shell.sh")
    if not os.path.exists(script):
        log(f"{script} not found, skipping the tunnel")
        return None
    log("starting tunnel (Create/remote-shell.sh)")
    env = dict(os.environ)
    env["SERVE_HTTP"] = "0"   # app.py owns the allocated port
    env["SELF_PING"] = "0"    # nothing to ping on a panel
    try:
        return subprocess.Popen(
            ["bash", script], env=env, stdout=sys.stdout, stderr=sys.stderr
        )
    except OSError as exc:
        log(f"tunnel failed to start: {exc}")
        return None


def main():
    threading.Thread(target=serve_health, daemon=True).start()
    tunnel = start_tunnel()

    if os.environ.get("PANEL_SHELL", "1") != "1":
        if tunnel:
            tunnel.wait()
        return

    # The panel console is line-based, not a tty, so bash prints no prompt, but
    # it reads commands fine.
    rc = subprocess.call(["bash", "-i"])
    log(f"shell exited with {rc}")
    if tunnel:
        log("tunnel still up; idling so the panel does not crash-loop")
        while True:
            time.sleep(3600)
    log("idling so the panel does not crash-loop; restart to get a console back")
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
