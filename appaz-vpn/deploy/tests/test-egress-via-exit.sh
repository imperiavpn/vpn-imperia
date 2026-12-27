#!/bin/bash
# ============================================================================
# test-egress-via-exit.sh — offline-тест глаголов node-agent `install-egress-key`,
# `egress-setup-bek`, `update-agent-bek` (exit→бек) и `recv-agent` (на беке).
# Мастер→exit→бек; IP бека заблокирован для мастера напрямую.
# Фейковый ssh (EGRESS_SSH_BIN) эмулирует бек; реальный node-agent.sh исполняется.
# Проверяем:
#   • install-egress-key пишет приватный ключ в EGRESS_KEY_FILE (0600), ключ НЕ в выводе;
#   • не-ключ → ok=false;
#   • egress-setup-bek гонит egress-gw на бек по ssh (на нужный host:port), прокидывает ok;
#   • провал бека (ok=false) → ok=false; нет egress-ключа → ok=false;
#   • update-agent-bek: exit пакует СВОЙ deploy/ и шлёт беку глагол recv-agent по
#     egress-ключу (БЕЗ HTTP — bytes-relay); беку уходит непустой blob на stdin;
#   • recv-agent (бек): распаковывает blob в SCRIPT_DIR; пустой/без node-agent.sh → ok=false.
# Запуск:  bash deploy/tests/test-egress-via-exit.sh   (0 = PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$HERE/../node-agent.sh"
[ -f "$AGENT" ] || { echo "нет $AGENT"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "нужен jq"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
BIN="$TMP/bin"; STATE="$TMP/state"; mkdir -p "$BIN" "$STATE"
KEYFILE="$STATE/egress_key"

# Фейковый ssh: логирует вызов и печатает JSON-ответ "бека" (как node-agent emit).
# Verb-aware: recv-agent (update-agent-bek) читает blob со stdin и отвечает своим verb'ом;
# прочее (egress-setup-bek) — egress-gw. Размер принятого blob пишем в recv_blob_bytes.
cat > "$BIN/fssh" <<FS
#!/bin/bash
echo "\$*" >> "$STATE/ssh.log"
# FAKE_BEK_NOISE — эмулирует stderr-варнинг ssh «Warning: Permanently added … known hosts»
# (accept-new, ПЕРВЫЙ коннект): агент берёт вывод через 2>&1, поэтому варнинг попадёт в \$out
# ПЕРЕД JSON — проверяем, что разбор берёт именно JSON-строку, а не весь блоб.
[ -n "\${FAKE_BEK_NOISE:-}" ] && echo "Warning: Permanently added '9.9.9.9' (ED25519) to the list of known hosts." >&2
case "\$*" in
  *recv-agent*)
    blob="\$(cat)"   # exit пайпит base64 tar.gz на stdin
    printf '%s' "\$blob" | wc -c > "$STATE/recv_blob_bytes"
    # FAKE_BEK_OLD — эмулирует СТАРЫЙ агент бека (нет глагола recv-agent → catch-all)
    if [ -n "\${FAKE_BEK_OLD:-}" ]; then echo '{"ok":false,"verb":"recv-agent","msg":"неизвестный глагол (не в whitelist)"}'; exit 2
    elif [ "\${FAKE_BEK_OK:-1}" = 1 ]; then echo '{"ok":true,"verb":"recv-agent","msg":"агент бека установлен"}'
    else echo '{"ok":false,"verb":"recv-agent","msg":"boom"}'; exit 1; fi ;;
  *update-agent*)
    echo "UPDATE_AGENT_CALLED" >> "$STATE/fallback.log"   # HTTP-фолбэк (разовый переход старого бека)
    if [ "\${FAKE_BEK_OK:-1}" = 1 ]; then echo '{"ok":true,"verb":"update-agent","msg":"агент обновлён (HTTP)"}'
    else echo '{"ok":false,"verb":"update-agent","msg":"download fail"}'; exit 1; fi ;;
  *)
    if [ "\${FAKE_BEK_OK:-1}" = 1 ]; then echo '{"ok":true,"verb":"egress-gw","msg":"шлюз ок"}'
    else echo '{"ok":false,"verb":"egress-gw","msg":"boom"}'; exit 1; fi ;;
