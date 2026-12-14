# remote-shell

Gets you an interactive shell on a container you control (Render, Railway, Koyeb,
any Docker host) with **no inbound ports, no root, no sshd**.

PaaS platforms don't expose SSH and their containers usually have no `sshd` and
no privileged access, so the trick is the reverse: the container dials **out** to
a relay and the relay hands you the connection.

## Two backends

| MODE | you get | needs |
|---|---|---|
| `tmate` (default) | a real `ssh` command, works in any terminal, scp-able | outbound 443 to `tmate.io` |
| `sshx` | a URL you open in a browser, zero client setup, shareable | outbound 443 to `sshx.io` |

## Render, in 3 steps

1. Put this folder in a repo (the `Dockerfile` and `render.yaml` are already here).
2. Render → **New → Web Service** → your repo → Runtime **Docker**.
3. Deploy, then open **Logs**. You'll see either

   ```
   ssh:  ssh abc123@lon1.tmate.io
   ```
   or
   ```
   browser terminal ready: https://sshx.io/s/xxxxxxxx#yyyy
   ```

Then just run the printed command from your laptop.

**Why the script also serves HTTP:** Render (and Koyeb, Railway) kills a service
that never binds `$PORT`, usually before the tunnel is even up. So the script
runs a tiny `200 OK` endpoint on `$PORT` alongside the tunnel. That's also why
the health URL works as a normal web service.

**Why `SELF_PING`:** Render's free web services spin down after ~15 min without
traffic, which would kill your shell. With `SELF_PING=1` the script curls its own
`RENDER_EXTERNAL_URL` every 5 minutes to stay warm.

## Other platforms

Same repo, same script — only the "how do I deploy it" part changes.

| platform | how | notes |
|---|---|---|
| **Render** | Docker runtime, or the included `render.yaml` | free tier spins down; `SELF_PING` handles it |
| **Railway** | New Project → Deploy from repo | auto-detects the `Dockerfile` |
| **Koyeb** | Create Service → Docker | auto-detects; health check path `/` |
| **Heroku** | default stack + the included `Procfile` | stack already has bash, curl, python3 |
| **Any Docker host** | `docker run -d -e MODE=tmate -e PORT=8080 -p 8080:8080 remote-shell` | works on a VPS, NAS, k8s pod |
| **GitHub Actions / CI** | `./remote-shell.sh` as a step | gets you a shell inside a failing CI job |
| **Fly.io** | don't use this — `fly ssh console` is native | Fly gives real VMs |

Everything that matters is the same everywhere: bind `$PORT` or the platform
kills the service, and the container must be able to dial out on 443.

## Local test / any Docker host

```bash
MODE=tmate ./remote-shell.sh          # prints the ssh command
MODE=sshx  ./remote-shell.sh          # prints the browser URL
./remote-shell.sh --check             # just install the binary and print version
```

Useful env vars: `PORT`, `SERVE_HTTP=0` (skip the HTTP endpoint on a background
worker), `SELF_PING=0`, `TMATE_WAIT=90`, `BIN_DIR`.

## Read this before you use it

- **Anyone with the URL gets a shell.** tmate/sshx links are bearer tokens. Don't
  paste them in chat, and don't run this on a container holding production
  secrets — treat the whole filesystem as exposed.
- **Only on infrastructure you're allowed to use.** This is a normal debugging
  tool (it's what tmate and sshx exist for), but using it to keep a free tier
  alive for mining, proxying or similar will get the account banned — that's
  what free-tier resource rules are about.
- **Nothing survives.** PaaS containers are ephemeral; a redeploy or restart ends
  the session. No persistent disk unless you add one.
- **Platforms that don't need this:** Fly.io gives real VMs — use `fly ssh
  console`. This script is for the ones that don't (Render, Railway, Koyeb).

## Self-hosting the relay

Both backends can point at a relay you run, so no third party sees the session:

- tmate: build [tmate-ssh-server](https://github.com/tmate-io/tmate-ssh-server)
  on a VPS, then `tmate -S /tmp/t.sock new-session -d -s shell -f ~/.tmate.conf`
  with `set -g tmate-server-host "your.vps"` in the conf.
- sshx: `sshx-server` from the same repo, then `sshx --server https://your.host`.
