# VPN Imperia — состояние сессии

## Ключевые решения

- По решению владельца защита от абуза пока только в плане (этапы 7 и 12). Открытая подписка без шифрования ссылок и внешнего API HAPP. При выдаче фиксировать TTL 24–48 часов. По истечении при следующем `/sub` ротировать ключи на нодах с отзывом старых конфигов. Предусмотреть `profile-update-interval` для автообновления.
- На нодах 3x-ui отдельный клиент на каждое устройство. Поле `email` в формате `{shortId}_{subId}_{deviceNum}` (например, `xxxx_xxxx_1`) привязано к HWID. Лимит `limitIp = 4` на клиента. Код этих изменений на этапах 1–3 не писать.

- Новый коммерческий проект для блогера. Старый прод и все его интеграции полностью исключены. Разрешённое тестовое окружение указано в `AGENTS.md`.
- Код можно менять без требований к сохранению прежней реализации. Цель — переработка бэкенда, сайта и Telegram-бота с новым дизайном и удобными пользовательскими сценариями.
- Контекст хранится в этом файле. Перед сжатием сохраняется один последний снимок рабочих записей и Git. Переписка, содержимое файлов, секреты и сетевые проверки в снимок не входят.

## Текущие задачи

- Первый этап завершён. Изучена структура репозитория, созданы `AGENTS.md`, `SESSION_STATE.md`, `.codex/hooks.json` и `.codex/precompact.py`. Код приложения не менялся, сервисы, тесты приложения и деплой не запускались.
- Команда хука проверена из `siha-billing/api/` на локальных событиях `manual` и `auto`. Рабочие записи остались целыми, снимок заменяется без накопления копий. Некорректное событие оставило файл без изменений.
- Осталось подтвердить новый хук в Codex через Settings → Hooks или `/hooks` в CLI. Реальное сжатие чата не запускалось. После первого сжатия проверить время и триггер последнего снимка.
- Завершён статический аудит версии `f2f932e`. В корне — [отчёт и план из 12 этапов](VPN_IMPERIA_AUDIT.md) и [реестр 666 файлов с номерами строк](VPN_IMPERIA_INVENTORY.csv). Исправлена опечатка в описании маркера снимка в `AGENTS.md`. Код проекта не менялся.
- До изоляции не запускать старые утилиты, ноды и приложение с реальными данными. Обнаружены старый домен в утилите снимков, встроенный URI ноды, IP-исключения в примере, старые контакты, Git-источник установщика и передача ссылки внешнему API HAPP. Подробности и условия срабатывания — P0-01–10 отчёта.
- Этапы 1–3 реализованы локально. Актуальные команды в [README.md](README.md). Веб в режиме просмотра, админка ограничена настройками, у воркера только проверка состояния. Отключены отправки, автозапуск ботов и старые служебные операции. Модель защиты от абуза пока только в плане.
- PostgreSQL 17.5 в `D:\BD\PostgreSQL\17\bin`. Для `local` и `test` созданы отдельные кластеры в игнорируемой `.imperia/`, порты 55432 и 55433. Не повторять init для существующих кластеров. Оба остановлены. Проверены миграция 001, повторное применение, права роли, тестовая транзакция с откатом и пустые реестры. Веб и воркер запущены в проверке с тестовым PostgreSQL и заглушками Redis, главная и /health вернули 200.
- Redis подготовлен на портах 56379 и 56380 с отдельными паролями и пятью логическими БД на профиль. Реального redis-server, Docker и работающего WSL нет. Проверены файлы настроек и параметры Python-клиентов. Следующая проверка при наличии локального Redis — запустить его через local.py, выполнить check-redis и проверить /health/ready и pub/sub. Не использовать существующий Redis или чужой сервер.
- Python 3.13, `.venv` создано из локального кэша. Pytest 9.2.0, pytest-asyncio 1.5.0, Ruff 0.17.5 отличаются от версий в requirements-dev.txt. 2561 тест прошёл, 3 проверки прав POSIX пропущены на Windows, 7 предупреждений. Ruff, проверка пакета из 176 файлов и git diff --check прошли. Следующий запланированный этап 4 — имитаторы интеграций. Этапы 1–3 фиксируются одной контрольной точкой в main. Снимок Git ниже относится к моменту подготовки коммита.