esac
FS
chmod +x "$BIN/fssh"
export PATH="$BIN:$PATH"

FAILED=0
ok(){ echo "  PASS: $1"; }
bad(){ echo "  FAIL: $1"; FAILED=1; }
b64(){ printf '%s' "$1" | base64 | tr -d '\n'; }
run(){ SSH_ORIGINAL_COMMAND="$1" EGRESS_KEY_FILE="$KEYFILE" EGRESS_SSH_BIN="$BIN/fssh" bash "$AGENT" 2>/dev/null; }

echo "== install-egress-key: пишет ключ в EGRESS_KEY_FILE (0600), ключ НЕ в выводе =="
KEY=$'-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAdeadbeef0000\n-----END OPENSSH PRIVATE KEY-----'
out="$(run "install-egress-key $(b64 "$(jq -nc --arg k "$KEY" '{key:$k}')")")"
echo "$out" | jq -e '.ok==true' >/dev/null 2>&1 && ok "ok=true" || bad "ok!=true: $out"
{ [ -f "$KEYFILE" ] && grep -q 'deadbeef0000' "$KEYFILE"; } && ok "ключ записан" || bad "ключ не записан"
perm="$(stat -c '%a' "$KEYFILE" 2>/dev/null)"; [ "$perm" = 600 ] && ok "права 600" || bad "права '$perm' (ждали 600)"
echo "$out" | grep -q 'deadbeef0000' && bad "КЛЮЧ УТЁК в вывод" || ok "ключа нет в выводе"

echo "== install-egress-key: не-ключ → ok=false =="
out="$(run "install-egress-key $(b64 '{"key":"не похоже на ключ"}')")"
echo "$out" | jq -e '.ok==false' >/dev/null 2>&1 && ok "мусор → ok=false" || bad "принял мусор: $out"

echo "== egress-setup-bek: гонит egress-gw на бек через ssh, прокидывает ok =="
: > "$STATE/ssh.log"
GW='{"peer_ip":"1.2.3.4","tun_name":"siha-egr-5","tun_local":"10.201.0.1/30","tun_remote":"10.201.0.2","dry_run":false,"remove":false}'
SPEC="$(jq -nc --argjson g "$GW" '{bek_host:"9.9.9.9",bek_ssh_port:2250,gw_spec:$g}')"
out="$(FAKE_BEK_OK=1 run "egress-setup-bek $(b64 "$SPEC")")"
echo "$out" | jq -e '.ok==true' >/dev/null 2>&1 && ok "ok=true (бек настроен)" || bad "ok!=true: $out"
grep -q 'root@9.9.9.9' "$STATE/ssh.log" && ok "ssh на бек 9.9.9.9" || bad "ssh не на бек: $(cat "$STATE/ssh.log")"
grep -q 'egress-gw' "$STATE/ssh.log" && ok "глагол egress-gw на беке" || bad "нет egress-gw в ssh"
grep -qE '[-]p 2250' "$STATE/ssh.log" && ok "порт бека 2250 прокинут" || bad "порт не прокинут"
grep -qE "[-]i $KEYFILE" "$STATE/ssh.log" && ok "egress-ключ прокинут (-i)" || bad "ключ не прокинут"

echo "== egress-setup-bek: ssh-варнинг known-hosts в выводе → всё равно ok=true (регресс ноя-2026) =="
out="$(FAKE_BEK_OK=1 FAKE_BEK_NOISE=1 run "egress-setup-bek $(b64 "$SPEC")")"
echo "$out" | jq -e '.ok==true' >/dev/null 2>&1 && ok "варнинг ssh не ломает разбор → ok=true" || bad "варнинг сломал разбор (бек ок, а exit читает провал): $out"

echo "== egress-setup-bek: бек вернул ok=false → ok=false =="
out="$(FAKE_BEK_OK=0 run "egress-setup-bek $(b64 "$SPEC")")"
echo "$out" | jq -e '.ok==false' >/dev/null 2>&1 && ok "провал бека → ok=false" || bad "не поймал провал: $out"

echo "== egress-setup-bek: нет egress-ключа → ok=false (сначала install-egress-key) =="
rm -f "$KEYFILE"
out="$(run "egress-setup-bek $(b64 "$SPEC")")"
echo "$out" | jq -e '.ok==false' >/dev/null 2>&1 && ok "нет ключа → ok=false" || bad "без ключа не упал: $out"

