#!/usr/bin/env bash
set -euo pipefail

if [ -d /root/.ssh-host ]; then
    mkdir -p /root/.ssh
    cp -a /root/.ssh-host/. /root/.ssh/
    chown -R root:root /root/.ssh
    chmod 700 /root/.ssh
    find /root/.ssh -type d -exec chmod 700 {} +
    find /root/.ssh -type f -exec chmod 600 {} +
    find /root/.ssh -type f -name '*.pub' -exec chmod 644 {} +
fi

exec "$@"
