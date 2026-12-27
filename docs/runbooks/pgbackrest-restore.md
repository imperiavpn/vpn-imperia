# Disaster Recovery: восстановление БД из pgBackRest

Runbook для восстановления PostgreSQL-БД SihaVPN из backup'ов в Selectel S3.
Все команды копируются и выполняются буквально. Где нужно подставить
значение — `<...>` обозначает плейсхолдер.

**Когда читать:** прод сломался. Не тратьте время на чтение целиком —
сразу прыгайте в нужный сценарий по симптомам ниже.

## ⚡ Быстрая навигация по симптомам

| Симптом | Сценарий |
|---|---|
| Случайно `DROP TABLE` / `UPDATE без WHERE` / битая миграция | **A** — Point-in-Time Recovery (PITR) |
| Postgres не стартует / БД повреждена | **B** — Full restore на тот же VDS |
| VDS умер целиком / новый сервер | **C** — Full restore на новый VDS |
| Хочу проверить что backup живой | **D** — Smoke verify (без даунтайма) |

## 🧰 Pre-flight checklist (общий для всех сценариев)

Перед началом убедитесь:

```bash
# 1. У вас есть Secret Key от Selectel S3 (НЕ в git, держите в надёжном месте)
# 2. У вас есть .env проекта (содержит DB_PASS, ADMIN_PASSWORD и т.д.)
# 3. SSH-доступ к VDS (или к новому VDS для сценария C)
# 4. Версия Postgres совпадает между backup и target (видна в pgbackrest info)
```

Если поднимаете НА НОВОЙ машине — поставьте сначала те же версии:

```bash
sudo apt update
sudo apt install -y postgresql-16 pgbackrest python3-venv
# Останавливаем чтобы не мешал восстановлению
sudo systemctl stop postgresql
```

---

## A) Point-in-Time Recovery (PITR)

**Когда применять:** случайный `DROP TABLE`, битая миграция, неправильный
массовый `UPDATE`. Хотим откатить БД ровно на момент **до** инцидента.

**RTO:** 15-30 минут. **Потеря данных:** от момента инцидента до текущего
момента (т.е. вся работа после инцидента откатится).

### A.1. Определите целевое время

```bash
# Точно знаем когда был инцидент? — этим временем и пользуемся.
# Если нет — посмотрите в audit-логи / логи приложения / Sentry.

# Время в UTC! Не MSK!
# Например: инцидент в 14:32 MSK = 11:32 UTC.
# Для безопасности — берите минусом 1-2 минуты до инцидента.

TARGET_TIME="2026-06-13 11:30:00+00"   # ← подставьте своё
```

### A.2. Остановите ВСЕ сервисы, использующие БД

```bash
sudo systemctl stop sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2
# Cron-таски тоже остановите (закомментируйте billing и traffic_collector)
sudo crontab -u root -e
# Закомментируйте строки с billing.py / traffic_collector.py
```

Можно оставить nginx работающим — он будет отдавать 502 пока всё не поднимется.

### A.3. Сохраните текущее состояние (на случай отката отката)

```bash
sudo systemctl stop postgresql
sudo cp -a /var/lib/postgresql/16/main /var/lib/postgresql/16/main.before-pitr
```

### A.4. Выполните PITR

```bash
# Удалить текущий data dir (он будет восстановлен из backup)
sudo rm -rf /var/lib/postgresql/16/main/*

# Восстановить из последнего backup + проиграть WAL до целевого времени
sudo -u postgres pgbackrest --stanza=sihavpn \
  --type=time --target="$TARGET_TIME" \
  --target-action=promote \
  restore

# Запустить Postgres
sudo systemctl start postgresql

# Подождать пока Postgres проиграет WAL и promote'нется
sleep 10
sudo journalctl -u postgresql --since "2 min ago" --no-pager | tail -30
# Ожидаемо в конце: "database system is ready to accept connections"
```

### A.5. Verify восстановления

