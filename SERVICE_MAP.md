# SERVICE_MAP.md — AI-Friendly карта сервиса SihaVPN (vpn-billing)

> Документ сгенерирован автоматическим код-ревью (read-only анализ).
> Никакой исходный код при его создании не изменялся.
> Назначение: дать другому ИИ-агенту/инженеру быстрый, но подробный
> навигационный граф системы — какие компоненты есть, за что отвечают,
> с чем связаны, что принимают на вход и отдают на выход.
>
> Парный документ: [`AUDIT_AND_RECOMMENDATIONS.md`](AUDIT_AND_RECOMMENDATIONS.md)
> (security / performance / refactoring).

---

## 0. TL;DR для агента

- **Что это:** продакшн-биллинг VPN-сервиса. Продаёт и обслуживает доступ к
  VPN-нодам (3x-ui / Xray), берёт деньги через Platega, общается с юзером
  через Telegram-бот и веб-кабинет, раздаёт конфиги через эндпоинт `/sub`.
- **Монорепа, две половины:**
  - `siha-billing/` — **Python** (FastAPI + aiogram + arq). Весь биллинг, ЛК,
    бот, воркеры. ~62 000 строк Python. **Основной объект этой карты.**
  - `appaz-vpn/` — **bash/nginx/config**-тулинг, разворачивающий сами VPN-ноды
    (не Python). Описан кратко в §9.
- **Хранилища:** PostgreSQL (через PgBouncer, asyncpg) + Redis (кэш, rate-limit,
  очереди arq, IP-tracking).
- **Все команды/пути в `siha-billing/` относительны этой подпапки.**
- **Правило слоёв (важно для навигации):** `api/*`, `bot/*`, `workers/*` —
  верхний слой; `core/*`, `stores/*`, `panel/*` — фундамент. Фундамент
  **никогда** не импортирует верхний слой.

---

## 1. Топология процессов (systemd-юниты)

Все процессы сейчас работают **от root** (dedicated user `siha` ещё не заведён;
префикс `siha` в именах юнитов — только соглашение об имени).

| Юнит | Тип | Entrypoint | Роль |
|------|-----|-----------|------|
| `sihaweb` | long-running | `uvicorn api.web:app` (:8000) | Публичный кабинет + `/sub` + платежи |
| `sihaadmin` | long-running | `uvicorn api.admin_app:app` (:8001, 127.0.0.1) | Админ-панель |
| `sihabot` | long-running | `python -m bot.bot` | Telegram-бот (aiogram) |
| `sihaworker@1`, `@2` | long-running (HA) | `arq workers.arq_worker.WorkerSettings` | Фоновые/cron-задачи, event-triggered джобы |
| `sihamigrate` | one-shot | `python -m scripts.migrate` | Идемпотентные миграции БД |
| `sihabilling` | timer (00:00) | `stores/billing.py` | Подневное списание с балансов |
| `sihabypass` | timer (05:00) | `workers/bypass_billing.py` | Месячный биллинг обход-тарифов |
| `sihabonus` | timer (1×/час) | `workers/bonus_lifecycle.py` | Жизненный цикл бонус-устройств |
| `sihanotify-balance` | timer (11:00) | `workers/notify_balance.py` | Уведомления о балансе |
| `sihanotify-nudges` | timer (11:15) | `workers/notify_nudges.py` | Follow-up раз в 14 дней |
| `sihanotify-topup-idle` | timer (11:20) | `workers/notify_topup_idle.py` | «Пополнил, но устройство не в сети» |
| `sihanotify-bonus` | timer (11:05) | `workers/notify_bonus_reminder.py` | 3 напоминания о welcome-бонусе |
| `sihaautodelete` | timer (03:30) | `workers/auto_delete.py` | Авто-удаление мёртвых устройств/аккаунтов |
| `sihacleanup` | timer (04:00) | `workers/cleanup.py` | Retention 60д + REFRESH MV |
| `sihapartner-convert` | timer (08:00/20:00) | `workers/partner_convert.py` | Конвертация реф-заработка RUB→USDT |
| `sihageo-update` | timer | `scripts/update_geo_files.sh` | Обновление geoip/geosite `.dat` |

**HTTP-роутинг nginx:** `/admin/*` → `:8001` (sihaadmin), всё остальное → `:8000`
(sihaweb). Разделение процессов — защита: компрометация публичных эндпоинтов
не даёт автоматом доступа к админ-процессу.

---

## 2. Граф зависимостей слоёв

```
        ┌─────────────────────────────────────────────┐
        │  ВЕРХНИЙ СЛОЙ (точки входа, не переиспользуемы)│
        │  api/*      bot/*      workers/*              │
        └───────┬───────────┬──────────────┬───────────┘
                │           │              │
                ▼           ▼              ▼
        ┌─────────────────────────────────────────────┐
        │  stores/*  (data access layer, бизнес-логика) │
        └───────┬──────────────────────────┬───────────┘
                │                           │
                ▼                           ▼
        ┌───────────────┐          ┌──────────────────┐
        │  panel/*      │◄─────────┤  core/*          │
        │ (3x-ui/Xray)  │          │ (config,db,crypto│
        └───────┬───────┘          │  metrics,auth…)  │
                │                  └──────────────────┘
                ▼
        ┌───────────────────────────┐
        │  Внешние VPN-ноды (3x-ui)  │  ← HTTP API + (опц.) SSH forced-command
        └───────────────────────────┘
```

- `api.*` → `core.*`, `stores.*`, `panel.*`, `bot.bot_content` (только тексты).
- `bot.*` → `core.*`, `stores.*`.
- `workers.*` → `core.*`, `stores.*`, `panel.*`.
- `stores.*` → `core.*`, `panel.*` (в основном `device_service`).
- `panel.*` → `core.*` + узкие точки `stores.server_store`, `stores.inbound_overrides_store`.
- `core.*` — низ, ни от кого выше не зависит; `config.py` — самый нижний.

---

## 3. Схема БД (37 таблиц, PostgreSQL)

Определения — `scripts/migrate.py` (идемпотентный `CREATE TABLE IF NOT EXISTS`).
Группировка по домену:

