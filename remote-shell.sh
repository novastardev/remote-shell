#!/usr/bin/env bash
# remote-shell.sh - get a shell on a container you control (Render, Railway,
# Fly, Koyeb, any Docker host) with no inbound ports, no root, no sshd.
#
#   MODE=tmate ./remote-shell.sh     # ssh client  (best for real ssh access)
#   MODE=sshx  ./remote-shell.sh     # browser terminal (works behind anything)
#
# On a PaaS the platform expects you to listen on $PORT, so by default this also
# runs a tiny HTTP health endpoint there. Without it Render/Koyeb mark the
# deploy as failed and kill it before your tunnel is usable.
set -euo pipefail

MODE="${MODE:-tmate}"
PORT="${PORT:-${SERVER_PORT:-}}"        # set by Render/Railway/Koyeb/Fly/Pterodactyl
BIN_DIR="${BIN_DIR:-$HOME/.local/bin}"
TMATE_SESSION="${TMATE_SESSION:-shell}"
SERVE_HTTP="${SERVE_HTTP:-auto}"       # auto | 1 | 0
SELF_PING="${SELF_PING:-1}"            # keep free tiers from spinning down
RESTART_DELAY="${RESTART_DELAY:-5}"
TMATE_WAIT="${TMATE_WAIT:-90}"         # seconds to wait for the tmate relay

log()  { printf '[remote-shell] %s\n' "$*" >&2; }
die()  { printf '[remote-shell] error: %s\n' "$*" >&2; exit 1; }
fail() { printf '[remote-shell] error: %s\n' "$*" >&2; return 1; }

usage() {
  cat <<'EOF'
usage: remote-shell.sh [--check] [--help]

env:
  MODE=tmate|sshx     tunnel backend (default: tmate)
  PORT=<port>         port to serve a health endpoint on (auto-detected on PaaS)
  SERVE_HTTP=auto|1|0 serve the health endpoint (default: auto = only if PORT set)
  SELF_PING=1|0       curl your own public URL to avoid idle spin-down
  SELF_PING_URL=<u>   override the self-ping target (default: $RENDER_EXTERNAL_URL)
  TMATE_SESSION=<n>   tmate session name (default: shell)
  BIN_DIR=<dir>       where downloaded binaries go (default: ~/.local/bin)

--check   download/prepare the backend and print versions, then exit
EOF
}

arch() {
  case "$(uname -m)" in
    x86_64|amd64)  echo amd64 ;;
    aarch64|arm64) echo arm64 ;;
    armv7l|armv6l) echo armhf ;;
    i386|i686)     echo i386  ;;
    *) die "unsupported architecture: $(uname -m)" ;;
  esac
}

fetch() { # fetch <url> <dest>
  local url="$1" dest="$2"
  mkdir -p "$(dirname "$dest")"
  log "downloading $(basename "$url")"
  curl -fsSL --retry 3 --retry-delay 2 --connect-timeout 20 -o "$dest.part" "$url" \
    || die "download failed: $url"
  mv "$dest.part" "$dest"
}

extract_xz() { # extract_xz <archive> <destdir>
  local arc="$1" dest="$2"
  if command -v xz >/dev/null 2>&1 && tar -xJf "$arc" -C "$dest"; then
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    log "xz unavailable, extracting with python3 (built-in lzma)"
    python3 - "$arc" "$dest" <<'PY'
import sys, tarfile
kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
with tarfile.open(sys.argv[1], "r:xz") as t:
    t.extractall(sys.argv[2], **kw)
PY
    return $?
  fi
  fail "cannot unpack $(basename "$arc"): neither xz nor python3 is available"
}

runs() { # runs <path> - true if the binary actually executes (catches noexec mounts)
  local out
  out="$("$1" -V 2>&1)" || true
  [[ "$out" == *tmate* ]]
}

install_tmate() {
  local bin="$BIN_DIR/tmate"
  if [[ -x "$bin" ]] && runs "$bin"; then echo "$bin"; return; fi
  local a ver=2.4.0 tmp src
  a="$(arch)"
  tmp="$(mktemp -d)"
  fetch "https://github.com/tmate-io/tmate/releases/download/${ver}/tmate-${ver}-static-linux-${a}.tar.xz" "$tmp/t.tar.xz" \
    || { rm -rf "$tmp"; return 1; }
  extract_xz "$tmp/t.tar.xz" "$tmp" || { rm -rf "$tmp"; return 1; }
  src="$(find "$tmp" -type f -name tmate -print -quit)"
  [[ -n "$src" ]] || { rm -rf "$tmp"; fail "tmate binary missing from archive"; }
  # Some panels mount the server dir noexec; fall back to /tmp before giving up.
  local target
  for target in "$BIN_DIR/tmate" "${TMPDIR:-/tmp}/remote-shell-bin/tmate"; do
    mkdir -p "$(dirname "$target")"
    install -m 0755 "$src" "$target" 2>/dev/null || continue
    if runs "$target"; then echo "$target"; rm -rf "$tmp"; return 0; fi
  done
  rm -rf "$tmp"
  fail "tmate downloaded but will not execute (noexec mount?) - try MODE=sshx"
}

# sshx publishes no GitHub release assets, so the only supported install is its
# own installer script (https://sshx.io/get). It drops the binary somewhere in
# PATH; find it afterwards.
install_sshx() {
  local bin="$BIN_DIR/sshx"
  if [[ -x "$bin" ]]; then echo "$bin"; return; fi
  if command -v sshx >/dev/null 2>&1; then command -v sshx; return; fi
  mkdir -p "$BIN_DIR"
  log "installing sshx via https://sshx.io/get"
  curl -fsSL --retry 3 --connect-timeout 20 https://sshx.io/get | sh >&2 \
    || fail "sshx installer failed (needs https://sshx.io reachable)"
  for c in "$BIN_DIR/sshx" "$HOME/.sshx/bin/sshx" "$HOME/.local/bin/sshx" /usr/local/bin/sshx; do
    if [[ -x "$c" ]]; then echo "$c"; return; fi
  done
  local found
  found="$(command -v sshx || true)"
  [[ -n "$found" ]] && { echo "$found"; return; }
  fail "sshx installed but not found; re-run with BIN_DIR pointing at it, or use MODE=tmate"
}