## Beget

- 2026-12-27. После локальных этапов 1–3 статус Beget без изменений. Внешних подключений не было. DNS, состояние сервера, развёртывание и работа тестовых ботов не проверены.
- Заявленное окружение — `test.klac.website` → `109.172.47.69`, `@test_my_vpnbot` и `@test_my_supportbot`. Команда SSH приведена в `AGENTS.md`.

## Карта репозитория

- На старте ветка `main`, коммит `f2f932e`, рабочее дерево чистое. Старые названия каталогов сохранены.
- `siha-billing/api/web.py` — FastAPI, лендинг и личный кабинет, включая встроенные шаблоны и JS. `api/admin/` и `frontend/` — админка. В `appaz-vpn/website/` есть отдельные статические страницы.
- Внутри `siha-billing/` основной бот — `bot/bot.py`, поддержка — `bot/support_bot.py`, тексты — `bot/bot_content.py`. Стек включает aiogram, PostgreSQL, Redis и arq.
- `core/` — настройки и общие модули, `stores/` — данные и бизнес-логика, `panel/` — интеграция с 3x-ui/Xray, `workers/` — фоновые задачи, `scripts/migrate.py` — миграции. CI в `.github/workflows/ci.yml` использует Python 3.11, Ruff и pytest для `siha-billing/`.
- `appaz-vpn/` содержит также средства развёртывания VPN-нод. `ansible/`, `docs/`, прежние инструкции и хуки `.claude/` относятся к старой инфраструктуре. Не запускать по ним операции.

<!-- checkpoint -->

## Последний снимок

2026-12-27T16:06:27+00:00 · `checkpoint` · HEAD `f2f932e`

