# Runbook: перенос `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `PROXY_URL` в credstore

## Что и зачем

Три ключа сейчас лежат plain-text в `/opt/vpn_billing/backend/.env`:

- `S3_ACCESS_KEY` / `S3_SECRET_KEY` — креды к бэкапному S3 (Selectel).
  Утечка = доступ к бэкапам БД.
- `PROXY_URL` — `http://user:pass@host:port` для бота. Утечка = чужой
  бот ходит через наш прокси-канал.

Цель — перенести их в `systemd-creds` (как `BOT_TOKEN`, `DB_PASS` и др.),
удалить из `.env`, обновить код чтения на `_secret(...)` вместо `_env(...)`.

`TURNSTILE_SITE_KEY` не трогаем — публичный ключ, ему в .env самое место.

**Время выполнения**: 10 минут.
**Downtime**: ~5 секунд на restart сервисов.

## Шаг 1. Зашифровать секреты в credstore

Для каждого из трёх ключей — отдельная команда (запись **только** этого
файла в credstore, остальные ключи не трогаются). Значения берутся из
текущего `.env` (уже открытого перед вами).

```bash
# S3_ACCESS_KEY (получить значение из .env)
S3_ACCESS_KEY_VALUE="$(grep '^S3_ACCESS_KEY=' /opt/vpn_billing/backend/.env | cut -d= -f2-)"
echo -n "$S3_ACCESS_KEY_VALUE" | sudo systemd-creds encrypt \
  --name=S3_ACCESS_KEY - /etc/credstore.encrypted/S3_ACCESS_KEY
unset S3_ACCESS_KEY_VALUE

# S3_SECRET_KEY
S3_SECRET_KEY_VALUE="$(grep '^S3_SECRET_KEY=' /opt/vpn_billing/backend/.env | cut -d= -f2-)"
echo -n "$S3_SECRET_KEY_VALUE" | sudo systemd-creds encrypt \
  --name=S3_SECRET_KEY - /etc/credstore.encrypted/S3_SECRET_KEY
unset S3_SECRET_KEY_VALUE

# PROXY_URL
PROXY_URL_VALUE="$(grep '^PROXY_URL=' /opt/vpn_billing/backend/.env | cut -d= -f2-)"
echo -n "$PROXY_URL_VALUE" | sudo systemd-creds encrypt \
  --name=PROXY_URL - /etc/credstore.encrypted/PROXY_URL
unset PROXY_URL_VALUE

# Проверка: все 3 файла появились в credstore, остальные ключи целы
sudo ls -la /etc/credstore.encrypted/
# Должны быть (среди прочего):
#   BOT_TOKEN, DB_PASS, ADMIN_SECRET, ADMIN_PASSWORD_HASH,
#   SESSION_SECRET, SERVERS_FERNET_KEY, PLATEGA_MERCHANT_ID,
#   PLATEGA_API_KEY, RESEND_API_KEY, TURNSTILE_SECRET_KEY,
#   → NEW: S3_ACCESS_KEY, S3_SECRET_KEY, PROXY_URL

# Smoke-check: расшифровка работает
sudo systemd-creds decrypt /etc/credstore.encrypted/S3_ACCESS_KEY - | head -c 4
# должны увидеть первые 4 символа ключа
```

## Шаг 2. Прописать LoadCredentialEncrypted в drop-in каждого юнита

Юниты, которые импортируют `config.py`:
- `sihaweb`, `sihabot`, `sihaadmin`, `sihaworker@`, `sihamigrate`,
  `sihabilling`, `sihanotify-balance`.

Для 4 «своих» юнитов (не в репе) — через `systemctl edit`:

