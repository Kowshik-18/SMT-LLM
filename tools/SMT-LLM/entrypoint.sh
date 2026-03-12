#!/bin/bash
set -e

# Fix Docker socket permissions at container start
if [ -S /var/run/docker.sock ]; then
    if stat --version &>/dev/null; then
        # GNU stat (Linux)
        SOCK_GID=$(stat -c '%g' /var/run/docker.sock 2>/dev/null || echo "0")
    else
        # BSD stat (macOS container edge-case)
        SOCK_GID=$(stat -f '%g' /var/run/docker.sock 2>/dev/null || echo "0")
    fi

    USER_GROUPS=$(id -G $UNAME)
    if ! echo "$USER_GROUPS" | grep -q "\b$SOCK_GID\b"; then
        echo "Adding $UNAME to Docker socket group (GID: $SOCK_GID)"
        GROUP_NAME=$(getent group $SOCK_GID | cut -d: -f1 2>/dev/null || echo "dockerhost")
        if [ "$GROUP_NAME" = "dockerhost" ] || [ -z "$GROUP_NAME" ]; then
            groupadd -g $SOCK_GID dockerhost 2>/dev/null || true
            GROUP_NAME="dockerhost"
        fi
        usermod -aG $GROUP_NAME $UNAME 2>/dev/null || true
    fi
fi

exec gosu $UNAME "$@"
