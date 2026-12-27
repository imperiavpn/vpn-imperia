#!/bin/bash
# ============================================================================
# test-node-ips.sh — offline-тест глаголов node-agent для мульти-IP finalize с
# мастера: `list-ips` (read-only), `set-ingress-ip`, `set-egress-ip`. БЕЗ реальных
# nginx/ip/xray — фейковые `ip`/`nginx` в PATH, а bind-nginx-ip.sh/set-egress-ip.sh
# подменяются фейками в SCRIPT_DIR (пишут полученный env, возвращают заданный rc).
# jq/base64 — реальные. Проверяет:
#   1) list-ips → ips/free/nginx_ip/egress из фейкового `ip`/`nginx`;
#   2) set-ingress-ip dry → bind-nginx-ip.sh получил HTTP_IP=<ip> NONINT=1 DRY=1;
#   3) set-ingress-ip live → DRY=0, ok:true;
#   4) set-ingress-ip: скрипт вернул rc!=0 → ok:false, rc в выводе;
#   5) set-ingress-ip битый/пустой ip → ok:false, скрипт НЕ звался;
#   6) set-egress-ip dry/live/fail аналогично (EGRESS=<ip>);
#   7) нет аргумента → ok:false.
# Запуск:  bash deploy/tests/test-node-ips.sh   (0 = все PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$HERE/../node-agent.sh"
[ -f "$AGENT" ] || { echo "нет $AGENT"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq"; exit 1; }
command -v base64 >/dev/null 2>&1 || { echo "нужен base64"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; FSD="$TMP/scripts"; mkdir -p "$BIN" "$STATE" "$FSD"

# фейковый ip: addr show → 2 IPv4; route show default → src .10
cat > "$BIN/ip" <<'FAKE'
#!/bin/bash
case "$*" in
  *"addr show scope global"*)
    echo "2: eth0    inet 203.0.113.10/24 brd 203.0.113.255 scope global eth0"
    echo "2: eth0    inet 203.0.113.11/24 brd 203.0.113.255 scope global eth0" ;;
  *"route show default"*)
    echo "default via 203.0.113.1 dev eth0 proto static src 203.0.113.10" ;;