**Пользователи и деньги**
- `users` — юзеры, `balance_main`/`balance_bonus`, `tg_id`, `email`, `login`,
  `google_id`, `user_short`, `invited_by`, флаги (`is_deleted`, `is_inactive`,
  `subscription_stopped`, `is_partner`, `is_chargeback_banned`), `password_hash`.
- `transactions` — движения баланса (income/charge/refund_request/…).
- `transaction_items` — разбивка суммы списания по устройствам (CTE из billing).
- `payments` — платежи Platega (`provider_payment_id`, `status`, `amount`, `meta` jsonb).
- `identity_history` — история identity (tg/email) для антифрода бонусов.

**Устройства и тарифы**
- `devices` — **`id` = VARCHAR(36) UUID (НЕ int!)**, `user_id` bigint, `plan_id`,
  `key_string`, `expires_at`, `assigned_server_ids`, `synced_server_ids`,
  `is_paused`, `auto_renew`, `is_bonus`, `bonus_convert_plan_id`, `bonus_until`,
  `last_online_at`, `hwid`, `user_count`, `lifetime_traffic_*_bytes`.
- `devices_history` — журнал удалённых устройств. **Заполняется автоматически
  триггером БД** `devices_after_delete_history` (AFTER DELETE ON `devices` →
  `fn_devices_history_log()`, `scripts/migrate.py:815-833`), а не (только)
  прикладным кодом — любой `DELETE FROM devices` создаёт строку истории с
  `deleted_by='auto'`. См. §13 (скрытые зависимости).
- `plans` — тарифы: `sub_format` (`plain`|`json`), `billing_period` (`day`|`month`),
  `is_bypass`, `built_in_reserve`, `cdn_standalone`, `announce`.
- `device_hwids` — N-HWID слоты для месячных подписок.
- `tariff_access`, `user_allowed_plans` — ограничение тарифов на юзера.

**VPN-инфраструктура**
- `servers` — VPN-ноды: `host`, `port`, `login`, **`password`/`api_token` (Fernet)**,
  `display_name`, `is_active`, `sort_order`, `ssh_host`/`ssh_port`.
- `server_pools`, `pool_servers`, `plan_servers`, `plan_pools` — пулы v1/v2 и
  привязка серверов к тарифам.
- `pool_connections` — connection-пулы v2 (одно подключение наименее нагруженного).
- `domain_pool` — домены/IP для host-override (глобальные + per-server).
- `inbound_host_overrides`, `routing_rules`, `cdn_fronts` — оверрайды инбаундов,
  роутинг, CDN-фронты обхода.

**Подписка / телеметрия / трафик**
- `sub_settings` — заголовки подписки (интервал, поддержка, per-app split).
- `device_ip_log` — write-behind лог IP из `/sub` (антишеринг).
- `device_traffic_snapshots` — снимки трафика (retention 60д, архив в `devices`).
- `subscription_telemetry` — fire-and-forget телеметрия `/sub`.

**Уведомления / контент / аудит**
- `notification_log` — дедупликация пушей (UNIQUE по `user_id,kind,ref_key`).
- `notifications`, `notification_views` — «колокольчик» ЛК.
- `bot_messages`, `bot_buttons`, `site_content` — редактируемые тексты/кнопки.
- `audit_log` — аудит админ-действий (JSONL-подобный).
- `xray_pending_ops` — очередь ретраев панельных операций.

**Промо / партнёрка / антифрод**
- `promo_codes`, `user_promo_activations` — промокоды (обычные/partner/gift).
- `partner_earnings`, `partner_withdrawals` — сейф партнёра и выводы USDT.
- `chargeback_reviews`, `hwid_blacklist` — чарджбэк-очередь и блэклист HWID.
- `blacklisted_domains` — ЧС email-доменов.
- `bypass_ips` — deprecated (заменена `domain_pool`, оставлена для бэкап-чтения).

**Materialized views:** `user_topup_stats` (статистика топ-апов, REFRESH 1×/час),
`user_traffic_total` (суммарный трафик, REFRESH в cleanup).

---

## 4. Слой `core/` — фундамент

Не импортирует `api`/`bot`/`workers`. Модули ссылаются друг на друга как
`from core import X`.

### `core/config.py` (1173 стр.) — конфигурация и секреты
- **Назначение:** единая точка чтения секретов и констант; hot-reload
  бизнес-настроек через PEP 562 `__getattr__`.
- **Цепочка чтения секрета `_secret(name)`:** `$CREDENTIALS_DIRECTORY/<name>`
  (systemd-creds) → env-переменная → `.env`.
- **Хелперы:** `_env`/`_env_int`/`_env_float`/`_env_bool` → `str|int|float|bool`.
- **Стартовая валидация:** список `_REQUIRED` (`BOT_TOKEN`, `DB_PASS`,
  `ADMIN_SECRET`≥32, `SESSION_SECRET`≥32) + одно из `ADMIN_PASSWORD`(≥12)/
  `ADMIN_PASSWORD_HASH`(bcrypt). Отвергает placeholder-маркеры. При ошибке —
  `raise OSError` (процесс не стартует). **Insecure-defaults нет.**
- **Выход:** module-level константы + hot-reload через `_HOT_KEYS`
  (business_settings.json).

### `core/db.py` — пул asyncpg
- `create_pool()` → `asyncpg.Pool` (через PgBouncer transaction-mode).
- `lock_user(conn, user_id)`, `lock_two_users(conn, a, b)` — advisory-локи
  (deadlock-safe, порядок по возрастанию user_id) для конкурентных credit'ов.

### `core/auth.py` — аутентификация email-юзеров
- `hash_password(plain: str) -> str` — bcrypt (**синхронный**, см. аудит).
- `verify_password(plain: str, hashed: str) -> bool` — bcrypt.checkpw (**синхронный**).
- `create_session_cookie(user_id: int, entry_token: str|None) -> str` — подписанный
  itsdangerous v2-токен `{uid, v:2, ep:<epoch>, et?}`.
- `read_session_token(token) -> int|None` / `read_session(request) -> int|None` —
  проверка подписи + revocation (epoch INCR «выйти везде», entry_token в Redis).
- `issue_csrf_token() -> str` / `verify_csrf_token(token) -> bool` — CSRF
  double-submit (`nonce.hmac16`).
