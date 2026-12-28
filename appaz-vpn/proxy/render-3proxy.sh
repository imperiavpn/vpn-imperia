#!/bin/bash
set -euo pipefail
umask 077
secret=$(<"$CREDENTIALS_DIRECTORY/proxy-pass")
[[ $secret =~ ^[a-zA-Z0-9_!@%+=.,~-]{12,120}$ ]]
while IFS= read -r line || [[ -n $line ]]; do
    printf '%s\n' "${line/PROXY_PASSWORD/$secret}"
done </etc/3proxy/3proxy.cfg >/run/imperia-proxy/3proxy.cfg
