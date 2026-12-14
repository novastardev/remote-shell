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
import errno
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
PASS_FILE = os.path.join(ROOT, ".ssh_password")


def resolve_password():
    """SSH_PASSWORD, else a password saved from a previous run, else a new one.

    Persisting it means a panel restart does not invalidate your known password.
    """
    env = os.environ.get("SSH_PASSWORD")
    if env:
        return env
    try:
        with open(PASS_FILE, encoding="utf-8") as fh:
            saved = fh.read().strip()
        if saved:
            return saved
    except OSError:
        pass
    generated = secrets.token_urlsafe(12)
    try:
        fd = os.open(PASS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(generated + "\n")
    except OSError:
        pass
    return generated


PASSWORD = resolve_password()
PORT = int(os.environ.get("SERVER_PORT") or os.environ.get("PORT") or 22)


def host_key():
    if os.path.exists(HOSTKEY_PATH):
        return paramiko.RSAKey(filename=HOSTKEY_PATH)
    key = paramiko.RSAKey.generate(2048)
    key.write_private_key_file(HOSTKEY_PATH)
    os.chmod(HOSTKEY_PATH, 0o600)
    return key


DEBUG = os.environ.get("SSH_DEBUG") == "1"


def dbg(*parts):
    if DEBUG:
        log("sftp: " + " ".join(str(p) for p in parts))


class SFTPHandle(paramiko.SFTPHandle):
    def stat(self):
        try:
            return paramiko.SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def write(self, offset, data):
        dbg("write", offset, "len", len(data))
        return super().write(offset, data)

    def chattr(self, attr):
        dbg("fsetstat flags", attr._flags, "size", getattr(attr, "st_size", None),
            "mode", getattr(attr, "st_mode", None))
        # OpenSSH scp sends fsetstat{size} *after* writing the data. paramiko's
        # set_file_attr implements FLAG_SIZE by reopening with "w+", which
        # truncates the file to zeros - so do it on the open fd instead.
        if attr._flags & paramiko.SFTPAttributes.FLAG_SIZE and self.writefile is not None:
            try:
                self.writefile.flush()
                os.ftruncate(self.writefile.fileno(), attr.st_size)
            except OSError as exc:
                return paramiko.SFTPServer.convert_errno(exc.errno)
            attr._flags &= ~paramiko.SFTPAttributes.FLAG_SIZE
        try:
            paramiko.SFTPServer.set_file_attr(self.filename, attr)
            return paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def close(self):
        dbg("close", self.filename)
        super().close()
        return paramiko.SFTP_OK


class SFTP(paramiko.SFTPServerInterface):
    """SFTP rooted at the server directory, so scp/sftp both work."""

    ROOT = os.environ.get("HOME") or ROOT

    def _real(self, path):
        virtual = self.canonicalize(path)
        real = os.path.normpath(os.path.join(self.ROOT, virtual.lstrip("/")))
        if real != self.ROOT and not real.startswith(self.ROOT + os.sep):
            raise PermissionError(errno.EACCES, "outside the served root")
        return real

    def list_folder(self, path):
        try:
            real = self._real(path)
            out = []
            for name in sorted(os.listdir(real)):
                attr = paramiko.SFTPAttributes.from_stat(os.stat(os.path.join(real, name)))
                attr.filename = name
                out.append(attr)
            return out
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(os.stat(self._real(path)))
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def lstat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(os.lstat(self._real(path)))
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def open(self, path, flags, attr):
        dbg("open", path, "flags", flags, "mode", getattr(attr, "st_mode", None))
        try:
            real = self._real(path)
            mode = getattr(attr, "st_mode", None) or 0o666
            fd = os.open(real, flags, mode)
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)
        if flags & os.O_WRONLY:
            fstr = "wb"
        elif flags & os.O_RDWR:
            fstr = "r+b"
        else:
            fstr = "rb"
        try:
            f = os.fdopen(fd, fstr)
        except OSError as exc:
            os.close(fd)
            return paramiko.SFTPServer.convert_errno(exc.errno)
        handle = SFTPHandle(flags)
        handle.filename = real
        handle.readfile = f
        handle.writefile = f
        return handle

    def remove(self, path):
        try:
            os.remove(self._real(path))
            return paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def rename(self, oldpath, newpath):
        return self.posix_rename(oldpath, newpath)

    def posix_rename(self, oldpath, newpath):
        try:
            os.rename(self._real(oldpath), self._real(newpath))
            return paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def mkdir(self, path, attr):
        try:
            os.mkdir(self._real(path), getattr(attr, "st_mode", None) or 0o777)
            return paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def rmdir(self, path):
        try:
            os.rmdir(self._real(path))
            return paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def chattr(self, path, attr):
        real = self._real(path)
        if attr._flags & paramiko.SFTPAttributes.FLAG_SIZE:
            try:
                os.truncate(real, attr.st_size)
            except OSError as exc:
                return paramiko.SFTPServer.convert_errno(exc.errno)
            attr._flags &= ~paramiko.SFTPAttributes.FLAG_SIZE
        try:
            paramiko.SFTPServer.set_file_attr(real, attr)
            return paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def readlink(self, path):
        try:
            return os.readlink(self._real(path))
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def symlink(self, target_path, path):
        try:
            os.symlink(target_path, self._real(path))
            return paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)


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
    """Stream stdin/stdout/stderr between the channel and the command."""
    try:
        proc = subprocess.Popen(cmd, shell=True, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                bufsize=0, cwd=SFTP.ROOT)
    except Exception as exc:  # noqa: BLE001
        channel.send_stderr(f"{exc}\n".encode())
        channel.send_exit_status(1)
        channel.close()
        return
    out_fd, err_fd = proc.stdout.fileno(), proc.stderr.fileno()
    live = {out_fd, err_fd}
    stdin_fd = proc.stdin.fileno()
    try:
        while live:
            readable, _, _ = select.select([channel, *live], [], [], 0.5)
            if channel in readable:
                data = channel.recv(4096)
                if data:
                    try:
                        os.write(stdin_fd, data)
                    except OSError:
                        pass
                else:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            for fd in list(live):
                if fd not in readable:
                    continue
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    live.discard(fd)
                elif fd == out_fd:
                    channel.send(chunk)
                else:
                    channel.send_stderr(chunk)
            if proc.poll() is not None and not readable:
                break
        proc.wait()
        channel.send_exit_status(proc.returncode)
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            channel.close()
        except Exception:  # noqa: BLE001
            pass


def run_shell(channel):
    """Bridge the SSH channel to a real pty running bash."""
    env = dict(os.environ)
    env.setdefault("TERM", "xterm-256color")
    pid, fd = pty.fork()
    if pid == 0:  # child
        try:
            os.chdir(SFTP.ROOT)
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
        transport.set_subsystem_handler("sftp", paramiko.SFTPServer, SFTP)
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