# --- health endpoint -------------------------------------------------------
# Some platforms (Render free) refuse to route to a service that never binds
# the port, and kill it. A 200 on every path is enough.
serve_http() {
  [[ -n "$PORT" ]] || { log "no PORT set, skipping HTTP health server"; return; }
  case "$SERVE_HTTP" in
    0) log "SERVE_HTTP=0, skipping health server"; return ;;
    auto|1) : ;;
    *) die "SERVE_HTTP must be auto, 1 or 0" ;;
  esac
  log "health endpoint on 0.0.0.0:$PORT"
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$PORT" <<'PY' &
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def _ok(self):
        body = b"ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    do_GET = do_HEAD = do_POST = _ok
    def log_message(self, *a):
        pass

ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), H).serve_forever()
PY
  else
    # No python3: busybox nc serves one connection at a time and rebinds after
    # each one, so it's best-effort - health checks that retry will pass.
    log "python3 missing, using the nc health server (best effort)"
    ( while :; do
        { printf 'HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\nok\n'
          sleep 5; } | nc -l -p "$PORT" >/dev/null 2>&1 || sleep 1
      done ) &
  fi
}

keep_warm() {
  local url="${SELF_PING_URL:-${RENDER_EXTERNAL_URL:-}}"
  [[ "$SELF_PING" == 1 && -n "$url" ]] || return 0
  log "self-pinging $url every 5m to avoid idle spin-down"
  ( while :; do sleep 300; curl -fsS -o /dev/null --max-time 20 "$url" || true; done ) &
}

# --- backends --------------------------------------------------------------
run_tmate() {
  local bin sock errlog
  bin="$(install_tmate)" || return 1
  sock="${TMPDIR:-/tmp}/tmate.sock"
  errlog="${TMPDIR:-/tmp}/tmate.err"
  rm -f "$sock"
  log "starting tmate session '$TMATE_SESSION'"
  "$bin" -S "$sock" new-session -d -s "$TMATE_SESSION" 2>"$errlog" || {
    log "tmate could not start:"; sed 's/^/    /' "$errlog" >&2; return 1
  }
  # `wait tmate-ready` blocks indefinitely if the relay is unreachable, so cap it.
  if ! timeout "$TMATE_WAIT" "$bin" -S "$sock" wait tmate-ready 2>"$errlog"; then
    log "tmate relay handshake failed after ${TMATE_WAIT}s:"
    sed 's/^/    /' "$errlog" >&2 || true
    log "check egress: outbound 443 to tmate.io must be allowed"
    return 1
  fi
  local ssh_cmd web_url
  ssh_cmd="$("$bin" -S "$sock" display -p '#{tmate_ssh}' 2>/dev/null || true)"
  web_url="$("$bin" -S "$sock" display -p '#{tmate_web}' 2>/dev/null || true)"
  {
    echo
    echo "=============================================================="
    echo "  ssh access ready"
    echo
    [[ -n "$ssh_cmd" ]] && echo "  ssh:  $ssh_cmd"
    [[ -n "$web_url" ]] && echo "  web:  $web_url"
    echo
    echo "  add -t for a tty:  ${ssh_cmd} -t"
    echo "=============================================================="
    echo
  } >&2
  # keep the process group alive; the session lives in the tmate server
  while "$bin" -S "$sock" has-session -t "$TMATE_SESSION" 2>/dev/null; do sleep 30; done
  log "tmate session ended"
  return 1
}

run_sshx() {
  local bin
  bin="$(install_sshx)" || return 1
  log "starting sshx"
  "$bin" -q 2>&1 | while IFS= read -r line; do
    if [[ "$line" == *https://* ]]; then
      {
        echo
        echo "=============================================================="
        echo "  browser terminal ready:"
        echo "  $line"
        echo "=============================================================="
        echo
      } >&2
    else
      printf '[sshx] %s\n' "$line" >&2
    fi
  done
}

supervise() { # supervise <fn>
  local fn="$1"
  while :; do
    "$fn" || log "$fn exited ($?), restarting in ${RESTART_DELAY}s"
    sleep "$RESTART_DELAY"
  done
}

# --- main ------------------------------------------------------------------
case "${1:-}" in
  -h|--help) usage; exit 0 ;;
  --check)
    case "$MODE" in
      tmate) p="$(install_tmate)" || die "tmate unavailable" ;;
      sshx)  p="$(install_sshx)"  || die "sshx unavailable" ;;
      *) die "MODE must be tmate or sshx" ;;
    esac
    log "backend: $p"
    { "$p" --version 2>&1 || "$p" -V 2>&1 || true; } | head -n2
    exit 0 ;;
  "") : ;;
  *) die "unknown argument: $1 (try --help)" ;;
esac

case "$MODE" in
  tmate|sshx) : ;;
  *) die "MODE must be tmate or sshx (got: $MODE)" ;;
esac

mkdir -p "$BIN_DIR"
export PATH="$BIN_DIR:$PATH"
log "mode=$MODE port=${PORT:-none} arch=$(uname -m)"

serve_http
keep_warm

if [[ "$MODE" == tmate ]]; then
  supervise run_tmate
else
  supervise run_sshx
fi
