#!/usr/bin/env bash
# Run as root on the dedicated VPN Imperia backend with an approved local source tree.
set -euo pipefail
umask 077
cd /srv/imperia-admin
signer=/root/imperia-admin/release.pem
identity=/etc/imperia-ssh/identity
test -s "$identity.pub" && test -s "$signer"
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
function bundle() {
  local where="$1" source="$2" master="$3" identity="$4" signer="$5"
  install -d -m755 "$where"
  /srv/imperia-admin/venv/bin/python -I -B "$source/deploy/release.py" build "$where/release.bin" "$signer"
  python3 - "$where" "$source" "$master" "$identity" "$signer" <<'PY'
from pathlib import Path
import sys,json,hashlib,subprocess
_,where,source,master,identity,signer=sys.argv
where=Path(where)
pub=subprocess.check_output(['openssl','pkey','-in',signer,'-pubout']).decode().strip()
raw=(Path(source)/'bootstrap.sh').read_text().replace('@@PUBLIC_KEY@@',pub).encode()
assert b'BEGIN PUBLIC KEY' in raw
(where/'bootstrap.sh').write_bytes(raw)
key=' '.join(Path(identity+'.pub').read_text().split()[:2])+' VPN-Imperia'
(where/'operator.json').write_text(json.dumps(dict(master=master,public_key=key,checksum=hashlib.sha256(raw).hexdigest())))
PY
  chmod 644 "$where"/{bootstrap.sh,release.bin,operator.json}
  bash -n "$where/bootstrap.sh"
}
bundle "$stage" /srv/imperia-admin/node-agent 109.172.47.69 "$identity" "$signer"
install -d -m755 /var/lib/imperia-artifacts provision
for name in release.bin bootstrap.sh operator.json; do
  dir=/var/lib/imperia-artifacts
  if [[ "$name" == operator.json ]]; then dir=provision; fi
  install -m644 "$stage/$name" "$dir/$name.next"
  mv -f "$dir/$name.next" "$dir/$name"
done
