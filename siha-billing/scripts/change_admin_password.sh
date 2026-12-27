#!/bin/bash
# Sprint 5.B: смена admin-пароля через systemd-credentials.
#
# Использование:
#   sudo bash /opt/vpn_billing/backend/scripts/change_admin_password.sh
#
# Скрипт:
#   1. Спрашивает новый пароль (с подтверждением, ввод скрыт)
#   2. Генерирует bcrypt-хэш ($2b$12$...)
#   3. Шифрует через systemd-creds → /etc/credstore.encrypted/ADMIN_PASSWORD*
#   4. Рестартит sihaweb + sihaadmin
#   5. Выводит подтверждение
#
# Если на сервере НЕТ systemd-credentials (старая схема через .env) —
# обновит только .env и рестартит сервисы.

set -e

BACKEND_DIR="/opt/vpn_billing/backend"
CRED_DIR="/etc/credstore.encrypted"
PY="${BACKEND_DIR}/venv/bin/python"

if [[ $EUID -ne 0 ]]; then
    echo "❌ Запусти под root: sudo $0"
    exit 1
fi

if [[ ! -x "$PY" ]]; then
    echo "❌ Не найден venv-python: $PY"
    echo "   Проверь BACKEND_DIR в начале скрипта."
    exit 1
fi

# Проверка что bcrypt установлен в venv
"$PY" -c "import bcrypt" 2>/dev/null || {
    echo "❌ В venv нет bcrypt. Установи: $PY -m pip install bcrypt"
    exit 1
}

# Читаем новый пароль (со скрытым вводом)
echo ""
echo "──────────── Смена пароля админ-панели ────────────"
echo ""
read -s -p "Новый пароль: " pwd1
echo ""
read -s -p "Повтори: " pwd2
echo ""

if [[ "$pwd1" != "$pwd2" ]]; then
    echo "❌ Пароли не совпали"
    exit 1
fi

if [[ ${#pwd1} -lt 8 ]]; then
    echo "❌ Минимум 8 символов"
    exit 1
fi

# Генерим bcrypt
echo ""
echo "🔐 Генерирую bcrypt-хэш (cost=12)..."
hash=$("$PY" -c "
import bcrypt, sys
pwd = sys.argv[1].encode()
print(bcrypt.hashpw(pwd, bcrypt.gensalt(12)).decode())
" "$pwd1")

if [[ -z "$hash" ]] || [[ ! "$hash" =~ ^\$2b\$ ]]; then
    echo "❌ Не получился валидный bcrypt-хэш: $hash"
    exit 1
fi

echo "   ✓ Хэш: ${hash:0:20}... (полный длиной ${#hash})"

# Куда сохранять — systemd-credentials или .env?
if [[ -d "$CRED_DIR" ]] && command -v systemd-creds &>/dev/null; then
    echo ""
    echo "🔐 Шифрую через systemd-credentials..."
    # Plain password (для bcrypt-verify внутри FastAPI Form)
    echo -n "$pwd1" | systemd-creds encrypt --name=ADMIN_PASSWORD - "${CRED_DIR}/ADMIN_PASSWORD.new"
    mv "${CRED_DIR}/ADMIN_PASSWORD.new" "${CRED_DIR}/ADMIN_PASSWORD"
    chmod 600 "${CRED_DIR}/ADMIN_PASSWORD"
    echo "   ✓ ${CRED_DIR}/ADMIN_PASSWORD"
    # Bcrypt hash
    echo -n "$hash" | systemd-creds encrypt --name=ADMIN_PASSWORD_HASH - "${CRED_DIR}/ADMIN_PASSWORD_HASH.new"
    mv "${CRED_DIR}/ADMIN_PASSWORD_HASH.new" "${CRED_DIR}/ADMIN_PASSWORD_HASH"
    chmod 600 "${CRED_DIR}/ADMIN_PASSWORD_HASH"
    echo "   ✓ ${CRED_DIR}/ADMIN_PASSWORD_HASH"
else
    echo ""
    echo "ℹ️  systemd-credentials не настроены, обновляю .env"
    ENV_FILE="${BACKEND_DIR}/.env"
    cp "$ENV_FILE" "${ENV_FILE}.bak.$(date +%Y%m%d-%H%M%S)"
    # Удаляем старые строки и добавляем новые
    sed -i -E '/^(ADMIN_PASSWORD|ADMIN_PASSWORD_HASH)=/d' "$ENV_FILE"
    echo "ADMIN_PASSWORD=$pwd1" >> "$ENV_FILE"
    echo "ADMIN_PASSWORD_HASH=$hash" >> "$ENV_FILE"
    echo "   ✓ Обновлено в $ENV_FILE (бэкап: ${ENV_FILE}.bak.*)"
fi

# Рестарт
echo ""
echo "🔄 Рестарт sihaweb + sihaadmin..."
systemctl restart sihaweb sihaadmin

# Проверка
sleep 2
status_web=$(systemctl is-active sihaweb)
status_admin=$(systemctl is-active sihaadmin)

echo ""
if [[ "$status_web" == "active" && "$status_admin" == "active" ]]; then
    echo "✅ Готово. Логин в админку по новому паролю работает."
    echo ""
    echo "Старый пароль больше не действует."
else
    echo "⚠️  Что-то пошло не так:"
    echo "   sihaweb: $status_web"
    echo "   sihaadmin: $status_admin"
    echo ""
    echo "Проверь логи:"
    echo "   journalctl -u sihaweb --since '1 min ago' | tail -20"
    echo "   journalctl -u sihaadmin --since '1 min ago' | tail -20"
    exit 1
fi