```bash
# Подключитесь к БД и проверьте, что данные на нужном моменте
sudo -u postgres psql -d sihavpn -c "SELECT NOW();"
# Это текущее время, не время восстановления — это нормально

# Проверьте таблицу которая была повреждена:
sudo -u postgres psql -d sihavpn -c "SELECT COUNT(*) FROM users;"
sudo -u postgres psql -d sihavpn -c "SELECT MAX(created_at) FROM transactions;"
# MAX(created_at) должен быть ≤ TARGET_TIME (с поправкой на TZ)
```

### A.6. Cutover — поднимите сервисы обратно

```bash
sudo systemctl start sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2
sudo crontab -u root -e
# Раскомментируйте billing.py / traffic_collector.py
```

### A.7. Smoke-тест

```bash
curl -s -o /dev/null -w 'HTTP %{http_code}\n' https://sihavpn.site/
# 200
curl -s -o /dev/null -w 'HTTP %{http_code}\n' https://sihavpn.site/api/auth/captcha
# 200
```

### A.8. После успеха — удалите бэкап старого data dir

```bash
sudo rm -rf /var/lib/postgresql/16/main.before-pitr
```

### A.9. ⚠️ КРИТИЧНО: ИНИЦИАЛИЗИРОВАТЬ НОВУЮ TIMELINE

После PITR Postgres создаёт новую timeline (например timeline 2). Старая
timeline 1 в S3 больше не валидна как «текущая». Нужно сделать новый full
backup:

```bash
sudo -u postgres pgbackrest --stanza=sihavpn backup --type=full
```

Без этого следующие WAL не будут уметь восстанавливаться (mismatch
timeline). **Без этого шага DR-цепочка разорвана.**

---

## B) Full restore на ТОТ ЖЕ VDS

**Когда применять:** Postgres data dir повреждён (filesystem corruption,
случайно сломали data dir, etc), но сам VDS живой.

**RTO:** 15-30 минут.

```bash
# 1. Остановить всё
sudo systemctl stop sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 postgresql

# 2. Сохранить старое (на всякий)
sudo mv /var/lib/postgresql/16/main /var/lib/postgresql/16/main.broken

# 3. Восстановить из LAST backup
sudo -u postgres pgbackrest --stanza=sihavpn restore

# 4. Стартовать Postgres
sudo systemctl start postgresql
sleep 10
sudo journalctl -u postgresql --since "2 min ago" | grep -i "ready to accept"

# 5. Verify
sudo -u postgres psql -d sihavpn -c "SELECT COUNT(*) FROM users;"

# 6. Cutover
sudo systemctl start sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2

# 7. Smoke
curl -s -o /dev/null -w 'HTTP %{http_code}\n' https://sihavpn.site/

# 8. Если всё ОК — удалить старое
sudo rm -rf /var/lib/postgresql/16/main.broken
```

**Замечание:** при `restore` без `--type=time` восстанавливается
последний backup + ALL WAL до конечной точки. Это означает потерю данных
≤ archive_timeout (~5 минут) — то, что не успело быть в S3 на момент
поломки.

---

## C) Full restore на НОВЫЙ VDS

**Когда применять:** VDSina-Moscow сгорел / SSH недоступен / massive corruption.

**RTO:** 1-2 часа (включая поднятие нового VDS, установку всего стека).

### C.1. Поднимите новый VDS

- Ubuntu 24.04 LTS, минимум 4 GB RAM, 50 GB disk
- Свяжите домен sihavpn.site с новым IP (Cloudflare DNS update)

### C.2. Установите базовые пакеты

```bash
sudo apt update
sudo apt install -y postgresql-16 pgbackrest python3-venv git nginx \
                    pgbouncer redis-server certbot python3-certbot-nginx \
                    python3-certbot-dns-cloudflare
sudo systemctl stop postgresql   # пока не восстановили — не нужен
```

### C.3. Клонируйте репозиторий и поставьте Ansible

```bash
sudo mkdir -p /opt/vpn_billing
sudo git clone git@github.com:MuhammadAmadi/vpn-billing.git /opt/vpn_billing/backend
cd /opt/vpn_billing/backend
sudo python3 -m venv venv
sudo venv/bin/pip install -r requirements.txt
sudo apt install -y ansible
sudo ansible-galaxy collection install community.general
```

### C.4. Восстановите .env

