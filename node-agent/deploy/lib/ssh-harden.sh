#!/usr/bin/env bash
# ssh-harden.sh — общие функции «реально отключить вход по паролю» (sshd).
#
# ПРОБЛЕМА (боевой баг окт-2026): наш drop-in 99-custom.conf ставит
# `PasswordAuthentication no`, но на Ubuntu-облаках есть 50-cloud-init.conf с
# `PasswordAuthentication yes`. sshd читает `sshd_config.d/*.conf` по АЛФАВИТУ
# (50 РАНЬШЕ 99) и для каждого ключа берёт ПЕРВОЕ значение
# (man sshd_config: "the first obtained value will be used"). Итог: 50 (yes)
# побеждает 99 (no) → пароль по факту ОТКРЫТ, хотя агент «отключил».
#
# ПРИНЦИП ФИКСА: «проверяй эффект, а не верь файлу». Нейтрализуем любой
# конкурирующий `PasswordAuthentication yes` (кроме нашего keep-файла), запрещаем
# cloud-init включать его обратно, и в конце СВЕРЯЕМСЯ с `sshd -T` (эффективный
# конфиг — единственная правда). Только `yes`-строки комментим: `no` в других
# файлах безвредны (defense-in-depth) и не попадают под first-wins-ловушку.
#
# Функции чистые по отношению к путям — пути переопределяемы env для офлайн-теста
# (deploy/tests/test-ssh-harden.sh): SSH_HARDEN_SSHD_MAIN / _SSHD_DIR /
# _CLOUD_ROOT / _CLOUD_DIR. Источается и init-server.sh (новые ноды), и
# node-agent.sh (глаголы audit-ssh/harden-ssh для уже поднятых нод).

_SSHD_MAIN="${SSH_HARDEN_SSHD_MAIN:-/etc/ssh/sshd_config}"
_SSHD_DIR="${SSH_HARDEN_SSHD_DIR:-/etc/ssh/sshd_config.d}"
_CLOUD_ROOT="${SSH_HARDEN_CLOUD_ROOT:-/etc/cloud}"
_CLOUD_DIR="${SSH_HARDEN_CLOUD_DIR:-/etc/cloud/cloud.cfg.d}"

# Совпадает с незакомментированной строкой PasswordAuthentication yes (любой регистр/отступ).
_PWAUTH_YES_RE='^[[:space:]]*[Pp]assword[Aa]uthentication[[:space:]]+[Yy][Ee][Ss]([[:space:]]|$)'
_PWAUTH_ANY_RE='^[[:space:]]*[Pp]assword[Aa]uthentication[[:space:]]+'

