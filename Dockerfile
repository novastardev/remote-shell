FROM alpine:3.20

# bash/curl/tar/xz for the script itself, openssh-client because tmate sessions
# are plain ssh, python3 for the HTTP health endpoint (busybox nc alone can't
# hold the port open for more than one connection).
RUN apk add --no-cache bash curl tar xz openssh-client python3 busybox-extras

COPY remote-shell.sh /usr/local/bin/remote-shell
RUN chmod +x /usr/local/bin/remote-shell

# Render/Railway/Koyeb inject $PORT; the script serves a 200 there so the
# platform considers the deploy healthy.
CMD ["remote-shell"]
