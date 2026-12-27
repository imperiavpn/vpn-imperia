#!/bin/bash
# Sprint 5.B: запуск Python-скрипта с доступом к systemd-credentials.
#
# Использование:
#   sudo bash /opt/vpn_billing/backend/scripts/run_with_creds.sh \
#     /opt/vpn_billing/backend/venv/bin/python /opt/vpn_billing/backend/billing.py
#
#   sudo bash run_with_creds.sh venv/bin/python scripts/encrypt_server_passwords.py
#   sudo bash run_with_creds.sh venv/bin/python scripts/hard_delete_user.py 12345
#
# Зачем нужен:
# config.py читает секреты из $CREDENTIALS_DIRECTORY — это переменная
# которую systemd инжектит в юниты с LoadCredentialEncrypted=. Ручной
# запуск из shell этой переменной не имеет → config падает с
# «BOT_TOKEN не задана» и т.д.
#
# systemd-run создаёт временный one-shot unit с теми же креднами что у
# sihaweb/sihabot и запускает в нём команду. --pty чтоб видеть stdout
# в терминале (для скриптов с input — psw prompts, confirm yes/no).

set -e

if [[ $EUID -ne 0 ]]; then
    echo "❌ Запусти под root: sudo bash $0 <args>"
    exit 1
fi

if [[ $# -lt 1 ]]; then
    echo "Использование: sudo bash $0 <команда> [аргументы]"
    echo "Пример: sudo bash $0 venv/bin/python billing.py"
    exit 1
fi

# Динамически собираем --property=LoadCredentialEncrypted=... по тому
# что реально лежит в /etc/credstore.encrypted/. Если файла нет — не
# добавляем (systemd-run упал бы).
PROPS=()
for f in /etc/credstore.encrypted/*; do
    [[ -f "$f" ]] || continue
    name=$(basename "$f")
    PROPS+=("--property=LoadCredentialEncrypted=${name}:${f}")
done

if [[ ${#PROPS[@]} -eq 0 ]]; then
    echo "⚠️  /etc/credstore.encrypted/ пуст — запускаю без credentials"
fi

# WorkingDirectory того же что у сервисов — чтобы load_dotenv нашёл .env
# (там осталась несекретная часть).
exec systemd-run \
    --pty --quiet --collect \
    --unit="run-with-creds-$$" \
    --working-directory=/opt/vpn_billing/backend \
    "${PROPS[@]}" \
    "$@"
