# VDS Resize: тюнинг конфигов после увеличения железа

Когда VDSina (или другой провайдер) увеличивает CPU/RAM/диск, **данные на
диске и сервисы продолжают работать** — но конфиги PostgreSQL, PgBouncer,
Redis, приложения остаются настроенными под СТАРЫЙ размер. Этот runbook —
точные команды для пере-настройки под каждый из размеров.

Принцип: **больше RAM = больше буферов = быстрее БД, меньше disk I/O**.
**Больше CPU = больше параллельных воркеров = больше RPS.**

## 🧠 Что и почему мы настраиваем

| Параметр | Зачем |
|---|---|
| **Postgres `shared_buffers`** | Кэш страниц БД в RAM. Чем больше — тем меньше read'ов с диска. Правило: ~25% RAM. |
| **Postgres `effective_cache_size`** | Подсказка planner'у сколько памяти доступно для кэша (включая OS page cache). ~75% RAM. Не выделяет память, только влияет на выбор планов запросов. |
| **Postgres `work_mem`** | Memory на operation (ORDER BY, hash joins) на коннект. Слишком много = OOM (запросы могут параллелиться). Правило: ~RAM_GB × 4 MB. |
| **Postgres `max_connections`** | Сколько одновременных коннектов. Через pgbouncer нам нужно мало (~50). |
| **PgBouncer `default_pool_size`** | Сколько backend-коннектов держим к Postgres на каждую БД. |
| **PgBouncer `max_client_conn`** | Сколько клиентов могут параллельно держать коннект к pgbouncer. |
| **App `DB_POOL_MAX`** | Сколько asyncpg-коннектов держит каждый воркер sihaweb/sihabot к pgbouncer. |
| **Redis `maxmemory`** | Сколько RAM Redis может занять. При достижении — eviction по LRU. |
| **uvicorn `--workers`** | Сколько процессов sihaweb для обработки HTTP. Каждый воркер = ~100 MB + DB-пул. Правило: 2 × CPU cores. |
| **pgbackrest `process-max`** | Параллельные потоки заливки backup'ов в S3. Привязано к CPU cores. |

## 📋 Pre-flight checklist (общий)

Перед resize:

```bash
# 1. Зафиксируйте текущее состояние — на случай проблем
free -h > /tmp/before-resize-free.txt
df -h > /tmp/before-resize-disk.txt
cat /proc/cpuinfo | grep -c processor > /tmp/before-resize-cpus.txt
systemctl list-units --type=service --state=active | grep -E 'siha|nginx|postgres|redis|pgbouncer|pgbackrest' > /tmp/before-resize-services.txt

# 2. Сделайте свежий backup на всякий случай
sudo -u postgres pgbackrest --stanza=sihavpn backup --type=full
sudo -u postgres pgbackrest --stanza=sihavpn info | tail -10
# Запомните: full backup ID (например 20260613-200904F)

# 3. Убедитесь что в проде нет активных пользователей в этот момент
# (или предупредите в TG-канале «техработы 5-10 мин»)
```

После resize VDSina **обычно перезагружает VM** автоматически. Ваш SSH разорвётся, через 2-5 минут можно зайти снова.

После reboot **сразу проверьте**:

```bash
# 1. Все сервисы поднялись
systemctl is-active sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 \
                   pgbouncer postgresql redis-server nginx

# 2. Сайт отвечает
curl -s -o /dev/null -w 'HTTP %{http_code}\n' https://sihavpn.site/

# 3. Новый размер железа
free -h
nproc
df -h /
```

Запомните вывод `nproc` и `free -h` — это ваш **текущий VDS-размер**, под который нужно тюнить.

---

# Раздел 1 — Тюнинг под **2 core / 4 GB / 50 GB**

(Это ваш текущий целевой размер.)

## 1.1. PostgreSQL tuning