- `validate_tg_webapp_init_data(init_data, bot_token, max_age_sec) -> dict|None` —
  проверка подписи Telegram Mini App initData (HMAC WebAppData-схема, fail-soft).

### `core/security_utils.py` — чистые security-хелперы
- `is_bcrypt_hash(s) -> bool`, `admin_password_to_hash(plain) -> bytes` (cost=12),
  `admin_password_check(plain, hash_bytes) -> bool` (constant-time).
- `origin_matches(origin_header, allowed_domains) -> bool` — Origin/Referer-check
  (True если хедер отсутствует).
- `is_safe_external_host(host) -> (bool, reason)` — **SSRF-guard**: резолвит DNS,
  запрещает loopback/private/link-local/multicast/reserved/unspecified.

### `core/crypto.py` — Fernet-шифрование полей БД
- `encrypt(plain) -> str|None` (префикс `f1:`), `decrypt(value) -> str|None`,
  `is_configured() -> bool`. Pass-through, если `SERVERS_FERNET_KEY` не задан
  (см. аудит — риск тихого plaintext).

### `core/http_client.py` — HTTP-клиенты
- `get_xray_client() -> httpx.AsyncClient` — singleton для панелей,
  **`verify=False`** (self-signed, см. аудит).
- `get_external_client() -> httpx.AsyncClient` — singleton для Platega/Resend/
  Telegram, `verify=True`; прокси только для заблокированных РФ-хостов
  (`_external_proxied_hosts(proxy, telegram) -> list[str]`).

### `core/node_ssh.py` — SSH-оркестрация нод (за флагом `NODE_SSH_ENABLED`)
- `build_command(verb, args) -> str` — whitelist `WHITELIST_VERBS`, отвергает
  `\n\r\0` в аргументах (см. аудит — пробелы не отвергает).
- `parse_result(stdout) -> dict`, `run(server, verb, *args, timeout) -> NodeResult` —
  asyncssh через forced-command `node-agent.sh`; `known_hosts=None` (без проверки
  host-key, см. аудит); ретрай транзиентных ошибок.

### Прочие `core/`
| Файл | Назначение | Ключевой вход/выход |
|------|-----------|--------------------|
| `ratelimit.py` | Rate-limit Redis + Lua (token-bucket, репутация) | `check(rule,key)->Result(allowed,retry_after)`; `penalty`/`reward` |
| `rate_limits.py` | Декларативные правила (route → лимит) | dict-конфиг |
| `captcha.py` | Cloudflare Turnstile + math-капча | `generate()->dict`; `verify_any(...)->(ok,msg)` |
| `security_headers.py` | Middleware CSP/HSTS/Permissions-Policy | `security_headers_middleware(request,call_next)` |
| `mail.py` | Отправка писем (aiosmtplib + Resend fallback) | `send_*`, `is_configured()->bool` |
| `email_normalize.py` | Канонизация email (gmail-dots, plus) | `extract_domain(email)->str`, canonical |
| `domain_blacklist.py` | ЧС email-доменов (таблица + pip-пакет) | `is_blocked_domain(conn,domain)->(bool,reason)` |
| `audit_log.py` | Аудит админ-действий | `log_action(...)`, `log_action_bounded(...,timeout)` |
| `metrics.py` | Prometheus (Counter/Gauge/Histogram) | `metrics_response_body()->(body,ct)` |
| `redis_store.py` | Общий Redis-пул | `get/set/...` |
| `rapira.py` | Курс USDT/RUB (кэш Redis, fail-soft) | `get_usdt_rub_rate()->float|None` |
| `app_registry.py` | Реестр приложений (INCY/HAPP/v2RayTun) по ОС | `os_layout(os)`, `store_url`, `is_known_app` |
| `app_links.py` | Per-app ссылки + шифрование (crypt1/crypt5/RSA) | `build_app_link(...)` (**никогда не бросает**) |
| `business_settings.py` | Hot-reload бизнес-настроек из JSON | `get_float`/`get_int`/`get_str`; `start_subscriber()` |
| `utils.py` | Мелкие утилиты | `real_ip(request)->str` (см. аудит), `pluralize_ru`, `format_subscription_left` |
| `error_log.py`, `log_setup.py` | Файловый лог ошибок, приглушение логгеров | — |

---

## 5. Слой `stores/` — data access + бизнес-логика

Правило: **никакого FastAPI/aiogram кода.** Всё переиспользуемое из web/bot/workers.

