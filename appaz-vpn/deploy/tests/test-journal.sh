#!/bin/bash
# Only extracted installer functions and fake local transports. No changes to the host.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
source "$here/lib/presets.sh"
INSTALL_STATE=$(mktemp -d)
trap 'rm -rf "$INSTALL_STATE"' EXIT
printf '{"telegram":false}' >"$INSTALL_STATE/preset"
printf '{"token":"SECRET"}' >"$INSTALL_STATE/auth"
out="$INSTALL_STATE/events"
install_call() { if [[ $1 == finish ]]; then echo '{"finish":true}' >>"$out"; else cat >>"$out"; echo >>"$out"; fi; echo '{}'; }
log(){ :; }
step(){ :; }
err(){ :; }
ask_yn(){ return 0; }
SCRIPT_DIR="$INSTALL_STATE"
JOURNAL_ROLE=bek
bek_ensure_deps(){ :; }
bek_firewall_lockdown(){ :; }
install_egress_pubkey(){ :; }
enroll_available(){ :; }
enroll_choose_card(){ echo 2; }
enroll_public_ip(){ echo 192.0.2.1; }
enroll_sshd_port(){ echo 22; }
enroll_bek_payload(){ echo '{}'; }
enroll_ok(){ return 0; }
NOTIFY_RELAY_TOKEN=SECRET
SIHA_SERVER_NAME=test
enroll_post(){ echo '{"status":"ok","egress":{"via":{"ok":false,"msg":"setup-egress.sh rc=1 (Authorization: Bearer SECRET) XUI_PASSWORD=SECRET 3proxy://root:SECRET@host -----BEGIN PRIVATE KEY-----"}}}'; }
source <(sed -n '/^run_back() {/,/^}/p' "$here/init-server.sh")
( run_back ) >/dev/null
jq -se '.[0].reason=="attached" and .[1].reason=="egress_exit" and .[1].rc==1 and .[1].setup and .[1].level=="warning" and .[1].role=="bek" and .[-1].finish' "$out" >/dev/null
! grep -Eq 'SECRET|PRIVATE KEY|Authorization' "$out" || exit 1
rm -f "$INSTALL_STATE/closed"
for phase in ssl ssh dns proxy templates; do
    status=0
    ( journal_guard; JOURNAL_PHASE=$phase; exit 17 ) || status=$?
    [[ $status == 17 ]]
    jq -se --arg p "$phase" '.[-1].level=="error" and .[-1].rc==17 and .[-1].phase==$p' "$out" >/dev/null
done
printf '[stabilize] nginx -t не прошёл SECRET\n' | journal_network >/dev/null
jq -se '.[-1].reason=="nginx_check"' "$out" >/dev/null
! grep -q SECRET "$out" || exit 1
echo 'PASS: BACK attached + rc=1, EXIT traps, network diagnostics, redaction'

# Failure after bootstrap auth uses a grant, never a public token on its own.
(
    source <(sed -n '/^bootstrap_failure() {/,/^}/p' "$here/master/bootstrap-node.sh.template")
    TA_BODY="$INSTALL_STATE/test-grant"
    TMP=""
    NOTIFY_RELAY_URL=https://test.invalid/api/node-notify
    boot_phase=checksum
    curl() {
        case "${!#}" in
            */start) jq -e '.token=="SECRET" and (.grant|length)==43' >/dev/null && echo '{"session":"test"}' ;;
            */event) jq -e 'select(.session=="test" and .phase=="checksum" and .rc==22 and .level=="error")|.line' >"$INSTALL_STATE/boot" ;;
        esac
    }
    printf '{"grant":"%043d"}' 0 >"$TA_BODY"
    bootstrap_failure 22 151
) || [[ $? == 22 ]]
[[ $(cat "$INSTALL_STATE/boot") == 151 ]]
# Partial template warnings carry only numeric template ID and status.
(
    source <(sed -n '/^template_notice() {/,/^}/p' "$here/apply-templates.sh" | sed 's@\^/run/imperia-install.*\$ \&\&@^/tmp/.*$ \&\&@')
    template_notice tpl_api 42 503
    template_notice tpl_port 'SECRET' 'SECRET'
    [[ $(cat "$INSTALL_STATE/tpl-events") == $'tpl_api 42 503\ntpl_port 0 0' ]]
)
echo 'PASS: bootstrap and template diagnostics'

# Exercise curl retries against loopback only. No real credentials or external requests.
cd "$here"
python3 -IB - <<'PY'
from http.server import BaseHTTPRequestHandler,HTTPServer
import subprocess,threading,os,tempfile,json,pathlib
bodies=[]
class Test(BaseHTTPRequestHandler):
 def log_message(self,*a):pass
 def do_POST(self):
  bodies.append(self.rfile.read(int(self.headers['content-length'])))
  self.send_response(429 if len(bodies)==1 else 200)
  self.end_headers()
  self.wfile.write(b'{"ok":true}' if len(bodies)>1 else b'limit')
with HTTPServer(('127.0.0.1',0),Test) as server,tempfile.TemporaryDirectory() as d:
 threading.Thread(target=server.serve_forever,daemon=True).start()
 pathlib.Path(d,'auth').write_text('{"session":"dummy"}')
 subprocess.run(['bash','-ec',r'''
 source ./lib/presets.sh
 NOTIFY_RELAY_URL=https://test.invalid/api/node-notify
 curl(){ command curl "${@:1:$#-1}" "http://127.0.0.1:$PORT/"; }
 journal_egress 'fail:exit: setup-egress.sh rc=1'
 test ! -s "$INSTALL_STATE/retry"
 '''],env={**os.environ,'INSTALL_STATE':d,'PORT':str(server.server_port)},check=True)
 assert len(bodies)==2 and bodies[0]==bodies[1] and json.loads(bodies[0])['rc']==1
 print('PASS: HTTP 429 -> 200, identical body + id')
PY