esac
exit 0
FAKE
# фейковый nginx: -T → listen на .10 default_server
cat > "$BIN/nginx" <<'FAKE'
#!/bin/bash
[ "${1:-}" = "-T" ] && { echo "    listen 203.0.113.10:443 ssl default_server;"; exit 0; }
exit 0
FAKE
# фейковые sibling-скрипты: пишут env, возвращают заданный rc
cat > "$FSD/bind-nginx-ip.sh" <<'FAKE'
#!/bin/bash
echo "HTTP_IP=$HTTP_IP NONINT=${APPAZ_NONINTERACTIVE:-} DRY=${DRY_RUN:-}" >> "$FAKE_STATE/bind.log"
echo "fake bind output"; exit "${FAKE_BIND_RC:-0}"
FAKE
cat > "$FSD/set-egress-ip.sh" <<'FAKE'
#!/bin/bash
echo "EGRESS=$EGRESS NONINT=${APPAZ_NONINTERACTIVE:-} DRY=${DRY_RUN:-}" >> "$FAKE_STATE/egress.log"
echo "fake egress output"; exit "${FAKE_EGRESS_RC:-0}"
FAKE
chmod +x "$BIN"/* "$FSD"/*

export PATH="$BIN:$PATH" FAKE_STATE="$STATE"
export AGENT_LOG="$STATE/agent.log" AGENT_LOCK="$STATE/agent.lock"

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
b64(){ printf '%s' "$1" | base64 | tr -d '\n'; }

echo "== 1) list-ips — IP ноды (read-only) =="
OUT=$(SCRIPT_DIR="$FSD" bash "$AGENT" list-ips 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -rc '.ips' <<<"$OUT")" = '["203.0.113.10","203.0.113.11"]' ] && ok "ips=[.10,.11]" || bad "ips ($(jq -rc .ips <<<"$OUT"))"
[ "$(jq -rc '.free' <<<"$OUT")" = '["203.0.113.10","203.0.113.11"]' ] && ok "free=обе (нет xray config → taken=[])" || bad "free ($(jq -rc .free <<<"$OUT"))"
[ "$(jq -rc '.taken' <<<"$OUT")" = '[]' ] && ok "taken=[]" || bad "taken ($(jq -rc .taken <<<"$OUT"))"
[ "$(jq -r '.nginx_ip' <<<"$OUT")" = '203.0.113.10' ] && ok "nginx_ip=.10" || bad "nginx_ip ($(jq -r .nginx_ip <<<"$OUT"))"
[ "$(jq -r '.egress' <<<"$OUT")" = '203.0.113.10' ] && ok "egress=.10" || bad "egress ($(jq -r .egress <<<"$OUT"))"
[ "$(jq -r '.has_xray_config' <<<"$OUT")" = false ] && ok "has_xray_config:false" || bad "has_xray_config"

echo "== 2) set-ingress-ip dry — bind-nginx-ip.sh получил HTTP_IP/NONINT/DRY =="
: > "$STATE/bind.log"
OUT=$(SCRIPT_DIR="$FSD" bash "$AGENT" set-ingress-ip "$(b64 '{"ip":"203.0.113.11","dry_run":true}')" 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .dry_run <<<"$OUT")" = true ] && ok "dry_run:true" || bad "dry_run"
grep -q 'HTTP_IP=203.0.113.11 NONINT=1 DRY=1' "$STATE/bind.log" && ok "env HTTP_IP=.11 NONINT=1 DRY=1" || bad "env ($(cat "$STATE/bind.log"))"

echo "== 3) set-ingress-ip live — DRY=0, ok:true =="
: > "$STATE/bind.log"
OUT=$(SCRIPT_DIR="$FSD" bash "$AGENT" set-ingress-ip "$(b64 '{"ip":"203.0.113.11"}')" 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
grep -q 'HTTP_IP=203.0.113.11 NONINT=1 DRY=0' "$STATE/bind.log" && ok "env DRY=0" || bad "env ($(cat "$STATE/bind.log"))"

echo "== 4) set-ingress-ip — скрипт вернул rc!=0 → ok:false =="
: > "$STATE/bind.log"
OUT=$(SCRIPT_DIR="$FSD" FAKE_BIND_RC=1 bash "$AGENT" set-ingress-ip "$(b64 '{"ip":"203.0.113.11"}')" 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false при rc=1" || bad "ok:false ($OUT)"
[ "$(jq -r .rc <<<"$OUT")" = 1 ] && ok "rc=1 в выводе" || bad "rc"

echo "== 5) set-ingress-ip — битый/пустой ip → ok:false, скрипт НЕ звался =="
: > "$STATE/bind.log"
OUT=$(SCRIPT_DIR="$FSD" bash "$AGENT" set-ingress-ip "$(b64 '{"ip":"999.1.1.1"}')" 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "битый октет → ok:false" || bad "принял 999.x ($OUT)"
OUT=$(SCRIPT_DIR="$FSD" bash "$AGENT" set-ingress-ip "$(b64 '{"ip":""}')" 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "пустой ip → ok:false" || bad "принял пустой ip"
[ ! -s "$STATE/bind.log" ] && ok "скрипт не звался при битом ip" || bad "скрипт звался ($(cat "$STATE/bind.log"))"

echo "== 6) set-egress-ip dry/live/fail (EGRESS=<ip>) =="
: > "$STATE/egress.log"
OUT=$(SCRIPT_DIR="$FSD" bash "$AGENT" set-egress-ip "$(b64 '{"ip":"203.0.113.11","dry_run":true}')" 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "dry ok:true" || bad "dry ok ($OUT)"
grep -q 'EGRESS=203.0.113.11 NONINT=1 DRY=1' "$STATE/egress.log" && ok "env EGRESS=.11 DRY=1" || bad "env ($(cat "$STATE/egress.log"))"
: > "$STATE/egress.log"
OUT=$(SCRIPT_DIR="$FSD" FAKE_EGRESS_RC=1 bash "$AGENT" set-egress-ip "$(b64 '{"ip":"203.0.113.11"}')" 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "rc=1 → ok:false" || bad "ok:false ($OUT)"

echo "== 7) нет аргумента → ok:false =="
OUT=$(SCRIPT_DIR="$FSD" bash "$AGENT" set-ingress-ip 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "set-ingress-ip без b64 → ok:false" || bad "принял пустой arg"
OUT=$(SCRIPT_DIR="$FSD" bash "$AGENT" set-egress-ip 2>/dev/null)
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "set-egress-ip без b64 → ok:false" || bad "принял пустой arg"

echo
[ "$FAILED" = 0 ] && echo "ВСЕ ТЕСТЫ PASS" || echo "ЕСТЬ ПРОВАЛЫ"
exit "$FAILED"
