#!/bin/bash
# ============================================================================
# setup_node_ssh_key.sh — завести/обновить SSH-ключ бэкенда для нод (M4).
#
# Запускать НА БЭКЕНДЕ (биллинг-хост) от root. Идемпотентно.
#
# Что делает:
#   • Есть credstore NODE_SSH_KEY → REFRESH: выводит публичный ключ ИЗ credstore
#     (источник правды) и раскладывает его туда, откуда он раздаётся на ноды:
#     /root/backend_node_key.pub + (если это мастер) node-deploy-secrets.env.
#   • Нет ключа → спрашивает путь к СУЩЕСТВУЮЩЕМУ приватному ключу (переезд —
#     старые ноды продолжат работать) ИЛИ Enter = сгенерировать новый ed25519;
#     кладёт приватный в credstore (NODE_SSH_KEY), публичный — как выше.
#
# Публичный ключ (НЕ секрет) едет на ноды через deploy.sh (env BACKEND_NODE_PUBKEY,
# node-cmd.sh инжектит его в команду) — forced-command install-backend-key.sh на ноде
# ставит ИМЕННО этот нод-ограниченный ключ (agent-only), НЕ личный ключ входа на мастер.
#
# Config (env):
#   CRED_DIR              /etc/credstore.encrypted (где лежат зашифрованные секреты)
#   NODE_DEPLOY_SECRETS   /etc/appaz/node-deploy-secrets.env (мастер-кеш node-cmd.sh)
#   BACKEND_KEY_PATH      /root/backend_node_key (приватный на диске для ssh -i)
# ============================================================================
set -euo pipefail

CRED_DIR="${CRED_DIR:-/etc/credstore.encrypted}"
CRED="$CRED_DIR/NODE_SSH_KEY"
NODE_DEPLOY_SECRETS="${NODE_DEPLOY_SECRETS:-/etc/appaz/node-deploy-secrets.env}"
BACKEND_KEY_PATH="${BACKEND_KEY_PATH:-/root/backend_node_key}"
PUB_PATH="$BACKEND_KEY_PATH.pub"
KEY_COMMENT="backend@siha"

[ "$EUID" -eq 0 ] || { echo "❌ Запусти от root (credstore пишется root-only)"; exit 1; }
command -v systemd-creds >/dev/null 2>&1 || { echo "❌ нет systemd-creds (systemd 250+)"; exit 1; }
command -v ssh-keygen   >/dev/null 2>&1 || { echo "❌ нет ssh-keygen (openssh-client)"; exit 1; }

mkdir -p "$CRED_DIR"; chmod 700 "$CRED_DIR"

# Разложить публичный ключ ($1) туда, откуда он раздаётся на ноды.
distribute_pubkey() {
    local pub="$1"
    printf '%s\n' "$pub" > "$PUB_PATH"; chmod 644 "$PUB_PATH"
    echo "  ✓ публичный ключ → $PUB_PATH"
    # node-deploy-secrets.env (мастер-кеш node-cmd.sh) — только если это мастер
    # (каталог существует). node-cmd.sh всё равно засидит из $PUB_PATH, если файла нет.
    if [ -d "$(dirname "$NODE_DEPLOY_SECRETS")" ]; then
        touch "$NODE_DEPLOY_SECRETS"; chmod 600 "$NODE_DEPLOY_SECRETS"
        sed -i '/^BACKEND_NODE_PUBKEY=/d' "$NODE_DEPLOY_SECRETS"
        printf "BACKEND_NODE_PUBKEY='%s'\n" "$pub" >> "$NODE_DEPLOY_SECRETS"
        echo "  ✓ BACKEND_NODE_PUBKEY → $NODE_DEPLOY_SECRETS (node-cmd.sh подхватит)"
    else
        echo "  ⊘ $NODE_DEPLOY_SECRETS нет (это не мастер) — на мастере node-cmd.sh"
        echo "    сам засидит ключ из $PUB_PATH, либо скопируй туда $PUB_PATH."
    fi
}

# Вывести публичный ключ из приватного-файла ($1) как «тип материал КОММЕНТ».
# ssh-keygen -y на части версий возвращает pubkey УЖЕ с комментом приватника →
# берём только тип+материал ($1,$2) и добавляем ОДИН свой коммент (иначе задваивается).
pub_from_private() {
    local raw; raw="$(ssh-keygen -y -f "$1")" || return 1
    [ -n "$raw" ] || return 1
    # shellcheck disable=SC2086
    set -- $raw
    printf '%s %s %s\n' "$1" "$2" "$KEY_COMMENT"
}

NEW_KEY=0