```bash
sudo tee /etc/postgresql/16/main/conf.d/sihavpn-tuning.conf > /dev/null << 'EOF'
# SihaVPN PostgreSQL tuning для VDS 2 core / 4 GB.
# Управляется вручную через runbook docs/runbooks/vds-resize-tuning.md.

# Memory
shared_buffers = 1GB                # 25% от 4 GB
effective_cache_size = 3GB          # 75% от 4 GB (informational hint)
work_mem = 8MB                      # на operation на коннект
maintenance_work_mem = 256MB        # для VACUUM, CREATE INDEX, ALTER

# Connections
max_connections = 100               # с большим запасом — pgbouncer мультиплексирует

# WAL / checkpoint
wal_buffers = 16MB                  # дефолт автоматический, явно ОК для 4 GB
checkpoint_completion_target = 0.9  # размазать запись checkpoint по 90% интервала
min_wal_size = 1GB
max_wal_size = 4GB                  # рост max до next checkpoint

# Parallelism
max_worker_processes = 4
max_parallel_workers = 2            # параллельные query worker'ы (≤ CPU cores)
max_parallel_workers_per_gather = 2

# Random I/O cost (для SSD)
random_page_cost = 1.1              # дефолт 4.0 — слишком много для SSD

# Statistics
default_statistics_target = 100     # для лучших query plans

# Logging — slow queries для дальнейшей оптимизации
log_min_duration_statement = 500    # логировать запросы >500 ms
log_checkpoints = on
log_lock_waits = on
log_temp_files = 0                  # любой temp file → лог
EOF

# Применяем — нужен restart Postgres (shared_buffers требует cold restart)
sudo systemctl restart postgresql
sleep 5
sudo systemctl status postgresql --no-pager | head -5

# Проверка применилось ли:
sudo -u postgres psql -tA -c "SHOW shared_buffers; SHOW work_mem; SHOW max_connections;"
# Должно показать: 1GB | 8MB | 100
```

## 1.2. PgBouncer tuning

```bash
sudo tee -a /etc/pgbouncer/pgbouncer.ini > /dev/null << 'EOF'

; SihaVPN runtime tuning для VDS 2 core / 4 GB (Sprint 1.A.tuning).
; Управляется вручную через runbook docs/runbooks/vds-resize-tuning.md.
EOF

# Подставим новые значения через sed (заменяет существующие строки)
sudo sed -i 's/^default_pool_size = .*/default_pool_size = 40/' /etc/pgbouncer/pgbouncer.ini
sudo sed -i 's/^max_client_conn = .*/max_client_conn = 400/' /etc/pgbouncer/pgbouncer.ini

# Применить
sudo systemctl reload pgbouncer
# Проверить
sudo -u postgres psql -h 127.0.0.1 -p 6432 -d pgbouncer -c 'SHOW CONFIG;' 2>/dev/null | grep -E 'pool_size|max_client'
```

## 1.3. Redis tuning

```bash
# maxmemory — какую часть RAM можем дать Redis
sudo sed -i 's/^maxmemory .*/maxmemory 1gb/' /etc/redis/sihavpn-overrides.conf

sudo systemctl restart redis-server
sleep 2
redis-cli INFO memory | grep -E '^maxmemory:|^maxmemory_human:'
# maxmemory_human:1.00G
```

## 1.4. App tuning (.env + uvicorn)

```bash
# .env: увеличиваем asyncpg пул
sudo cp /opt/vpn_billing/backend/.env /opt/vpn_billing/backend/.env.before-tuning
sudo sed -i 's/^DB_POOL_MAX=.*/DB_POOL_MAX=15/' /opt/vpn_billing/backend/.env
sudo sed -i 's/^DB_POOL_MIN=.*/DB_POOL_MIN=3/' /opt/vpn_billing/backend/.env

# Проверить:
grep ^DB_POOL /opt/vpn_billing/backend/.env

# uvicorn для 2 ядер — 2 workers
# ВНИМАНИЕ: переход с web.py-режима (auto-reload) на uvicorn --workers требует
# изменения systemd-юнита. Делаем это аккуратно:

sudo cp /etc/systemd/system/sihaweb.service /etc/systemd/system/sihaweb.service.before-tuning

# Заменить ExecStart на uvicorn с workers
sudo sed -i 's|^ExecStart=.*|ExecStart=/opt/vpn_billing/backend/venv/bin/uvicorn web:app --host 0.0.0.0 --port 8000 --workers 2 --log-level info --proxy-headers --forwarded-allow-ips 127.0.0.1|' \
  /etc/systemd/system/sihaweb.service
# Также убираем WorkingDirectory если нет — добавляем
grep -q 'WorkingDirectory' /etc/systemd/system/sihaweb.service || \
  sudo sed -i '/^\[Service\]/a WorkingDirectory=/opt/vpn_billing/backend' \
  /etc/systemd/system/sihaweb.service

sudo systemctl daemon-reload
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2

# Проверка:
ps aux | grep -c uvicorn
# Должно быть 3+ (1 master + 2 worker для sihaweb + 1 для sihaadmin)

curl -s -o /dev/null -w 'HTTP %{http_code}\n' https://sihavpn.site/
# 200
```