```bash
for unit in sihaweb sihabot sihaadmin 'sihaworker@'; do
  sudo systemctl edit "${unit}.service"
  # В открывшемся редакторе добавить (в существующие drop-in или новые):
  #   [Service]
  #   LoadCredentialEncrypted=S3_ACCESS_KEY:/etc/credstore.encrypted/S3_ACCESS_KEY
  #   LoadCredentialEncrypted=S3_SECRET_KEY:/etc/credstore.encrypted/S3_SECRET_KEY
  #   LoadCredentialEncrypted=PROXY_URL:/etc/credstore.encrypted/PROXY_URL
done
```

Для 3 юнитов из репо (`sihamigrate`, `sihabilling`, `sihanotify-balance`) —
дописать эти строки в `scripts/systemd/*.service` и залить на прод через
`git pull` + `sudo cp`. **Не в этом runbook'е** — это код-изменение,
делается вместе с шагом 3 (обновление кода чтения) в общем коммите.

## Шаг 3. Обновить код чтения на `_secret(...)`

`grep -n 'S3_ACCESS_KEY\|S3_SECRET_KEY\|PROXY_URL' core/config.py` покажет
текущие строки. Обычно они выглядят как:

```python
S3_ACCESS_KEY = _env("S3_ACCESS_KEY")
S3_SECRET_KEY = _env("S3_SECRET_KEY")
PROXY_URL = _env("PROXY_URL")
```

(На момент написания этого runbook'а `S3_*` и `PROXY_URL` **не** объявлены
в `core/config.py` — их читают напрямую скрипты бэкапа / bot. Проверить
где они используются:

```bash
grep -rn 'S3_ACCESS_KEY\|S3_SECRET_KEY\|PROXY_URL' \
  /opt/vpn_billing/backend --include='*.py' | grep -v __pycache__
```

Скорее всего результат:
- `PROXY_URL` — в `bot/bot.py` или `core/http_client.py` через
  `os.getenv("PROXY_URL")`.
- `S3_*` — в скрипте бэкапа (не в этом репо, отдельный shell/python
  скрипт, дёргает через `os.getenv`).

Заменить `os.getenv("NAME")` на `config._secret("NAME")` (или добавить
`NAME = _secret("NAME")` в `core/config.py` и импортировать).

## Шаг 4. Убрать секреты из `.env`

**Только после того, как все юниты имеют `LoadCredentialEncrypted=` и
код перешёл на `_secret(...)`**:

```bash
# Бэкап .env перед правкой
sudo cp /opt/vpn_billing/backend/.env /opt/vpn_billing/backend/.env.bak.$(date +%Y%m%d)

# Удалить 3 строки
sudo sed -i '/^S3_ACCESS_KEY=/d' /opt/vpn_billing/backend/.env
sudo sed -i '/^S3_SECRET_KEY=/d' /opt/vpn_billing/backend/.env
sudo sed -i '/^PROXY_URL=/d'     /opt/vpn_billing/backend/.env

# Проверить
grep -E '^(S3_ACCESS_KEY|S3_SECRET_KEY|PROXY_URL)=' \
  /opt/vpn_billing/backend/.env
# → пусто (grep вернёт rc=1)
```

## Шаг 5. Применить

```bash
sudo systemctl daemon-reload
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2

# Проверка: без ошибок валидации
sudo journalctl -u sihaweb --since "1 min ago" --no-pager | tail -30

# Функциональная проверка (спусковой крючок для S3_*)
# запустить руками бэкап-скрипт и убедиться что успешно загружает в S3.
# Например (если есть отдельный юнит sihabackup.timer):
sudo systemctl start sihabackup.service
sudo journalctl -u sihabackup --since "1 min ago" | grep -iE 'upload|s3'
```

## Rollback

Если что-то сломалось, вернуть плейн-текст в `.env`:

```bash
sudo cp /opt/vpn_billing/backend/.env.bak.<дата> /opt/vpn_billing/backend/.env
# и откатить код чтения обратно на _env(...)
git revert <commit-hash-с-переходом-на-_secret>
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2
```

Секреты в `/etc/credstore.encrypted/` можно оставить — они безобидны;
следующая попытка миграции пропустит шаг 1.