| Модуль | Строк | Назначение | Ключевые функции (вход → выход) |
|--------|------:|-----------|----------------------------------|
| `users_store.py` | 2594 | Юзеры, балансы, топ-апы, referral, сессии, партнёрка | `get_user_by_email/login/tg_id(conn,...)→row`; `add_balance(conn,uid,amount,...)`; `charge_activation(...)`; `apply_topup_referral_rewards(conn,...)→dict`; `get_users(conn,*,search,status,sort,order,page)→dict` (пагинация, whitelisted sort) |
| `device_service.py` | 2099 | Устройства: заведение/удаление на панелях, ребаланс, GC, HWID, бонус/free-days | `add_device(...)`; `delete_device(...)`; `rebalance_device(...)`; `resume_device(...)`; `_reactivate_paused_device_prorata(...)`; `delete_confirm_prompt(...)` |
| `billing.py` | 545 | Подневное списание (partial billing) | `fit_device_count(prices,budget)->int`; `partition_devices_by_budget(...)`; `convert_expired_bonus_devices(...)`; `bonus_conversion_target(...)` |
| `prorate.py` | — | Pro-rata за остаток дня | `prorate_amount(...)->float` (полные часы, округл. вниз 0.10₽); `is_downgrade(...)` |
| `server_store.py` | 779 | VPN-серверы, пулы, ребаланс, карта нагрузки | `resolve_servers_for_plan(...)`; `apply_hysteresis_filter(...)`; `server_load_map(...)`; `sticky_resolution(...)`; `get_active_servers()` |
| `node_orchestrator.py` | 901 | Провижн нод по SSH (M4): чистые планы + исполнители | `make_exit(server_id)`; `link_origin(origin_id)`; `make_lifeline(server_id)` + чистые `*_plan`/`*_spec` |
| `payments.py` | 352 | Клиент Platega, подписи, webhook, возвраты | `create_payment(*,user_id,amount)->dict`; `get_transaction(id)->dict`; `apply_payment_status(conn,row,status,raw)->str`; `verify_callback_headers(headers)->bool` (constant-time); `validate_topup(amount,balance)->(ok,msg)` |
| `payment_reconcile.py` | — | Чистая логика реконсайлера pending-платежей | SQL-отбор + `should_stop(...)` |
| `chargeback.py` | — | Чарджбэк: откат баланса, очередь бана, блэклист HWID | `apply_chargeback(conn,row,threshold,meta)->dict`; `is_hwid_blacklisted(...)`; `ban_user`/`unban_user`; `decide_review(...)` |
| `promo_store.py` | 734 | Промокоды (обычные/partner/gift) | `create/validate/activate_partner_code`; `create/activate_gift_code` |
| `partner_store.py` | 572 | Сейф партнёра, вывод USDT, перевод в ЛК | `mask_name/email/identity(...)`; `withdraw_preview(...)`; `create_withdrawal(...)`; `transfer_to_balance(...)` |
| `trial_store.py` | — | Пробный доступ (`BONUS_MODE=sub_trial`) | `parse_since`; `trial_button_visible(...)`; `grant_trial(...)` (atomic claim) |
| `bypass.py` | 586 | Месячный биллинг обход-тарифов | `plan_monthly_actions(...)` (чистая); `carry_bonus_gb(...)`; `hwid_decision(...)` |
| `bonus_lifecycle.py` | — | Жизненный цикл бонус-устройств | `parse_reminder_hours(...)` |
| `sub_cache.py` | 371 | Redis-кэш `/sub`, IP-tracking, applink-кэш | `get_cached_response(device_id)`; `track_ip/count_ips(...)`; `is_debug_device(...)`; `build_app_link_cached(...)` |
| `sub_settings.py` | 295 | Заголовки подписки (нормализация per-app) | `get/set(...)` |
| `telemetry_store.py` | — | Телеметрия `/sub` | fire-and-forget write, `_headers_json(...)` |
| `notifications.py` | 1340 | Отправка сообщений юзерам через бот-токен | `notify_user(...,greet,tg_reply_markup)`; `notify_payment_received(...)`; `notify_nudge_*`; `notify_admin_alert(...)` |
| `notifications_store.py` | 413 | Дедупликация уведомлений | `notification_log`-операции |
| `pool_overrides.py` / `pool_store.py` | 298/— | Пулы v2 (за флагом) | `resolve_pool_overrides(...)`; `pick_pool_connection(...)`; `get_connection_pools_for_plan(...)` |
| `domain_store.py`, `inbound_overrides_store.py`, `cdn_fronts_store.py`, `bypass_settings.py`, `landing_store.py`, `site_content_store.py`, `config_files.py`, `auto_delete.py`, `topup_idle.py` | — | Домены, оверрайды инбаундов, CDN-фронты, настройки обхода, лендинг, контент, редактирование файлов из UI, SQL-кандидаты авто-удаления/idle | SELECT-хелперы + сеттеры |

---

## 6. Слой `panel/` — интеграция с 3x-ui / Xray

| Модуль | Строк | Назначение | Ключевые функции |
|--------|------:|-----------|------------------|
| `xray_api.py` | 2818 | HTTP-клиент панелей: логин (v3.2+/legacy), CRUD клиентов, sub-links | `add_client/remove_client_by_email(...)`; `get_client_links_grouped(...,conn_types,keep_inbound_ids)`; `get_origin_exit_links(...)`; `add_bridge_client(...)` (API клиент-сущностей); `build_exit_plain_links(...)`; `_resolve_servers(...)` (сорт по нагрузке) |
| `xray_json.py` | 1185 | JSON-подписка (`sub_format='json'`): URI→outbound + сборка контейнеров | `build_subscription(...,pool_profiles)`; `build_connection_profile(...)`; `client_kind_from_ua(ua)->str`; `load_routing_config(...)`; `_balancer_setup(...)` (стратегия+observatory парой) |
| `xray_retry.py` | — | Ретраи с backoff + логгинг в arq-очередь | `enqueue_op(...)` |
| `xray_reconcile.py` | — | Сверка БД ↔ панель (источник правды `assigned_server_ids`) | reconcile-проход, alert на дрейф |
| `xray_anti_share.py` | — | Обнаружение шаринга (concurrent IP) | `enforce_anti_share(...)` (за флагом `ANTI_SHARE_ENABLED`) |

---

## 7. Слой `api/` — FastAPI (публичный веб + админка)

### `api/web.py` (9604 стр.) — `sihaweb` (:8000)
Публичный кабинет, `/sub`, платежи, регистрация/логин. **Крупнейший файл проекта**
(см. аудит — кандидат на распил). Middleware: `security_headers_middleware`,
`csrf_middleware` (double-submit для POST/PUT/DELETE/PATCH к `/api/*`, кроме
`_CSRF_EXEMPT_PREFIXES`). Auto-instrumentation Prometheus.

Ключевые хелперы:
- `_real_ip(request) -> str` = `core.utils.real_ip` (см. аудит).
- `_user_id_from_request(request, fallback_token) -> int|None` — cookie-сессия →
  fallback magic-token.
- `_set_session_cookie(response, user_id)`, `_clear_session_cookie(response)`.

Ключевые эндпоинты (≈75 маршрутов, выборка):

