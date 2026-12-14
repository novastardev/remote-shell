#!/usr/bin/env python3
"""
sshd.py - a small SSH server for hosts that give you a public port but no sshd.

Built for Pterodactyl-style containers: no root, no openssh-server, but a mapped
inbound port and Python with pip. Uses paramiko (pure-python, wheels only).

Auth: password only. Generated at startup and printed to the console unless
SSH_PASSWORD is set, so the panel console is where you read your credentials.

Env:
  SERVER_PORT / PORT   port to listen on (Pterodactyl sets SERVER_PORT)
  SSH_USER             login name (default: container)
  SSH_PASSWORD         login password (default: random, printed at startup)
"""
import os
import pty
import select
import socket
import subprocess
import sys
import threading
import time
import secrets

ROOT = os.path.dirname(os.path.abspath(__file__))
LOCAL = os.path.join(ROOT, ".local")
HOSTKEY_PATH = os.path.join(ROOT, ".ssh_host_key")


def log(msg):
    print(f"[sshd] {msg}", flush=True)


def ensure_paramiko():
    """Import paramiko, installing it into .local/site-packages on first run.

    --target is used rather than --prefix because Debian patches pip to nest
    --prefix output (e.g. .local/local/lib/.../dist-packages), which differs
    between images.
    """
    site = os.path.join(LOCAL, "site-packages")
    if os.path.isdir(site) and site not in sys.path:
        sys.path.append(site)
    try:
        import paramiko  # noqa: F401
        return paramiko
    except ImportError:
        pass
    log("paramiko missing, installing into .local/site-packages (first run only)")
    rc = subprocess.call([sys.executable, "-m", "pip", "install", "-q",
                          "--disable-pip-version-check", "--no-warn-script-location",
                          "--target", site, "paramiko"])
    if rc != 0:
        log("pip install failed; cannot continue")
        sys.exit(1)
    if site not in sys.path:
        sys.path.append(site)
    import paramiko
    return paramiko


paramiko = ensure_paramiko()

USER = os.environ.get("SSH_USER") or "container"
PASSWORD = os.environ.get("SSH_PASSWORD") or secrets.token_urlsafe(12)
PORT = int(os.environ.get("SERVER_PORT") or os.environ.get("PORT") or 22)


def host_key():
    if os.path.exists(HOSTKEY_PATH):
        return paramiko.RSAKey(filename=HOSTKEY_PATH)
    key = paramiko.RSAKey.generate(2048)
    key.write_private_key_file(HOSTKEY_PATH)
    os.chmod(HOSTKEY_PATH, 0o600)
    return key


class Server(paramiko.ServerInterface):
    def __init__(self):
        self.done = threading.Event()

    def check_auth_password(self, username, password):
        ok = username == USER and secrets.compare_digest(password, PASSWORD)
        return paramiko.AUTH_SUCCESSFUL if ok else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, channel, term, width, height,
                                 pixelwidth, pixelheight, modes):
        channel._term_size = (width, height)
        return True

    def check_channel_shell_request(self, channel):
        threading.Thread(target=run_shell, args=(channel,), daemon=True).start()
        return True

    def check_channel_exec_request(self, channel, command):
        cmd = command.decode() if isinstance(command, bytes) else command
        threading.Thread(target=run_exec, args=(channel, cmd), daemon=True).start()
        return True


def run_exec(channel, cmd):
    try:
        proc = subprocess.run(cmd, shell=True, capture_output=True)
        if proc.stdout:
            channel.send(proc.stdout)
        if proc.stderr:
            channel.send_stderr(proc.stderr)
        channel.send_exit_status(proc.returncode)
    except Exception as exc:  # noqa: BLE001
        channel.send_stderr(f"{exc}\n".encode())
    finally:
        channel.close()


def run_shell(channel):
    """Bridge the SSH channel to a real pty running bash."""
    env = dict(os.environ)
    env.setdefault("TERM", "xterm-256color")
    pid, fd = pty.fork()
    if pid == 0:  # child
        try:
            os.execvpe("bash", ["bash", "-i"], env)
        finally:
            os._exit(1)
    width, height = getattr(channel, "_term_size", (80, 24))
    try:
        import fcntl
        import struct
        import termios
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
    except Exception:  # noqa: BLE001
        pass
    try:
        while True:
            readable, _, _ = select.select([channel, fd], [], [], 1.0)
            if channel in readable:
                data = channel.recv(4096)
                if not data:
                    break
                os.write(fd, data)
            if fd in readable:
                try:
                    out = os.read(fd, 4096)
                except OSError:
                    break
                if not out:
                    break
                channel.send(out)
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.kill(pid, 9)
        except OSError:
            pass
        try:
            channel.close()
        except Exception:  # noqa: BLE001
            pass


def handle(client, key):
    transport = paramiko.Transport(client)
    try:
        transport.add_server_key(key)
        server = Server()
        transport.start_server(server=server)
        channel = transport.accept(30)
        if channel is None:
            return
        while transport.is_active():
            time.sleep(1)
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            transport.close()
        except Exception:  # noqa: BLE001
            pass


def main():
    key = host_key()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", PORT))
    sock.listen(32)
    log(f"listening on 0.0.0.0:{PORT}")
    log(f"user:     {USER}")
    log(f"password: {PASSWORD}")
    log(f"connect:  ssh -p {PORT} {USER}@<host>")
    while True:
        client, _addr = sock.accept()
        threading.Thread(target=handle, args=(client, key), daemon=True).start()


if __name__ == "__main__":
    main()
