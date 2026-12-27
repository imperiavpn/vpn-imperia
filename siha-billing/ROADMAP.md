# SihaVPN — глобальный roadmap

**Назначение:** зафиксированный глобальный план развития, чтобы следующий Claude / разработчик мог быстро понять «что уже сделано, что осталось, где мы сейчас».

**Источник:** roadmap Мухаммада (Part 0 + Part 1 «блок C» + Part 2 «8 пунктов без деталей»). Приложен ниже целиком, с проставленным статусом по каждому пункту.

**Легенда:**
- ✅ — сделано, проверено в проде.
- ⚠️ — сделано частично / отклоняется от изначального дизайна.
- ❌ — не сделано.

**Параллельная работа (вне этого roadmap'а):** REG-001..REG-060 — антиабуз, компактификация user_id, реферальная система v2 (PROMO_MODE + CPA + RevShare + уведомления), эшелонированный антифрод регистрации по email, Smart Routing v2 (8.1–8.3), reconcile DB↔xray. Полностью закрыто, детали в `HANDOFF.md` → Roadmap.

**Текущий эпик — «Глобальный рефакторинг тарифов/пулов/нод» (в проде):** блок «Подписка v2» — два формата подписки (`plain` | `json`, Xray full-config с observatory/`leastLoad`-балансировщиком + decoy VLESS-TCP-REALITY), HWID-привязка устройства, телеметрия `/sub`, отдача гео-файлов, `servers.display_name` + пулы↔серверы + домены-на-сервер, а также экран выбора приложения (INCY/HAPP/v2RayTun) с per-app шифрованием ссылки подписки (INCY crypt1 локально / HAPP crypt5 через API / v2raytun RSA за флагом; фолбэк на import — никогда не падаем) в боте и кабинете. Плюс БС/обход-тариф через CDN (XHTTP+padding, per-exit АВТО/СВОБОДА) и админ-инструмент «Debug-ключи» (ничейный ключ под тариф для проверки выдачи `/sub` по UA/приложению/ОС/крипто). Детали и открытые вопросы — `HANDOFF.md` → «Подписка v2» / «Phase 5». **Пулы v2 (за `SUB_POOL_V2_ENABLED`, на тест-тарифах):** «пулы подключений» — тариф отдаёт ДОП-контейнер = одно подключение наименее нагруженного сервера пула (несколько пулов, очередь `sort_order`, имя по подключению до `\|`, маркер `\| pool` прячет спец-подключение из обычных контейнеров, mixed/hybrid listener); выборочный on-demand провижн (клиент привязан только к нужному инбаунду), СВОБОДА берёт не-авто exit, обход провижит только используемые exit-входы. TTL кэша `/sub` вынесен в business_settings (`sub_cache_ttl_sec`). Осталось: пер-пул гейт по версии приложения (AmneziaWG-пул). Серверный whitelist-routing lifeline — СДЕЛАНО (`node_orchestrator._lifeline_routing_rules` + `make_lifeline`/кнопка «Сделать lifeline», whitelist `LIFELINE_ALLOW_DOMAINS`/`_IPS`). Детали — `HANDOFF.md` → «Пулы v2». **M4 — SSH-оркестрация нод (авто-провижн мульти-exit):** бэкенд провижнит exit/origin-ноды по SSH через forced-command обёртку (`node-agent.sh`) там, где 3x-ui API не может (NAT/сокеты/инбаунды/xray-шаблон/nginx); кнопки «три точки» в карточке сервера (make-exit / link-origin / migrate-sockets / status), за флагом `NODE_SSH_ENABLED`. **БОЕВОЙ на проде** (проверено 2026-09-20: `NODE_SSH_ENABLED=true`, origin #5 + per-exit инбаунды `/exit-N` видны в `/sub`, тариф СВОБОДА держит ТСПУ). Детали — `HANDOFF.md` → «M4 — SSH-оркестрация нод» / «Phase 5». **Партнёрка блогеров + 3-й бонус-режим (на той же ветке):** персональные промокоды блогеров (реферал + бонус-подписка), реф-заработок 10% партнёра в выводимый USDT-сейф (pending RUB → cron-конвертация по курсу Rapira → вывод вручную / перевод в баланс ЛК), и режим `BONUS_MODE=sub_trial` — кнопка «Получить пробный доступ» (короткая бесплатная подписка новичку взамен баланс-бонуса). Вкладка партнёра в боте (`/partner`) и ЛК, обработка заявок вывода в админке. Детали — `HANDOFF.md` → «Партнёрка блогеров». **Follow-up (та же ветка):** бонусные тарифы настраиваются В КАРТОЧКЕ ТАРИФА (роль `welcome`/`promo` + дни + тариф-приёмник), выданное бонус-устройство идёт с баджем «🎁 Бонус» и по истечении срока авто-конвертируется в приёмник → обычный биллинг; подарочные промокоды `kind='gift'` с фиксированной датой окончания (Рамадан/Курбан-байрам); ID тарифов в админке; фиксы Bug A (ложное «продлено» без бонус-устройства) и Bug B (партнёрский сейф не зависел от бонус-режима). **Клиентская конфигурация подключения инбаунда (сделано, за `SUB_INBOUND_CLIENT_STREAM_ENABLED`, деф. True):** владелец в разделе Inbounds видит ПОЛНЫЙ клиентский outbound каждого инбаунда и правит его целиком только для этого подключения (`inbound_host_overrides.client_stream_json`); применяется ВЕРБАТИМ, идентичность ноды (host/path/sni/serviceName) подставляется поверх; без правки — выдача байт-в-байт прежняя; деталь — `HANDOFF.md` → «Клиентские stream-шаблоны обычных инбаундов». **Шаблоны подключений + fp по устройству (ноя-2026, сделано):** мастер держит «шаблоны подключений» (блобы инбаундов, таблица `connection_templates`, вкладка админки), нода создаёт их инбаундами через 3x-ui API (`deploy/apply-templates.sh` на поднятии / бэкенд-кнопка «Применить шаблоны»), remark несёт маркер `@tpl<id>`; на /sub uTLS-fp подменяется ПО UA устройства взвешенным round-robin поверх кэша (пер-шаблон `@tpl` + глоб-fallback, `SUB_FP_PER_DEVICE_ENABLED` деф. False); плюс фиксы «правка инбаунда прилипала к чужому транспорту» и «скрытый инбаунд id 1» (node-agent `unhide-inbounds`), и опциональный отказ от выбора ОС при добавлении устройства (`DEVICE_OS_PICKER_ENABLED`, деф. True — fp теперь по UA, ОС стала рудиментом). Детали — `HANDOFF.md` → «connection_templates». **Бек/exit/фронт (ноя-2026, сделано):** фича «фронт» (сменный входной IP) удалена целиком (не доработана); бек (egress через IPIP) переведён из отдельной серверной карточки в ПОЛЯ карточки exit (`servers.bek_host`/`bek_ssh_port`); добавлена саморегистрация ноды на мастере — скрипт поднятия POST'ит `/api/node/enroll-exit` (создать/изменить карточку) и `/enroll-bek` (прикрепить бек по id), деплой-токен + гейт `NODE_ENROLL_ENABLED` (деф. off). **Бренд сайта (ноя-2026, сделано):** знак «щит SV» (починенный щит владельца; фавикон и иконки) и анимированный лого «SIHA VPN SECURE» из картинок владельца (цепи расходятся → SECURE делает оборот → сходятся, раз в 30 с; в шапках длиннее ×1.8) в шапках лендинга/doc/ЛК; в телефоне-макете главной — вариант владельца «цепи втягиваются в точки» в раскладке «SIHA VPN / SECURE» + щит SV, серверы +Франция/Финляндия; ассеты по `/api/brand/*` (видны и через edge-домены ЛК), `core/brand.py`. Детали — `HANDOFF.md` → «Бренд сайта». **Бот v2 (дек-2026, сделано, раскатка по гейту):** новый вид бота под одним гейтом `BOT_V2_USERS` (чистая `utils.rollout_on`, та же, что у выбора способа оплаты) — оферта «Принимаю/Не принимаю» ДО создания аккаунта (ссылки на соглашение и политику), пополнение без мусора в переписке (удаление старых сообщений + кнопки «Отменить оплату»/«Главное меню» + снятие кнопки «Оплатить» по сроку счёта без поллинга), баннер приветствия `/api/brand/bot-banner.mp4` и нижняя клавиатура из одной кнопки «Главное меню». Детали — `HANDOFF.md` → «Бот v2».

**Эпик «Поддержка» (стартовал, замена стороннего LivegramBot):** своя поддержка через собственный бот `sihasupport` + форум-топики. **Фаза 1 (сделано):** клиент пишет боту в ЛС → тред-топик «Тикет #N · Имя» в форуме-супергруппе владельца, ответ владельца в топике уходит клиенту в ЛС; антифлуд (`support_tg_msg`), escape, гейт `SUPPORT_TG_ENABLED`. **Фаза 2 (сделано):** веб-livechat на сайте и в ЛК — виджет (плавающая кнопка + панель, `api/support_widget.py`), аноним через имя/контакт+Turnstile, залогиненный сливается с TG-тредом; клиент→форум через Redis-реле бота, ответ владельца→браузер по SSE; журнал `support_messages` (история + под ИИ), SSE-лимиты (коннекты/IP+idle+heartbeat); гейт `SUPPORT_WEB_ENABLED`. **Вложения (скриншоты/логи/видео) во всех каналах — хранилище Telegram** (в БД только `file_id`): в TG шлют нативно, в вебе «скрепка» → `POST /api/support/upload` → бот постит в форум → показ через прокси `GET /api/support/file/{id}`; лимиты (business_settings) картинки/файлы 5МБ, видео 20МБ; гейт `SUPPORT_WEB_UPLOAD_ENABLED`. **Фаза 3 (сделано):** операторы — личная TG-группа на оператора (приватность: не видят архив/чужое/старую переписку — редакт-шапка без контактов, реплей только текущей сессии), онбординг `/op_add`+`/register`, ступенчатая раздача «Принять #N» + атомарный claim, слоты=5, авто-закрытие 12ч (+ кнопка «Закрыть»), фон-sweep (очередь/ретеншн); ретеншн архива `SUPPORT_ARCHIVE_TTL_DAYS` в админке (деф. вечно, под будущую ИИ-первую линию); гейт `SUPPORT_OPERATORS_ENABLED`. Детали — `HANDOFF.md` → «Поддержка».

**Будущее (вне объёма):** ИИ-первая линия — архив `support_messages` копится под дообучение; точка вставки ПЕРЕД раздачей операторам (ИИ отвечает → не решено/просит человека → ступенчатая раздача).

**Эпик (ПЛАН, не начат) — разделение доменов/IP + CF-автоматизация + админ-инструменты нод:** снизить single-point-of-failure по доменам/IP (разнести сайт/ЛК-APP/подписку на независимые домены с CF roundRobin/фейловером по нодам) и убрать ручной SSH из рутины (CF-клиент на account-API → домен→A-запись→серт→nginx из админки; токены заведения нод с тумблером SSH-ключа — заодно системный фикс Bug #4; IP-инвентарь нод; ветка/коммит прода в админке). Подписка уже ~готова (`SUB_PATH`/`role_sub`/`set-sub-proxy`), CF уже используется для DNS-01 сертов — эпик это обобщает и централизует. Полный дизайн, фазы, риски и порядок — **`docs/epics/domain-ip-cf-admin.md`**.

---

## Part 0: /attach — модалка + выбор + merge

### ✅ 0.1. Web (`web.py`)
- ✅ POST `/api/auth/tg_link` → JSON `{tg_url, tg_app_url, attach_cmd, expires_in_min}`. Helper `_issue_tg_link_token(user_id)`.
- ✅ GET `/auth/tg-link` **оставлен** как legacy-redirect (для старых закладок). Отклонение от плана осознанное.
- ✅ Кнопка «Привязать Telegram» → `openLinkTgModal()`.
- ✅ Модалка `tg-link-modal` с тремя кнопками (приложение / браузер / копировать команду) + toast.

### ✅ 0.2. Bot (`bot.py`)
- ✅ **UX-упрощение (сент 2026): `/start` СРАЗУ создаёт ЛК** — экран выбора
  «🆕 Создать / 🔗 Привязать» (`_start_choice_kb` + callbacks
  `start_create`/`start_attach_info`) удалён (лишний клик). Привязка существующего
  email-кабинета осталась без изменений: deep-link `start=link_<token>` из ЛК,
  скрытая `/attach <token>`, и слияние через `attach_tg_via_token`.
- ✅ `Command("attach")` → `cmd_attach` — скрытая команда (нет в `_base_commands`);
  клиент копирует её из ЛК (⋯ → «Привязать Telegram» → «Скопировать команду»).

### ✅ 0.3. Merge-логика (`users_store.py`)
- ✅ `attach_tg_via_token(conn, sender_tg_id, token)` — вся 9-шаговая транзакционная логика на месте (`users_store.py:1073`).
- ✅ ACID через `conn.transaction()` + FK `ON DELETE CASCADE`.
- ✅ Audit `user.merge`.

---

## Part 1: блок C — админ-панель

### ⚠️ C.0. Стратегия rebuild UI — Sidebar сделан
- ✅ **Sidebar layout**: горизонтальные табы (17 кнопок overflow-x) заменены на фиксированный левый sidebar с 5 логическими секциями (Дашборд / Клиенты / Инфраструктура / Система / Логи). Active-состояние через левый акцент (border-l-green). Mobile — hamburger + backdrop, автозакрытие после выбора.
- ✅ **Audit UI**: детали пре-парсятся `JSON.parse`; при успехе рендерятся построчно `key: <b>value</b>` в `<pre>`, fallback — raw text. Больше не «сплошная кишка».
- ❌ **Не сделано (осталось на будущее):** админка НЕ разнесена на модули `admin/routes/*.py` + Jinja templates — единый `admin_panel.py` (~5k строк) остаётся, разгон в модули отклонён как boilerplate без выигрыша при текущем размере.
- ❌ **Не сделано:** общий table-компонент, toast-уведомления (`alert()` местами), унифицированная кнопка ↑↓ — точечные визуальные UPD пойдут по мере правок.

### ✅ C.1. Пункт 5 — создание ЭК + tariff_access + email-вместо-имени
- ✅ Создание ЭК: `users.login VARCHAR(64) UNIQUE`, endpoint `POST /admin/api/user/create`, модалка «Создать ЭК» + копирование креденшилов (bug пустой админки резолвен, см. пункт «Post-deploy bug» ниже).
- ✅ Логин в `web.py /auth/login` поддерживает email ИЛИ login (case-insensitive для email).
- ✅ Таблица `tariff_access(user_id, plan_id, kind allow/deny)`. Helper `get_plans_for_user`. Endpoint `set_tariff_access`. Radio-buttons в модалке юзера.
- ✅ Email-вместо-имени: **REG-040** — `_DISPLAY_NAME_SQL` c приоритетом `COALESCE(email, login, username, '#user_short')`.

### ✅ C.2. Пункт 7 — трафик в Пользователях + сортировки
- ✅ Вкладка «Трафик» удалена из tab-bar (проверено: `switchTab` больше не содержит `'traffic'`).
- ✅ Materialized view `user_traffic_total` (`migrate.py:842`) + `UNIQUE INDEX` для `REFRESH … CONCURRENTLY`. Cron refresh из `traffic_collector`.
- ✅ Колонка «Трафик» в `/admin/api/users` + человекочитаемый формат `format_bytes`.
- ✅ Трафик по устройствам в модалке юзера.
- ✅ Сортировки + кнопка ↑↓ (унифицировано, dropdown полей).
- ✅ `devices_history` таблица + триггер `AFTER DELETE ON devices`. Колонка «Устройств» в формате `current / historical` (`5 / 8`).

### ✅ C.3. Пункт 8 — фильтры по периоду + вкладка «События»
- ✅ Endpoint `GET /admin/api/events?from&to&types&user`.
- ✅ 5 источников: `topup`, `refund`, `registration`, `device_add`, `device_del` (`_EVENT_TYPES` в admin_panel.py). `balance_low` не в источниках — П.2 отправляет напрямую в `notification_log`, отдельного merge с событиями не сделано.
- ✅ Вкладка «События»: date range + multi-select типов (chips) + search + таблица + CSV-экспорт.

### ✅ C.4. Dashboard (новая главная) — закрыто полностью
- ✅ `/admin` → `switchTab('dashboard')` по умолчанию. `loadDashboard()` вызывает `/api/dashboard`.
- ✅ KPI-карточки: users total/tg/email/login/active_30d, income d7/d30, payments pending/refund_pending, devices active/history, servers total/active, traffic total/d30, errors_24h.
- ✅ **Графики Chart.js** (за 30 дней): пополнения (bar, ₽), трафик upload+download (line, GB), регистрации (bar, count). CDN `chart.js@4.4.0` defer. Endpoint `/admin/api/dashboard/charts`. Календарное заполнение — «пустые» дни не сжимают ось. Chart-instances кэшируются в `_dashCharts` + `destroy()` при повторной загрузке.
- ✅ **Топ-5** — три блока: по балансу (₽), по трафику (bytes), по пополнениям (₽). display_name резолвится по REG-040 (email > login > username > #short). is_deleted юзеры исключены. Медаль-badge для 1/2/3 места.

### ✅ C.5. Важные миграции
- ✅ `ALTER TABLE users ADD COLUMN login VARCHAR(64) UNIQUE`.
- ✅ `CREATE TABLE tariff_access`.
- ✅ `CREATE TABLE devices_history` + триггер `AFTER DELETE`.
- ✅ `CREATE MATERIALIZED VIEW user_traffic_total`.
- ✅ FK `ON DELETE CASCADE` на всех дочерних таблицах юзера (`identity_history`, `devices`, `transactions`, `payments`, `notification_log`, `xray_pending_ops`, `device_ip_log`, …).

### ✅ Post-deploy bug: пустая админка (резолвед)
Диагноз в исходном плане верен: `Uncaught SyntaxError` из-за `\'` в inline-`onclick` внутри Python triple-quoted string (`createUserSubmit()`). Fix через `data-attribute` был применён, админка работает.

---

## Part 2: 8 пунктов (без детализации)

### ✅ П.1. UX логина/регистрации
- ✅ Enter в email → focus password (`onkeydown` handlers в `web.py landing`).
- ✅ Auto-submit кода: `onCodeInput(el)` шлёт после 6-й цифры.
- ✅ Коммит `bd45be6 feat(ux): Enter-навигация в логине/регистрации + auto-submit кода`.

### ✅ П.2. Авто-уведомления по балансу (TG/email)
- ✅ Cron `notify_balance.py` (11:00 МСК) — пороги 7 / 3 / 1 / 0 дней, TG → email fallback (`ENABLE_PROMO_EMAILS` rubilnik).
- ✅ Дедупликация через `notification_log(user_id, kind, ref_key)` UNIQUE.
- ✅ Цвета баланса в ЛК (5 порогов).
- ✅ Чек о пополнении.

### ✅ П.3. Placeholder имени устройства
- ✅ Коммит `bd45be6` — placeholder добавлен в модалку «Редактировать устройство».

### ⚠️ П.4. Контент в БД + редактор (i18n-ready) — foundation закрыт, backfill постепенный
- ✅ Таблица `site_content(key, lang, value, title, placeholders, updated_at, updated_by)` PK(key,lang) + CHECK lang IN ('ru','en').
- ✅ `site_content_store.py` — DEFAULTS-словарь (единственный source of truth для новых установок + fallback), `t(key, lang, **params)` с in-memory кэшем TTL 1h + Redis pub/sub `site_content.invalidate` (аналогично bot_content). `list_content`, `update_content`, `copy_language`, `reset_key`.
- ✅ **Language detection** (`_detect_lang` в web.py): `?lang=en` → cookie `siha_lang` → `Accept-Language` → default `ru`. `?lang=` пишет cookie на 90 дней. Cookie SameSite=Lax, HttpOnly=false (JS-переключатель сможет читать).
- ✅ **Web lifespan**: `start_invalidation_listener` подписывается на Redis-канал, локальный кэш сбрасывается сразу как админ жмёт «Сохранить».
- ✅ Мультиязычность `ru | en`. SUPPORTED_LANGS в store; расширение до `de/tr/...` — добавить в кортеж + CHECK constraint в migrate.py.
- ✅ **Админ-вкладка «Контент сайта»**: список всех ключей с бейджем `default`/`custom`, textarea редактирования, кнопки «Сохранить» / «Сброс» / «Заполнить из RU» (`copy_lang only_missing=true`).
- ✅ **Endpoints**: `GET /admin/api/site_content?lang=`, `POST /admin/api/site_content`, `POST /admin/api/site_content/copy_lang`, `POST /admin/api/site_content/reset`.
- ⚠️ **Backfill хардкодных строк**: pilot-набор в landing (hero, buttons, section titles) переведён на `t()`. Остальные строки (cabinet header/footer, Platega модалки, error pages) остаются хардкодом — переводятся инкрементально по мере правок. Ключи для этих строк уже засеяны в DEFAULTS, добавление новых через простое: `await t('new.key', lang)` + запись в DEFAULTS.

### ✅ П.6. Уведомления в ЛК (рекламные / обычные / личные) — закрыто полностью
- ✅ Таблица `notifications(id, kind ad/info/personal, title, body, target_user_id, max_views, max_unique_users, expires_at, is_active, created_at, created_by)` с CHECK constraint `kind='personal' ⇒ target_user_id NOT NULL`.
- ✅ Таблица `notification_views(notification_id, user_id, viewed_at, dismissed_at)` — PK на (notification_id, user_id) даёт идемпотентность первого показа. `dismissed_at` — юзер нажал «Закрыть», item больше не всплывает.
- ✅ Индексы под inbox-запрос: partial `idx_notifications_active_created` (is_active=TRUE), `idx_notifications_target_user`, `idx_notif_views_user`.
- ✅ `notifications_store.py` — CRUD + inbox: один SQL с LEFT JOIN на views и подзапросом на quota (`max_views` / `max_unique_users`). `get_inbox`, `unread_count`, `mark_viewed`, `mark_dismissed`, `dismiss_all`, `list_all`, `create`, `toggle_active`, `delete`, `get_stats`, хелпер `create_personal(dedup_key=…)`, `notify_balance_low_inapp`.
- ✅ **ЛК-UI** (`web.py`): колокольчик в header с badge непрочитанных, dropdown-панель с items (стилизация по kind: ad=purple, info=blue, personal=yellow), клик → `POST /api/notifications/{id}/read`, кнопка «✖» → `dismiss`, «Прочитать всё» → `dismiss_all`. Polling каждые 60с.
- ✅ **Endpoints** ЛК: `GET /api/notifications/inbox`, `POST /api/notifications/{id}/read`, `POST /api/notifications/{id}/dismiss`, `POST /api/notifications/dismiss_all`.
- ✅ **Админ-вкладка «Уведомления»**: форма создания (kind selector, title, body, target_user_id для personal, max_views/max_unique_users для ad/info, expires_at datetime-local) + таблица всех уведомлений с колонками showing/uniques/status и кнопками toggle/delete.
- ✅ **Endpoints** админа: `GET /admin/api/notifications`, `POST /admin/api/notification`, `POST /admin/api/notification/{id}/toggle`, `DELETE /admin/api/notification/{id}`, `GET /admin/api/notification/{id}/stats`.
- ✅ **Кросс-функция с П.2**: `notify_balance.py` после успешного TG/email push вызывает `notifications_store.notify_balance_low_inapp` — юзер видит balance_7d/3d/1d/stopped прямо в кабинете (dedup_key на заголовок, повторный тик того же порога в тот же день noop).
- ✅ notification_log (TG/email history) остаётся как был — это отдельный слой для дедупа push-каналов, не смешивается с in-app.
- ✅ **Web Push API в ЛК** (П.6-5): на `DOMContentLoaded` вешаем one-shot listener на первый click юзера — `Notification.requestPermission()` только если `permission==='default'`. `loadNotifications` polling диффит `_notifSeenIds` (Set) — новые непрочитанные items триггерят `new Notification(title, {body, tag, icon})`. Клик по системному toast'у фокусит вкладку + помечает как read. Первый tick после загрузки считаем «уже виденным» (нет спама старыми).
- ✅ **Публичные ads-баннеры** (П.6-5): `GET /api/notifications/public_ads` (без авторизации) отдаёт активные `kind='ad'` для гостей — quota (max_views / max_unique_users) игнорируем (гости не трекаются в БД). `notifications_store.list_public_ads`.
- ✅ **Ads-strip UI**: встроен в `_DOC_PAGE_BASE` (landing + все docs — privacy/terms/pricing/expired-link) + в cabinet HTML (absolute поверх контента). Baneр рендерится сверху страницы, gradient purple→pink, крестик «✖» для dismiss. Dismissed id хранится в `localStorage['siha_dismissed_ads']` (JSON-массив int'ов) — гость больше не увидит этот баннер в этом браузере; переустановил приложение / открыл другой браузер — увидит снова.

### ✅ П.9. Платежи: цвета возвратов + история транзакций — закрыто полностью
- ✅ (ноя-2026) Сбой создания платежа у Platega → алерт владельцу в админ-форум с причиной и стороной
  (наша / Platega), троттл повторов, «✅ восстановлено» при первой успешной оплате (`stores/payment_alerts`).
- ✅ Helper `_classify_refund_risk(conn, user_id, amount, balance_main) → (color, reason)`:
  - 🔴 **red**: `amount >= balance_main` (полный вывод, chargeback-риск).
  - 🟢 **green**: exact-match с одним из последних 10 confirmed payments ИЛИ cumulative-match с суммой последних N (greedy).
  - 🟡 **yellow**: иначе — баланс достаточен, но сумма не матчится с пополнениями (частичный возврат / требует внимания).
- ✅ `/admin/api/payments` обогащает каждый `refund_requests[]` полями `risk_color` + `risk_reason`.
- ✅ Новый endpoint `GET /admin/api/refund/{refund_id}/details` — user card (display_name, balances, reg_date) + история (20 последних транзакций) + последние 10 confirmed payments (с флагом `matches=true` если сумма совпадает с refund).
- ✅ UI: refund-карточка красится по `risk_color` (border + bg + amount + badge с иконкой и tooltip'ом обоснования). Кнопка «Показать историю» раскрывает expandable с 3 колонками (юзер / пополнения / история транзакций). Совпадающее пополнение подсвечивается зелёным. Тип транзакции получает цвет-подпись.

### ✅ П.10. Метрики сервера + правильный трафик + drill-down + аналитика — закрыто полностью
- ✅ **CPU/RAM/disk/net через `psutil`** — endpoint `GET /admin/api/system/metrics`.
  Возвращает: `cpu` (percent + физ./лог. cores + load 1/5/15), `ram` (total/used/percent), `disk /` (total/used/percent), `net` (in/out bps, delta от прошлого запроса).
- ✅ **Скорость сети live** — считается как `(bytes_recv/sent - prev) / dt` в module-level state `_sys_net_last`. Non-blocking (не sleep 1сек внутри handler'а). После рестарта sihaadmin первое поколение = 0 (нет baseline'а), дальше корректно.
- ✅ **UI на Dashboard**: секция «Здоровье VDS» (4 карточки CPU/RAM/Диск/Сеть) с прогресс-барами, цветом порогов (≥75% → yellow, ≥90% → red) и timestamp последнего обновления. Polling каждые 5 сек **только когда вкладка Dashboard активна** (`startSysMetricsPoll` / `stopSysMetricsPoll` через `switchTab`).
- ✅ **Трафик 30 дней** — SUM из `device_traffic_snapshots` (уже был). После fix double-count (см. ниже) значения корректны.
- ✅ **Double-count fix** — найдены и устранены две причины:
  1. **`xray_api.get_client_traffics`** SUM'ил per-inbound clientStats одного email → 2× при 3x-ui-баге репликации счётчиков между inbound'ами одного клиента. Исправлено на **MAX** (юзер физически подключается к одному inbound'у за раз).
  2. **`traffic_collector._insert_snapshot`** без advisory-lock мог race'иться между cron и `_capture_device_traffic_now` (при add/delete/update_key устройства) — оба видели один last snapshot и вставляли одинаковую дельту. Обёрнуто в `conn.transaction()` + `pg_advisory_xact_lock(hashtext(device_id), server_id)` — конкурентные вызовы сериализуются.
- ❌ **Прокси к 3x-ui `/panel/api/clients/traffic/<email>`** для live-данных — не сделано (не в scope П.10 после закрытия остальных задач; `xray_api.get_client_traffics` bulk-запрос уже покрывает cron-сценарий).
- ✅ **psutil==6.1.0** в `requirements.txt`.
- ✅ **Drill-down трафика юзера** (в модалке «Пользователи» → карточка юзера): accordion **device → server** (2 уровня). Endpoint `/admin/api/user/{uid}/traffic_drilldown`. Каждый уровень имеет свой SUM. Inbound-уровень принципиально невозможен — см. ниже.
- ✅ **Глобальная аналитика на Dashboard**: топ сервер по SUM(delta) за 30 дней + топ-10 рейтинг. Endpoint `/admin/api/dashboard/traffic_preferences`. «Топ inbound» убран — данных нет.
- ✅ **Реальная модель API 3x-ui**: `GET /panel/api/clients/list` — единый bulk-endpoint, возвращает `[{email, inboundIds, traffic:{up, down}}, ...]`. Панель уже **сама** консолидирует трафик клиента даже если он на нескольких inbound'ах — один `traffic` per client. **Double-count на стороне xray отсутствует.** Per-inbound разбивку панель НЕ отдаёт → таблица `device_inbound_snapshots` удалена как ненужная.
- ✅ **Bulk-pipeline под 30-40k клиентов на сервер**:
  - `xray_api.get_all_clients_bulk(server)` — один HTTP-запрос к `clients/list`.
  - `traffic_collector.collect_for_server`: один HTTP → один resolve-JOIN → один `DISTINCT ON (device_id)` SELECT last-snapshots → расчёт дельт в памяти → **один `conn.copy_records_to_table`** (bulk-COPY, самый быстрый asyncpg путь).
  - Серверы обрабатываются **параллельно** через `asyncio.gather` + отдельный `conn` на каждый.
  - Никаких advisory-lock'ов — с bulk-INSERT в single-statement single-transaction race невозможен в принципе.
- ✅ **Скрипт очистки** `scripts/reset_traffic_snapshots.py` (bulk-версия): TRUNCATE + REFRESH `user_traffic_total` + параллельные bulk-запросы к серверам + **один `copy_records_to_table`** на все baseline'ы. Baseline'ы имеют delta=0 — следующий cron начнёт считать с этого момента.

### ✅ П.11. Отключение пользователей при остановке кабинета (v2: bulkDisable/bulkEnable)
- ✅ `users_store.stop_subscription_xray_disable(conn, user_ids)` — при `subscription_stopped=TRUE` вызывает `POST /panel/api/clients/bulkDisable` параллельно на всех серверах. Клиент остаётся в БД панели с прежним UUID/subId/keys — только `enable=false`. Больше НЕ удаляем (было в v1: `remove_client` + retry-mesh).
- ✅ `users_store.maybe_resume_subscription(conn, user_id)` — после пополнения вызывает `POST /panel/api/clients/bulkEnable` — юзер получает того же клиента с сохранённой подпиской, не нужно перекачивать конфиг.
- ✅ Fallback: если bulk-endpoint упал на N-м сервере — per-email retry через `xray_pending_ops` с новыми op_type `disable` / `enable`. `xray_api.toggle_client_enable` для одиночного enable через `POST /panel/api/clients/update/{email}`.
- ✅ Bulk-функции: `xray_api.bulk_disable_clients` / `bulk_enable_clients` / `bulk_toggle_on_all_servers` — параллельно по серверам, один HTTP-запрос на N email.
- ✅ Backwards-compat: `stop_subscription_xray_remove` остаётся как alias на `stop_subscription_xray_disable`.
- ✅ Fix авторизации 3x-ui (жёсткий Bearer): `xray_api.get_auth_kwargs` — **только** `Authorization: Bearer <server.api_token>`. POST /login и куки-сессия удалены — были источником 302 → 404 при параллельных запросах. Сервер без api_token не обслуживается (громкий warning в логах).
- ✅ **Fix Fernet-decrypt**: `api_token` в `servers` хранится зашифрованным (`f1:gAAAA...`), а `traffic_collector` / `reset_traffic_snapshots.py` / `device_service._capture_device_traffic_now` читали raw SQL — Bearer уходил с cipher-строкой, панель отклоняла как invalid token → 302 → 404. Все три места переведены на `server_store.get_active_servers()` (уже прогоняет через `crypto.decrypt()`). `get_auth_kwargs` теперь дополнительно вызывает `crypto.decrypt()` защитно — no-op на plain-строке, идемпотентно, ловит любых будущих callers.
- ✅ SSL: `http_client.get_xray_client` — `verify=False` (self-signed / просроченные сертификаты панелей). Проверено — уже было, не сломалось.
- ✅ Документация: `docs/3x-ui-openapi.json` — OpenAPI 3.0 схема панели (login, inbounds/list, clients/{list,get,add,update,del,attach,detach,links,bulkDisable,bulkEnable,onlines}, server/status).

### ✅ П.14. Smart Routing (пулы серверов) + Приватные тарифы — закрыто полностью
- ✅ **Схема БД**: `server_pools(id, name, description)`, `pool_servers(pool_id, server_id)`, `plan_servers(plan_id, server_id)`, `plan_pools(plan_id, pool_id)`. Плюс `plans.is_private BOOLEAN` + `user_allowed_plans(user_id, plan_id, granted_at, granted_by, PK(user_id, plan_id))`. Все ON DELETE CASCADE — удаление сервера/пула/тарифа/юзера автоматически чистит связки.
- ✅ **Smart Routing логика** (`server_store.resolve_servers_for_plan`):
  1. Собираем прямые `plan_servers` (все выбранные попадают в set).
  2. Для каждого пула из `plan_pools` — SQL с `LEFT JOIN` на 24h device_traffic_snapshots + `ORDER BY load ASC, sort_order` → берём наименее нагруженный active-сервер.
  3. Union по всем + dedupe (dict.fromkeys preserving order).
  4. Тариф без биндингов (ни plan_servers, ни plan_pools) → **пустой список**. (Беклог 8.1) backward-compat fallback на «все active-серверы» **удалён** — он маскировал misconfigured-тариф и молча пускал устройство на все серверы. Теперь пустой резолв = явная ошибка.
- ✅ **Wire в add_device** (`device_service.add_device`): вычисляет `servers_filter = set(resolve_servers_for_plan(plan_id))` и пробрасывает в `xray_api.add_client_to_all_servers(..., servers_filter=...)`. (Беклог 8.1) пустой резолв → `DeviceError("Тариф не имеет привязанных серверов — обратитесь к администратору.")` **до** вызова xray. Критично: `add_client_to_all_servers` использует `if servers_filter:` — пустой set/None падал бы в ветку «без фильтра = все серверы», поэтому guard обязателен.
- ✅ **Приватные тарифы** (`users_store`):
  - `get_plans_for_user`: три слоя — tariff_access `allow` перекрывает всё → фильтр `is_private=FALSE OR EXISTS(user_allowed_plans)` → минус deny-list.
  - `list_user_allowed_plans`, `grant_plan_access`, `revoke_plan_access` — CRUD.
- ✅ **Admin API**: `GET /admin/api/pools`, `GET /admin/api/pool/{id}`, `POST /admin/api/pool` (upsert), `DELETE /admin/api/pool/{id}`. `GET /admin/api/plan/{id}/bindings`. `GET /admin/api/user/{id}/allowed_plans`, `POST .../grant`, `POST .../revoke`. `plans/save` теперь принимает `is_private`, `server_ids[]`, `pool_ids[]`.
- ✅ **Admin UI**:
  - Новая вкладка **«Пулы серверов»** в секции Инфраструктура. Таблица + модалка (name/description/checkboxes серверов). Deactivated-серверы отображаются серым + line-through.
  - Обновлённый **plan editor**: расширен с `max-w-sm → max-w-lg`. Добавлены чекбокс «🔒 Приватный», секция «Прямые серверы» (max-h-32 scroll), секция «Пулы» (max-h-28 scroll). (Беклог 8.1) подсказка про backward-compat заменена на amber-warning «выберите хотя бы один сервер/пул — без привязок тариф не выдаёт серверов».
  - **User card**: новая секция «Приватные тарифы» с granted-списком и dropdown+кнопка «Выдать» для не-выданных.
  - Plans list: badge «🔒 приватный» рядом с активен/отключён.
- ✅ Audit-log: `plan.update/add` теперь включает `is_private`, `server_ids`, `pool_ids`. Новые action-типы: `pool.add/update/delete`, `plan.grant/revoke`.

### ✅ Беклог 8.2. Port Hopping для Hysteria (per-inbound) — закрыто полностью
- ✅ **Схема БД**: 2 колонки в `inbound_host_overrides` — `port_hop_range VARCHAR(32)` ('START-END', напр. '20000-30000') + `hop_interval INTEGER`. Идемпотентные `ALTER ... ADD COLUMN IF NOT EXISTS` + в CREATE TABLE для fresh installs.
- ✅ **Store** (`inbound_overrides_store.py`): `set_port_hop` (EXCLUDED без COALESCE — очистка занулять), `_port_hop_params(range, interval) → {mport, hop_interval}`. `get_map()` кладёт `entry["port_hop"]` отдельно от `url_params`, чтобы инжектить только в hysteria-URI.
- ✅ **Admin API**: `POST /admin/api/inbounds/port_hop` + `_parse_port_hop` — валидация: формат `START-END`, порты 1-65535, `start < end`, `interval > 0` (interval опционален). Пустой диапазон → выключить. `api_inbounds_all` отдаёт `port_hop_range`/`hop_interval`.
- ✅ **Admin UI** (вкладка «Inbounds»): у **hysteria**-инбаундов строка «Port hopping» (инпут диапазона + hop сек + Сохранить). Для vless/trojan не рендерится.
- ✅ **Проброс в URI** (`xray_api.py`): `mport`/`hop_interval` инжектятся **только в hysteria2-URI** (`_HYSTERIA_SCHEMES`/`_HYSTERIA_PROTOCOLS`) — в v3.2-пути `_apply_override_to_url` и в legacy `_build_links → build_hysteria2_link`. vless/trojan не трогаются, существующие params (sni/alpn/…) сохраняются. Подписка `/sub/{device_id}` = список URI → hop-параметры автоматически в подписке (отдельного JSON/sing-box формата в проекте нет).
- ✅ **Verified**: юнит-прогон `_apply_override_to_url` (hysteria → `?...&mport=20000-30000&hop_interval=30`, vless — без изменений), `build_hysteria2_link`, `_parse_port_hop` (все валид/невалид кейсы), `_port_hop_params`.

### ✅ П.13. Промокоды (bonus_balance top-up + anti-abuse) — закрыто полностью
- ✅ **Схема БД**: `promo_codes(code PK VARCHAR(20), bonus_amount, max_uses NULLABLE, current_uses default 0, expires_at NULLABLE, created_at, created_by)` + `user_promo_activations(user_id, code, activated_at, bonus_credited, PK(user_id, code))`. Нет FK на promo_codes.code — cleanup сохраняет историю активаций.
- ✅ **Два индекса** под hot-path: `idx_promo_activations_user_time(user_id, activated_at DESC)` для кулдаун-запроса, partial `idx_promo_expires ... WHERE expires_at IS NOT NULL` для cleanup.
- ✅ **Store** (`promo_store.py`):
  - `generate_code(length=5)` — cryptographic random из безопасного алфавита (без 0/1/I/O/L) → 32^5 = 33M.
  - `create_bulk_random`, `create_manual` (3-20 A-Z/0-9), `validate_manual`, `normalize` (uppercase).
  - **`activate(conn, user_id, code)` — ACID + race-safe**:
    1. `pg_advisory_xact_lock(user_id)` — сериализует параллельные попытки того же юзера.
    2. Cooldown check (config.PROMO_COOLDOWN_SECONDS = 6h).
    3. Atomic `UPDATE promo_codes SET current_uses=current_uses+1 WHERE code=$1 AND (max_uses IS NULL OR current_uses<max_uses) AND (expires_at IS NULL OR expires_at>NOW()) RETURNING`. 0 rows → отдельный SELECT определяет reason (invalid/exhausted/expired).
    4. `INSERT INTO user_promo_activations` (PK защита от re-activation).
    5. `UPDATE users SET balance_bonus += bonus` + запись в `transactions`.
  - `PromoError` с полем `.code` (cooldown/invalid/exhausted/expired/already/bad_format) — единый формат ошибок.
- ✅ **Web API** (`web.py`): `POST /api/promo/activate` с двойной защитой — rate-limit `promo_ip` (5/мин per-IP) + cooldown per-user через store. Session-authed.
- ✅ **ЛК-UI**: инпут промокода в balance-card под кнопками «Пополнить»/«История». Enter = submit. Reply-message окрашивается по итогу.
- ✅ **Admin вкладка «Промокоды»** (`admin_panel.py`): tab switcher между «Авто-генерация N штук» и «Ручной код», поля bonus/max_uses/expires_at (dropdown never/1h/6h/1d/7d/30d), таблица всех кодов с бейджами Активен/Истёк/Исчерпан, copy-to-clipboard, delete.
- ✅ **Admin endpoints**: `GET /admin/api/promo`, `POST /admin/api/promo` (mode='random'|'manual'), `DELETE /admin/api/promo/{code}`.
- ✅ **Bot** (`bot.py`): `/promo` без аргумента → FSM `PromoActivate.waiting_code` → активация. `/promo XXXXX` — inline (без FSM). Общий `promo_store.activate` — та же ACID и cooldown что и в вебе.
- ✅ **Cleanup cron** (`arq_worker.py`): `cleanup_promocodes` раз в сутки в 03:20 — `DELETE FROM promo_codes WHERE (max_uses IS NOT NULL AND current_uses >= max_uses) OR (expires_at IS NOT NULL AND expires_at < NOW())`. Освобождает 5-char namespace. История активаций в `user_promo_activations` сохраняется (нет FK cascade).

### ✅ П.12 v2. Anti-share (kick, не бан) + IP-alibi + limitIp
- ✅ `xray_api.get_onlines(server)` — POST `/panel/api/clients/onlines` теперь отдаёт `[{email, ip}]`. Normalize'им два формата ответа 3x-ui (массив строк vs массив объектов).
- ✅ **v2 переработка** `xray_anti_share`:
  - **IP-alibi**: если email на ≥2 серверах но source IP идентичный → skip (тот же клиент за одним NAT, не шеринг).
  - **Grace period**: `ANTI_SHARE_REQUIRED_CONFIRMATIONS` подряд-тиков (default 2 при 3-мин cron = ~6 мин наблюдения). Ghost-сессии при смене Wi-Fi ↔ 4G пропадают за 1-2 тика.
  - **Kick, не бан**: `bulkDisable` → `sleep(5)` → `bulkEnable`. Все текущие подключения по email рвутся, honestный юзер переподключится автоматически; два реальных шерильщика будут выбивать друг друга.
- ✅ `_PENDING` state в памяти воркера + 30-мин TTL. Рестарт arq-worker сбрасывает счётчик, нарушителю даётся ещё один grace-cycle.
- ✅ **Нативный limitIp** в payload'ах xray: `config.DEFAULT_DEVICE_IP_LIMIT` (default=1) идёт в `_client_payload` и `_client_payload_v325`. xray-core сам отсекает второе соединение с другого IP на уровне ядра — real-time защита в дополнение к cron overlay.
- ✅ arq cron `enforce_anti_share` — каждые 3 минуты (`minute={2,5,8,…,59}`, `second={15}`). Idempotent, fail-soft.

### ✅ Diagnostics traffic collector
- ✅ Расширенное логирование `collect_for_server`: показывает per-server `clients from panel / mapped / with prev / first-seen / counter resets / Δup+Δdown`. Если все дельты 0 при наличии prev — WARNING «xray-счётчик не растёт, проверь /panel/api/clients/list» — сразу видно где обрыв конвейера.
- ✅ REFRESH MV fallback: `CONCURRENTLY` → non-concurrent если упало. Diagnostic summary после refresh: `MV total=… B, snapshots в БД=…`, чтобы админ по одному логу понял «трафик считается» vs «всё 0».

---

## Open Questions (из исходного плана)

1. **Скрин API для П.11** — не нужен, П.11 закрыт через remove/add через xray_pending_ops.
2. **Double-counting трафика** (П.10) — открыт, требует ревизии архитектуры snapshot'ов при multi-server.
3. **Набор KPI для Dashboard** (C.4) — минимум сделан, полноценные графики + топ-5 требуют подтверждения.
4. **Login-поле vs email** — выбран отдельный `login VARCHAR UNIQUE` (сделано в C.1).
5. **Темплейты в `admin/templates/`** — отклонено, inline остался.
6. **Этапность Part 1** — сделано разными коммитами, эпик закрыт.

---

## Где мы сейчас (после П.10 закрытия)

**Закрыто полностью (из этого roadmap'а):**
- Part 0 (все три пункта /attach + merge).
- Part 1: C.1, C.2, C.3, **C.4** (Dashboard KPI + Chart.js-графики + топ-5), C.5.
- Part 2: П.1, П.2, П.3, **П.9** (цвета возвратов + expandable), **П.10** (psutil-метрики + double-count fix), П.11.

**Отложено осознанно:**
- Part 1 C.0 — full UI rebuild с sidebar + Jinja templates + разбиением `admin_panel.py` на модули. Функционально не нужно, boilerplate не окупается.

**Остаётся сделать:**
- ❌ Part 2 П.6 — in-app уведомления (реклама / инфо / личные) в ЛК. Средний, 2-3 дня. **(следующий по приоритету)**
- ❌ Part 2 П.4 — web-контент в БД + i18n-ready helper `t(key, lang)`. Крупный эпик, 3-5 дней.

---

## Рекомендация следующего шага

**П.6: In-app уведомления в ЛК** (реклама / инфо / личные) — средний скоуп ~2-3 дня. Даёт админу канал коммуникации с юзерами прямо в ЛК (типа «профилактика такого-то сервера в 03:00»), плюс personal-уведомления связываются с балансом (кросс-функция с П.2). Понятная UX-победа.

Потом — П.4 (i18n content) как крупный завершающий эпик.

---

## Новые эпики после Code Freeze (аналитика и учёт)

Global Refactor (тарифы/пулы/ноды + Подписка v2) фактически боевой (~90%+), поэтому
эти эпики разморожены владельцем. **A.2 и A.1 сделаны (2026-09-23).**

### ✅ A.1. Раздельная аналитика трат (bonus vs main) — СДЕЛАНО 2026-09-23

**Реализовано:** `transactions.spent_from_main` / `spent_from_bonus` (NUMERIC, NULL для
строк до внедрения / не-charge; бэкфилл невозможен — детализация утеряна). Заполняются в
`users_store.charge_activation` (все pro-rata: add_device/resume/plan-change/auto_renew/
bypass/bonus) и в подневном биллинге (`billing.py` `inserted_charged`). Порядок списания —
ОСНОВНОЙ, потом бонусный: чистый `users_store.split_charge(to_charge, main, bonus)` (тест=бой,
его же зовёт `charge_balance`); SQL подневного повторяет формулу (`LEAST(bm,cost)` /
`GREATEST(cost-bm,0)`). Дашборд (`/api/dashboard`, блок `spend`): «% на бонусах» (юзеры,
тратившие ТОЛЬКО бонус, за 30д), «ARPU платящих» (`SUM(spent_from_main)/кол-во платящих`),
bonus-burn vs main-burn — 2 KPI-карточки; test/family исключены (A.2). Метрика считает
только строки с НЕ-NULL split (с даты внедрения).

<details><summary>Исходный план (для истории)</summary>

### A.1. Раздельная аналитика трат (bonus vs main) — план

**Цель:** увидеть какая часть юзеров живёт «на халяве» — только на бонусном балансе (welcome + рефералка + промокоды) — а какая реально платит из своего кармана. Сейчас дашборд агрегирует всё вместе, что маскирует unit-экономику.

**Что нужно сделать:**

- **Схема.** Расширить `transactions` полями `debit_from` (или отдельные колонки `spent_from_main`/`spent_from_bonus`) для операций `charge` — списаний за подписку и добавление устройств. Сейчас charge пишет только суммарное `amount_num`, а списание в коде дербанит `balance_bonus` первым, потом `balance_main` — но эта детализация не сохраняется в истории.
- **Аналитика.** KPI-карточка «% юзеров на бонусах» = `SELECT COUNT(DISTINCT user_id) WHERE last_30d_spent_from_bonus > 0 AND last_30d_spent_from_main = 0`. Плюс график динамики bonus-burn vs paid-burn по дням.
- **ARPU метрика.** «ARPU только по платящим» — SUM(spent_from_main) / COUNT(DISTINCT платящих). Даёт трезвую картину экономики независимо от объёма промо-акций.
- **Реализация.** Список списаний `charge` в `stores/billing.py` (или где `_debit_from_balances` живёт) — добавить логирование в transactions с explicit разбивкой. Backfill старых `charge`-записей невозможен (детализация утеряна) → метрика показывает данные только с даты внедрения; в UI KPI-карточки подпись «за последние 30 дней».

**Скоуп:** ~1-2 дня. Миграция схемы + правка billing + KPI на дашборде.

**Кросс-связь:** этот эпик развязывает часть логики «Хотфикса `hotfix/dashboard-revenue`» — там мы уже отделили доход от бонусов на входе (через таблицу `payments`), теперь надо симметрично отделить расход.

</details>

> Не реализованное из плана A.1 (опционально, на потом): график bonus-burn vs paid-burn
> ПО ДНЯМ (сейчас только суммарно за 30д в KPI). Основной функционал (split в БД + % на
> бонусах + ARPU платящих) — готов.

### ✅ A.2. Флаг исключения из аналитики (`excluded_from_analytics`) — СДЕЛАНО 2026-09-23

**Реализовано:** одна колонка `users.excluded_from_analytics BOOLEAN NOT NULL DEFAULT FALSE`
(идемпотентный ALTER в `migrate.py`). Тумблер + чип в карточке юзера (админка) и бейдж
«вне стат.» в списке; endpoint `POST /admin/api/user/set_excluded` (audit `user.set_excluded`).
Фильтр применён во ВСЕЙ аналитике дашборда через 2 чистых хелпера (тест=бой):
`users_store.analytics_exclude_sql(alias)` (запросы с JOIN users) и
`analytics_exclude_subquery(col)` (payments/transactions/snapshots) — KPI (users/active/
income/traffic), графики по дням, все 3 топ-5, топ юзеров по трафику. Операционные счётчики
(devices/servers/errors/очереди платежей) и лог событий НЕ фильтруются намеренно. НЕ влияет
на биллинг/подписку. (Названо `excluded_from_analytics`, а не `is_vip`/`is_family` — семантика
«вне статистики» покрывает и test, и family одним флагом.)

<details><summary>Исходный план (для истории)</summary>

### A.2. Флаг исключения из бухгалтерии (`is_vip` / `is_family`) — план

**Цель:** возможность помечать тестовые аккаунты и родственные ЭК с безлимитным балансом, чтобы они полностью исключались из финансовой статистики. Сейчас Мухаммад / QA заводят себе аккаунты для теста, начисляют себе много бонусов через админку, а это искажает средние `balance_main`, ARPU, топ-5, метрики цикла жизни.

**Что нужно сделать:**

- **Схема.** Одна колонка `users.excluded_from_analytics BOOLEAN DEFAULT FALSE` (or `NOT NULL DEFAULT FALSE`). Идемпотентный ALTER в `migrate.py`. Обсудить название на UI: `is_vip` / `is_family` — это про кого именно (владелец, тест-аккаунты, друзья с бесплатной подпиской). Возможно два флага: `is_test_account` (для QA / dev) и `is_family` (владелец раздал близким) — для семантической точности.
- **UI.** Чекбокс в модалке юзера (админка → «Клиенты» → open user detail), рядом с `is_deleted`. При включении — визуальный badge в списке юзеров («🧪 test» / «👨‍👩‍👧 family»). Audit `user.excluded_from_analytics.toggle`.
- **SQL-фильтр.** ВСЕ запросы дашборда, KPI, топ-5 добавляют `AND excluded_from_analytics = FALSE`. Единая helper-функция в `stores/users_store` (условие в переменной, вставляется в SQL) — DRY, чтобы не забыть где-то.
- **ARPU и income:** для «Доход 7д / 30д» тоже фильтровать `WHERE user_id NOT IN (SELECT user_id FROM users WHERE excluded_from_analytics = TRUE)` — семейные накидывания не должны раздувать доход. Payments в таком случае считаются как real-money, но не идут в KPI.
- **Метрика прод-Prometheus.** `sihavpn_users_excluded_total` — количество вылетевших из статистики юзеров, отслеживать чтобы Мухаммад не «случайно» пометил половину базы.

**Скоуп:** ~1 день. Миграция + UI + фильтр во всех запросах дашборда.

**Кросс-связь:** после того как A.1 сделает split списаний, A.2 становится критичен — иначе `is_family` учитывался бы как «бонус-only юзер» и раздувал бы % халявщиков.

**Порядок реализации:** A.2 → A.1 (сначала отделить тест-аккаунты, потом раскладывать реальные метрики; иначе A.1 покажет искажённый baseline).

</details>

> Не реализованное из плана A.2 (опционально, на потом): Prometheus-метрика
> `sihavpn_users_excluded_total`. Основной функционал (флаг + фильтр во всей аналитике +
> UI) — готов.