### Git на момент чтения

    ## main...origin/main
    M  .claude/hooks/restore-context.sh
    M  .claude/hooks/save-context.sh
    M  .claude/settings.json
    A  .codex/hooks.json
    A  .codex/precompact.py
    M  .github/workflows/ci.yml
    M  .gitignore
    A  AGENTS.md
    M  README.md
    AM SESSION_STATE.md
    A  VPN_IMPERIA_AUDIT.md
    A  VPN_IMPERIA_INVENTORY.csv
    M  ansible/playbook.yml
    M  appaz-vpn/deploy/bootstrap.sh
    M  appaz-vpn/deploy/deploy.sh
    M  appaz-vpn/deploy/master/publish.sh
    M  siha-billing/.env.audit.example
    M  siha-billing/.env.example
    M  siha-billing/api/admin/_common.py
    M  siha-billing/api/admin/edge_domains.py
    M  siha-billing/api/admin/servers.py
    M  siha-billing/api/admin_app.py
    M  siha-billing/api/web.py
    M  siha-billing/bot/bot.py
    M  siha-billing/bot/bot_content.py
    M  siha-billing/bot/support_bot.py
    M  siha-billing/business_settings.json.example
    A  siha-billing/check_package.py
    M  siha-billing/core/apps.json.example
    M  siha-billing/core/arq_client.py
    M  siha-billing/core/business_settings.py
    M  siha-billing/core/cdn_templates.json.example
    M  siha-billing/core/cloudflare.py
    M  siha-billing/core/config.py
    M  siha-billing/core/container.json.example
    M  siha-billing/core/db.py
    M  siha-billing/core/howto.json.example
    A  siha-billing/core/imperia.py
    M  siha-billing/core/mail.py
    A  siha-billing/core/offline.py
    M  siha-billing/core/payment_methods.json.example
    M  siha-billing/core/ratelimit.py
    M  siha-billing/core/redis_store.py
    M  siha-billing/core/routing.json.example
    M  siha-billing/core/ru_direct.json.example
    M  siha-billing/core/security_headers.py
    M  siha-billing/core/security_utils.py
    M  siha-billing/core/utils.py
    M  siha-billing/frontend/admin_dashboard.html
    M  siha-billing/frontend/admin_login.html
    M  siha-billing/frontend/admin_no_password.html
    M  siha-billing/frontend/admin_verify_code.html
    M  siha-billing/frontend/static/admin_dashboard.js
    M  siha-billing/landing.json.example
    A  siha-billing/local.py
    M  siha-billing/panel/xray_json.py
    M  siha-billing/requirements.txt
    A  siha-billing/scripts/001_imperia.sql
    M  siha-billing/scripts/audit/sub_snapshot.sh
    M  siha-billing/scripts/check_migration.py
    M  siha-billing/scripts/compact_user_ids.py
    M  siha-billing/scripts/diag_payment_qr.py
    M  siha-billing/scripts/migrate.py
    M  siha-billing/scripts/migrate_to_per_device.py
    M  siha-billing/scripts/ops/deploy.sh
    M  siha-billing/scripts/ops/rollback.sh
    M  siha-billing/scripts/system_control.py
    M  siha-billing/scripts/test_notify.py
    M  siha-billing/scripts/test_smtp.py
    M  siha-billing/stores/bypass.py
    M  siha-billing/stores/cdn_fronts_store.py
    M  siha-billing/stores/config_files.py
    M  siha-billing/stores/conn_templates.py
    M  siha-billing/stores/deploy_ops.py
    M  siha-billing/stores/edge_master.py
    M  siha-billing/stores/edge_proxy.py
    M  siha-billing/stores/landing_store.py
    M  siha-billing/stores/node_orchestrator.py
    M  siha-billing/stores/node_tokens.py
    M  siha-billing/stores/notifications.py
    M  siha-billing/stores/payments.py
    M  siha-billing/stores/server_store.py
    M  siha-billing/stores/site_content_store.py
    M  siha-billing/stores/sub_cache.py
    M  siha-billing/stores/sub_cert.py
    M  siha-billing/stores/sub_settings.py
    M  siha-billing/tests/conftest.py
    M  siha-billing/tests/smoke_xray.py
    M  siha-billing/tests/test_audit_remediation.py
    M  siha-billing/tests/test_business_settings.py
    M  siha-billing/tests/test_config_files.py
    A  siha-billing/tests/test_imperia_local.py
    M  siha-billing/tests/test_landing_render.py
    M  siha-billing/tests/test_landing_seo.py
    M  siha-billing/tests/test_payment_methods.py
    M  siha-billing/tests/test_pending_activation.py
    M  siha-billing/tests/test_reconcile.py
    M  siha-billing/tests/test_server_store_async.py
    M  siha-billing/tests/test_xray_json.py
    M  siha-billing/workers/arq_worker.py

<details>
<summary>Решения, задачи и Beget на момент снимка</summary>

### Ключевые решения

- По решению владельца защита от абуза пока только в плане (этапы 7 и 12). Открытая подписка без шифрования ссылок и внешнего API HAPP. При выдаче фиксировать TTL 24–48 часов. По истечении при следующем `/sub` ротировать ключи на нодах с отзывом старых конфигов. Предусмотреть `profile-update-interval` для автообновления.
- На нодах 3x-ui отдельный клиент на каждое устройство. Поле `email` в формате `{shortId}_{subId}_{deviceNum}` (например, `xxxx_xxxx_1`) привязано к HWID. Лимит `limitIp = 4` на клиента. Код этих изменений на этапах 1–3 не писать.

