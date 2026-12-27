#!/bin/bash
# ============================================================================
# test-ssh-harden.sh — offline-тест lib/ssh-harden.sh (нейтрализация
# конкурирующего 'PasswordAuthentication yes', sshd FIRST-WINS) без реального sshd.
#
# Пути sshd/cloud переопределены env (SSH_HARDEN_SSHD_MAIN/_DIR/_CLOUD_*) на
# временное дерево. Проверяет чистые файловые функции (боевой путь = эти же
# функции зовут init-server.sh::harden_ssh и node-agent.sh::harden-ssh):
#   1) competing_yes_files видит 50-cloud-init (yes), игнорит keep/no/коммент;
#   2) neutralize комментит yes в 50, НЕ трогает keep и main(no), возвращает 50;
#   3) после neutralize конкурентов нет; повтор — идемпотентен (0 изменений);
#   4) keep_set_no приводит наш файл к 'no';
#   5) cloudinit_pwauth_off пишет ssh_pwauth: false;
#   6) bash -n для node-agent.sh и init-server.sh (синтаксис правок).
# Запуск:  bash deploy/tests/test-ssh-harden.sh   (0 = все PASS; 1 = FAIL).
# ============================================================================
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB="$HERE/../lib/ssh-harden.sh"
[ -f "$LIB" ] || { echo "нет $LIB"; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
export SSH_HARDEN_SSHD_MAIN="$TMP/ssh/sshd_config"
export SSH_HARDEN_SSHD_DIR="$TMP/ssh/sshd_config.d"
export SSH_HARDEN_CLOUD_ROOT="$TMP/cloud"
export SSH_HARDEN_CLOUD_DIR="$TMP/cloud/cloud.cfg.d"
mkdir -p "$SSH_HARDEN_SSHD_DIR" "$SSH_HARDEN_CLOUD_ROOT"

KEEP="$SSH_HARDEN_SSHD_DIR/99-custom.conf"

seed() {
  printf 'X11Forwarding no\nPasswordAuthentication no\n' > "$SSH_HARDEN_SSHD_MAIN"   # main: no (безвреден)
  printf '# cloud-init\nPasswordAuthentication yes\n' > "$SSH_HARDEN_SSHD_DIR/50-cloud-init.conf"
  printf '# already commented\n#PasswordAuthentication yes\n' > "$SSH_HARDEN_SSHD_DIR/60-commented.conf"
  printf 'Port 1922\nPasswordAuthentication no\nPubkeyAuthentication yes\n' > "$KEEP"
}

PASS=0; FAIL=0
ok(){ PASS=$((PASS+1)); echo "  PASS: $1"; }
bad(){ FAIL=$((FAIL+1)); echo "  FAIL: $1"; }

# shellcheck disable=SC1090
. "$LIB"

seed
# 1) конкуренты — только 50 (yes), без keep/main(no)/комментов
comp="$(ssh_competing_pwauth_yes_files "$KEEP")"
case "$comp" in
  *50-cloud-init.conf*) [ "${comp//50-cloud-init.conf/}" = "${comp/50-cloud-init.conf/}" ] && :;;
esac
if printf '%s' "$comp" | grep -q '50-cloud-init.conf' \
   && ! printf '%s' "$comp" | grep -q '99-custom.conf' \
   && ! printf '%s' "$comp" | grep -q '60-commented.conf' \
   && ! printf '%s' "$comp" | grep -q 'sshd_config$'; then
  ok "competing_yes_files видит только 50-cloud-init"
else bad "competing_yes_files=[$comp]"; fi

# 2) neutralize: комментит 50, возвращает его, keep/main не трогает
changed="$(ssh_neutralize_pwauth "$KEEP" | tr '\n' ' ')"
if printf '%s' "$changed" | grep -q '50-cloud-init.conf'; then ok "neutralize вернул 50"; else bad "neutralize changed=[$changed]"; fi
if grep -qE '^[[:space:]]*PasswordAuthentication[[:space:]]+[Yy]es' "$SSH_HARDEN_SSHD_DIR/50-cloud-init.conf"; then
  bad "в 50 остался активный yes"; else ok "в 50 yes закомментирован"; fi
if grep -q 'siha-harden' "$SSH_HARDEN_SSHD_DIR/50-cloud-init.conf"; then ok "маркер siha-harden проставлен"; else bad "нет маркера"; fi
grep -qE '^Port 1922' "$KEEP" && grep -qE '^PasswordAuthentication no' "$KEEP" && ok "keep (99-custom) не тронут" || bad "keep изменён"
grep -qE '^PasswordAuthentication no' "$SSH_HARDEN_SSHD_MAIN" && ok "main(no) не тронут" || bad "main изменён"