Возьмите `.env` из вашего secure-backup'а (НЕ из git). Обязательно должны
быть актуальные: BOT_TOKEN, DB_PASS, ADMIN_PASSWORD, ADMIN_SECRET,
SESSION_SECRET, RESEND_API_KEY, PLATEGA_*.

```bash
sudo cp /path/to/your/backup/.env /opt/vpn_billing/backend/.env
sudo chown root:root /opt/vpn_billing/backend/.env
sudo chmod 600 /opt/vpn_billing/backend/.env
```

### C.5. Восстановите pgbackrest config + Secret Key

```bash
sudo mkdir -p /etc/pgbackrest
sudo cp /opt/vpn_billing/backend/ansible/roles/pgbackrest/templates/pgbackrest.conf.j2 \
        /etc/pgbackrest/pgbackrest.conf
# Конвертировать Jinja-шаблон в реальный файл (заменить переменные руками)
# Самое важное: впишите ваш S3 Secret Key вместо __FILL_S3_SECRET__
sudo nano /etc/pgbackrest/pgbackrest.conf
# Замените все {{ pgbackrest_* }} на актуальные значения из group_vars/all.yml
# или просто скопируйте config с старого VDS если есть бэкап.
sudo chown postgres:postgres /etc/pgbackrest/pgbackrest.conf
sudo chmod 600 /etc/pgbackrest/pgbackrest.conf

# Также создайте директории
sudo mkdir -p /var/log/pgbackrest /var/lib/pgbackrest /var/spool/pgbackrest
sudo chown postgres:postgres /var/log/pgbackrest /var/lib/pgbackrest /var/spool/pgbackrest
sudo chmod 750 /var/log/pgbackrest /var/lib/pgbackrest /var/spool/pgbackrest
```

### C.6. Создайте пустой Postgres-cluster, потом восстановите поверх

```bash
# 1. Постгрес уже инициализирован apt'ом (создаст /var/lib/postgresql/16/main).
#    Очистим его — будем заливать из backup.
sudo systemctl stop postgresql
sudo rm -rf /var/lib/postgresql/16/main/*

# 2. Восстановить из последнего S3-backup
sudo -u postgres pgbackrest --stanza=sihavpn restore

# 3. Стартовать
sudo systemctl start postgresql
sleep 15
sudo journalctl -u postgresql --since "2 min ago" | grep -iE 'ready|error|fatal'

# 4. Проверка
sudo -u postgres psql -d sihavpn -c "SELECT COUNT(*) FROM users;"
sudo -u postgres psql -d sihavpn -c "SELECT MAX(created_at) FROM transactions;"
```

### C.7. Подымите весь стек через Ansible

```bash
cd /opt/vpn_billing/backend/ansible
ansible-playbook -i inventory.yml playbook.yml
# Подождать. Эта команда:
#  - common: apt, venv, requirements
#  - redis: установит и запустит
#  - pgbouncer: установит, сгенерит userlist (читает из .env)
#  - arq_worker: systemd unit + 2 инстанса
#  - sihaadmin: systemd unit на :8001
#  - pgbackrest: уже установлен и работает — будет skip
```

### C.8. Восстановите nginx-конфиг

```bash
sudo cp /opt/vpn_billing/backend/ansible/roles/.../nginx-template.conf \
        /etc/nginx/sites-available/sihavpn.site
# Если шаблона нет — восстановите из git-истории / своего бэкапа.
# Главное:
#   - server_name sihavpn.site
#   - location /admin → 127.0.0.1:8001
#   - location / → 127.0.0.1:8000
#   - SSL via Certbot

sudo ln -sf /etc/nginx/sites-available/sihavpn.site \
            /etc/nginx/sites-enabled/sihavpn.site
sudo certbot --nginx -d sihavpn.site --non-interactive --agree-tos \
             -m support@sihavpn.site
sudo nginx -t && sudo systemctl reload nginx
```

### C.9. Стартуйте sihaweb / sihabot