| Метод / путь | Назначение | Вход → Выход |
|--------------|-----------|--------------|
| `GET /sub/{device_id}` | **Основная выдача подписки** | header `x-hwid`, UA → plain base64 / JSON-конфиг; кэш-first; HWID-gate; IP-лимит; chargeback-block |
| `GET /geo/{name}` | Гео-файлы (geoip/geosite) | → `.dat` |
| `POST /api/auth/register` | Email-регистрация | `EmailRegister{email,password,captcha,ref}` → `{status}` |
| `POST /api/auth/verify` | Подтверждение кода | `{email,code}` → сессия |
| `POST /api/auth/login` | Вход email/login | `EmailLogin` → cookie (rate-limit IP+email, captcha, bcrypt) |
| `POST /api/auth/google` | Google Sign-In | `{credential:JWT}` → сессия (проверка RS256/aud/iss) |
| `POST /api/auth/tgwebapp` | Telegram Mini App вход | подписанный `initData` → сессия |
| `POST /api/auth/logout_all` | Revoke всех сессий | INCR epoch |
| `POST /api/device/add`, `/delete`, `/update_key`, `/change_plan`, `/autorenew`, `/resume`, `/buy_gb`, `/quota`, `/rename` | Управление устройствами | `{token,device_id,...}` → `{status}` |
| `POST /api/payment/create` | Создать платёж | `PaymentCreate{token,amount}` → `{payment_url}` |
| `POST /api/payment/webhook/platega`, `/api/platega/webhook` | **Callback Platega** | header X-MerchantId/X-Secret + body → 200/401 |
| `POST /api/payment/refund_request` | Запрос возврата | `RefundRequest` → `{status}` |
| `POST /api/promo/activate`, `/promo/partner_confirm` | Промокоды | `{code,token}` → `{status}` |
| `GET /api/partner/summary`, `/history`; `POST /partner/withdraw`, `/transfer`, `/create_code`, `/delete_code` | Партнёрка | → JSON сумм/истории/действий |
| `GET /api/csrf` | Выдать CSRF-токен | → `{token}` + cookie |
| `GET /health`, `/health/ready`, `/metrics` | Пробы + метрики | → JSON / Prometheus |
| `GET /cabinet`, `/cabinet/{token}`, `/auth/from_bot/{token}`, `/tgapp` | HTML кабинета / входы | → HTML |

### `api/admin_app.py` — `sihaadmin` (:8001)
- Middleware `admin_csrf_middleware` — Origin/Referer-check против `MAIN_DOMAIN`
  (активен только если `MAIN_DOMAIN` задан). Отдельный DB-пул. Mount `/admin/static`.

### Пакет `api/admin/` (распилен из моно-файла)
| Модуль | Роутов | Содержание |
|--------|-------:|-----------|
| `_common.py` | — | State/хелперы: `_is_authed(request)->bool` (cookie=HMAC(secret,ip)), `_admin_tier(request)->int` (заголовок X-Admin-Tier), 2FA (`_issue_2fa_challenge`/`_verify_2fa_code`) |
| `auth.py` | 6 | `/`, `/login`, `/verify-code`, `/logout` (bcrypt + email-2FA по tier) |
| `users.py` | 16 | `/api/user*`, `/api/users*`, tariff_access |
| `servers.py` | 30 | серверы, inbounds, пулы, тарифы, устройства, домены, провижн нод |
| `payments.py` | 8 | payments, refund, promo |
| `dashboard.py` | 18 | dashboard, traffic, events, audit, errors, system, config, телеметрия |
| `content.py` | 19 | site_content, bot messages/buttons, sub-settings, broadcast |
| `debug_keys.py` | 5 | debug-ключи (провижн без биллинга) |

---

## 8. Слой `bot/` и `workers/`

### `bot/` (aiogram 3.x + FSM)
- `bot.py` (4328 стр.) — хендлеры, меню, FSM, точка входа (`python -m bot.bot`).
  Inline-меню, edit-in-place (`_EditProxy`), пагинация, экран выбора приложения,
  онбординг `/start` (сразу создаёт ЛК), привязка email (`/attach <token>`).
- `bot_content.py` (1061 стр.) — тексты, клавиатуры, i18n-строки.
- **Уведомления юзерам идут НЕ из хендлеров, а через `stores/notifications.py`**
  (общая точка для web/бот/воркеров, без циклического импорта).

### `workers/` (см. §1 расписание)
- `arq_worker.py` (746 стр.) — `WorkerSettings`, cron + event-triggered джобы:
  `reconcile_pending_payments` (enqueue при создании платежа), `nightly_rebalance`,
  `resync_plan_assignments(ctx, plan_id)` (при сохранении тарифа/пула).
- `traffic_collector.py` — сбор трафика + `last_online_at`; чистые
  `last_online_ms_to_dt`/`last_online_updates`.
- `notify_*`, `auto_delete.py`, `cleanup.py`, `bypass_billing.py`,
  `partner_convert.py`, `broadcast.py` — фоновые задачи (все с dry-run флагами).

---

## 9. Компонент `appaz-vpn/` (bash/nginx — разворачивание VPN-нод)

**Не Python.** Разворачивает сами VPN-ноды (хосты `*.appaz.xyz`), маскированные
под легитимный HTTPS-сайт. Ключевые части:
- `deploy/deploy.sh` (57 КБ) — основной установщик ноды (роли `exit`/`bridge`).
  Целостность проверяется `deploy/deploy.sh.sha256` (при правке — пересчитать!).
- `deploy/node-agent.sh` (36 КБ) — **forced-command обёртка** для SSH-оркестрации
  с бэкенда: whitelist глаголов (`ping`/`status`/`create-inbound`/`origin-add-exit`/
  `make-lifeline`/…), парсинг `SSH_ORIGINAL_COMMAND` (`read -a` → verb+args),
  JSON-ответ. Пара к `core/node_ssh.WHITELIST_VERBS`.
- `deploy/bootstrap.sh`, `deploy/master/*` — доставка тарбола `appaz-vpn/` на ноды.
- `nginx/appaz.conf` — реверс-прокси нод (`proxy_set_header X-Forwarded-For
  $proxy_add_x_forwarded_for` — релевантно аудиту).
- `deploy/finalize-node.sh` + `net-tune.sh`/`bind-nginx-ip.sh`/`fix-hysteria-hopping.sh`/
  `mask-hysteria-ip.sh`/`set-egress-ip.sh` — пост-настройка multi-IP нод.
- Собственный `appaz-vpn/.gitignore` защищает `*.key/*.pem/*.crt`, `secrets/`.

---

## 10. Внешние интеграции