# Все sshd-конфиги (main + .d/*.conf), по одному на строку.
_ssh_harden_files() {
  [ -f "$_SSHD_MAIN" ] && printf '%s\n' "$_SSHD_MAIN"
  local f
  for f in "$_SSHD_DIR"/*.conf; do [ -f "$f" ] && printf '%s\n' "$f"; done
}

# ssh_competing_pwauth_yes_files <keep_abspath> → файлы (кроме keep) с
# незакомментированным `PasswordAuthentication yes` (через пробел). Пусто = конкурентов нет.
ssh_competing_pwauth_yes_files() {
  local keep="$1" f out=""
  while IFS= read -r f; do
    [ "$f" = "$keep" ] && continue
    grep -qE "$_PWAUTH_YES_RE" "$f" 2>/dev/null && out="$out $f"
  done < <(_ssh_harden_files)
  printf '%s' "${out# }"
}

# ssh_neutralize_pwauth <keep_abspath> → комментирует `PasswordAuthentication yes`
# во ВСЕХ файлах кроме keep (бэкап <f>.imperiabak.<ts>, маркер для реверса/грепа).
# Печатает изменённые файлы (по одному на строку). Идемпотентно (после коммента
# строка начинается с '#' и под regex не попадает).
ssh_neutralize_pwauth() {
  local keep="$1" f
  while IFS= read -r f; do
    [ "$f" = "$keep" ] && continue
    grep -qE "$_PWAUTH_YES_RE" "$f" 2>/dev/null || continue
    cp -a "$f" "$f.imperiabak.$(date +%s)" 2>/dev/null || true
    sed -i -E "s|^([[:space:]]*[Pp]assword[Aa]uthentication[[:space:]]+[Yy][Ee][Ss].*)|# imperia-harden отключил (sshd first-wins): \1|" "$f"
    printf '%s\n' "$f"
  done < <(_ssh_harden_files)
}

# ssh_keep_set_no <keep_abspath> → гарантирует, что НАШ файл несёт
# `PasswordAuthentication no` (создаёт/правит; бэкап при правке). keep — единый авторитет.
ssh_keep_set_no() {
  local keep="$1"
  mkdir -p "$(dirname "$keep")" 2>/dev/null || true
  if [ -f "$keep" ] && grep -qE "$_PWAUTH_ANY_RE" "$keep" 2>/dev/null; then
    cp -a "$keep" "$keep.imperiabak.$(date +%s)" 2>/dev/null || true
    sed -i -E "s|^([[:space:]]*)[Pp]assword[Aa]uthentication[[:space:]]+.*|\1PasswordAuthentication no|" "$keep"
  elif [ -f "$keep" ]; then
    printf 'PasswordAuthentication no\n' >> "$keep"
  else
    printf 'PasswordAuthentication no\n' > "$keep"
  fi
}

# ssh_cloudinit_pwauth_off → не давать cloud-init снова включить пароль после ребута
# (ssh_pwauth: false). Только если cloud-init присутствует. Идемпотентно.
ssh_cloudinit_pwauth_off() {
  [ -d "$_CLOUD_ROOT" ] || return 0
  local f="$_CLOUD_DIR/99-imperia-ssh-pwauth.cfg"
  grep -q '^ssh_pwauth:' "$f" 2>/dev/null && return 0
  mkdir -p "$_CLOUD_DIR" 2>/dev/null || true
  printf '# imperia-harden: не давать cloud-init включать вход по паролю обратно\nssh_pwauth: false\n' > "$f" 2>/dev/null || true
}

# ssh_ensure_runtime_dir → гарантирует privilege-separation каталог sshd (/run/sshd).
# `sshd -t`/`sshd -T` падают «Missing privilege separation directory: /run/sshd», если
# его нет: /run — tmpfs, каталог создаёт юнит ssh при СТАРТЕ, а на свежей ноде (sshd в
# этой загрузке ещё не стартовал, либо каталог вычистился) его может не быть → ЛОЖНЫЙ
# «sshd -t: конфиг невалиден» (боевой кейс: Missing privilege separation directory).
# Путь переопределяем env для офлайн-теста. Идемпотентно, best-effort (не фейлит).
ssh_ensure_runtime_dir() {
  local d="${SSH_HARDEN_RUNTIME_DIR:-/run/sshd}"
  [ -d "$d" ] && return 0
  mkdir -p "$d" 2>/dev/null || true
  chmod 0755 "$d" 2>/dev/null || true
}

# ssh_effective_pwauth → ЭФФЕКТИВНОЕ значение PasswordAuthentication из `sshd -T`
# (единственная правда, независимо от порядка файлов). Пусто = sshd -T не отработал.
ssh_effective_pwauth() {
  command -v sshd >/dev/null 2>&1 || return 0
  ssh_ensure_runtime_dir
  sshd -T 2>/dev/null | awk 'tolower($1)=="passwordauthentication"{print tolower($2); exit}'
}

# ssh_socket_active → true/false: включена ли socket-активация sshd (`ssh.socket`,
# дефолт Ubuntu 24.04). Диагностика для audit-ssh. Env SSH_HARDEN_SYSTEMCTL — для теста.
ssh_socket_active() {
  local sc="${SSH_HARDEN_SYSTEMCTL:-systemctl}"
  "$sc" is-active --quiet ssh.socket 2>/dev/null && echo true || echo false
}

# ssh_prefer_persistent_sshd → перевести sshd с socket-активации (`ssh.socket`) на
# ПОСТОЯННЫЙ демон (`ssh.service`). ЗАЧЕМ: socket-активация под нагрузкой (рестарт xray на
# мелком origin) на миг не слушает → новый connect получает RST = `ECONNREFUSED`, что рвёт
# SSH-оркестрацию бэкенда (relink/restart-xui, боевой баг окт-2026). Постоянный sshd держит
# слушатель ВСЕГДА (SYN уходит в backlog → медленный accept, а не отказ). Идемпотентно:
# `ssh.socket` не активен → no-op (rc=1 = «не меняли»); активен → disable socket + restart +
# enable (rc=0 = «перевели»). ⚠️ ТЕКУЩАЯ SSH-сессия (через которую позвали harden-ssh)
# ПЕРЕЖИВАЕТ restart sshd — рестарт заменяет только слушателя, установленные соединения не
# рвутся. Порт НЕ трогаем (его меняет init-server.sh своим безусловным restart'ом).
# Env SSH_HARDEN_SYSTEMCTL — подмена systemctl для офлайн-теста.
ssh_prefer_persistent_sshd() {
  local sc="${SSH_HARDEN_SYSTEMCTL:-systemctl}"
  "$sc" is-active --quiet ssh.socket 2>/dev/null || return 1   # уже постоянный → ничего
  "$sc" disable --now ssh.socket >/dev/null 2>&1 || true
  "$sc" restart ssh >/dev/null 2>&1 || "$sc" restart sshd >/dev/null 2>&1 || true
  "$sc" enable  ssh >/dev/null 2>&1 || "$sc" enable  sshd >/dev/null 2>&1 || true
  return 0
}
