# SihaVPN — VPN-биллинг

Продакшн-биллинг VPN-сервиса: FastAPI-веб + Telegram-бот + arq-воркеры,
поверх PostgreSQL и Redis, интеграция с 3x-ui / Xray-панелями.

Все процессы сейчас работают **от root** (systemd-юниты `sihaweb`, `sihabot`,
`sihaadmin`, `sihaworker@1`, `sihaworker@2`, `sihamigrate`,
`sihabilling.timer`, `sihanotify-balance.timer` — префикс `siha` в именах
не отражает пользователя ОС). После стабилизации проекта планируется
завести dedicated user `siha` и перевесить владельца
`/opt/vpn_billing/backend` + venv на него — тогда команды ниже нужно будет
запускать через `sudo -u siha`. Пока — прямо от root. Секреты — через
`systemd-creds` (см. `CLAUDE.md`).

## Структура репозитория

С 2026-07-11 репозиторий — **монорепо**: Python-компонент живёт в подпапке
`siha-billing/`, а `docs/`/`ansible/` — в КОРНЕ монорепо (не внутри siha-billing).

```
vpn-billing/                 — монорепо (корень)
├── siha-billing/            — ЭТОТ Python-компонент (биллинг/ЛК/бот):
│   ├── api/          — FastAPI: публичный веб (/sub), админ-панель, уведомления
│   ├── bot/          — Telegram-бот (aiogram) и его текстовое наполнение
│   ├── core/         — фундамент: config, БД, крипто, метрики, secrets, JSON-конфиги
│   ├── stores/       — слой данных: users_store, server_store, device_service, …
│   ├── panel/        — интеграция с 3x-ui / Xray API (панельные вызовы, retry, reconcile)
│   ├── workers/      — фоновые задачи: arq-worker, notify_balance, broadcast, traffic_collector
│   ├── scripts/      — миграции, служебные one-shot-скрипты, systemd-юниты (systemd/)
│   ├── frontend/     — HTML-шаблоны + static/ (admin_dashboard, admin_login, …)
│   └── tests/        — тесты (без БД, гоняются в CI)
├── appaz-vpn/        — bash/nginx-тулинг для VPN-нод (НЕ Python, свой CLAUDE.md)
├── docs/             — runbook’и (в КОРНЕ монорепо)
└── ansible/          — деплой-роли (в КОРНЕ монорепо)
```

Каждая подпапка содержит собственный `README.md` с таблицей файлов и их
ответственностью.

## Оглавление

| Раздел      | Что внутри                                          | README                               |
|-------------|-----------------------------------------------------|--------------------------------------|
| `api/`      | HTTP-эндпоинты, админ-панель                        | [api/README.md](api/README.md)       |
| `bot/`      | Telegram-бот                                        | [bot/README.md](bot/README.md)       |
| `core/`     | Общий фундамент (config, БД, метрики, secrets, JSON)| [core/README.md](core/README.md)     |
| `stores/`   | Репозитории (данные, стейт)                         | [stores/README.md](stores/README.md) |
| `panel/`    | 3x-ui / Xray-панели                                 | [panel/README.md](panel/README.md)   |
| `workers/`  | Фоновые задачи, cron                                | [workers/README.md](workers/README.md) |
| `scripts/`  | Служебные one-shot-скрипты и systemd                | [scripts/README.md](scripts/README.md) |
| `frontend/` | HTML/JS/CSS админки                                 | [frontend/README.md](frontend/README.md) |
| `tests/`    | smoke-тесты                                         | —                                    |
| `docs/`     | runbook’и                                           | —                                    |
| `ansible/`  | деплой                                              | —                                    |

## Быстрая карта импортов

- `api/*` импортирует `core.*`, `stores.*`, `panel.*`, `bot.bot_content`.
- `bot/*` импортирует `core.*`, `stores.*`.
- `workers/*` импортирует `core.*`, `stores.*`, `panel.*`.
- `stores/*` импортирует `core.*`, `panel.*` (только `device_service`).
- `panel/*` импортирует `core.*`, `stores.server_store` / `stores.inbound_overrides_store`.
- `scripts/*` может импортировать что угодно — это one-shot-утилиты.

Правило: **никогда** не импортировать из `api.*` / `bot.*` / `workers.*` в
`core.*` / `stores.*` / `panel.*`. Это гарантирует, что фундамент
переиспользуемый и не тянет за собой веб-фреймворк.

## Деплой (после переезда)

На прод-сервере файлы лежат в `/opt/vpn_billing/backend/`. После pull-а
новой ветки:

```bash
# 1. Забираем изменения (все команды выполняются от root)
cd /opt/vpn_billing/backend
git fetch origin
git checkout main
git pull origin main

# 2. Обновляем systemd-юниты (монорепо: юниты лежат в siha-billing/scripts/systemd/)
sudo cp siha-billing/scripts/systemd/sihabilling.service         /etc/systemd/system/
sudo cp siha-billing/scripts/systemd/sihamigrate.service         /etc/systemd/system/
sudo cp siha-billing/scripts/systemd/sihanotify-balance.service  /etc/systemd/system/

# Для sihaweb / sihabot / sihaadmin / sihaworker@ — сверить ExecStart с
# шаблонами scripts/systemd/*.service.example и обновить в текущем юните:
sudo systemctl edit --full sihaweb.service     # ExecStart → uvicorn api.web:app
sudo systemctl edit --full sihabot.service     # ExecStart → python -m bot.bot
sudo systemctl edit --full sihaadmin.service   # ExecStart → uvicorn api.admin_app:app
sudo systemctl edit --full sihaworker@.service # ExecStart → arq workers.arq_worker.WorkerSettings

sudo systemctl daemon-reload

# 3. Миграция БД (если что-то изменилось в migrate.py; здесь — нет)
sudo systemctl start sihamigrate.service

# 4. Перезапуск всех сервисов
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2

# 5. Проверка
systemctl status sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2 --no-pager
journalctl -u sihaweb -u sihabot -u sihaadmin --since "1 min ago" --no-pager
```