| Сервис | Направление | Модуль | Аутентификация |
|--------|------------|--------|----------------|
| **Platega** (платежи) | out (create/status) + in (webhook) | `stores/payments.py` | X-MerchantId + X-Secret (заголовки) |
| **Telegram Bot API** | out (бот + уведомления) | `bot/`, `stores/notifications.py` | BOT_TOKEN; прокси для РФ |
| **3x-ui / Xray панели** | out (HTTP API) + опц. SSH | `panel/xray_api.py`, `core/node_ssh.py` | login/pass (Fernet), `verify=False` |
| **Resend / Unisender / SMTP** | out (email) | `core/mail.py` | API-ключи (credstore) |
| **Cloudflare Turnstile** | out (verify) | `core/captcha.py` | TURNSTILE_SECRET_KEY |
| **Google Identity** | out (JWKS) | `api/web.py` | публичный CLIENT_ID + проверка JWT |
| **Rapira** (курс USDT/RUB) | out | `core/rapira.py` | нет (публичный, fail-soft) |

---

## 11. Конфигурация и секреты (карта)

- **Секреты (systemd-creds):** `BOT_TOKEN`, `DB_PASS`, `ADMIN_SECRET`,
  `ADMIN_PASSWORD_HASH`, `SESSION_SECRET`, `SERVERS_FERNET_KEY`,
  `PLATEGA_MERCHANT_ID`, `PLATEGA_API_KEY`, `RESEND_API_KEY`,
  `TURNSTILE_SECRET_KEY`, `NODE_SSH_KEY`, `NODE_BRIDGE_UUID`, `LIFELINE_UUID`.
- **Ещё в `.env` (план переноса, заморожено):** `S3_ACCESS_KEY`/`S3_SECRET_KEY`,
  `PROXY_URL`.
- **Бизнес-настройки (НЕ секреты):** `business_settings.json` (бонусы, лимиты,
  комиссии, флаги; hot-reload через админку). Не в git.
- **Клиентские конфиги (не в git):** `core/routing.json`, `core/apps.json`
  (правятся через админку, читаются fail-soft из `.example`).

---

## 12. Быстрые «точки входа» для типовых задач агента

| Задача | Начни отсюда |
|--------|--------------|
| Изменить выдачу подписки | `api/web.py::get_subscription` + `panel/xray_json.py` / `xray_api.py` |
| Тронуть биллинг/списание | `stores/billing.py` + `stores/prorate.py` (+ тесты `test_partial_billing.py`) |
| Платежи/webhook | `stores/payments.py` + `api/web.py::api_payment_webhook` |
| Аутентификация ЛК | `core/auth.py` + `api/web.py` (login/register/google/tgwebapp) |
| Админка | `api/admin/*` + `api/admin/_common.py` |
| Устройства | `stores/device_service.py` + `panel/xray_api.py` |
| Панельные вызовы | `panel/xray_api.py` |
| Новый config-флаг | `core/config.py` (`_env*`) + `core/README.md` |
| Новая таблица | `scripts/migrate.py` (идемпотентно) + `HANDOFF.md` |
| Развернуть VPN-ноду | `appaz-vpn/deploy/deploy.sh` (bash) |

---

## 13. Скрытые зависимости и неочевидные связи (добавлено в Фазе 2)

Этот раздел фиксирует то, что не видно при беглом чтении сигнатур: триггеры БД,
фоновые подписчики, модель конкурентности, каналы eventual-consistency и
fail-режимы. Именно здесь чаще всего ломаются рефакторинги.

### 13.1 Триггеры и «магия» на стороне PostgreSQL
- **`devices_after_delete_history`** (AFTER DELETE ON `devices`, функция
  `fn_devices_history_log()` — `scripts/migrate.py:815-833`). При **любом**
  `DELETE FROM devices` строка автоматически копируется в `devices_history`
  (`deleted_by='auto'`). Следствия для агента:
  - Не нужно вручную писать `devices_history` при удалении устройства — триггер
    сделает это сам; двойная вставка = дубль.
  - `deleted_by` из триггера всегда `'auto'` — он **не** фиксирует, кто удалил
    (админ/юзер/cron). Если нужна атрибуция — она задаётся отдельно вызывающим
    кодом, а не триггером.
  - `ON DELETE CASCADE` на дочерних таблицах (`device_traffic_snapshots` и т.п.)
    срабатывает вместе с удалением — поэтому `device_service.delete_device`
    ПЕРЕД удалением фиксирует финальный дельта-снимок трафика (`device_service.py:650+`).

### 13.2 Фоновые задачи и жизненный цикл процессов
- **`sihaweb` startup** (`api/web.py::lifespan`, строки 87-128):
  1. `db.create_pool()`;
  2. **массовый `UPDATE devices SET links_updated_at = NULL`** — сброс кэша
     подписок при каждом рестарте (ленивый ресинк на следующем `/sub`);
  3. запуск **четырёх Redis pub/sub-подписчиков** hot-reload:
     `bot_content.start_subscriber()`, `sub_settings.start_subscriber()`,
     `business_settings.start_subscriber()`,
     `site_content_store.start_invalidation_listener()` (ссылки на task'и
     хранятся в module-level/`app.state` — защита от GC).
- **`sihaadmin` startup** (`api/admin_app.py::lifespan`): свой DB-пул (не шарится
  с web) + `business_settings.start_subscriber()`.
- **Fire-and-forget task-реестры** (защита от сборки GC незавершённых задач —
  корректный паттерн `set` + `add_done_callback(discard)`):
  `api/web.py::_PULL_GC_TASKS` (снятие клиента со старых серверов после pull),
  `_TELEMETRY_TASKS` (запись телеметрии `/sub`).
- **Event-triggered arq-джобы** (НЕ cron): `reconcile_pending_payments`
  (enqueue из `api_payment_create`, singleton через Redis-лок, живёт пока есть
  pending) и `resync_plan_assignments(plan_id)` (enqueue при сохранении
  тарифа/пула/удалении сервера из админки).

### 13.3 Модель конкурентности (advisory-локи и `FOR UPDATE`)
Финансовая и claim-логика сериализуется **per-user** через
`core.db.lock_user` / `lock_two_users` (deadlock-safe, порядок по возрастанию
`user_id`). Где используется:
- `stores/device_service.add_device` — `conn.transaction()` + `lock_user` вокруг
  проверки баланса → провижн → списание (сериализация add_device одного юзера).
- `stores/payments.apply_payment_status` — `lock_user`/`lock_two_users` +
  повторная проверка `status` под локом (идемпотентность webhook↔admin-sync).
