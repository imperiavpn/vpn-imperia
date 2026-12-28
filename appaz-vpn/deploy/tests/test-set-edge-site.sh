#!/bin/bash
# ============================================================================
# test-set-edge-site.sh — offline-тест глагола `set-edge-site` node-agent.sh
# (эпик разделения доменов/IP: отдельный nginx server-блок edge-домена + серт)
# без реального nginx и без SSH.
#
# Фейковые nginx/systemctl в PATH (jq/base64 — реальные), пути conf/серта —
# временные (APPAZ_EDGE_CONF_DIR / APPAZ_EDGE_CERT_DIR). Проверяет:
#   1) dry_run=true → НИ conf, НИ серта, НИ reload, changed:true;
#   2) live → conf + cert.crt + private.key записаны, nginx reload;
#   3) повторный live (та же спека) → changed:false, без reload (идемпотентность);
#   4) nginx -t ПРОВАЛ → ОТКАТ (conf снят), ok:false;
#   5) битый domain → ok:false, ничего не тронуто;
#   6) remove=true → conf+серт удалены, reload;
#   7) мульти-IP (APPAZ_EDGE_LISTEN_IPS) → listen на конкретных IP, wildcard убран, идемпотентно;
#   8) одно-IP (APPAZ_EDGE_LISTEN_IPS пусто) → wildcard `listen 443` не тронут.
# Запуск:  bash deploy/tests/test-set-edge-site.sh   (0 = все PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$HERE/../node-agent.sh"
[ -f "$AGENT" ] || { echo "нет $AGENT"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq для теста"; exit 1; }
command -v base64 >/dev/null 2>&1 || { echo "нужен base64 для теста"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; mkdir -p "$BIN" "$STATE"
cat > "$BIN/nginx" <<'FAKE'
#!/bin/bash
echo "nginx $*" >> "$FAKE_STATE/nginx.log"
[ "${1:-}" = "-t" ] && exit "${FAKE_NGINX_RC:-0}"
exit 0
FAKE
cat > "$BIN/systemctl" <<'FAKE'
#!/bin/bash
echo "systemctl $*" >> "$FAKE_STATE/systemctl.log"
exit 0
FAKE
chmod +x "$BIN"/*

export PATH="$BIN:$PATH" FAKE_STATE="$STATE"
export SCRIPT_DIR="$HERE/.." AGENT_LOG="$STATE/agent.log" AGENT_LOCK="$STATE/agent.lock"
CONF_DIR="$STATE/conf.d"; CERT_DIR="$STATE/ssl-edge"; mkdir -p "$CONF_DIR" "$CERT_DIR"
export APPAZ_EDGE_CONF_DIR="$CONF_DIR" APPAZ_EDGE_CERT_DIR="$CERT_DIR"
DOM="example.invalid"
CONF="$CONF_DIR/edge-$DOM.conf"
CDIR="$CERT_DIR/$DOM"

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
reset(){ : > "$STATE/nginx.log"; : > "$STATE/systemctl.log"; rm -rf "$CONF" "$CONF".bak.* "$CDIR" 2>/dev/null; export FAKE_NGINX_RC=0; }
b64(){ printf '%s' "$1" | base64 | tr -d '\n'; }
run(){ bash "$AGENT" set-edge-site --stdin <<<"$(b64 "$1")" 2>/dev/null; }

CONF_TXT='server { listen 443 ssl; server_name example.invalid; location / { proxy_pass https://1.2.3.4; } }'
SPEC_DRY=$(jq -cn --arg c "$CONF_TXT" '{domain:"example.invalid",conf:$c,cert:"CERTPEM",key:"KEYPEM",dry_run:true}')
SPEC_LIVE=$(jq -cn --arg c "$CONF_TXT" '{domain:"example.invalid",conf:$c,cert:"CERTPEM",key:"KEYPEM",dry_run:false}')
SPEC_RM='{"domain":"example.invalid","remove":true,"dry_run":false}'
SPEC_BAD=$(jq -cn --arg c "$CONF_TXT" '{domain:"not a domain",conf:$c,cert:"C",key:"K",dry_run:false}')

echo "== 1) dry_run=true — ничего не пишем, changed:true =="
reset
OUT=$(run "$SPEC_DRY")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = true ] && ok "changed:true" || bad "changed:true"
[ ! -f "$CONF" ] && ok "conf НЕ создан" || bad "conf создан в dry-run"
[ ! -f "$CDIR/cert.crt" ] && ok "серт НЕ создан" || bad "серт создан в dry-run"
[ ! -s "$STATE/systemctl.log" ] && ok "reload НЕ вызван" || bad "reload вызван в dry-run"

echo "== 2) live — conf + серт + reload =="
reset
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ "$(jq -r .changed <<<"$OUT")" = true ] && ok "changed:true" || bad "changed:true"
grep -q 'server_name example.invalid;' "$CONF" && ok "conf записан" || bad "conf не записан"
[ "$(cat "$CDIR/cert.crt")" = "CERTPEM" ] && ok "cert.crt записан" || bad "cert.crt не записан"
[ "$(cat "$CDIR/private.key")" = "KEYPEM" ] && ok "private.key записан" || bad "private.key не записан"
grep -q 'reload nginx' "$STATE/systemctl.log" && ok "nginx reload вызван" || bad "reload не вызван"

echo "== 3) повторный live — идемпотентно, changed:false, без reload =="
: > "$STATE/systemctl.log"; : > "$STATE/nginx.log"
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true"
[ "$(jq -r .changed <<<"$OUT")" = false ] && ok "changed:false" || bad "changed:false ($OUT)"
[ ! -s "$STATE/systemctl.log" ] && ok "reload НЕ вызван" || bad "reload вызван повторно"

echo "== 4) nginx -t ПРОВАЛ — откат, ok:false =="
reset
export FAKE_NGINX_RC=1
OUT=$(run "$SPEC_LIVE")
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false" || bad "ok:false ($OUT)"
[ ! -f "$CONF" ] && ok "conf откатан (удалён)" || bad "conf остался при провале nginx -t"
! grep -q 'reload nginx' "$STATE/systemctl.log" && ok "reload НЕ вызван" || bad "reload вызван при провале"
export FAKE_NGINX_RC=0

echo "== 5) битый domain — ok:false, ничего не тронуто =="
reset
OUT=$(run "$SPEC_BAD")
[ "$(jq -r .ok <<<"$OUT")" = false ] && ok "ok:false" || bad "ok:false ($OUT)"
[ ! -f "$CONF" ] && ok "conf НЕ создан" || bad "conf создан при битом domain"

echo "== 6) remove — conf+серт удалены, reload =="
reset
run "$SPEC_LIVE" >/dev/null                 # сперва раскатать
: > "$STATE/systemctl.log"
OUT=$(run "$SPEC_RM")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
[ ! -f "$CONF" ] && ok "conf удалён" || bad "conf остался после remove"
[ ! -d "$CDIR" ] && ok "серт-каталог удалён" || bad "серт остался после remove"
grep -q 'reload nginx' "$STATE/systemctl.log" && ok "nginx reload вызван" || bad "reload не вызван при remove"

# Многострочный conf (как реальный build_edge_server_block) — awk-замена listen работает
# по ОТДЕЛЬНОЙ строке `listen 443 ssl;`, а не inline.
CONF_ML=$'server {\n    listen 443 ssl;\n    listen [::]:443 ssl;\n    server_name example.invalid;\n    location / { proxy_pass https://1.2.3.4; }\n}'
SPEC_ML=$(jq -cn --arg c "$CONF_ML" '{domain:"example.invalid",conf:$c,cert:"CERTPEM",key:"KEYPEM",dry_run:false}')

echo "== 7) мульти-IP (APPAZ_EDGE_LISTEN_IPS) — listen на конкретных IP, wildcard убран =="
reset
export APPAZ_EDGE_LISTEN_IPS="2.27.201.137 144.31.14.196"
OUT=$(run "$SPEC_ML")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
grep -q 'listen 2.27.201.137:443 ssl;' "$CONF" && ok "listen 2.27.201.137:443" || bad "нет listen 2.27.201.137:443"
grep -q 'listen 144.31.14.196:443 ssl;' "$CONF" && ok "listen 144.31.14.196:443" || bad "нет listen 144.31.14.196:443"
! grep -qE '^[[:space:]]*listen[[:space:]]+443[[:space:]]+ssl;[[:space:]]*$' "$CONF" && ok "wildcard listen 443 убран" || bad "wildcard listen 443 остался"
grep -q 'listen \[::\]:443 ssl;' "$CONF" && ok "IPv6 listen сохранён" || bad "IPv6 listen потерян"

echo "== 7b) мульти-IP повторно — идемпотентно (changed:false, без reload) =="
: > "$STATE/systemctl.log"
OUT=$(run "$SPEC_ML")
[ "$(jq -r .changed <<<"$OUT")" = false ] && ok "changed:false" || bad "changed:false ($OUT)"
[ ! -s "$STATE/systemctl.log" ] && ok "reload НЕ вызван" || bad "reload вызван повторно"
unset APPAZ_EDGE_LISTEN_IPS

echo "== 8) одно-IP (APPAZ_EDGE_LISTEN_IPS пусто) — wildcard listen 443 не тронут =="
reset
export APPAZ_EDGE_LISTEN_IPS=""
OUT=$(run "$SPEC_ML")
[ "$(jq -r .ok <<<"$OUT")" = true ] && ok "ok:true" || bad "ok:true ($OUT)"
grep -qE '^[[:space:]]*listen[[:space:]]+443[[:space:]]+ssl;[[:space:]]*$' "$CONF" && ok "wildcard listen 443 сохранён" || bad "wildcard listen 443 пропал"
! grep -qE 'listen[[:space:]]+([0-9]{1,3}\.){3}[0-9]{1,3}:443' "$CONF" && ok "нет спец-IP listen" || bad "спец-IP listen на одно-IP ноде"
unset APPAZ_EDGE_LISTEN_IPS

echo
if grep -qE 'CERTPEM|KEYPEM|eyJ' "$AGENT_LOG"; then bad "секрет в аудите"; fi
[ "$FAILED" = 0 ] && { echo "ВСЕ PASS"; exit 0; } || { echo "ЕСТЬ FAIL"; exit 1; }
