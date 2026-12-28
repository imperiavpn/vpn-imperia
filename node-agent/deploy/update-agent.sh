#!/usr/bin/env bash
# The same signature is required over HTTPS and on a relay from the exit.
set -euo pipefail
umask 077
file=$(mktemp)
trap 'rm -f -- "$file"' EXIT
if [[ $1 == --stdin ]]; then
    head -c 3000001 >"$file"
else
    [[ "$1" == https://* && "$1" == "$(cat /etc/imperia/release-origin)" ]] || exit 2
    curl -fsS --proto '=https' --max-filesize 3000000 --max-time 25 "$1/release.bin" -o "$file"
fi
exec 8>/run/imperia-release.lock
flock -w 10 8
python3 -I -B /opt/vpn-imperia/deploy/release.py install "$file" /etc/imperia/release.pub