- `stores/partner_store.create_withdrawal` / `transfer_to_balance` — `lock_user`
  + пере-чтение доступного баланса сейфа под локом (нет двойного вывода).
- `stores/users_store.charge_balance` — `SELECT … FOR UPDATE` + кламп к
  доступному (списание не уходит в минус, конкурентные списания сериализуются).
- `stores/users_store.add_balance` — атомарный инкремент `col = col + $1`.

⚠️ **Исключение (см. аудит S11):** N-HWID claim в `api/web.py::_hwid_gate` НЕ
берёт per-device лок — `count(*) → INSERT WHERE c < cap` подвержен TOCTOU-гонке.

### 13.4 Eventual consistency БД ↔ панели Xray
Состояние клиента живёт в двух местах: наша БД (`devices.assigned_server_ids` —
**источник правды**) и панели 3x-ui. Каналы согласования:
- `panel/xray_retry` — очередь `xray_pending_ops`: упавшие панельные операции
  (add/remove) ретраятся с backoff.
- `panel/xray_reconcile` — периодическая сверка БД↔панель, alert на дрейф.
- Провижн в `add_device`/`update_device_key` идёт **внутри** DB-транзакции
  вместе с HTTP к панели (см. аудит: долгая tx поверх сетевого I/O).
- `/sub` НЕ ребалансит; изменения состава тарифа пропагируются ресинком
  (`resync_plan_assignments`), инвалидация кэша — `links_updated_at=NULL`.

### 13.5 Fail-режимы (что происходит при недоступности Redis)
- **Rate-limit** (`core/ratelimit.py:139-150`): `fail_mode='open'` для
  `login`/`register`/`sub` (Redis down → **пропускаем**), `fail_mode='closed'`
  для admin-логина/2FA (Redis down → отказ). См. аудит S12.
- **Auth revocation** (`core/auth.py`): epoch-чек «выйти везде» при сбое Redis →
  epoch 0 (**fail-open** — ревокация не срабатывает); entry_token-чек при сбое
  Redis → `None` (**fail-closed** — считаем сессию отозванной).
- **`/sub` IP-tracking**: Redis fail → fallback на DB-путь (`_track_device_ip_db`).
- **Логические Redis-БД разделены:** rate-limit (`REDIS_DB_RATELIMIT`), sub_cache
  (свой db), очереди arq — разные номера db одного Redis.

### 13.6 Двойная схема аутентификации в ЛК
`_user_id_from_request` (`api/web.py:2080`): сначала cookie-сессия
(`auth.read_session`), затем fallback на magic-token из тела (`_resolve_user_id`).
Все device-эндпоинты передают полученный `user_id` в `device_service`, а тот
**строго скоупит по `user_id`** (`WHERE id=$1 AND user_id=$2` либо проверка
`device["user_id"] != user_id`) — IDOR по устройствам отсутствует (проверено в
Фазе 2).

---

## 14. Системный и сетевой слой (добавлено в Фазе 3)

Низкоуровневый срез: пулы соединений, таймауты, файловые дескрипторы, очереди,
владение памятью и точки блокировки event loop. Нужен, чтобы оценивать
поведение под нагрузкой и при сетевых сбоях.

### 14.1 Пулы соединений и их границы

| Ресурс | Где создаётся | Границы / параметры |
|--------|---------------|---------------------|
| **PostgreSQL** (web) | `core/db.create_pool()` → `app.state.db` | asyncpg-пул через **PgBouncer** (transaction-mode) |
| **PostgreSQL** (admin) | `api/admin_app.lifespan` | **Отдельный** пул, не шарится с web |
| **Redis: sessions** | `core/redis_store.get_redis()` | `BlockingConnectionPool`, `max_connections=20`, `timeout=2`, `socket_timeout=2` |
| **Redis: rate-limit** | `core/ratelimit._get_redis()` | `BlockingConnectionPool`, `max_connections=20`, `socket_timeout=2`, + Lua `token_bucket.lua` (`script_load` один раз, fallback на `eval` при `NOSCRIPT`) |
| **Redis: sub_cache** | `stores/sub_cache._get_redis()` | `BlockingConnectionPool`, своя логическая БД |
| **Redis: pub/sub** | `core/redis_store.create_pubsub_client()` | **Отдельный клиент без ограничения пула**; `socket_keepalive=True`, `health_check_interval=30`, **без `socket_timeout`** (см. аудит L4) |
| **Redis: arq** | `core/arq_client` / `workers/arq_worker` | `REDIS_DB_ARQ=0` |
| **HTTP: xray-панели** | `core/http_client.get_xray_client()` | singleton, `verify=False`, `max_connections=100`, `max_keepalive=20`, default `timeout=10`, **per-request `HTTP_TIMEOUT=3.0`** (`panel/xray_api.py:58`) |
| **HTTP: внешние API** | `core/http_client.get_external_client()` | singleton, `verify=True`, `max_connections=50`, `max_keepalive=10`, `timeout=20`, `mounts` для прокси-хостов |
| **HTTP: broadcast** | `workers/broadcast._make_client()` | **отдельный** клиент на прогон рассылки, `timeout=20`, живёт всё время рассылки (десятки минут) |
| **SSH: ноды** | `core/node_ssh.run()` | asyncssh, per-node `asyncio.Lock` (`_locks[server_id]`), `NODE_SSH_TIMEOUT=60`, `NODE_SSH_RETRIES=4` |

Логические Redis-БД **разделены** намеренно: деградация одной подсистемы не
должна ронять соседние. Но они живут в **одном инстансе Redis** — исчерпание
`maxclients`/памяти бьёт по всем сразу (см. аудит L3/L5).

### 14.2 Бюджеты времени (таймауты и потолки удержания)
- Панельный вызов: `HTTP_TIMEOUT=3.0` **на запрос**. `add_device`/`update_device_key`
  провижнят N серверов × несколько вызовов → кумулятивно **до десятков секунд**
  под DB-транзакцией и advisory-локом (аудит P3/L9).
- Провижн ноды: весь handler в `asyncio.timeout(NODE_PROVISION_TIMEOUT=150)`,
  вторичная запись аудита — `log_action_bounded(timeout=NODE_AUDIT_TIMEOUT=5)`.
  **Это единственное место с общим бюджетом времени** — паттерн для остальных.