echo "== egress-setup-bek: bek_host не IPv4 → ok=false =="
printf 'x' > "$KEYFILE"
BADSPEC="$(jq -nc --argjson g "$GW" '{bek_host:"not-an-ip",bek_ssh_port:22,gw_spec:$g}')"
out="$(run "egress-setup-bek $(b64 "$BADSPEC")")"
echo "$out" | jq -e '.ok==false' >/dev/null 2>&1 && ok "плохой bek_host → ok=false" || bad "принял не-IP: $out"

echo "== update-agent-bek: exit пакует СВОЙ deploy/ и шлёт беку recv-agent (bytes-relay, БЕЗ HTTP) =="
: > "$STATE/ssh.log"; rm -f "$STATE/recv_blob_bytes"
printf 'x' > "$KEYFILE"   # egress-ключ на exit есть
EXITDEPLOY="$TMP/exitdeploy"; mkdir -p "$EXITDEPLOY/lib"
printf '#!/bin/bash\necho exit-agent\n' > "$EXITDEPLOY/node-agent.sh"
printf '#!/bin/bash\n:\n' > "$EXITDEPLOY/lib/helper.sh"
USPEC="$(jq -nc '{bek_host:"9.9.9.9",bek_ssh_port:2250}')"
out="$(SSH_ORIGINAL_COMMAND="update-agent-bek $(b64 "$USPEC")" EGRESS_KEY_FILE="$KEYFILE" \
  EGRESS_SSH_BIN="$BIN/fssh" SCRIPT_DIR="$EXITDEPLOY" FAKE_BEK_OK=1 bash "$AGENT" 2>/dev/null)"
echo "$out" | jq -e '.ok==true' >/dev/null 2>&1 && ok "ok=true (агент бека обновлён relay)" || bad "ok!=true: $out"
grep -q 'recv-agent' "$STATE/ssh.log" && ok "глагол recv-agent на беке (не HTTP update-agent)" || bad "нет recv-agent: $(cat "$STATE/ssh.log")"
grep -q 'root@9.9.9.9' "$STATE/ssh.log" && ok "ssh на бек 9.9.9.9" || bad "ssh не на бек"
grep -qE '[-]p 2250' "$STATE/ssh.log" && ok "порт бека 2250 прокинут" || bad "порт не прокинут"
grep -qE "[-]i $KEYFILE" "$STATE/ssh.log" && ok "egress-ключ прокинут (-i)" || bad "ключ не прокинут"
{ [ -s "$STATE/recv_blob_bytes" ] && [ "$(cat "$STATE/recv_blob_bytes")" -gt 0 ]; } && ok "беку ушёл непустой blob на stdin" || bad "blob пустой/не ушёл"

echo "== update-agent-bek: нет egress-ключа → ok=false (сначала install-egress-key) =="
rm -f "$KEYFILE"
out="$(SSH_ORIGINAL_COMMAND="update-agent-bek $(b64 "$USPEC")" EGRESS_KEY_FILE="$KEYFILE" \
  EGRESS_SSH_BIN="$BIN/fssh" SCRIPT_DIR="$EXITDEPLOY" bash "$AGENT" 2>/dev/null)"
echo "$out" | jq -e '.ok==false' >/dev/null 2>&1 && ok "без ключа → ok=false" || bad "без ключа не упал: $out"

echo "== update-agent-bek: СТАРЫЙ агент бека (нет recv-agent) + base_url → разовый HTTP-фолбэк update-agent =="
: > "$STATE/ssh.log"; : > "$STATE/fallback.log"; printf 'x' > "$KEYFILE"
USPEC2="$(jq -nc '{bek_host:"9.9.9.9",bek_ssh_port:2250,base_url:"https://node.example/appaz-deploy/TOK"}')"
out="$(SSH_ORIGINAL_COMMAND="update-agent-bek $(b64 "$USPEC2")" EGRESS_KEY_FILE="$KEYFILE" \
  EGRESS_SSH_BIN="$BIN/fssh" SCRIPT_DIR="$EXITDEPLOY" FAKE_BEK_OLD=1 FAKE_BEK_OK=1 bash "$AGENT" 2>/dev/null)"