## 1.5. pgbackrest tuning

```bash
sudo sed -i 's/^process-max=.*/process-max=2/' /etc/pgbackrest/pgbackrest.conf
# 2 потока — ровно под 2 CPU
```

## 1.6. Verify под 2/4

```bash
free -h
# Ожидаемо used примерно 1.5-2 GB, free 2+ GB

systemctl is-active sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 \
                   pgbouncer postgresql redis-server nginx

curl -s -o /dev/null -w 'HTTP %{http_code}\n' https://sihavpn.site/
# 200
```

---

# Раздел 2 — Тюнинг под **4 core / 8 GB / 150 GB**

(Применять перед рекламной кампанией при 5-10k активных юзеров.)

## 2.1. PostgreSQL

```bash
sudo tee /etc/postgresql/16/main/conf.d/sihavpn-tuning.conf > /dev/null << 'EOF'
# SihaVPN PostgreSQL tuning для VDS 4 core / 8 GB.

# Memory
shared_buffers = 2GB                # 25% от 8 GB
effective_cache_size = 6GB          # 75% от 8 GB
work_mem = 16MB                     # удвоено
maintenance_work_mem = 512MB

# Connections
max_connections = 150

# WAL
wal_buffers = 64MB                  # больше — лучше throughput на пиках
checkpoint_completion_target = 0.9
min_wal_size = 2GB
max_wal_size = 8GB

# Parallelism
max_worker_processes = 8
max_parallel_workers = 4            # = CPU cores
max_parallel_workers_per_gather = 2

# SSD
random_page_cost = 1.1
effective_io_concurrency = 200      # SSD умеет много параллельных IO

# Stats
default_statistics_target = 100

# Logging
log_min_duration_statement = 500
log_checkpoints = on
log_lock_waits = on
log_temp_files = 0
EOF

sudo systemctl restart postgresql
sleep 5
sudo -u postgres psql -tA -c "SHOW shared_buffers; SHOW work_mem; SHOW max_parallel_workers;"
# 2GB | 16MB | 4
```

## 2.2. PgBouncer

```bash
sudo sed -i 's/^default_pool_size = .*/default_pool_size = 80/' /etc/pgbouncer/pgbouncer.ini
sudo sed -i 's/^max_client_conn = .*/max_client_conn = 600/' /etc/pgbouncer/pgbouncer.ini
sudo systemctl reload pgbouncer
```

## 2.3. Redis

```bash
sudo sed -i 's/^maxmemory .*/maxmemory 3gb/' /etc/redis/sihavpn-overrides.conf
sudo systemctl restart redis-server
redis-cli INFO memory | grep maxmemory_human
# 3.00G
```

## 2.4. App

```bash
sudo sed -i 's/^DB_POOL_MAX=.*/DB_POOL_MAX=30/' /opt/vpn_billing/backend/.env
sudo sed -i 's/^DB_POOL_MIN=.*/DB_POOL_MIN=5/' /opt/vpn_billing/backend/.env

# uvicorn — 4 workers под 4 CPU
sudo sed -i 's|--workers 2|--workers 4|' /etc/systemd/system/sihaweb.service
sudo systemctl daemon-reload
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2

# arq workers — оставляем 2 (этого достаточно для бэка)
```

## 2.5. pgbackrest

```bash
sudo sed -i 's/^process-max=.*/process-max=4/' /etc/pgbackrest/pgbackrest.conf
```

## 2.6. ulimit / sysctl (для большего количества соединений)

```bash
# Открытых файлов на процесс. Дефолт 1024, маловато для multi-worker.
sudo tee /etc/security/limits.d/sihavpn.conf > /dev/null << 'EOF'
root soft nofile 65536
root hard nofile 65536
postgres soft nofile 65536
postgres hard nofile 65536
EOF

# Network tuning
sudo tee /etc/sysctl.d/99-sihavpn.conf > /dev/null << 'EOF'
# TCP backlog для пиковой нагрузки
net.core.somaxconn = 4096
net.ipv4.tcp_max_syn_backlog = 4096

# Меньше время в TIME_WAIT — освобождать сокеты быстрее
net.ipv4.tcp_fin_timeout = 15
net.ipv4.tcp_tw_reuse = 1

# Allow больше file descriptors глобально
fs.file-max = 200000

# VM overcommit для Redis
vm.overcommit_memory = 1
EOF

sudo sysctl -p /etc/sysctl.d/99-sihavpn.conf

# Перезагрузить сервисы чтобы они подобрали новые лимиты:
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 \
                       redis-server pgbouncer postgresql
```