```bash
sudo systemctl start sihaweb sihabot sihaadmin
sudo systemctl enable sihaweb sihabot sihaadmin

# Восстановите cron'ы:
sudo crontab -e
# Добавить:
#   0 0 * * * cd /opt/vpn_billing/backend && venv/bin/python billing.py
#   0 * * * * cd /opt/vpn_billing/backend && venv/bin/python traffic_collector.py
#
sudo crontab -u postgres -e
# Добавить pgbackrest cron как в шаге 1.E.3
```

### C.10. Smoke и обновить DNS

```bash
curl -s -o /dev/null -w 'HTTP %{http_code}\n' https://sihavpn.site/
# 200
# Telegram-бот должен заработать (проверьте /start)
```

### C.11. ВАЖНО: новый full backup

```bash
sudo -u postgres pgbackrest --stanza=sihavpn backup --type=full
```

Иначе цепочка WAL-restore сломается при будущей катастрофе.

---

## D) Smoke verify (без даунтайма прода)

**Когда применять:** периодически (раз в неделю/месяц) хотите убедиться,
что backup-цепочка реально рабочая.

```bash
# 1. Проверить что pgbackrest видит backup + WAL
sudo -u postgres pgbackrest --stanza=sihavpn info
# status: ok
# Должен быть хотя бы один full backup
# wal archive min/max — диапазон должен быть актуальный

# 2. Verify-команда — проверяет checksums локально + читает headers из S3
sudo -u postgres pgbackrest --stanza=sihavpn check
# Должно завершиться успешно
```

**Полный verify с локальным restore** (по-хорошему раз в месяц):

```bash
# На ТЕСТОВОМ VDS (не на проде!) выполните полный сценарий C
# Или на этом же VDS если есть свободный диск ≥ 50GB:
sudo mkdir -p /tmp/pgbackrest-test-restore
sudo chown postgres:postgres /tmp/pgbackrest-test-restore
sudo -u postgres pgbackrest --stanza=sihavpn \
  --pg1-path=/tmp/pgbackrest-test-restore restore
# Если этот рестор успешно завершился — backup рабочий.
sudo rm -rf /tmp/pgbackrest-test-restore
```

---

## Частые ошибки

### `ERROR: [055]: unable to load info file '...'`

Не можем прочитать backup-метаданные из S3. Скорее всего:
- Неверный S3 Secret Key в config
- Нет доступа к bucket
- Networking issue до Selectel

Проверка:
```bash
sudo -u postgres pgbackrest --stanza=sihavpn info 2>&1 | head -20
```

### `ERROR: [056]: WAL segment X not found`

Какой-то WAL потерялся между backup и сейчас. PITR на этот момент
невозможен. Только последний full backup без WAL replay:
```bash
sudo -u postgres pgbackrest --stanza=sihavpn restore --type=immediate
```

### Postgres не стартует после restore

```bash
sudo tail -100 /var/log/postgresql/postgresql-16-main.log
```

Чаще всего: permissions на /var/lib/postgresql. Должно быть owner postgres:postgres.
```bash
sudo chown -R postgres:postgres /var/lib/postgresql/16/main
sudo systemctl start postgresql
```

### "could not open file ... archive_status/X.ready"

WAL подвис в archive_status. Можно вручную попробовать push:
```bash
sudo -u postgres pgbackrest --stanza=sihavpn archive-push \
  /var/lib/postgresql/16/main/pg_wal/<WAL_FILE>
```

---

## Контакт-лист на случай реального DR

- **Selectel support** (если bucket недоступен): https://my.selectel.ru → Поддержка
- **Cloudflare support** (если DNS-проблема): https://dash.cloudflare.com → Help
- **VDSina support** (если новый VDS нужен): https://vdsina.ru/account
- **Postgres docs PITR**: https://www.postgresql.org/docs/16/continuous-archiving.html
- **pgBackRest docs**: https://pgbackrest.org/user-guide.html

## Поминки backup'а

Раз в квартал устраивайте «DR-учения»:
1. Поднимите тестовый VDS
2. Выполните Сценарий C от начала до конца
3. Зафиксируйте время (RTO)
4. Удалите тестовый VDS
5. Запишите время в этот runbook — если RTO растёт, надо тюнить

Последние замеры RTO:

| Дата | RTO | Кто делал | Заметки |
|---|---|---|---|
| <впервые после первого backup'а> | _ | _ | _ |