# 3) после neutralize конкурентов нет; повтор идемпотентен
comp2="$(ssh_competing_pwauth_yes_files "$KEEP")"
[ -z "$comp2" ] && ok "после neutralize конкурентов нет" || bad "остались конкуренты=[$comp2]"
changed2="$(ssh_neutralize_pwauth "$KEEP" | tr '\n' ' ')"
[ -z "${changed2// /}" ] && ok "повторный neutralize идемпотентен (0 изменений)" || bad "повтор изменил=[$changed2]"

# 4) keep_set_no: файл с yes → no
printf 'Port 1922\nPasswordAuthentication yes\n' > "$KEEP"
ssh_keep_set_no "$KEEP"
grep -qE '^[[:space:]]*PasswordAuthentication[[:space:]]+no' "$KEEP" \
  && ! grep -qE '^[[:space:]]*PasswordAuthentication[[:space:]]+yes' "$KEEP" \
  && ok "keep_set_no привёл keep к 'no'" || bad "keep_set_no не сработал"

# 5) cloudinit off
ssh_cloudinit_pwauth_off
if grep -q '^ssh_pwauth: false' "$SSH_HARDEN_CLOUD_DIR/99-siha-ssh-pwauth.cfg" 2>/dev/null; then
  ok "cloudinit ssh_pwauth:false записан"; else bad "cloudinit cfg не записан"; fi

# 5b) ensure_runtime_dir: создаёт privilege-separation каталог по SSH_HARDEN_RUNTIME_DIR
# (fix «Missing privilege separation directory: /run/sshd» на свежей ноде). Реальный
# /run/sshd НЕ трогаем — путь переопределён во временное дерево.
RT="$TMP/run/sshd"
SSH_HARDEN_RUNTIME_DIR="$RT" ssh_ensure_runtime_dir
[ -d "$RT" ] && ok "ensure_runtime_dir создал каталог" || bad "ensure_runtime_dir не создал $RT"
SSH_HARDEN_RUNTIME_DIR="$RT" ssh_ensure_runtime_dir \
  && ok "ensure_runtime_dir идемпотентен (каталог уже есть)" || bad "ensure_runtime_dir не идемпотентен"

# 5c) socket_active / prefer_persistent_sshd: подменяем systemctl ФЕЙКОМ (реальные службы
# не трогаем). Фейк логирует вызовы и эмулирует is-active ssh.socket по FAKE_SOCKET_ACTIVE.
FAKE="$TMP/systemctl.sh"; FLOG="$TMP/sc.log"
cat > "$FAKE" <<'FAKEEOF'
#!/bin/bash
echo "$*" >> "$SC_LOG"
if [ "$1 $2 $3" = "is-active --quiet ssh.socket" ]; then
  [ "${FAKE_SOCKET_ACTIVE:-0}" = "1" ] && exit 0 || exit 1
fi
exit 0
FAKEEOF
chmod +x "$FAKE"
export SSH_HARDEN_SYSTEMCTL="$FAKE" SC_LOG="$FLOG"

# ssh_socket_active: true при активной ssh.socket, false иначе
[ "$(FAKE_SOCKET_ACTIVE=1 ssh_socket_active)" = true ]  && ok "socket_active=true при активной ssh.socket"  || bad "socket_active active"
[ "$(FAKE_SOCKET_ACTIVE=0 ssh_socket_active)" = false ] && ok "socket_active=false при неактивной"          || bad "socket_active inactive"

# prefer_persistent_sshd: socket активен → disable+restart+enable (rc=0)
: > "$FLOG"; FAKE_SOCKET_ACTIVE=1 ssh_prefer_persistent_sshd; rc=$?
if [ "$rc" = 0 ] && grep -q 'disable --now ssh.socket' "$FLOG" \
   && grep -q 'restart ssh' "$FLOG" && grep -q 'enable ssh' "$FLOG"; then
  ok "prefer_persistent_sshd: socket активен → disable+restart+enable (rc=0)"
else bad "prefer_persistent active: rc=$rc log=[$(tr '\n' '|' <"$FLOG")]"; fi

# prefer_persistent_sshd: socket НЕ активен → no-op (rc=1), ничего не дёргаем
: > "$FLOG"; FAKE_SOCKET_ACTIVE=0 ssh_prefer_persistent_sshd; rc=$?
if [ "$rc" = 1 ] && ! grep -q 'disable' "$FLOG" && ! grep -q 'restart' "$FLOG"; then
  ok "prefer_persistent_sshd: socket неактивен → no-op (rc=1)"
else bad "prefer_persistent inactive: rc=$rc log=[$(tr '\n' '|' <"$FLOG")]"; fi
unset SSH_HARDEN_SYSTEMCTL SC_LOG

# 6) синтаксис правок
for f in node-agent.sh init-server.sh; do
  if bash -n "$HERE/../$f" 2>/dev/null; then ok "bash -n $f"; else bad "bash -n $f"; fi
done

echo "────────────────────────────────"
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" = 0 ]