if [ -f "$CRED" ]; then
    # ── REFRESH: ключ уже в credstore → вынуть pubkey из него (источник правды) ──
    echo "✓ credstore NODE_SSH_KEY уже есть — режим refresh (раскладываю публичный ключ)."
    tmp="$(mktemp)"; chmod 600 "$tmp"
    trap 'shred -u "$tmp" 2>/dev/null || rm -f "$tmp"' EXIT
    systemd-creds decrypt --name=NODE_SSH_KEY "$CRED" "$tmp"
    PUB="$(pub_from_private "$tmp")" || { echo "❌ не смог вывести pubkey из credstore"; exit 1; }
    [ -n "$PUB" ] || { echo "❌ пустой pubkey из credstore"; exit 1; }
    shred -u "$tmp" 2>/dev/null || rm -f "$tmp"; trap - EXIT
    distribute_pubkey "$PUB"
    echo ""
    echo "Готово. Ничего в юнитах менять не нужно (ключ уже подключён)."
    echo "Публичный ключ бэкенда:"
    echo "  $PUB"
    exit 0
fi

# ── Ключа нет: ввести существующий (переезд) или сгенерировать новый ──────────
echo "На бэкенде НЕТ нод-ключа (credstore $CRED)."
echo "  • Путь к СУЩЕСТВУЮЩЕМУ приватному ключу — при переезде на новый хост"
echo "    (старые ноды продолжат принимать бэкенд без ре-энроллмента)."
echo "  • Enter — сгенерировать новый ed25519 (новым нодам ок; старые надо ре-энроллить)."
printf "Путь к приватному ключу [Enter=сгенерировать]: "
read -r KEYPATH || KEYPATH=""

if [ -n "$KEYPATH" ]; then
    [ -r "$KEYPATH" ] || { echo "❌ не читается: $KEYPATH"; exit 1; }
    ssh-keygen -y -f "$KEYPATH" >/dev/null 2>&1 || { echo "❌ не приватный SSH-ключ (или под паролем): $KEYPATH"; exit 1; }
    systemd-creds encrypt --name=NODE_SSH_KEY "$KEYPATH" "$CRED"
    chmod 600 "$CRED"
    # приватный на диск (для ssh -i), если это не он же
    if [ "$KEYPATH" != "$BACKEND_KEY_PATH" ]; then
        install -m 600 "$KEYPATH" "$BACKEND_KEY_PATH"
    fi
    PUB="$(pub_from_private "$BACKEND_KEY_PATH")" || { echo "❌ не смог вывести pubkey"; exit 1; }
    echo "  ✓ приватный ключ зашифрован в credstore ($CRED) из $KEYPATH"
else
    [ -f "$BACKEND_KEY_PATH" ] && { echo "❌ $BACKEND_KEY_PATH уже есть — укажи его путём выше или удали"; exit 1; }
    ssh-keygen -t ed25519 -N '' -C "$KEY_COMMENT" -f "$BACKEND_KEY_PATH" >/dev/null
    chmod 600 "$BACKEND_KEY_PATH"
    systemd-creds encrypt --name=NODE_SSH_KEY "$BACKEND_KEY_PATH" "$CRED"
    chmod 600 "$CRED"
    PUB="$(cat "$PUB_PATH")"
    NEW_KEY=1
    echo "  ✓ сгенерирован новый ed25519 → $BACKEND_KEY_PATH, зашифрован в credstore ($CRED)"
fi

distribute_pubkey "$PUB"

echo ""
echo "──────────── Следующие шаги (минимум телодвижений) ────────────"
echo ""
echo "1. Подключи секрет к юнитам, читающим config.py (минимум — sihaadmin;"
echo "   для полноты — sihaweb/sihabot/sihaworker@/sihamigrate). Drop-in:"
echo "     systemctl edit sihaadmin.service"
echo "   [Service]"
echo "   LoadCredentialEncrypted=NODE_SSH_KEY:$CRED"
echo ""
echo "2. systemctl daemon-reload"
echo "3. systemctl restart sihaadmin   # (+ остальные, если добавлял им)"
echo ""
echo "4. Проверь, что бэкенд видит ключ (нет ошибки 'NODE_SSH_KEY не задан'):"
echo "   journalctl -u sihaadmin --since '1 min ago' | grep -i 'node_ssh\\|NODE_SSH'"
echo ""
if [ "$NEW_KEY" = 1 ]; then
    echo "⚠ Сгенерирован НОВЫЙ ключ — существующие ноды его пока НЕ принимают."
    echo "  Для каждой ноды один раз: deploy.sh с env BACKEND_NODE_PUBKEY (node-cmd.sh"
    echo "  инжектит сам), либо на ноде:"
    echo "    AGENT_PATH=<путь>/node-agent.sh bash install-backend-key.sh '$PUB'"
    echo ""
fi
echo "Публичный ключ бэкенда (forced-command, для install-backend-key.sh):"
echo "  $PUB"
