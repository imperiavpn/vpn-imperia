#!/bin/bash
# Sprint 5.B: bulk encrypt .env-секретов в systemd-credentials.
#
# Использование:
#   1. Сначала убедись что systemd-creds setup сделан (генерит host key):
#      systemd-creds setup
#      systemd-creds list   # должно показать ключ
#
#   2. Запусти этот скрипт от root:
#      sudo bash /opt/vpn_billing/backend/scripts/encrypt_env_secrets.sh
#
#   3. Добавь в systemd-юниты соответствующие LoadCredentialEncrypted=
#      (см. EXAMPLE_UNITS внизу).
#
#   4. systemctl daemon-reload && systemctl restart sihaweb sihaadmin sihabot sihaworker@1 sihaworker@2
#
#   5. После проверки что всё работает — удали зашифрованные ключи из .env:
#      • убери строки BOT_TOKEN=, DB_PASS=, ADMIN_*, PLATEGA_*, RESEND_*, SMTP_PASS, SERVERS_FERNET_KEY, TURNSTILE_SECRET_KEY
#      • оставь публичные/несекретные: REDIS_HOST, WEB_PORT, MAIN_DOMAIN, BOT_USERNAME, и т.п.
#
# Откат: если что-то пошло не так — верни ключи в .env, перезапусти сервисы.
# config._secret() сначала пробует creds, потом fallback на _env() — старая схема работает.

set -e

ENV_FILE="${1:-/opt/vpn_billing/backend/.env}"
CRED_DIR="/etc/credstore.encrypted"

if [[ ! -r "$ENV_FILE" ]]; then
    echo "❌ .env не найден: $ENV_FILE"
    exit 1
fi

mkdir -p "$CRED_DIR"
chmod 700 "$CRED_DIR"

# Список секретов которые шифруем. Должны совпадать с _secret(...) в config.py.
SECRETS=(
    BOT_TOKEN
    DB_PASS
    ADMIN_PASSWORD
    ADMIN_PASSWORD_HASH
    ADMIN_SECRET
    SERVERS_FERNET_KEY
    PLATEGA_MERCHANT_ID
    PLATEGA_API_KEY
    SMTP_PASS
    RESEND_API_KEY
    UNISENDER_API_KEY
    TURNSTILE_SECRET_KEY
)

encrypted=0
skipped=0

for name in "${SECRETS[@]}"; do
    # Достаём значение из .env (учитываем кавычки и export-форму)
    value=$(grep -E "^(export\s+)?${name}=" "$ENV_FILE" | head -1 \
            | sed -E "s/^(export\s+)?${name}=//; s/^[\"']//; s/[\"']\$//")
    if [[ -z "$value" ]]; then
        echo "  ⊘ ${name}: пусто в .env, пропускаю"
        ((skipped++)) || true
        continue
    fi
    out="${CRED_DIR}/${name}"
    if [[ -f "$out" ]]; then
        echo "  ⊘ ${name}: $out уже есть, пропускаю (удали вручную если нужно перезашифровать)"
        ((skipped++)) || true
        continue
    fi
    # systemd-creds encrypt пишет cipher в файл; --name= обязателен —
    # cipher привязан к имени, нельзя переименовать без перешифрования.
    printf '%s' "$value" | systemd-creds encrypt --name="$name" - "$out"
    chmod 600 "$out"
    echo "  ✓ ${name} → $out"
    ((encrypted++)) || true
done

echo ""
echo "Зашифровано: $encrypted, пропущено: $skipped"
echo ""
echo "──────────── Следующие шаги ────────────"
echo ""
echo "1. Добавь в /etc/systemd/system/sihaweb.service.d/limits.conf (или новый override):"
cat <<'EOF'

[Service]
LoadCredentialEncrypted=BOT_TOKEN:/etc/credstore.encrypted/BOT_TOKEN
LoadCredentialEncrypted=DB_PASS:/etc/credstore.encrypted/DB_PASS
LoadCredentialEncrypted=ADMIN_PASSWORD_HASH:/etc/credstore.encrypted/ADMIN_PASSWORD_HASH
LoadCredentialEncrypted=ADMIN_SECRET:/etc/credstore.encrypted/ADMIN_SECRET
LoadCredentialEncrypted=SERVERS_FERNET_KEY:/etc/credstore.encrypted/SERVERS_FERNET_KEY
LoadCredentialEncrypted=PLATEGA_MERCHANT_ID:/etc/credstore.encrypted/PLATEGA_MERCHANT_ID
LoadCredentialEncrypted=PLATEGA_API_KEY:/etc/credstore.encrypted/PLATEGA_API_KEY
LoadCredentialEncrypted=SMTP_PASS:/etc/credstore.encrypted/SMTP_PASS
LoadCredentialEncrypted=RESEND_API_KEY:/etc/credstore.encrypted/RESEND_API_KEY
LoadCredentialEncrypted=UNISENDER_API_KEY:/etc/credstore.encrypted/UNISENDER_API_KEY
LoadCredentialEncrypted=TURNSTILE_SECRET_KEY:/etc/credstore.encrypted/TURNSTILE_SECRET_KEY
EOF
echo ""
echo "   Те же строки добавь в sihaadmin.service.d, sihabot.service.d, sihaworker@.service.d"
echo "   (не во все нужны все секреты — например, sihabot не нужен PLATEGA_API_KEY, но безвредно)"
echo ""
echo "2. systemctl daemon-reload"
echo "3. systemctl restart sihaweb sihaadmin sihabot sihaworker@1 sihaworker@2"
echo ""
echo "4. Проверь логи — config._secret() должен молча подтянуть из creds:"
echo "   journalctl -u sihabot --since '1 min ago' | grep -i 'secret\\|cred\\|error'"
echo ""
echo "5. Когда убедился что работает — удали зашифрованные ключи из .env:"
echo "   sed -i.bak -E '/^(BOT_TOKEN|DB_PASS|ADMIN_PASSWORD|ADMIN_PASSWORD_HASH|ADMIN_SECRET|SERVERS_FERNET_KEY|PLATEGA_MERCHANT_ID|PLATEGA_API_KEY|SMTP_PASS|RESEND_API_KEY|UNISENDER_API_KEY|TURNSTILE_SECRET_KEY)=/d' $ENV_FILE"
echo "   (backup останется как $ENV_FILE.bak)"
echo "   Снова рестартни сервисы и проверь что работает."