- Платежи: `create_payment` 20с, `get_transaction` 15с.
- Redis short-lived: `socket_timeout=2` (быстрый отказ → fail-open/closed по правилу).

### 14.3 Жизненный цикл фоновых задач (кто держит ссылку)

| Задача | Где | Ссылка удерживается? |
|--------|-----|----------------------|
| 4 pub/sub-подписчика hot-reload (`bot_content`, `sub_settings`, `business_settings`, `site_content`) | `lifespan` web/admin | ✅ module-level `_subscriber_task` / `app.state._site_content_task` |
| Pull-based GC (снятие клиента со старых серверов) | `api/web.py::_fire_and_forget_gc` | ✅ `_PULL_GC_TASKS` + `add_done_callback(discard)` |
| Телеметрия `/sub` | `api/web.py::_capture_sub_telemetry` | ✅ `_TELEMETRY_TASKS` + `add_done_callback(discard)` |
| **Массовая рассылка** | `workers/broadcast.py:189` | ❌ **нет** (аудит L7) |
| **bg-drain при реактивации сервера** | `api/admin/servers.py:220` | ❌ **нет** (аудит L7) |
| **legacy channel bonus** | `bot/bot.py:3848` | ❌ **нет** (аудит L7) |

### 14.4 Очереди и их ёмкость

| Очередь | Носитель | Производитель → Потребитель | Ограничение |
|---------|----------|------------------------------|-------------|
| `sub:ipq` (write-behind IP-логов) | Redis LIST | `/sub` (`LPUSH`) → arq cron `drain_sub_ip_queue` (30с) | `LPOP count=IPQ_DRAIN_MAX(5000)`; **длина списка не ограничена** → ёмкость дренажа ≈166 зап/с (аудит L5) |
| `xray_pending_ops` | PostgreSQL | упавшие панельные операции → `xray_retry.drain` (cron 30с + bg-drain) | таблица, чистится retention'ом |
| arq job queue | Redis db 0 | web/bot enqueue → `sihaworker@1/@2` | стандартные лимиты arq |
| Telegram-рассылка | in-process цикл | админка → `_run` | `THROTTLE_DELAY=0.05` (~20 msg/s), guard `_state["running"]` (аудит L7) |

### 14.5 Файловые ресурсы (кто пишет, кто читает, конкуренция)

| Файл | Писатель | Читатель | Конкуренция |
|------|----------|----------|-------------|
| `business_settings.json` | админка (`config_files.save_file`) | **все процессы** (`business_settings._load()` по pub/sub) | ⚠️ truncate-then-write, без `os.replace`/fsync/flock (аудит L1) |
| `core/routing.json` | админка | **`/sub` на каждом cache-miss** (`load_routing_config`, **кэша нет**) | ⚠️ то же + блокирующий `json.load` в event loop (L1) |
| `core/apps.json`, `landing.json` | админка | `app_registry` / `landing_store` (fail-soft → `.example`) | ⚠️ то же |
| `core/email_rules.json` | админка | кэш в RAM, требует рестарта | — |
| `core/logs/errors.jsonl` (+`.1`) | **все процессы** (`error_log.log_error`) | админка (`get_recent_errors`, `count_errors_since`) | ⚠️ `threading.Lock` только внутри процесса; ротация 5 МБ — межпроцессная гонка (аудит L8) |
| `$PROMETHEUS_MULTIPROC_DIR/*.db` | каждый worker-процесс (mmap, per-PID) | `GET /metrics` (mmap **всех** файлов) | ⚠️ `mark_process_dead` не вызывается; очистка — внешний systemd `ExecStartPre` вне git (аудит L6) |
| `/run/credentials/<unit>/*` | systemd (ro tmpfs) | `config._secret()` при старте | — |

### 14.6 Владение памятью (что живёт долго)
- `business_settings._settings` — dict, **заменяется по ссылке** целиком
  (`_settings = data`) → читатели видят консистентный снимок; при ошибке
  парсинга заменяется на `{}` (аудит L2).
- `api/web.py::_PULL_GC_TASKS` / `_TELEMETRY_TASKS` — self-cleaning (ограничены
  текущей конкурентностью, не растут).
- `api/admin/_common.py::_pending_codes` — 2FA-коды в RAM, чистятся
  `_purge_expired_codes()` на каждой попытке логина (TTL 300с).
- `core/node_ssh.py::_locks` — dict `server_id → asyncio.Lock`, растёт по числу
  серверов (ограничено, не утечка).
- `workers/broadcast.py::_state` — глобальный прогресс-dict (TOCTOU, аудит L7).
- singleton httpx-клиенты — живут всю жизнь процесса, намеренно не закрываются.

### 14.7 Точки блокировки event loop (синхронный код в async-пути)
Значимо, т.к. прод — 2 vCPU и uvicorn-воркеры однопоточны:

| Место | Что блокирует | Оценка |
|-------|---------------|--------|
| `core/auth.verify_password` / `security_utils.admin_password_check` | bcrypt cost=12 | ~250 мс/вызов (аудит P1) |
| `core/metrics.metrics_response_body()` в `GET /metrics` | mmap + агрегация **всех** `.db` | растёт с числом файлов (L6) |
| `panel/xray_json.load_routing_config()` | `open` + `json.load` на каждом cache-miss `/sub` | зависит от размера routing.json (L1) |
| `core/error_log.log_error()` | `open`/`write` под `threading.Lock` | при пачке ошибок / медленном диске (L8) |
| `core/error_log.get_recent_errors/count_errors_since` | парсинг до 10 МБ JSONL | O(размер файла) на запрос (L8) |
| `core/security_utils.is_safe_external_host()` | `socket.getaddrinfo` (блокирующий DNS) | только admin-формы, вне горячего пути |
| `core/business_settings._load()` | `json.load` конфига | по pub/sub-invalidate, редко |

---

_Карта отражает состояние репозитория на момент анализа. Источники истины —
код и README подпапок (`api/`, `core/`, `stores/`, `panel/`, `bot/`, `workers/`,
`scripts/`), а также `HANDOFF.md` (история решений) и `CLAUDE.md` (правила)._