## 2.7. Verify под 4/8

```bash
free -h
# used ~2-3 GB, free 5+ GB

cat /proc/$(pgrep -f uvicorn | head -1)/limits | grep "Max open files"
# Soft: 65536, Hard: 65536

ulimit -n
# 65536

curl -s -o /dev/null -w 'HTTP %{http_code}\n' https://sihavpn.site/
```

---

# Раздел 3 — Тюнинг под **6 core / 12 GB / 200 GB**

(Применять при ≥15k активных юзеров или если 4/8 начинает упираться.)

## 3.1. PostgreSQL

```bash
sudo tee /etc/postgresql/16/main/conf.d/sihavpn-tuning.conf > /dev/null << 'EOF'
# SihaVPN PostgreSQL tuning для VDS 6 core / 12 GB.

shared_buffers = 3GB                # 25% от 12 GB
effective_cache_size = 9GB          # 75% от 12 GB
work_mem = 24MB
maintenance_work_mem = 768MB

max_connections = 200

wal_buffers = 128MB
checkpoint_completion_target = 0.9
min_wal_size = 4GB
max_wal_size = 16GB

max_worker_processes = 12
max_parallel_workers = 6            # = CPU cores
max_parallel_workers_per_gather = 3

random_page_cost = 1.1
effective_io_concurrency = 200

default_statistics_target = 200     # точнее planner на бóльшем датасете

log_min_duration_statement = 500
log_checkpoints = on
log_lock_waits = on
log_temp_files = 0
EOF

sudo systemctl restart postgresql
```

## 3.2. PgBouncer

```bash
sudo sed -i 's/^default_pool_size = .*/default_pool_size = 120/' /etc/pgbouncer/pgbouncer.ini
sudo sed -i 's/^max_client_conn = .*/max_client_conn = 1000/' /etc/pgbouncer/pgbouncer.ini
sudo systemctl reload pgbouncer
```

## 3.3. Redis

```bash
sudo sed -i 's/^maxmemory .*/maxmemory 4gb/' /etc/redis/sihavpn-overrides.conf
sudo systemctl restart redis-server
```

## 3.4. App

```bash
sudo sed -i 's/^DB_POOL_MAX=.*/DB_POOL_MAX=50/' /opt/vpn_billing/backend/.env
sudo sed -i 's/^DB_POOL_MIN=.*/DB_POOL_MIN=10/' /opt/vpn_billing/backend/.env

# uvicorn — 6 workers
sudo sed -i 's|--workers [0-9]*|--workers 6|' /etc/systemd/system/sihaweb.service
sudo systemctl daemon-reload
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2

# arq workers — увеличиваем до 4 для параллелизма retry/xray-задач
# Это меняет переменную в group_vars/all.yml и применяется через Ansible:
sudo sed -i 's/^arq_worker_instances: .*/arq_worker_instances: 4/' \
  /opt/vpn_billing/backend/ansible/group_vars/all.yml
cd /opt/vpn_billing/backend/ansible
sudo ansible-playbook -i inventory.yml playbook.yml --tags arq
# Поднимется sihaworker@3, sihaworker@4
```

## 3.5. pgbackrest

```bash
sudo sed -i 's/^process-max=.*/process-max=6/' /etc/pgbackrest/pgbackrest.conf
```

## 3.6. sysctl (более агрессивные значения)

```bash
sudo tee /etc/sysctl.d/99-sihavpn.conf > /dev/null << 'EOF'
net.core.somaxconn = 8192
net.ipv4.tcp_max_syn_backlog = 8192
net.ipv4.tcp_fin_timeout = 15
net.ipv4.tcp_tw_reuse = 1
fs.file-max = 500000
vm.overcommit_memory = 1
# Больший read-buffer на сетевые сокеты
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
EOF
sudo sysctl -p /etc/sysctl.d/99-sihavpn.conf
```

---

# 📊 Шпаргалка-сравнение