echo "$out" | jq -e '.ok==true' >/dev/null 2>&1 && ok "старый бек → HTTP-фолбэк → ok=true" || bad "фолбэк не сработал: $out"
grep -q 'update-agent https://node.example' "$STATE/ssh.log" && ok "фолбэк дёрнул update-agent с deploy-URL" || bad "update-agent не вызван: $(cat "$STATE/ssh.log")"
grep -q 'http-fallback' <<<"$out" && ok "в ответе помечен http-fallback" || bad "нет пометки http-fallback: $out"

echo "== update-agent-bek: СТАРЫЙ агент бека БЕЗ base_url → просьба переподнять (ok=false, без HTTP) =="
: > "$STATE/ssh.log"
USPEC3="$(jq -nc '{bek_host:"9.9.9.9",bek_ssh_port:2250}')"
out="$(SSH_ORIGINAL_COMMAND="update-agent-bek $(b64 "$USPEC3")" EGRESS_KEY_FILE="$KEYFILE" \
  EGRESS_SSH_BIN="$BIN/fssh" SCRIPT_DIR="$EXITDEPLOY" FAKE_BEK_OLD=1 bash "$AGENT" 2>/dev/null)"
echo "$out" | jq -e '.ok==false' >/dev/null 2>&1 && ok "старый бек без URL → ok=false" || bad "не упал: $out"
grep -q 'переподними' <<<"$out" && ok "подсказка «переподними бек / задай URL»" || bad "нет подсказки: $out"
grep -q 'update-agent' "$STATE/ssh.log" && bad "без URL не должен звать HTTP: $(cat "$STATE/ssh.log")" || ok "HTTP НЕ вызван без URL"

echo "== recv-agent (бек): распаковывает blob (base64 tar.gz) со stdin в SCRIPT_DIR =="
SRC="$TMP/src"; mkdir -p "$SRC/lib"
printf '#!/bin/bash\necho agent-v2\n' > "$SRC/node-agent.sh"
printf '#!/bin/bash\n:\n' > "$SRC/lib/helper.sh"
BLOB="$(tar czf - -C "$SRC" . | base64 | tr -d '\n')"
DEST="$TMP/bektarget"; mkdir -p "$DEST"
out="$(printf '%s' "$BLOB" | SSH_ORIGINAL_COMMAND="recv-agent" SCRIPT_DIR="$DEST" bash "$AGENT" 2>/dev/null)"
echo "$out" | jq -e '.ok==true' >/dev/null 2>&1 && ok "recv-agent ok=true" || bad "recv-agent не ок: $out"
grep -q 'agent-v2' "$DEST/node-agent.sh" 2>/dev/null && ok "node-agent.sh установлен из blob" || bad "агент не установлен"
[ -f "$DEST/lib/helper.sh" ] && ok "lib/ установлен из blob" || bad "lib не установлен"

echo "== recv-agent: пустой stdin → ok=false =="
out="$(printf '' | SSH_ORIGINAL_COMMAND="recv-agent" SCRIPT_DIR="$TMP/bektarget2" bash "$AGENT" 2>/dev/null)"
echo "$out" | jq -e '.ok==false' >/dev/null 2>&1 && ok "пустой blob → ok=false" || bad "принял пустой: $out"

echo "== recv-agent: blob без node-agent.sh → ok=false (не ставим мусор) =="
SRC2="$TMP/src2"; mkdir -p "$SRC2"; printf 'x\n' > "$SRC2/readme.txt"
BLOB2="$(tar czf - -C "$SRC2" . | base64 | tr -d '\n')"
out="$(printf '%s' "$BLOB2" | SSH_ORIGINAL_COMMAND="recv-agent" SCRIPT_DIR="$TMP/bektarget3" bash "$AGENT" 2>/dev/null)"
echo "$out" | jq -e '.ok==false' >/dev/null 2>&1 && ok "нет node-agent.sh → ok=false" || bad "принял без агента: $out"

[ "$FAILED" = 0 ] && echo "ВСЕ ТЕСТЫ ПРОЙДЕНЫ" || { echo "ЕСТЬ ПРОВАЛЫ"; exit 1; }