- Новый коммерческий проект для блогера. Старый прод и все его интеграции полностью исключены. Разрешённое тестовое окружение указано в `AGENTS.md`.
- Код можно менять без требований к сохранению прежней реализации. Цель — переработка бэкенда, сайта и Telegram-бота с новым дизайном и удобными пользовательскими сценариями.
- Контекст хранится в этом файле. Перед сжатием сохраняется один последний снимок рабочих записей и Git. Переписка, содержимое файлов, секреты и сетевые проверки в снимок не входят.

### Текущие задачи

- Первый этап завершён. Изучена структура репозитория, созданы `AGENTS.md`, `SESSION_STATE.md`, `.codex/hooks.json` и `.codex/precompact.py`. Код приложения не менялся, сервисы, тесты приложения и деплой не запускались.
- Команда хука проверена из `siha-billing/api/` на локальных событиях `manual` и `auto`. Рабочие записи остались целыми, снимок заменяется без накопления копий. Некорректное событие оставило файл без изменений.
- Осталось подтвердить новый хук в Codex через Settings → Hooks или `/hooks` в CLI. Реальное сжатие чата не запускалось. После первого сжатия проверить время и триггер последнего снимка.
- Завершён статический аудит версии `f2f932e`. В корне — [отчёт и план из 12 этапов](VPN_IMPERIA_AUDIT.md) и [реестр 666 файлов с номерами строк](VPN_IMPERIA_INVENTORY.csv). Исправлена опечатка в описании маркера снимка в `AGENTS.md`. Код проекта не менялся.
- До изоляции не запускать старые утилиты, ноды и приложение с реальными данными. Обнаружены старый домен в утилите снимков, встроенный URI ноды, IP-исключения в примере, старые контакты, Git-источник установщика и передача ссылки внешнему API HAPP. Подробности и условия срабатывания — P0-01–10 отчёта.
- Этапы 1–3 реализованы локально. Актуальные команды в [README.md](README.md). Веб в режиме просмотра, админка ограничена настройками, у воркера только проверка состояния. Отключены отправки, автозапуск ботов и старые служебные операции. Модель защиты от абуза пока только в плане.
- PostgreSQL 17.5 в `D:\BD\PostgreSQL\17\bin`. Для `local` и `test` созданы отдельные кластеры в игнорируемой `.imperia/`, порты 55432 и 55433. Не повторять init для существующих кластеров. Оба остановлены. Проверены миграция 001, повторное применение, права роли, тестовая транзакция с откатом и пустые реестры. Веб и воркер запущены в проверке с тестовым PostgreSQL и заглушками Redis, главная и /health вернули 200.
- Redis подготовлен на портах 56379 и 56380 с отдельными паролями и пятью логическими БД на профиль. Реального redis-server, Docker и работающего WSL нет. Проверены файлы настроек и параметры Python-клиентов. Следующая проверка при наличии локального Redis — запустить его через local.py, выполнить check-redis и проверить /health/ready и pub/sub. Не использовать существующий Redis или чужой сервер.
- Python 3.13, `.venv` создано из локального кэша. Pytest 9.2.0, pytest-asyncio 1.5.0, Ruff 0.17.5 отличаются от версий в requirements-dev.txt. 2561 тест прошёл, 3 проверки прав POSIX пропущены на Windows, 7 предупреждений. Ruff, проверка пакета из 176 файлов и git diff --check прошли. Следующий запланированный этап 4 — имитаторы интеграций. Этапы 1–3 фиксируются одной контрольной точкой в main. Снимок Git ниже относится к моменту подготовки коммита.

### Beget

- 2026-12-27. После локальных этапов 1–3 статус Beget без изменений. Внешних подключений не было. DNS, состояние сервера, развёртывание и работа тестовых ботов не проверены.
- Заявленное окружение — `test.klac.website` → `109.172.47.69`, `@test_my_vpnbot` и `@test_my_supportbot`. Команда SSH приведена в `AGENTS.md`.

</details>