| Параметр | 1/2 (start) | **2/4** | 4/8 | 6/12 | 8/16 |
|---|---|---|---|---|---|
| Postgres `shared_buffers` | 128MB | **1GB** | 2GB | 3GB | 4GB |
| Postgres `effective_cache_size` | 384MB | **3GB** | 6GB | 9GB | 12GB |
| Postgres `work_mem` | 4MB | **8MB** | 16MB | 24MB | 32MB |
| Postgres `max_connections` | 100 | **100** | 150 | 200 | 300 |
| Postgres `max_parallel_workers` | 1 | **2** | 4 | 6 | 8 |
| PgBouncer `default_pool_size` | 30 | **40** | 80 | 120 | 160 |
| PgBouncer `max_client_conn` | 300 | **400** | 600 | 1000 | 1500 |
| Redis `maxmemory` | 1GB | **1GB** | 3GB | 4GB | 6GB |
| App `DB_POOL_MAX` | 10 | **15** | 30 | 50 | 80 |
| uvicorn `--workers` | 1 (reload) | **2** | 4 | 6 | 8 |
| arq `arq_worker_instances` | 2 | **2** | 2 | 4 | 4 |
| pgbackrest `process-max` | 4 | **2** | 4 | 6 | 8 |

(Примечание: на 1 ядре `process-max=4` для pgbackrest — это **больше CPU**,
чем доступно; нормально для одиночной async-загрузки в S3 потому что
много IO-ожиданий. На 2+ ядрах лучше = числу ядер.)

---

# 🔄 Откат к предыдущему размеру (если что-то пошло не так)

```bash
# Восстановить старые конфиги из .before-tuning бэкапов
sudo cp /etc/pgbouncer/pgbouncer.ini.before-tuning /etc/pgbouncer/pgbouncer.ini 2>/dev/null
sudo cp /opt/vpn_billing/backend/.env.before-tuning /opt/vpn_billing/backend/.env 2>/dev/null
sudo cp /etc/systemd/system/sihaweb.service.before-tuning /etc/systemd/system/sihaweb.service 2>/dev/null

# Удалить tuning drop-in (вернётся к defaults)
sudo rm /etc/postgresql/16/main/conf.d/sihavpn-tuning.conf

# Откатить sysctl
sudo rm /etc/sysctl.d/99-sihavpn.conf
sudo rm /etc/security/limits.d/sihavpn.conf

# Перезагрузить всё
sudo systemctl daemon-reload
sudo systemctl restart postgresql pgbouncer redis-server \
                       sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2
sudo sysctl --system
```

---

# 🧪 Стресс-тест после tuning

После любого апгрейда хорошо прогнать smoke-тест нагрузки:

```bash
# Apache Bench — простой HTTP-тест на /api/auth/captcha (lightweight endpoint)
sudo apt install -y apache2-utils
ab -n 1000 -c 50 https://sihavpn.site/api/auth/captcha
# Смотрите:
#  - Time per request — должно быть <50 ms
#  - Failed requests — 0
#  - 99% percentile — <200 ms

# Если есть failed или latency >500 ms — что-то не оптимально, копаемся.
```

```bash
# Postgres под нагрузкой — pgbench (на тестовой БД)
sudo -u postgres createdb pgbench_test 2>/dev/null
sudo -u postgres pgbench -i -s 10 pgbench_test
sudo -u postgres pgbench -c 20 -j 4 -T 30 pgbench_test
# tps (transactions per second):
#  - 2/4: ожидаемо 200-400 tps
#  - 4/8: 500-1000 tps
#  - 6/12: 1000-2000 tps
sudo -u postgres dropdb pgbench_test
```

---

# 📝 Чек-лист после каждого апгрейда

- [ ] VDS reboot прошёл, все сервисы active
- [ ] HTTPS 200 на sihavpn.site
- [ ] Применён правильный раздел этого runbook'а (1, 2 или 3)
- [ ] `free -h` показывает что используется ожидаемая память
- [ ] Postgres `SHOW shared_buffers` соответствует новому размеру
- [ ] Старые конфиги сохранены как `.before-tuning` (для отката)
- [ ] Стресс-тест прошёл без failures
- [ ] Бот отвечает на `/start`
- [ ] Вход в админку работает
- [ ] pgbackrest успешный full backup сразу после tuning
- [ ] Запись в этот runbook: дата апгрейда, новый размер, тюнинг применён

# Журнал апгрейдов

| Дата | Старый размер | Новый размер | Применён раздел | Кто | Заметки |
| 2026-06-14 | 1/2/50 | 2/4/100 | 1 | вы | первый апгрейд, всё гладко |