⚠️ **Монорепо:** Python-пакеты (`core/`, `api/`, …) лежат в подпапке
`/opt/vpn_billing/backend/siha-billing/`, поэтому у сервис-юнитов
`WorkingDirectory=/opt/vpn_billing/backend/siha-billing` — иначе `python -m core.config`
не найдёт пакет. Проставляется деплоем monorepo-коммита (см.
`docs/runbooks/monorepo-migration.md`); git-команды — из корня монорепо
`/opt/vpn_billing/backend/`.

## Секреты: добавление нового ключа в credstore

`config.py` требует ряд обязательных секретов (`BOT_TOKEN`, `DB_PASS`,
`ADMIN_SECRET`, `SESSION_SECRET`, `ADMIN_PASSWORD` / `ADMIN_PASSWORD_HASH`).
Каждый живёт в отдельном файле `/etc/credstore.encrypted/<NAME>` —
добавление нового секрета **не** затрагивает остальные ключи.

```bash
# 1. Зашифровать значение — перезаписывает ТОЛЬКО файл этого секрета
echo -n 'реальное_значение' | sudo systemd-creds encrypt \
  --name=NEW_SECRET - /etc/credstore.encrypted/NEW_SECRET

# 2. Убедиться что старые ключи целы (список должен быть таким же,
#    только с добавившимся NEW_SECRET)
sudo ls -la /etc/credstore.encrypted/

# 3. Для каждого юнита, который импортирует config.py, добавить
#    LoadCredentialEncrypted в drop-in (НЕ трогая сам юнит):
sudo systemctl edit sihaweb.service    # затем в редакторе:
#   [Service]
#   LoadCredentialEncrypted=NEW_SECRET:/etc/credstore.encrypted/NEW_SECRET
# Повторить для sihabot / sihaadmin / sihaworker@ / sihamigrate /
# sihabilling / sihanotify-balance.

# 4. Перечитать конфигурацию и рестартнуть сервисы
sudo systemctl daemon-reload
sudo systemctl restart sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2

# 5. Проверка
sudo journalctl -u sihaweb --since "1 min ago" --no-pager | tail -30
```

Если сервис упал с «`<NAME>: не задана`» — сам `config.py` печатает в
stderr пошаговый гайд ровно для этого секрета (виден в `journalctl`).

Никогда не подсовывать секреты через `EnvironmentFile=`/`.env`
плейн-текстом на прод-сервере — только через `systemd-creds` (см. также
`CLAUDE.md` → «Секреты и креды»).

Бэкап и восстановление host-key `systemd-creds` — см.
[docs/runbooks/systemd-creds-backup.md](docs/runbooks/systemd-creds-backup.md).

## Бизнес-настройки (бонусы, лимиты, URL'ы)

Раньше жили в `.env` вперемешку с секретами и инфрой. Теперь в отдельном
файле `/opt/vpn_billing/backend/siha-billing/business_settings.json` (монорепо —
рядом с Python-кодом), редактируется через админку (`/admin → Файлы →
business_settings.json`). Не в git — пример структуры:
`siha-billing/business_settings.json.example`.

Приоритет чтения (в `core/config.py`):
1. Значение из `business_settings.json`.
2. Env-переменная (fallback, для миграции с .env).
3. Default в `config.py`.

Изменения через админку требуют рестарта sihaweb/sihabot/sihaadmin/
sihaworker@ — `config.py` кеширует значения при импорте. Hot-reload —
tech-debt на будущее (потребует переписать usage-site'ы с
`config.BONUS_SUBSCRIBE` на прямой `business_settings.get_float`).

**`.env` больше не редактируется через веб-UI** — эндпоинт админки
редактирует только `business_settings.json`, `routing.json` и
`email_rules.json`. Правки `.env` — через SSH при деплое.

## Локальный запуск (dev)

```bash
/opt/vpn_billing/backend/venv/bin/pip install -r requirements.txt

# API (порт 8000)
venv/bin/uvicorn api.web:app --host 0.0.0.0 --port 8000 --reload

# Админка (порт 8001)
venv/bin/uvicorn api.admin_app:app --host 127.0.0.1 --port 8001 --reload

# Бот
venv/bin/python -m bot.bot

# Воркер
venv/bin/arq workers.arq_worker.WorkerSettings

# Миграции
venv/bin/python -m scripts.migrate
```

⚠️ **Монорепо:** Python-команды (uvicorn/bot/arq/migrate) запускать из
`/opt/vpn_billing/backend/siha-billing/`, чтобы пакеты `core`, `stores`, `panel`,
`bot`, `api`, `workers` резолвились относительно cwd (у юнитов это
`WorkingDirectory`). venv — в корне монорепо `/opt/vpn_billing/backend/venv`
(ExecStart юнитов и `pip` выше используют именно его). git-команды — из корня
`/opt/vpn_billing/backend/`.

## Смежные документы

- [CLAUDE.md](CLAUDE.md) — правила для AI-агента (систем, миграции, секреты).
- [HANDOFF.md](HANDOFF.md) — история архитектурных решений по релизам.
- [TESTING.md](TESTING.md) — regression-тесты (REG-XXX).
- [ROADMAP.md](ROADMAP.md) — план развития.
