"""Единая миграция БД.

Запуск:  python migrate.py

Объединяет всё что раньше было в init_db.py + admin_migrate.py + bot_content_migrate.py:
  • Базовые таблицы (users, devices, transactions)
  • Таблицы админ-панели (servers, bypass_ips)
  • Контент бота (bot_messages, bot_buttons)
  • Индексы
  • Однократный перенос серверов и bypass-адресов из .env

Скрипт идемпотентен: можно запускать многократно, ничего не сломается.
"""

import asyncio
import logging

from core import db

from core import config

from bot import bot_content as bc


logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("migrate")


SCHEMA = [
    # ── Пользователи ──
    # user_id остаётся PK (для существующих юзеров = Telegram ID; для будущих
    # Google-only — генерится из BIGSERIAL-офсета). tg_id и google_id —
    # явные ссылочные поля; user_short — 7-символьная hex-uppercase часть
    # email клиента в xray (вместе с devices.device_short образует
    # «{user_short}_{device_short}», уникальный per-device).
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id           BIGINT PRIMARY KEY,
        tg_id             BIGINT UNIQUE,
        google_id         VARCHAR(255) UNIQUE,
        user_short        CHAR(7) UNIQUE,
        username          VARCHAR(255),
        balance_main      DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
        balance_bonus     DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
        days_left         INT DEFAULT 0,
        invited_by        BIGINT,
        magic_token       VARCHAR(100) UNIQUE,
        phone             VARCHAR(50),
        bonus_given       BOOLEAN DEFAULT FALSE,
        phone_bonus_given BOOLEAN DEFAULT FALSE,
        created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # ── Тарифы (эпик C) ──
    # Создаются админкой; каждое устройство привязано к одному тарифу.
    # Цена биллинга = SUM(plans.price_per_day) по устройствам юзера.
    """
    CREATE TABLE IF NOT EXISTS plans (
        id            SERIAL PRIMARY KEY,
        name          VARCHAR(100) NOT NULL UNIQUE,
        price_per_day DECIMAL(10, 2) NOT NULL,
        description   TEXT,
        is_active     BOOLEAN NOT NULL DEFAULT TRUE,
        sort_order    INTEGER NOT NULL DEFAULT 0,
        created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # ── Устройства ──
    # device_short — вторая (per-user уникальная) часть xray-email.
    # plan_id появился в эпике C (раньше все были на одном тарифе с фиксированной
    # ценой PRICE_PER_DEVICE). plan_changed_at — для cooldown'а 24h при смене.
    """
    CREATE TABLE IF NOT EXISTS devices (
        id               VARCHAR(36) PRIMARY KEY,
        short_id         VARCHAR(10) NOT NULL DEFAULT '',
        device_short     CHAR(4),
        user_id          BIGINT REFERENCES users(user_id) ON DELETE CASCADE,
        plan_id          INTEGER REFERENCES plans(id),
        plan_changed_at  TIMESTAMP,
        name             VARCHAR(255),
        os               VARCHAR(50),
        key_string       TEXT,
        links_updated_at TIMESTAMP,
        created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (user_id, device_short)
    );
    """,
    # ── История операций ──
    """
    CREATE TABLE IF NOT EXISTS transactions (
        id          SERIAL PRIMARY KEY,
        user_id     BIGINT REFERENCES users(user_id) ON DELETE CASCADE,
        type        VARCHAR(50),
        title       VARCHAR(255),
        description TEXT,
        amount      VARCHAR(50),
        created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # ── VPN-серверы (управляются админкой) ──
    """
    CREATE TABLE IF NOT EXISTS servers (
        id          SERIAL PRIMARY KEY,
        name        VARCHAR(255) NOT NULL,
        scheme      VARCHAR(10)  NOT NULL DEFAULT 'https',
        host        VARCHAR(255) NOT NULL,
        port        INTEGER      NOT NULL DEFAULT 2053,
        base_path   VARCHAR(255) NOT NULL DEFAULT '',
        login       VARCHAR(255) NOT NULL DEFAULT 'admin',
        password    VARCHAR(255) NOT NULL DEFAULT 'admin',
        api_token   VARCHAR(255) NOT NULL DEFAULT '',
        client_host VARCHAR(255) NOT NULL DEFAULT '',
        is_active   BOOLEAN      NOT NULL DEFAULT TRUE,
        sort_order  INTEGER      NOT NULL DEFAULT 0,
        created_at  TIMESTAMP    DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # ── Bypass IP / домены (deprecated — заменено на domain_pool, но таблица оставлена для бэкап-чтения) ──
    """
    CREATE TABLE IF NOT EXISTS bypass_ips (
        id         SERIAL PRIMARY KEY,
        value      VARCHAR(255) NOT NULL,
        label      VARCHAR(255),
        is_active  BOOLEAN      NOT NULL DEFAULT TRUE,
        sort_order INTEGER      NOT NULL DEFAULT 0,
        created_at TIMESTAMP    DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # ── Пул доменов (host + опциональный port + label) ──
    # Из этого пула админ назначает host'ы конкретным inbound'ам сервера.
    """
    CREATE TABLE IF NOT EXISTS domain_pool (
        id         SERIAL PRIMARY KEY,
        host       VARCHAR(255) NOT NULL,
        port       INTEGER,
        label      VARCHAR(255),
        is_active  BOOLEAN      NOT NULL DEFAULT TRUE,
        sort_order INTEGER      NOT NULL DEFAULT 0,
        created_at TIMESTAMP    DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # ── Per-inbound override host'а ──
    # На каждый inbound каждого сервера можно назначить домен из domain_pool.
    # Без override используется server.client_host или server.host (как сейчас).
    """
    CREATE TABLE IF NOT EXISTS inbound_host_overrides (
        server_id        INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
        inbound_id       INTEGER NOT NULL,
        inbound_remark   VARCHAR(255),
        inbound_port     INTEGER,
        domain_id        INTEGER REFERENCES domain_pool(id) ON DELETE SET NULL,
        url_params_json  TEXT,
        port_hop_range   VARCHAR(32),
        hop_interval     INTEGER,
        updated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (server_id, inbound_id)
    );
    """,
    # ── Шаблоны подключений (создаются как инбаунды на ноде по 3x-ui API) ──
    # inbound_json — УНИВЕРСАЛЬНЫЙ блоб = payload для POST /panel/api/inbounds/add
    #   (protocol/port/remark/streamSettings/sniffing, clients=[]). «Всё между скобками».
    # fp_rules_json — ПЕР-ШАБЛОН fp-конструктор: список правил
    #   [{"os":"android|ios|windows|*","app":"happ|*","fp":[["chrome",3],["qq",1]]}].
    #   На /sub fp подменяется ПО UA устройства взвешенным round-robin (см. stores/conn_templates).
    # enabled — включать ли шаблон в набор «добавить подключения». is_fallback=TRUE —
    #   особая строка ГЛОБАЛЬНОГО fp-фолбэка (для инбаундов без маркера @tpl<id>: уже
    #   выданные/ручные подписки тоже получают fp по правилам). Ровно одна fallback-строка.
    """
    CREATE TABLE IF NOT EXISTS connection_templates (
        id             SERIAL PRIMARY KEY,
        name           VARCHAR(128) NOT NULL DEFAULT '',
        enabled        BOOLEAN NOT NULL DEFAULT TRUE,
        is_fallback    BOOLEAN NOT NULL DEFAULT FALSE,
        inbound_json   TEXT NOT NULL DEFAULT '',
        fp_rules_json  TEXT NOT NULL DEFAULT '',
        sort_order     INTEGER NOT NULL DEFAULT 0,
        created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_conn_templates_fallback ON connection_templates(is_fallback) WHERE is_fallback;",
    # ── Правила роутинга для JSON-подписки ──
    # kind = direct | proxy | block. target = domain | ip.
    """
    CREATE TABLE IF NOT EXISTS routing_rules (
        id         SERIAL PRIMARY KEY,
        kind       VARCHAR(10) NOT NULL DEFAULT 'direct',
        target     VARCHAR(10) NOT NULL DEFAULT 'domain',
        value      VARCHAR(255) NOT NULL,
        note       VARCHAR(255),
        is_active  BOOLEAN     NOT NULL DEFAULT TRUE,
        sort_order INTEGER     NOT NULL DEFAULT 0,
        created_at TIMESTAMP   DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # Sprint 4: key/value настройки /sub-headers — редактируются из админки
    # без рестарта sihaweb (pub/sub invalidation как у bot_content).
    # Пустая value трактуется как «не задано» — берётся config-default.
    """
    CREATE TABLE IF NOT EXISTS sub_settings (
        key        VARCHAR(64) PRIMARY KEY,
        value      TEXT        NOT NULL DEFAULT '',
        updated_at TIMESTAMP   NOT NULL DEFAULT NOW()
    );
    """,
    # ── Журнал IP-адресов с которых обращались за подпиской устройства ──
    # Нужен чтобы блокировать «расшаренные» подписки: после N уникальных
    # IP с этого устройства /sub возвращает 403 и юзер должен через бот
    # обновить ключ. На update_key записи стираются — счётчик сбрасывается.
    """
    CREATE TABLE IF NOT EXISTS device_ip_log (
        device_id     VARCHAR(36) NOT NULL,
        ip            VARCHAR(45) NOT NULL,
        first_seen_at TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_seen_at  TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (device_id, ip)
    );
    """,
    # ── Телеметрия клиентских устройств (этап исследования) ──
    # Сырые метаданные КАЖДОГО GET /sub/{id}: какое приложение (по User-Agent),
    # ОС, IP, полный URL с query, весь блок заголовков (JSONB — чтобы ничего
    # не упустить на этапе исследования). Пишется fire-and-forget из
    # api/web.get_subscription, конечному юзеру в ответ ничего не попадает.
    # Независимая таблица (без FK на devices) — «режим логгера»: sub_id
    # хранится как есть, даже если устройство удалят/пересоздадут. Read-only
    # лента в админке («Исследование логов»). Ограничение роста —
    # опортунистический trim до SUB_TELEMETRY_MAX_ROWS в telemetry_store.
    """
    CREATE TABLE IF NOT EXISTS subscription_telemetry (
        id          BIGSERIAL   PRIMARY KEY,
        sub_id      VARCHAR(64) NOT NULL,
        user_agent  TEXT,
        ip          VARCHAR(45),
        url         TEXT,
        raw_headers JSONB,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    # ── Контент бота: сообщения ──
    """
    CREATE TABLE IF NOT EXISTS bot_messages (
        key          VARCHAR(50) PRIMARY KEY,
        title        VARCHAR(255),
        text         TEXT,
        placeholders VARCHAR(255)
    );
    """,
    # ── Контент бота: кнопки ──
    """
    CREATE TABLE IF NOT EXISTS bot_buttons (
        id        SERIAL PRIMARY KEY,
        menu      VARCHAR(30)  NOT NULL,
        action    VARCHAR(50)  NOT NULL,
        text      VARCHAR(255) NOT NULL,
        kind      VARCHAR(20)  NOT NULL DEFAULT 'action',
        msg_key   VARCHAR(50),
        row       INTEGER      NOT NULL DEFAULT 0,
        position  INTEGER      NOT NULL DEFAULT 0,
        enabled   BOOLEAN      NOT NULL DEFAULT TRUE
    );
    """,
    # ── Платежи (эпик E) ──
    # provider_payment_id = UUID транзакции на стороне Platega.
    # status — наш зеркальный стейт: pending|confirmed|canceled|chargebacked|refund_pending|refunded
    # meta — произвольные поля (raw ответ Platega, тип возврата и т.д.)
    """
    CREATE TABLE IF NOT EXISTS payments (
        id                   BIGSERIAL PRIMARY KEY,
        user_id              BIGINT REFERENCES users(user_id) ON DELETE CASCADE,
        provider             VARCHAR(50) NOT NULL DEFAULT 'platega',
        provider_payment_id  VARCHAR(255) UNIQUE,
        amount               DECIMAL(12, 2) NOT NULL,
        currency             VARCHAR(10)    NOT NULL DEFAULT 'RUB',
        status               VARCHAR(30)    NOT NULL DEFAULT 'pending',
        payment_url          TEXT,
        meta                 JSONB,
        created_at           TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        completed_at         TIMESTAMP
    );
    """,
    # Статус Disputed от Platega (спор по платежу, с ноя-2026). Фиксируем факт
    # спора ОТДЕЛЬНОЙ колонкой, НЕ трогая status: иначе заблокировали бы первое
    # начисление pending→confirmed ИЛИ задвоили бы при возврате спора в Confirmed.
    # Баланс на время спора не трогаем (Platega показывает сумму замороженной на
    # своей стороне); откат — только при Chargebacked. Снимается при Confirmed.
    # disputed_at IS NOT NULL + status — вместе дают «в споре/заморожено».
    "ALTER TABLE payments ADD COLUMN IF NOT EXISTS disputed_at TIMESTAMP;",
    # Заморозка аккаунта на время спора (Platega Disputed). На Disputed →
    # is_frozen=TRUE: VPN не работает (/sub отдаёт lifeline), биллинг пропускает
    # юзера (не списываем за время спора), в ЛК/боте заблокированы денежные
    # действия. Снимается на Confirmed (спор в нашу пользу) или вручную админом;
    # при Chargebacked остаётся до решения админа (бан/разморозка). Обратимо,
    # биллинг-состояние подписок не трогаем → на разморозке всё как было.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_frozen BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS frozen_at TIMESTAMP;",
    # ── Снимки трафика по устройствам (эпик G) ──
    # Раз в час traffic_collector.py берёт с каждой xray-панели clientStats и
    # сохраняет снимок (up_bytes, down_bytes — счётчики панели как есть)
    # вместе с дельтой от предыдущего снимка того же (device_id, server_id).
    # При сбросе счётчика на панели (рестарт xray) дельта = текущее значение.
    # Перед delete_device / update_device_key bot/web синхронно делают
    # capture, чтобы дельта между cron-снимками не терялась.
    # FK: ON UPDATE CASCADE нужен для update_device_key (где меняется PK
    # devices.id на новый UUID после ротации ключа).
    """
    CREATE TABLE IF NOT EXISTS device_traffic_snapshots (
        id                BIGSERIAL PRIMARY KEY,
        device_id         VARCHAR(36) NOT NULL REFERENCES devices(id) ON DELETE CASCADE ON UPDATE CASCADE,
        server_id         INTEGER     NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
        user_id           BIGINT REFERENCES users(user_id) ON DELETE CASCADE,
        captured_at       TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP,
        up_bytes          BIGINT      NOT NULL DEFAULT 0,
        down_bytes        BIGINT      NOT NULL DEFAULT 0,
        delta_up_bytes    BIGINT      NOT NULL DEFAULT 0,
        delta_down_bytes  BIGINT      NOT NULL DEFAULT 0
    );
    """,
    # ── П.10 v3: удаляем device_inbound_snapshots (была ошибкой).
    # 3x-ui `/panel/api/clients/list` УЖЕ отдаёт консолидированный per-client
    # трафик (один traffic-объект даже если клиент в нескольких inbound'ах).
    # Drill-down до inbound'а невозможен — панель не отдаёт per-inbound
    # разбивку. Оставляем только device_traffic_snapshots (aggregate).
    # DROP явный по просьбе Мухаммада; данных ценных не было (таблица
    # только-только создавалась и не заполнялась).
    "DROP TABLE IF EXISTS device_inbound_snapshots CASCADE;",
    # ── Sprint 5.A: audit log админских действий ──
    # «Кто, когда, что» для критичных операций (balance, user delete,
    # server toggle). who хранится как строка-описание (IP админа +
    # marker), не FK — админов мало, формат гибкий.
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        id         BIGSERIAL  PRIMARY KEY,
        ts         TIMESTAMP  NOT NULL DEFAULT CURRENT_TIMESTAMP,
        who        VARCHAR(255) NOT NULL,
        action     VARCHAR(100) NOT NULL,
        target     VARCHAR(255),
        details    JSONB
    );
    """,
    # ── Sprint 4.A: pending xray-операции (retry-mesh) ──
    # Когда панель временно недоступна, операцию (add/remove/update_uuid)
    # для конкретного server_id кладём сюда. arq cron retry_xray_ops
    # с экспоненциальным backoff'ом дотягивает до успеха или dead-letter.
    """
    CREATE TABLE IF NOT EXISTS xray_pending_ops (
        id           BIGSERIAL    PRIMARY KEY,
        op_type      VARCHAR(50)  NOT NULL,   -- add | remove | update_uuid
        server_id    INTEGER      REFERENCES servers(id) ON DELETE CASCADE,
        email        VARCHAR(255) NOT NULL,
        client_uuid  VARCHAR(64),
        old_uuid     VARCHAR(64),
        tariff       VARCHAR(50),
        attempts     INTEGER      NOT NULL DEFAULT 0,
        last_error   TEXT,
        scheduled_at TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
        created_at   TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
        dead         BOOLEAN      NOT NULL DEFAULT FALSE
    );
    """,
    # ── П.2: лог отправленных уведомлений (защита от дублей) ──
    # kind:
    #   balance_7d      — баланс на ≤7 дней (предупреждение, оранжевый)
    #   balance_3d      — баланс на ≤3 дня (срочное, красный)
    #   balance_1d      — баланс на 1 день
    #   balance_stopped — подписка остановлена (баланс закончился)
    #   payment_received — чек о пополнении (для каждого payment_id уникально)
    # ref_key — детализирующий ключ:
    #   для balance_*   — дата YYYY-MM-DD (не шлём дважды в день)
    #   для payment_*   — provider_payment_id (уникальный per-платёж)
    """
    CREATE TABLE IF NOT EXISTS notification_log (
        id          BIGSERIAL PRIMARY KEY,
        user_id     BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        kind        VARCHAR(32) NOT NULL,
        ref_key     VARCHAR(64) NOT NULL DEFAULT '',
        channel     VARCHAR(8) NOT NULL,
        sent_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        ok          BOOLEAN NOT NULL DEFAULT TRUE,
        error       TEXT,
        UNIQUE(user_id, kind, ref_key)
    );
    """,
    # ── Per-user доступ к тарифам (блок C.1) ──
    # kind='allow' — юзеру доступны ТОЛЬКО перечисленные тарифы (whitelist).
    # kind='deny' — юзеру недоступны перечисленные тарифы (blacklist).
    # Если на user_id нет allow-строк, действуют все активные тарифы кроме deny.
    """
    CREATE TABLE IF NOT EXISTS tariff_access (
        user_id    BIGINT  NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        plan_id    INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        kind       VARCHAR(8) NOT NULL CHECK (kind IN ('allow', 'deny')),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, plan_id)
    );
    """,
    # ── История устройств (блок C.2) ──
    # При удалении устройства триггер devices_after_delete_history копирует
    # сюда строку. Используется для счётчика «всего устройств за историю» в
    # админ-панели и для фильтра «удалено устройств» по периоду.
    """
    CREATE TABLE IF NOT EXISTS devices_history (
        id            BIGSERIAL PRIMARY KEY,
        device_id     VARCHAR(36) NOT NULL,
        user_id       BIGINT,
        device_short  CHAR(4),
        short_id      VARCHAR(10),
        os            VARCHAR(50),
        name          VARCHAR(255),
        plan_id       INTEGER,
        created_at    TIMESTAMP,
        deleted_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        deleted_by    VARCHAR(16) NOT NULL DEFAULT 'auto'
    );
    """,
    # ── Поддержка (sihasupport, Фаза 1) ──
    # Тред = один на человека = топик в форуме ВЛАДЕЛЬЦА = архив со всей историей;
    # id = номер тикета («Тикет #N»). person_kind/web_session/user_id заложены
    # сразу под Ф2 (веб-livechat) и Ф3 (операторы) — чтобы встали без репэйнта.
    # Сессии (эпизоды для операторов) и support_operators появятся в Ф3.
    """
    CREATE TABLE IF NOT EXISTS support_threads (
        id               BIGSERIAL PRIMARY KEY,
        person_kind      VARCHAR(16) NOT NULL DEFAULT 'tg',
        tg_user_id       BIGINT,
        user_id          BIGINT,
        web_session      VARCHAR(64),
        forum_chat_id    BIGINT NOT NULL,
        forum_thread_id  BIGINT,
        title            VARCHAR(160),
        status           VARCHAR(16) NOT NULL DEFAULT 'open',
        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_msg_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    # Поддержка (Ф2, веб-livechat): журнал сообщений треда. Нужен веб-виджету —
    # история при открытии + реплей по SSE. TG-only треды тут НЕ дублируем
    # (их архив — форум); пишем веб-сообщения обеих сторон (client/owner).
    # session_id (NULL) и channel заложены под Ф3 (операторы) без репэйнта.
    #   direction   — 'in' (клиент→нам) | 'out' (нам→клиент)
    #   sender_role — 'client' | 'owner' | 'operator' | 'system'
    #   channel     — 'web' | 'tg'
    """
    CREATE TABLE IF NOT EXISTS support_messages (
        id              BIGSERIAL PRIMARY KEY,
        thread_id       BIGINT NOT NULL,
        session_id      BIGINT,
        direction       VARCHAR(8)  NOT NULL,
        sender_role     VARCHAR(16) NOT NULL DEFAULT 'client',
        channel         VARCHAR(8)  NOT NULL DEFAULT 'web',
        text            TEXT NOT NULL DEFAULT '',
        file_id         VARCHAR(256),
        file_type       VARCHAR(12),
        file_name       VARCHAR(256),
        file_size       BIGINT,
        tg_message_id   BIGINT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    # Поддержка (Ф3, операторы): реестр операторов. role: owner|admin (полный
    # доступ, члены форума-архива) | operator (работает в СВОЕЙ группе, видит
    # только текущую сессию, БЕЗ контактов клиента). group_chat_id — личная
    # группа-форум оператора (ловится на /register). last_active_at — для
    # «ступенчатой» раздачи (дольше не брал → первым). max_slots — потолок
    # одновременных сессий.
    """
    CREATE TABLE IF NOT EXISTS support_operators (
        tg_user_id      BIGINT PRIMARY KEY,
        name            VARCHAR(128),
        role            VARCHAR(16) NOT NULL DEFAULT 'operator',
        group_chat_id   BIGINT,
        max_slots       INT NOT NULL DEFAULT 5,
        active          BOOLEAN NOT NULL DEFAULT TRUE,
        last_active_at  TIMESTAMPTZ,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    # Поддержка (Ф3): СЕССИЯ — эпизод обращения (единица работы оператора).
    # Один тред (человек) = много сессий во времени. status:
    # unassigned (ждёт оператора) | assigned (взята) | closed. operator_topic_id
    # — топик сессии в ГРУППЕ оператора (удаляется при закрытии = «скрытие»).
    # *_last_*_at — для авто-закрытия 12ч (оператор ответил, клиент молчит).
    """
    CREATE TABLE IF NOT EXISTS support_sessions (
        id                      BIGSERIAL PRIMARY KEY,
        thread_id               BIGINT NOT NULL,
        operator_id             BIGINT,
        operator_topic_id       BIGINT,
        status                  VARCHAR(16) NOT NULL DEFAULT 'unassigned',
        opened_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        assigned_at             TIMESTAMPTZ,
        operator_last_reply_at  TIMESTAMPTZ,
        client_last_msg_at      TIMESTAMPTZ,
        last_dispatch_at        TIMESTAMPTZ,
        closed_at               TIMESTAMPTZ,
        close_reason            VARCHAR(24)
    );
    """,
]

# ALTER-ы для случая, когда таблицы уже были созданы старыми версиями.
ALTERS = [
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS short_id VARCHAR(10) NOT NULL DEFAULT '';",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS links_updated_at TIMESTAMP;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone VARCHAR(50);",
    # google_email — почта привязанного Google (DISPLAY-ONLY, НЕ login-email и НЕ
    # UNIQUE): показываем в ЛК «какой Google привязан» + Google считается запасным
    # входом (приглашение «Привязать почту» при наличии google_id не навязываем).
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS google_email VARCHAR(255);",
    # Отображаемое имя (TG first+last / введённое) — для рефералки БЕЗ утечки
    # @username: инвайтеру показываем имя, не кликабельный handle и не телефон.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name VARCHAR(255);",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS bonus_given BOOLEAN DEFAULT FALSE;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_bonus_given BOOLEAN DEFAULT FALSE;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_deleted BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_inactive BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS inactive_since TIMESTAMP;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS broadcast_failures INTEGER NOT NULL DEFAULT 0;",
    # Sprint 4 (билинг-флаг): TRUE если последний билинг не смог списать.
    # Снимается при пополнении когда balance >= daily_cost. Используется
    # UI/sub/STATUS_MAP вместо runtime-сравнения balance vs daily_cost,
    # чтобы «Остановлен» появлялся только после неудачного списания, а
    # не сразу при ручном уменьшении баланса админом.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_stopped BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_stopped_at TIMESTAMP;",
    # Денормализация (Sprint 4): дата когда баланса перестанет хватать на
    # daily_cost. Пересчитывается в bulk-billing SQL + add_balance +
    # add_device + delete_device. NULL = нет устройств ИЛИ stopped.
    # Используется в /sub (subscription-userinfo expire=...) и в ЛК для
    # шапки «Истекает: 24.05.2036» без N+1 JOIN с devices/plans.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_expires_at TIMESTAMPTZ;",
    # ── Партнёрка блогеров ──
    # is_partner — админ включает избранным (блогерам): даёт создавать персональные
    # промокоды и выводить реф-заработок в USDT. trial_granted — one-shot флаг «пробный
    # доступ уже получен» (3-й бонус-режим sub_trial): после первой выдачи кнопка скрыта.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_partner BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS trial_granted BOOLEAN NOT NULL DEFAULT FALSE;",
    # excluded_from_analytics (эпик A.2) — тест/семейные аккаунты владельца/QA с
    # накрученным балансом исключаются из ВСЕЙ финансовой статистики дашборда (KPI,
    # доход, топ-5, трафик, ARPU), чтобы не искажать unit-экономику. Тумблер в карточке
    # юзера. НЕ влияет на биллинг/подписку — только на аналитику.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS excluded_from_analytics BOOLEAN NOT NULL DEFAULT FALSE;",
    # channel_bonus_checked_at — throttle авто-проверки подписки на канал для СТАРЫХ юзеров
    # (рег. до go-live) в переходном режиме sub_trial: при заходе в бот проверяем подписку не
    # чаще раза/сутки и авто-начисляем денежный бонус подписанным (событийно, не скан).
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS channel_bonus_checked_at TIMESTAMP;",
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS api_token VARCHAR(255) NOT NULL DEFAULT '';",
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS client_host VARCHAR(255) NOT NULL DEFAULT '';",
    # Отображаемое имя сервера («Нидерланды») — имя профиля-контейнера в
    # JSON-подписке (следующая фаза). Отдельно от технического name.
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS display_name VARCHAR(255) NOT NULL DEFAULT '';",
    # Per-server домены/IP: server_id NULL = глобальный домен (для любого
    # сервера, как раньше); server_id = X = только для inbounds сервера X.
    "ALTER TABLE domain_pool ADD COLUMN IF NOT EXISTS server_id INTEGER REFERENCES servers(id) ON DELETE CASCADE;",
    # Sprint 1.B: Fernet-cipher длиннее 255 символов для нетривиальных паролей.
    # Расширяем до TEXT — никакого размера-лимита, идемпотентно (NO-OP если уже TEXT).
    # Уведомление уходит СРАЗУ по нескольким каналам (колокольчик ЛК + TG +
    # почта у важного), и channel пишется как «lk+tg+email» — в VARCHAR(8) это
    # не влезало. Идемпотентно (NO-OP, если тип уже расширен).
    "ALTER TABLE notification_log ALTER COLUMN channel TYPE VARCHAR(32);",
    "ALTER TABLE servers ALTER COLUMN password TYPE TEXT;",
    "ALTER TABLE servers ALTER COLUMN api_token TYPE TEXT;",
    "ALTER TABLE inbound_host_overrides ADD COLUMN IF NOT EXISTS url_params_json TEXT;",
    # ── Поля для перехода на per-device email ──
    # tg_id / google_id — явные ссылки на внешние идентификаторы; user_short /
    # device_short — две части email клиента в xray ({user_short}_{device_short}).
    # На уже развёрнутой БД накатываются как nullable; миграционный скрипт
    # migrate_to_per_device.py их заполняет и потом дотягивает NOT NULL.
    "ALTER TABLE users   ADD COLUMN IF NOT EXISTS tg_id      BIGINT;",
    "ALTER TABLE users   ADD COLUMN IF NOT EXISTS google_id  VARCHAR(255);",
    "ALTER TABLE users   ADD COLUMN IF NOT EXISTS user_short CHAR(7);",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS device_short CHAR(4);",
    # ── Раздельный баланс: balance → balance_main + balance_bonus (эпик B) ──
    # Старые установки имели колонку balance; новые сразу создают balance_main.
    # Rename идемпотентный: переименовываем только если есть balance и нет main.
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name='users' AND column_name='balance')
           AND NOT EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_name='users' AND column_name='balance_main')
        THEN
            ALTER TABLE users RENAME COLUMN balance TO balance_main;
        END IF;
    END
    $$;
    """,
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS balance_main  DECIMAL(10, 2) NOT NULL DEFAULT 0.00;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS balance_bonus DECIMAL(10, 2) NOT NULL DEFAULT 0.00;",
    # ── Тарифы (эпик C) ──
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS plan_id INTEGER REFERENCES plans(id);",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS plan_changed_at TIMESTAMP;",
    # ── HWID-привязка подписки к устройству ──
    # hwid — единственное поле «замка» (стабильный аппаратный ID от v2raytun
    # и др.). app_name/device_os/device_model — записываем для инфо (не
    # блокируем по ним). hwid_bound_at — момент TOFU-привязки. NULL hwid =
    # ещё не привязано (следующий запрос с x-hwid привяжет).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS hwid VARCHAR(64);",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS app_name VARCHAR(50);",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS device_os VARCHAR(50);",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS device_model VARCHAR(128);",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS hwid_bound_at TIMESTAMPTZ;",
    # «Последний онлайн» из 3x-ui (POST /panel/api/clients/lastOnline, unix ms).
    # Пишется часовым traffic_collector'ом. Третий (самый правдивый) сигнал
    # активности для авто-удаления «простаивающих» — панель фиксирует сам факт
    # подключения (хендшейк), даже без передачи данных, поэтому убирает ложные
    # уведомления «устройство давно не подключалось» у тех, кто коннектится, но
    # почти не льёт трафик и не дёргает /sub.
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS last_online_at TIMESTAMPTZ;",
    # Счётчик попыток захода с чужого hwid (для «Исследования логов» в админке).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS hwid_mismatch_count INTEGER NOT NULL DEFAULT 0;",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS hwid_last_mismatch_at TIMESTAMPTZ;",
    # (device_hwids — N-HWID замок месячных подписок — создаётся ниже, в блоке
    #  Phase 5 рядом с cdn_fronts; см. CREATE TABLE device_hwids + GRANT.)
    # Retention 60 дней (workers/cleanup.py): при удалении старых snapshot'ов
    # из device_traffic_snapshots агрегируем их дельты и прибавляем сюда,
    # чтобы историческая сумма трафика (админ-показатель «всего X ГБ») не
    # обнулялась. MV user_traffic_total читает lifetime + свежие snapshots.
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS lifetime_traffic_up_bytes BIGINT NOT NULL DEFAULT 0;",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS lifetime_traffic_down_bytes BIGINT NOT NULL DEFAULT 0;",
    # ── Partial billing (баг uid=63): при balance < daily_cost биллинг
    # приостанавливает новейшие устройства (created_at DESC) по одному, а
    # не отключает весь ЛК всё-или-ничего. Устройство с is_paused=TRUE:
    #   • в биллинге не учитывается (daily_cost считается без него);
    #   • в /sub отдаётся как fake-подключение с announce «пополни баланс»
    #     (юзер видит его в клиенте, но подключиться не может);
    #   • в 3x-ui клиент enable=false (bulkDisable для этого email).
    # Приостановка снимается автоматически в maybe_resume_subscription
    # (при пополнении включаются от старых к новым, пока хватает баланса).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS is_paused BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS paused_at TIMESTAMP;",
    # ── Бонусные устройства (follow-up: бонусные тарифы) ──
    # is_bonus — устройство выдано как бонус (пробный / промокод / подарок) → бадж «🎁 Бонус».
    # bonus_convert_plan_id — СНИМОК тарифа-приёмника (из карточки бонус-тарифа на момент
    # выдачи): по истечении expires_at суточный run_billing конвертирует устройство на этот
    # тариф, снимает is_bonus и обнуляет expires_at → дальше обычный биллинг. NULL = не
    # конвертить (после срока устройство само входит в биллинг на своём бонус-плане).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS is_bonus BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS bonus_convert_plan_id INTEGER REFERENCES plans(id);",
    # Частичный индекс для почасового воркера жизненного цикла бонусов (sihabonus):
    # запрос по is_bonus=TRUE + окно expires_at. Малое подмножество — индекс лёгкий.
    "CREATE INDEX IF NOT EXISTS idx_devices_bonus_expiry ON devices(expires_at) WHERE is_bonus = TRUE;",
    # ── Автопродление (F3) ──
    # auto_renew=FALSE → устройство НЕ продлевается: в ближайший биллинг (00:00)
    # оно выключается (is_paused=TRUE + xray disable), не списываясь. Дефолт TRUE
    # (обычное поведение). Отличие от «funds-паузы» (is_paused по нехватке денег):
    # maybe_resume НЕ авто-возобновляет auto_renew=FALSE устройства — их включает
    # только тумблер (device_service.set_auto_renew, сразу + pro-rata за остаток дня).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS auto_renew BOOLEAN NOT NULL DEFAULT TRUE;",
    # Отложенное удаление: «Удалить» у АКТИВНОЙ оплаченной подписки не удаляет сразу
    # (защита импульсивного удаления — клиент теряет оплаченный период), а ставит
    # auto_renew=FALSE + этот флаг: подписка доживает оплаченный период (сутки/месяц) и
    # УДАЛЯЕТСЯ в ближайшем биллинге (daily run_billing / monthly sihabypass) вместо
    # паузы. Ручное выключение автопродления (без этого флага) → обычная пауза. Сброс
    # флага — при включении автопродления (set_auto_renew). pending/paused → удаляются
    # сразу (терять нечего), флаг не ставится.
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS delete_on_expiry BOOLEAN NOT NULL DEFAULT FALSE;",
    # Частичный индекс: run_billing каждый прогон ищет помеченные на удаление (их мало —
    # только выбравшие удаление). Partial (WHERE delete_on_expiry) → индекс крошечный,
    # не сканирует всю таблицу устройств на 100k+.
    "CREATE INDEX IF NOT EXISTS idx_devices_delete_on_expiry ON devices (id) "
    "WHERE delete_on_expiry;",
    # ── Чарджбэк-защита ──
    # Возвратный платёж (CHARGEBACKED webhook) на УЖЕ confirmed платёж.
    # apply_chargeback списывает сумму с balance_main (может уйти в минус) и,
    # если итог < -CHARGEBACK_FRAUD_THRESHOLD_RUB (деньги потрачены), банит
    # юзера + блэклистит все его hwid. /sub блокирует любой заход с hwid из
    # blacklist или для is_chargeback_banned юзера (переиспользует
    # _hwid_block_response). См. docs/integrations/platega-api.md.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_chargeback_banned BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS chargeback_banned_at TIMESTAMPTZ;",
    """
    CREATE TABLE IF NOT EXISTS hwid_blacklist (
        hwid       VARCHAR(64) PRIMARY KEY,
        user_id    BIGINT,
        reason     VARCHAR(32) NOT NULL DEFAULT 'chargeback',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hwid_blacklist_user ON hwid_blacklist(user_id);",
    # Очередь заявок на чарджбэк-бан для админки (auto-создаётся на каждый
    # чарджбэк; админ жмёт «подтвердить» (→ ban_user) или «отмена»). Разбан —
    # через карточку юзера. status: pending|confirmed|dismissed.
    """
    CREATE TABLE IF NOT EXISTS chargeback_reviews (
        id                  BIGSERIAL PRIMARY KEY,
        user_id             BIGINT NOT NULL,
        payment_id          BIGINT,
        provider_payment_id VARCHAR(80),
        amount              NUMERIC(10,2) NOT NULL DEFAULT 0,
        balance_after       NUMERIC(10,2),
        fraud_suspected     BOOLEAN NOT NULL DEFAULT FALSE,
        status              VARCHAR(16) NOT NULL DEFAULT 'pending',
        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        decided_at          TIMESTAMPTZ,
        decided_by          VARCHAR(64)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chargeback_reviews_pending "
    "ON chargeback_reviews(created_at DESC) WHERE status = 'pending';",
    # ── Email-регистрация (эпик F) ──
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS email VARCHAR(255);",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash VARCHAR(255);",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMP;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verification_code VARCHAR(10);",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verification_expires_at TIMESTAMP;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_code_requested_at TIMESTAMP;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_code_requests_count INTEGER NOT NULL DEFAULT 0;",
    # Sprint 0.3: счётчик неудачных попыток ввести 6-значный код подтверждения.
    # После 5 неверных кодов сам код инвалидируется → защита от брутфорса
    # (1 000 000 / 5 = заведомо невозможно).
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verify_attempts INTEGER NOT NULL DEFAULT 0;",
    # Sprint 0.5: magic_token (URL ЛК TG-юзера, cookie email-юзера) теперь
    # имеет sliding TTL. NULL = legacy-токен без срока, первое использование
    # после deploy выставит реальный expires_at. Истёкшие токены отдают 404.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS magic_token_expires_at TIMESTAMP;",
    # Бонус за регистрацию через email + привязка Telegram к email-аккаунту
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS email_bonus_given BOOLEAN NOT NULL DEFAULT FALSE;",
    # Sprint 3.B.fix7 / REG-043: one-time бонус инвайтеру за достижение
    # рефералом порога суммарных подтверждённых пополнений. FALSE → бонус
    # ещё не выдан. Раньше колонка называлась `referral_bonus_given` (legacy),
    # переименована в `referral_first_topup_bonus_given` чтобы освободить
    # пространство имён под рефералку v2 (parallel флаги per-event:
    # first_device / first_topup / activated_notified).
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name = 'users'
                     AND column_name = 'referral_bonus_given')
           AND NOT EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_name = 'users'
                             AND column_name = 'referral_first_topup_bonus_given') THEN
            ALTER TABLE users RENAME COLUMN referral_bonus_given
                TO referral_first_topup_bonus_given;
        END IF;
    END$$;
    """,
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_first_topup_bonus_given "
    "BOOLEAN NOT NULL DEFAULT FALSE;",
    # REG-043 рефералка v2: per-event антифрод-флаги на стороне реферала.
    # Все проверки/UPDATE этих флагов идут под db.lock_user(referral_user_id),
    # one-shot per referral.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_first_device_bonus_given "
    "BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_activated_notified "
    "BOOLEAN NOT NULL DEFAULT FALSE;",
    # Суммарный RevShare уже выплаченный по этому рефералу — нужен для
    # аналитики / админ-кабинета. Cap не введён в v2, но колонка готова.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_revshare_total "
    "NUMERIC(12, 2) NOT NULL DEFAULT 0;",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS tg_link_token VARCHAR(64);",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS tg_link_token_expires_at TIMESTAMP;",
    # REG-023: resurrected_at — момент когда soft-deleted юзер был оживлён
    # (ensure_user UPDATE is_deleted=FALSE / api_auth_register reactivation
    # ветка). В течение 7 дней после этой метки юзер может сменить
    # email/TG в ЛК (на случай если потерял доступ к старому). После окна
    # — кнопки смены скрываются до следующего soft-delete.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS resurrected_at TIMESTAMP;",
    # REG-024: resurrected_via — через какой канал юзер воскрес ('tg' / 'email').
    # Если 'tg' → можно сменить только email (TG он уже доказал); если 'email'
    # → можно сменить только TG. После однократной смены — обнуляем
    # resurrected_at чтобы кнопки исчезли (one-shot smen).
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS resurrected_via VARCHAR(8);",
    # REG-029 / REG-044: native PostgreSQL SEQUENCE для user_id. Sequence
    # двигается только вперёд, при hard_delete никогда не возвращается.
    #
    # REG-044 fix: раньше START WITH 10^13 + MINVALUE 10^13 + setval =
    # GREATEST(MAX, 10^13). После scripts/compact_user_ids.py user_id < 1000
    # и sequence был пересажен на 1. Старый блок при следующем запуске
    # миграции возвращал sequence обратно на 10^13 → новые регистрации
    # получали user_id = 10000000000001 (порушенная компактификация).
    # Теперь START WITH 1 / MINVALUE 1. ALTER SEQUENCE ниже гарантирует
    # что на prod, где CREATE не пересоздаст существующий sequence,
    # MINVALUE будет понижен. setval безопасно синхронизирует на MAX
    # без хардкода 10^13.
    "CREATE SEQUENCE IF NOT EXISTS users_user_id_seq AS BIGINT "
    "  START WITH 1 INCREMENT 1 MINVALUE 1 NO CYCLE;",
    # На prod sequence уже существует — CREATE IF NOT EXISTS его не трогает.
    # Понижаем MINVALUE через ALTER (idempotent: если уже 1 — no-op).
    "ALTER SEQUENCE users_user_id_seq MINVALUE 1;",
    # Привязываем sequence к колонке user_id как DEFAULT — INSERT'ы без
    # явного user_id будут брать nextval автоматически.
    "ALTER TABLE users ALTER COLUMN user_id "
    "  SET DEFAULT nextval('users_user_id_seq');",
    # Подтягиваем sequence до текущего MAX(user_id). Без хардкода — работает
    # одинаково для compact'нутой БД (MAX < 1000 → следующий ID будет MAX+1)
    # и для свежей prod-БД (MAX > 10^13 → тоже от MAX+1). GREATEST(.., 1)
    # защищает от пустой users (MAX=NULL → COALESCE 0 → setval упал бы на
    # MINVALUE=1).
    """
    SELECT setval('users_user_id_seq',
                  GREATEST(COALESCE((SELECT MAX(user_id) FROM users), 0), 1),
                  TRUE);
    """,
    # GRANT для приложения — без USAGE/SELECT на sequence приложение не
    # сможет вычислить nextval (хотя INSERT с DEFAULT иногда срабатывает,
    # лучше явно).
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT USAGE, SELECT, UPDATE ON SEQUENCE users_user_id_seq TO siha_user;
        END IF;
    END$$;
    """,
    # REG-024 identity_history: история всех когда-либо привязанных
    # tg_id/email/phone к user_id. При выдаче бонуса проверяется по этой
    # таблице — если identity_value уже фигурировал с received_bonus=TRUE,
    # повторный бонус не выдаём (даже на новом user_id).
    # REG-026: ON DELETE CASCADE — hard_delete админа считается полным
    # сбросом (см. soft_delete_user — там запись остаётся, blocklist
    # сохраняется через сохранение user_id; hard_delete намеренно стирает
    # всю историю чтобы юзер мог зарегистрироваться заново «с чистого листа»).
    """
    CREATE TABLE IF NOT EXISTS identity_history (
        id              BIGSERIAL PRIMARY KEY,
        user_id         BIGINT REFERENCES users(user_id) ON DELETE CASCADE,
        identity_type   VARCHAR(8)   NOT NULL,
        identity_value  VARCHAR(255) NOT NULL,
        received_bonus  BOOLEAN      NOT NULL DEFAULT FALSE,
        linked_at       TIMESTAMP    NOT NULL DEFAULT NOW(),
        bonus_at        TIMESTAMP
    );
    """,
    # REG-026: миграция для prod-БД где таблица уже существует с SET NULL.
    # Пересоздаём FK через DROP + ADD; идемпотентно через IF EXISTS на старом
    # constraint name (Postgres даёт ему `identity_history_user_id_fkey`).
    """
    DO $$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conname = 'identity_history_user_id_fkey'
        ) THEN
            ALTER TABLE identity_history
                DROP CONSTRAINT identity_history_user_id_fkey;
            ALTER TABLE identity_history
                ADD CONSTRAINT identity_history_user_id_fkey
                FOREIGN KEY (user_id) REFERENCES users(user_id)
                ON DELETE CASCADE;
        END IF;
    END$$;
    """,
    "CREATE INDEX IF NOT EXISTS idx_identity_history_lookup "
    "ON identity_history (identity_type, LOWER(identity_value));",
    "CREATE INDEX IF NOT EXISTS idx_identity_history_user "
    "ON identity_history (user_id);",
    # REG-026: GRANT для application user (siha_user). Без этого приложение
    # не могло INSERT в новую таблицу — «permission denied for table
    # identity_history». siha_user задан в config.DB_USER (default 'siha_user');
    # если в окружении другой — миграции запускаются под postgres,
    # GRANT надо сделать на правильное имя. Через current_setting нельзя
    # — это application-level, а не БД-level. Хардкодим siha_user
    # (стандарт проекта), для других имён — миграция игнорирует ошибку.
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON identity_history TO siha_user;
            GRANT USAGE, SELECT ON SEQUENCE identity_history_id_seq TO siha_user;
        END IF;
    END$$;
    """,
    # REG-037: добавляем кнопку «🏠 Главное меню» в reply-keyboard main-меню
    # для существующих установок. Идемпотентно — пропускает если уже есть.
    # Row = max+1 (внизу) чтобы не ломать существующую раскладку Мухаммада.
    """
    INSERT INTO bot_buttons (menu, action, text, kind, row, position, enabled)
    SELECT 'main', 'main_menu', '🏠 Главное меню', 'action',
           COALESCE((SELECT MAX(row) FROM bot_buttons WHERE menu = 'main'), -1) + 1,
           0, TRUE
     WHERE NOT EXISTS (
         SELECT 1 FROM bot_buttons WHERE menu = 'main' AND action = 'main_menu'
     );
    """,
    # Кнопка «🤝 Пригласить друга» — рефералка. Идемпотентно, как main_menu.
    # На проде bot_buttons уже заполнен, `_seed_bot_content` для новых
    # DEFAULT_BUTTONS-строк отработает и без этого ALTER, но: явный
    # INSERT из migrate.py гарантирует что кнопка появится сразу после
    # `sudo systemctl start sihamigrate` (не после следующего рестарта
    # sihabot с прогонкой seed'ера через 1ч TTL кэша). Дополнительно
    # bot_content._inject_required_actions добавляет её synth-строкой
    # даже без миграции — двойная защита.
    """
    INSERT INTO bot_buttons (menu, action, text, kind, row, position, enabled)
    SELECT 'main', 'invite_friend', '🤝 Пригласить друга', 'action', 5, 1, TRUE
     WHERE NOT EXISTS (
         SELECT 1 FROM bot_buttons WHERE menu = 'main' AND action = 'invite_friend'
     );
    """,
    # REG-024 backfill: для существующих юзеров копируем tg_id и email
    # в identity_history с received_bonus = соответствующий флаг. Без
    # этого старые юзеры с bonus_given=TRUE после hard_delete юзера
    # могли бы повторно получить бонус с того же tg_id.
    # Идемпотентно: NOT EXISTS защищает от повторного запуска миграции.
    """
    INSERT INTO identity_history (user_id, identity_type, identity_value,
                                  received_bonus, linked_at, bonus_at)
    SELECT user_id, 'tg', tg_id::text,
           COALESCE(bonus_given, FALSE),
           COALESCE(created_at, NOW()),
           CASE WHEN COALESCE(bonus_given, FALSE)
                THEN COALESCE(created_at, NOW()) END
      FROM users
     WHERE tg_id IS NOT NULL
       AND NOT EXISTS (
           SELECT 1 FROM identity_history h
            WHERE h.user_id = users.user_id
              AND h.identity_type = 'tg'
              AND h.identity_value = users.tg_id::text);
    """,
    """
    INSERT INTO identity_history (user_id, identity_type, identity_value,
                                  received_bonus, linked_at, bonus_at)
    SELECT user_id, 'email', LOWER(email),
           COALESCE(email_bonus_given, FALSE) OR COALESCE(bonus_given, FALSE),
           COALESCE(created_at, NOW()),
           CASE WHEN COALESCE(email_bonus_given, FALSE) OR COALESCE(bonus_given, FALSE)
                THEN COALESCE(created_at, NOW()) END
      FROM users
     WHERE email IS NOT NULL
       AND NOT EXISTS (
           SELECT 1 FROM identity_history h
            WHERE h.user_id = users.user_id
              AND h.identity_type = 'email'
              AND LOWER(h.identity_value) = LOWER(users.email));
    """,
    # ── Блок C.1: login для админ-созданных кабинетов без email/TG ──
    # /auth/login принимает email OR login. UNIQUE через DO-блок (см. ниже).
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS login VARCHAR(64);",
    # UNIQUE constraints обернуты в DO-блок, чтобы быть идемпотентными
    # (ALTER TABLE ADD CONSTRAINT IF NOT EXISTS появилось только в PG 17).
    """
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_tg_id_key') THEN
            ALTER TABLE users ADD CONSTRAINT users_tg_id_key UNIQUE (tg_id);
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_google_id_key') THEN
            ALTER TABLE users ADD CONSTRAINT users_google_id_key UNIQUE (google_id);
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_user_short_key') THEN
            ALTER TABLE users ADD CONSTRAINT users_user_short_key UNIQUE (user_short);
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'devices_user_devshort_key') THEN
            ALTER TABLE devices ADD CONSTRAINT devices_user_devshort_key UNIQUE (user_id, device_short);
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_email_key') THEN
            ALTER TABLE users ADD CONSTRAINT users_email_key UNIQUE (email);
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_login_key') THEN
            ALTER TABLE users ADD CONSTRAINT users_login_key UNIQUE (login);
        END IF;
    END
    $$;
    """,
    # ── Блок C.2: триггер AFTER DELETE для devices_history ──
    # CREATE OR REPLACE FUNCTION идемпотентен; для триггера используем
    # DROP+CREATE (PG <14 не имеет CREATE OR REPLACE TRIGGER).
    """
    CREATE OR REPLACE FUNCTION fn_devices_history_log() RETURNS TRIGGER AS $$
    BEGIN
        INSERT INTO devices_history (
            device_id, user_id, device_short, short_id, os, name, plan_id,
            created_at, deleted_at, deleted_by
        ) VALUES (
            OLD.id, OLD.user_id, OLD.device_short, OLD.short_id,
            OLD.os, OLD.name, OLD.plan_id,
            OLD.created_at, NOW(), 'auto'
        );
        RETURN OLD;
    END;
    $$ LANGUAGE plpgsql;
    """,
    "DROP TRIGGER IF EXISTS devices_after_delete_history ON devices;",
    """
    CREATE TRIGGER devices_after_delete_history
        AFTER DELETE ON devices
        FOR EACH ROW EXECUTE FUNCTION fn_devices_history_log();
    """,
    # ── Sprint 2.D: transactions.amount_num NUMERIC ──
    # Раньше amount хранился строкой типа "+150.00₽" — display-friendly,
    # но непригоден для математики (refund_decision парсил через replace+float).
    # Новая колонка amount_num — численное значение со знаком (+ кредит, -
    # списание). Старая amount остаётся как display-only.
    "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS amount_num NUMERIC(12, 2);",
    # spent_from_main / spent_from_bonus (эпик A.1) — разложение списания (expense) на
    # основной vs бонусный баланс. NULL = строка до внедрения / не-charge (бэкфилл
    # невозможен — детализация утеряна). Заполняется в charge_activation и подневном
    # биллинге. Аналитика «% на бонусах» / bonus-burn vs main-burn считает только
    # строки с НЕ-NULL split (с даты внедрения).
    "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS spent_from_main NUMERIC(12, 2);",
    "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS spent_from_bonus NUMERIC(12, 2);",
    # Backfill для существующих записей: парсим первое число из строки
    # amount (с опциональным знаком, точкой/запятой как разделителем дробей).
    # Запятая → точка, удаляем '₽' и пробелы. Только для строк где amount_num
    # ещё NULL — повторный запуск migrate безопасен.
    r"""
    UPDATE transactions
       SET amount_num = CAST(
             REPLACE(
               REGEXP_REPLACE(amount, '[^0-9,.\-+]+', '', 'g'),
               ',', '.'
             ) AS NUMERIC
           )
     WHERE amount_num IS NULL
       AND amount IS NOT NULL
       AND amount ~ '[0-9]';
    """,
    # REG-049: канонизированный email для антифрод-блока «один человек =
    # один аккаунт». Заполняется при INSERT через email_normalize.get_canonical_email
    # (логика в Python — gmail-dots/plus/aliases по email_rules.json).
    # ВНИМАНИЕ: UNIQUE-constraint здесь НЕ создаётся автоматически —
    # сначала нужно прогнать scripts/backfill_canonical_email.py и
    # вручную разрулить дубли (старые юзеры, прошедшие до REG-049).
    # После этого admin вручную выполняет:
    #   ALTER TABLE users ADD CONSTRAINT users_canonical_email_unique
    #     UNIQUE (canonical_email);
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS canonical_email VARCHAR(255);",
    # Non-unique индекс — для быстрой проверки SELECT при регистрации даже
    # если UNIQUE ещё не добавлен. Идемпотентен.
    "CREATE INDEX IF NOT EXISTS idx_users_canonical_email ON users(canonical_email);",
    # REG-049: blacklist почтовых доменов. Управляется через админку
    # /admin/api/blacklisted_domains. Pre-fill пуст — Мухаммад добавляет
    # руками или массово. Параллельно работает встроенный disposable-list
    # из pip-пакета disposable-email-domains (без записи в таблицу).
    """
    CREATE TABLE IF NOT EXISTS blacklisted_domains (
        domain    TEXT PRIMARY KEY,
        added_at  TIMESTAMP NOT NULL DEFAULT NOW(),
        reason    TEXT
    );
    """,
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, DELETE ON blacklisted_domains TO siha_user;
        END IF;
    END$$;
    """,
    # ── П.4: контент сайта в БД, i18n-ready ──
    # key      — стабильный ID (например 'landing.hero.tagline'). Обработчик
    #            вызывает site_content_store.t('landing.hero.tagline', lang).
    # lang     — 'ru' | 'en' (расширяемо через CHECK; сейчас поддерживаем 2).
    # value    — сам текст (html/plain — на усмотрение шаблона).
    # title    — админ-подпись «Заголовок лендинга» для UI редактора.
    # placeholders — csv-список того что рендерер подставит через .format()
    #                (например '{support_url}, {support_email}'), нужно как
    #                памятка в UI редактора.
    # updated_at — для аудита правок админом.
    # PK по (key, lang) — один текст на язык. Fallback ru↔en в t().
    """
    CREATE TABLE IF NOT EXISTS site_content (
        key          VARCHAR(128) NOT NULL,
        lang         VARCHAR(8)   NOT NULL DEFAULT 'ru',
        value        TEXT         NOT NULL DEFAULT '',
        title        VARCHAR(255) NOT NULL DEFAULT '',
        placeholders VARCHAR(255) NOT NULL DEFAULT '',
        updated_at   TIMESTAMP    NOT NULL DEFAULT NOW(),
        updated_by   VARCHAR(64)  NOT NULL DEFAULT 'system',
        PRIMARY KEY (key, lang),
        CHECK (lang IN ('ru', 'en'))
    );
    """,
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON site_content TO siha_user;
        END IF;
    END$$;
    """,
    # ── П.13: Промокоды ──
    # code — PK, VARCHAR(20) (авто-генерация = 5 chars, ручной = 3-20).
    #        Хранится ALWAYS UPPERCASE. Сравнение — тоже uppercase.
    # bonus_amount — начисление на balance_bonus (только бонусы, никаких %).
    # max_uses / current_uses — лимит и счётчик активаций. max_uses=NULL → безлимит.
    # expires_at — NULL = не истекает, иначе TIMESTAMP.
    # created_by — админ-username / 'system' / 'bot:...'.
    # Cleanup: cron cleanup_promocodes раз в сутки удаляет строки где
    #   (current_uses >= max_uses) OR (expires_at < NOW()).
    """
    CREATE TABLE IF NOT EXISTS promo_codes (
        code          VARCHAR(20)   PRIMARY KEY,
        bonus_amount  DECIMAL(10,2) NOT NULL CHECK (bonus_amount > 0),
        max_uses      INTEGER       CHECK (max_uses IS NULL OR max_uses > 0),
        current_uses  INTEGER       NOT NULL DEFAULT 0 CHECK (current_uses >= 0),
        expires_at    TIMESTAMP,
        created_at    TIMESTAMP     NOT NULL DEFAULT NOW(),
        created_by    VARCHAR(64)   NOT NULL DEFAULT 'admin'
    );
    """,
    # Активации. Нет FK на promo_codes.code — иначе cleanup при DELETE
    # старых кодов утянет за собой историю. История нужна для аудита
    # и для проверки кулдауна пользователя.
    """
    CREATE TABLE IF NOT EXISTS user_promo_activations (
        user_id         BIGINT        NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        code            VARCHAR(20)   NOT NULL,
        activated_at    TIMESTAMP     NOT NULL DEFAULT NOW(),
        bonus_credited  DECIMAL(10,2) NOT NULL,
        PRIMARY KEY (user_id, code)
    );
    """,
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON promo_codes           TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON user_promo_activations TO siha_user;
        END IF;
    END$$;
    """,
    # ── Партнёрка: персональные (блогерские) промокоды ──
    # kind='balance' — текущий код (даёт bonus_amount на balance_bonus).
    # kind='partner' — блогерский: ставит invited_by=owner (если ещё не реферал) +
    # выдаёт бонус-подписку (дни/тариф из business_settings). bonus_amount тогда не
    # используется → снимаем NOT NULL (CHECK bonus_amount>0 пропускает NULL).
    "ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS kind VARCHAR(16) NOT NULL DEFAULT 'balance';",
    "ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS owner_user_id BIGINT;",
    "ALTER TABLE promo_codes ALTER COLUMN bonus_amount DROP NOT NULL;",
    # kind='gift' — подарочный код с ФИКСИРОВАННОЙ датой окончания (админский, для
    # праздничных кампаний Рамадан/Курбан-байрам). grant_plan_id — бонус-тариф, который
    # выдаётся; дата окончания устройства = promo_codes.expires_at (тот же cutoff, что и
    # валидность кода): активировал 16.09 или 10.10 — устройство всё равно закончится 16.10.
    "ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS grant_plan_id INTEGER REFERENCES plans(id);",
    # partner_earnings — реф-заработок партнёра (10% с пополнений его рефералов).
    # state: pending (RUB, откатываемо PARTNER_CONVERT_DELAY_DAYS дней) → converted
    # (в USDT по курсу, откату НЕ подлежит) | voided (реферал вернул платёж в окне).
    # source_payment_ref = payments.provider_payment_id (join для отката при возврате).
    """
    CREATE TABLE IF NOT EXISTS partner_earnings (
        id                 BIGSERIAL     PRIMARY KEY,
        partner_id         BIGINT        NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        referral_id        BIGINT        REFERENCES users(user_id) ON DELETE SET NULL,
        source_payment_ref VARCHAR(255),
        amount_rub         DECIMAL(12,2) NOT NULL,
        state              VARCHAR(16)   NOT NULL DEFAULT 'pending',
        rate_rub_usdt      DECIMAL(18,6),
        amount_usdt        DECIMAL(18,6),
        accrued_at         TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
        converted_at       TIMESTAMPTZ
    );
    """,
    # cron конвертации: pending старше N дней → индекс по accrued_at (partial).
    "CREATE INDEX IF NOT EXISTS idx_partner_earnings_pending "
    "ON partner_earnings(accrued_at) WHERE state = 'pending';",
    "CREATE INDEX IF NOT EXISTS idx_partner_earnings_partner ON partner_earnings(partner_id);",
    # откат при возврате: найти pending этого платежа.
    "CREATE INDEX IF NOT EXISTS idx_partner_earnings_payref "
    "ON partner_earnings(source_payment_ref) WHERE state = 'pending';",
    # partner_withdrawals — заявки на вывод USDT (ручная выплата админом).
    # state: requested (сумма+комиссия в hold) → paid | rejected (hold снят).
    """
    CREATE TABLE IF NOT EXISTS partner_withdrawals (
        id              BIGSERIAL     PRIMARY KEY,
        partner_id      BIGINT        NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        amount_usdt     DECIMAL(18,6) NOT NULL CHECK (amount_usdt > 0),
        commission_usdt DECIMAL(18,6) NOT NULL DEFAULT 0,
        network         VARCHAR(16)   NOT NULL,
        address         VARCHAR(255)  NOT NULL,
        memo            VARCHAR(255),
        state           VARCHAR(16)   NOT NULL DEFAULT 'requested',
        created_at      TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
        paid_at         TIMESTAMPTZ,
        admin_note      VARCHAR(255)
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_partner_withdrawals_partner ON partner_withdrawals(partner_id);",
    "CREATE INDEX IF NOT EXISTS idx_partner_withdrawals_pending "
    "ON partner_withdrawals(created_at DESC) WHERE state = 'requested';",
    # Скрытый долг партнёра (RUB): возникает, когда реферал вернул платёж ПОСЛЕ
    # конвертации начисления в USDT (converted снять нельзя) — сумму нельзя
    # забрать назад, поэтому вешаем на партнёра долг и гасим его из будущих
    # начислений (от любого реферала). Скрыт от партнёра, виден админу.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS partner_debt_rub DECIMAL(12,2) NOT NULL DEFAULT 0;",
    # Флаг «этот converted-accrual уже пересчитан в долг при возврате» — для
    # идемпотентности повторного колбэка чарджбэка/возврата.
    "ALTER TABLE partner_earnings ADD COLUMN IF NOT EXISTS clawback_debited BOOLEAN NOT NULL DEFAULT FALSE;",
    # Прозрачность долга: сколько из ЭТОГО pending-начисления ушло на погашение
    # долга партнёра (видно в детали начисления в ЛК). Долг теперь виден партнёру
    # (запись state='debt' в истории + минус в «заморозке»), а не скрыт.
    "ALTER TABLE partner_earnings ADD COLUMN IF NOT EXISTS debt_offset_rub DECIMAL(12,2) NOT NULL DEFAULT 0;",
    # Возврат/долг партнёрского начисления пишутся ОТДЕЛЬНОЙ строкой amount_rub<0
    # (state='refund'; строка прихода НЕ мутируется). Старый инлайновый
    # CHECK (amount_rub >= 0) это запрещал → возврат в админке падал с
    # partner_earnings_amount_rub_check. Разрешаем отрицательную сумму ТОЛЬКО
    # служебным строкам возврата/долга (приход/pending/converted остаются >= 0).
    "ALTER TABLE partner_earnings DROP CONSTRAINT IF EXISTS partner_earnings_amount_rub_check;",
    "ALTER TABLE partner_earnings ADD CONSTRAINT partner_earnings_amount_rub_check "
    "CHECK (amount_rub >= 0 OR state IN ('refund', 'debt'));",
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON partner_earnings    TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON partner_withdrawals TO siha_user;
        END IF;
    END$$;
    """,
    # ── Эпик Smart Routing (пулы серверов) ──
    # server_pools: именованный контейнер серверов. При добавлении устройства
    # тариф со ссылкой на пул выдаёт РОВНО ОДИН наименее нагруженный сервер
    # из пула (round-robin по метрике load). Пулы могут пересекаться серверами:
    # server_id может входить в несколько pool_servers одновременно.
    """
    CREATE TABLE IF NOT EXISTS server_pools (
        id          SERIAL      PRIMARY KEY,
        name        VARCHAR(64) NOT NULL UNIQUE,
        description VARCHAR(255),
        created_at  TIMESTAMP   NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS pool_servers (
        pool_id    INTEGER NOT NULL REFERENCES server_pools(id) ON DELETE CASCADE,
        server_id  INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
        PRIMARY KEY (pool_id, server_id)
    );
    """,
    # plan_servers: «прямые» серверы тарифа — попадают в set при add_device
    # всегда (в отличие от пулов, где 1 из N). Если у тарифа нет ни plan_servers,
    # ни plan_pools → resolve_servers_for_plan вернёт пустой список и add_device
    # кинет DeviceError (backward-compat fallback на «все серверы» убран, беклог 8.1).
    """
    CREATE TABLE IF NOT EXISTS plan_servers (
        plan_id    INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        server_id  INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
        PRIMARY KEY (plan_id, server_id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS plan_pools (
        plan_id    INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        pool_id    INTEGER NOT NULL REFERENCES server_pools(id) ON DELETE CASCADE,
        PRIMARY KEY (plan_id, pool_id)
    );
    """,
    # ── Пулы v2: пул подключений + пер-пул переопределения (за флагом
    #    SUB_POOL_V2_ENABLED). Аддитивно: NULL-колонки инертны для старого кода.
    #  pool_kind: 'server' (как сейчас — контейнер всех подключений наименее
    #    нагруженного сервера) | 'connection' (ОДНО подключение из пула, JSON без
    #    observatory) | 'lifeline' (TG-only для paused/expired — за SUB_LIFELINE_ENABLED)
    #    | 'split' (ПАРНЫЙ: tcp → одно подключение, udp → другое, в одном контейнере
    #    без observatory — за SUB_POOL_SPLIT_ENABLED; пара берётся с ОДНОГО сервера:
    #    conn_type=UDP-сторона, conn_type2=TCP-сторона).
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS pool_kind VARCHAR(16) NOT NULL DEFAULT 'server';",
    #  Пер-пул переопределения (NULL → глобальный конфиг SUB_JSON_*/routing.json,
    #  без хардкода). routing_ref — имя routing-набора для этого пула (см.
    #  config_files, мультифайл routing_<ref>.json); NULL → общий routing.json.
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS routing_ref VARCHAR(64);",
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS balancer_strategy VARCHAR(24);",
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS observatory_interval VARCHAR(16);",
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS observatory_interval_happ VARCHAR(16);",
    #   observatory_timeout — пер-пул таймаут ping-зонда observatory (NULL →
    #   глобальный SUB_JSON_OBSERVATORY_TIMEOUT). Под ТСПУ/высокий пинг поднять.
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS observatory_timeout VARCHAR(16);",
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS policy_uplink_only INTEGER;",
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS policy_downlink_only INTEGER;",
    #  sort_order: очередь пулов в подписке (несколько connection-пулов на тарифе
    #  → контейнеры идут по (sort_order, id), все ВЫШЕ АВТО-дублей/СВОБОДА). Правится
    #  в админке; без хардкода — можно добавлять/убирать пулы.
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS sort_order INTEGER NOT NULL DEFAULT 0;",
    #  inbound_protocol: локальный слушатель контейнера пула ('mixed' по умолчанию,
    #  SOCKS+HTTP на 127.0.0.1; 'socks' = SOCKS5 (UDP ок); 'http' = только TCP).
    #  NULL → 'mixed'. ('hybrid' убран — невалидный протокол xray.)
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS inbound_protocol VARCHAR(16);",
    #  container_json: пер-пул оверрайд скелета контейнера (JSON-объект: sniffing/
    #  log/policy) — deep-merge поверх глобального core/container.json. NULL = нет
    #  пер-пул оверрайда. Авто-части (outbounds/dns/routing) защищены whitelist'ом.
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS container_json TEXT;",
    #  split_primary: ПАРНЫЙ (split) пул — какая сторона идёт ПЕРВОЙ (имя контейнера +
    #  outbounds[0]): 'udp'|'tcp' или токен протокола (hysteria/vless-ws…). NULL →
    #  глобальный SUB_SPLIT_PRIMARY_PROTO (пер-пул поверх общего). У не-split пулов не
    #  используется.
    "ALTER TABLE server_pools ADD COLUMN IF NOT EXISTS split_primary VARCHAR(32);",
    #  pool_connections: конкретные подключения в connection/lifeline-пуле. На /sub
    #  берётся наименее нагруженный сервер пула → ОДНО его подключение из этого
    #  списка (если их >1 на сервере — рандом). conn_type = транспорт/протокол
    #  (vless-ws | vless-grpc | vless-reality | vless-xhttp | vless-httpupgrade |
    #  hysteria …); пустой → любой eligible инбаунд сервера.
    """
    CREATE TABLE IF NOT EXISTS pool_connections (
        id         SERIAL      PRIMARY KEY,
        pool_id    INTEGER     NOT NULL REFERENCES server_pools(id) ON DELETE CASCADE,
        server_id  INTEGER     NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
        conn_type  VARCHAR(32) NOT NULL DEFAULT '',
        sort_order INTEGER     NOT NULL DEFAULT 0,
        created_at TIMESTAMP   NOT NULL DEFAULT NOW()
    );
    """,
    #  conn_type2: ВТОРАЯ сторона для ПАРНОГО (split) пула — TCP-подключение того же
    #  сервера (conn_type = UDP-сторона). NULL у обычных пулов (connection/lifeline/
    #  server) — аддитивно, старый код колонку не читает. Токены — те же CONN_TYPES.
    "ALTER TABLE pool_connections ADD COLUMN IF NOT EXISTS conn_type2 VARCHAR(32);",
    "CREATE INDEX IF NOT EXISTS idx_pool_connections_pool ON pool_connections(pool_id);",
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON pool_connections TO siha_user;
            GRANT USAGE, SELECT ON SEQUENCE pool_connections_id_seq TO siha_user;
        END IF;
    END$$;
    """,
    # ── Приватные тарифы (access control) ──
    # plans.is_private=TRUE → тариф видят только те юзеры, у кого есть
    # запись в user_allowed_plans. Публичные (is_private=FALSE) видны всем
    # (модулируется tariff_access с kind='allow'/'deny' как было).
    """
    ALTER TABLE plans ADD COLUMN IF NOT EXISTS is_private BOOLEAN NOT NULL DEFAULT FALSE;
    """,
    # Формат подписки тарифа: 'plain' (base64 vless-ссылки, как сейчас) |
    # 'json' (Xray-JSON с observatory/балансировщиком — следующая фаза).
    """
    ALTER TABLE plans ADD COLUMN IF NOT EXISTS sub_format VARCHAR(16) NOT NULL DEFAULT 'plain';
    """,
    """
    CREATE TABLE IF NOT EXISTS user_allowed_plans (
        user_id     BIGINT      NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        plan_id     INTEGER     NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        granted_at  TIMESTAMP   NOT NULL DEFAULT NOW(),
        granted_by  VARCHAR(64) NOT NULL DEFAULT 'admin',
        PRIMARY KEY (user_id, plan_id)
    );
    """,
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON server_pools       TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON pool_servers       TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON plan_servers       TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON plan_pools         TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON user_allowed_plans TO siha_user;
            GRANT USAGE, SELECT ON SEQUENCE server_pools_id_seq TO siha_user;
        END IF;
    END$$;
    """,
    # ── Phase 5: БС/обход через CDN (xHTTP + Yandex/Selectel/Timeweb) ──
    # ВСЕ стейтменты ниже аддитивны и идемпотентны; поведение включается только
    # за фиче-флагом SUB_CDN_ENABLED (дефолт False). При OFF — паритет с текущим
    # продом (новые колонки/таблицы инертны для существующих запросов).
    #
    # plans: тип биллинга (day|month), признаки обхода и структуры подписки.
    #   billing_period='month' → тариф НЕ попадает в подневный run_billing (шов
    #   добавляется в M4 в _BULK_BILLING_SQL). is_bypass — CDN/обход-тариф.
    #   built_in_reserve — дублировать контейнеры вариантом (АВТО) с fallbackTag→CDN.
    #   cdn_standalone — отдавать отдельную запись СВОБОДА (чистый CDN, без пинга).
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS billing_period VARCHAR(8) NOT NULL DEFAULT 'day';",
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS is_bypass BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS built_in_reserve BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS cdn_standalone BOOLEAN NOT NULL DEFAULT FALSE;",
    #   cdn_testing — отдавать в этом байпас-тарифе ТЕСТИРУЕМЫЕ CDN-фронты
    #   (cdn_fronts.testing=TRUE) отдельными контейнерами «Тестирование». Тестовые
    #   фронты НЕ участвуют в АВТО-дублях/СВОБОДЕ — только как «Тестирование».
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS cdn_testing BOOLEAN NOT NULL DEFAULT FALSE;",
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS data_quota_gb INTEGER;",
    #   Дробная квота (0.5 ГБ у бонус-тарифа): INTEGER не хранит дробь →
    #   DOUBLE PRECISION. Идемпотентно (повторный прогон = no-op на нужном типе).
    "ALTER TABLE plans ALTER COLUMN data_quota_gb TYPE DOUBLE PRECISION;",
    #   price_tiers — сетка цен помесячно per-plan (JSON {"1":200,"2":350,...}),
    #   редактируется в карточке тарифа. NULL → fallback на business_settings.
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS price_tiers JSONB;",
    #   quota_tiers — per-тир override квоты трафика (JSON {"2":25,...} в ГБ):
    #   для конкретного числа пользователей своя квота вместо общей data_quota_gb.
    #   Пусто/нет тира → общая квота тарифа. NULL → override нет.
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS quota_tiers JSONB;",
    #   Бонусные тарифы (follow-up): роль тарифа как бонуса + срок + тариф-приёмник —
    #   всё правится В КАРТОЧКЕ ТАРИФА (без правки файлов).
    #   bonus_role — 'welcome' (приветственный/пробный) | 'promo' (промокод) | NULL.
    #     Синглтон: ровно один welcome и один promo (гарантирует api_plans_save).
    #   bonus_days — сколько дней действует бонус (welcome=1, promo=3 — правится в карточке).
    #   bonus_convert_to_plan_id — на какой тариф перейти после окончания бонуса (приёмник).
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS bonus_role VARCHAR(16);",
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS bonus_days INTEGER;",
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS bonus_convert_to_plan_id INTEGER REFERENCES plans(id);",
    #   announce — собственное объявление тарифа в подписке (приоритет 1: выше
    #   общего subscription_announce, ниже стоп/паузы). Пусто → общее объявление.
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS announce TEXT;",
    #   device_slots — МИНИМУМ HWID-слотов («устройств»), который тариф даёт КАЖДОЙ
    #   своей подписке без оплаты тира: «за 200 ₽ — 2 устройства», ПРОМО и
    #   приветственный бонус на двоих (дек-2026). Итоговый cap — чистая
    #   `hwid_connections.cap_for` = max(купленные места `devices.user_count`,
    #   этот минимум). NULL/пусто → минимума нет (для подневных работает hot-ключ
    #   DAILY_DEVICE_SLOTS, этот столбец важнее его). Правится в карточке тарифа.
    "ALTER TABLE plans ADD COLUMN IF NOT EXISTS device_slots SMALLINT;",
    # servers: признак origin/байпас-ноды (origin = обычный сервер + флаг, весь
    # провижн/трафик/bulkDisable переиспользуется). is_origin=TRUE → сервер служит
    # источником для CDN-фронтов (см. cdn_fronts.origin_server_id).
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS is_origin BOOLEAN NOT NULL DEFAULT FALSE;",
    #   auto_suffix — приставка к имени АВТО-дубля этого сервера в обход-подписке
    #   (per-node; пусто → общая из business_settings). Напр. « (АВТО🏳️/📵LTE)».
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS auto_suffix VARCHAR(64);",
    #   ssh_port — порт SSH для backend forced-command оркестрации (M4/lifeline);
    #   NULL → глобальный config.NODE_SSH_PORT. Единый источник истины: правится в
    #   карточке сервера, отдельный nodes.list на мастере больше не нужен.
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS ssh_port INTEGER;",
    #   panel_proxy_path — panel-over-443: секретный путь на nginx-443 ноды, который
    #   проксирует на локальную панель (127.0.0.1:port). Мастер ходит к панели через
    #   https://host:443/<panel_proxy_path>/<base_path>/... вместо прямого фильтруемого
    #   панель-порта (RU→US/FI ConnectTimeout). NULL → ходим прямо. Задаётся кнопкой
    #   «proxy панели» в карточке ноды; активен только при PANEL_PROXY_ENABLED.
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS panel_proxy_path VARCHAR(128);",
    #   front_* — «фронт» (сменный входной IP, анти-блок) УДАЛЁН (фича не доработана,
    #   решение владельца ноя-2026). Дропаем колонки идемпотентно. client_host остаётся
    #   (общий «домен для клиентов», НЕ про фронт). Легаси back_server_id (бек как отдельный
    #   сервер) тоже дропаем — бек теперь ПОЛЯ на карточке exit (bek_host/bek_ssh_port).
    "ALTER TABLE servers DROP COLUMN IF EXISTS front_ip;",
    "ALTER TABLE servers DROP COLUMN IF EXISTS front_domain;",
    "ALTER TABLE servers DROP COLUMN IF EXISTS front_ssh_port;",
    #   bek_host/bek_ssh_port — «БЕК» (egress через IPIP): бек НЕ отдельная серверная
    #   карточка, а ПОЛЯ на карточке exit-ноды. Интернет-трафик клиентов этой exit-ноды
    #   выходит через бек (IPIP+SNAT → назначение видит IP бека). Мастер SSH-ит на бек по
    #   bek_host:bek_ssh_port (тем же backend-ключом). Пусто → egress прямой. bek_up_at —
    #   когда туннель последний раз поднят (для UI). Привязка — кнопка «Привязать бек» в
    #   карточке / enroll-bek с ноды, гейт EGRESS_BACK_ENABLED. Бэкфилл из legacy back_server_id:
    #   если exit ссылался на бек-сервер — переносим его host/ssh_port в bek_host/bek_ssh_port.
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS bek_host VARCHAR(255) NOT NULL DEFAULT '';",
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS bek_ssh_port INTEGER;",
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS bek_up_at TIMESTAMPTZ;",
    # bek_name — ТЕХНИЧЕСКОЕ имя бека (hostname бека), показываем/правим в карточке exit
    # рядом с bek_host (ноя-2026). Пусто → в UI показываем bek_host.
    "ALTER TABLE servers ADD COLUMN IF NOT EXISTS bek_name VARCHAR(128);",
    # Бэкфилл идемпотентный: только если legacy-колонка back_server_id ещё существует
    # (на повторном прогоне миграции она уже дропнута — DO-гейт пропускает UPDATE).
    """DO $$
       BEGIN
         IF EXISTS (SELECT 1 FROM information_schema.columns
                     WHERE table_name='servers' AND column_name='back_server_id') THEN
           UPDATE servers e SET bek_host = COALESCE(b.host, ''), bek_ssh_port = b.ssh_port
             FROM servers b
            WHERE e.back_server_id = b.id AND e.bek_host = '' AND b.id IS NOT NULL;
         END IF;
       END $$;""",
    "ALTER TABLE servers DROP COLUMN IF EXISTS back_server_id;",
    # ── Флаги серверов (клиентские имена карточек, ноя-2026, stores/server_flags.py) ──
    # Управляемый на мастере список «флагов» (эмодзи+страна, напр. «🇳🇱 Нидерланды»):
    # при поднятии ноды скрипт показывает его номерами, выбранное → display_name карточки.
    """
    CREATE TABLE IF NOT EXISTS server_flags (
        id         SERIAL PRIMARY KEY,
        label      VARCHAR(128) NOT NULL,
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON server_flags TO siha_user;
            GRANT USAGE, SELECT ON SEQUENCE server_flags_id_seq TO siha_user;
        END IF;
    END$$;
    """,
    # devices: срок месячной подписки, докупленные ГБ, кол-во юзеров тарифа (тир N).
    #   auto_renew уже существует (фича автопродления) — переиспользуем, не дублируем.
    #   user_count = N (тир): лимит по xHWID, формула скорости, тарифная сетка.
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS data_quota_gb_bonus INTEGER NOT NULL DEFAULT 0;",
    #   Докупленные/бонусные ГБ — тоже дробные (суммирование welcome 0.5 + promo и
    #   докупка дробью). INTEGER → DOUBLE PRECISION, идемпотентно.
    "ALTER TABLE devices ALTER COLUMN data_quota_gb_bonus TYPE DOUBLE PRECISION;",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS user_count INTEGER NOT NULL DEFAULT 1;",
    # CDN-фронты: клиентские домены → провайдер/origin (мульти-провайдер).
    """
    CREATE TABLE IF NOT EXISTS cdn_fronts (
        id               SERIAL PRIMARY KEY,
        domain           VARCHAR(255) NOT NULL UNIQUE,
        provider         VARCHAR(32)  NOT NULL DEFAULT '',
        uplink_method    VARCHAR(8)   NOT NULL DEFAULT 'OPTIONS',
        origin_server_id INTEGER REFERENCES servers(id) ON DELETE SET NULL,
        enabled          BOOLEAN NOT NULL DEFAULT TRUE,
        sort_order       INTEGER NOT NULL DEFAULT 0,
        created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    #   params — механизм обхода per-front (JSON: path, uplink_method, xPadding*,
    #   sc*), редактируется в карточке CDN-фронта. Пусто/NULL → дефолты из
    #   core.config (SUB_CDN_*). Так смена механизма обхода — правка в UI, не код.
    "ALTER TABLE cdn_fronts ADD COLUMN IF NOT EXISTS params JSONB;",
    #   testing — фронт «в тесте»: НЕ идёт в АВТО-дубли/СВОБОДУ, а отдаётся
    #   отдельным контейнером «Тестирование» тем байпас-тарифам, где включён
    #   plans.cdn_testing. Проверка нового CDN на реальных устройствах без риска
    #   для боевого обхода. Снял галку → фронт вернулся в обычную ротацию.
    "ALTER TABLE cdn_fronts ADD COLUMN IF NOT EXISTS testing BOOLEAN NOT NULL DEFAULT FALSE;",
    #   template — имя CDN-шаблона (core/cdn_templates.json): пара-блоб механизма
    #   packet-up. Задан → client_stream шаблона отдаётся клиенту вербатим (единый
    #   источник нода+клиент). Пусто → дефолты SUB_CDN_* + params (как раньше).
    "ALTER TABLE cdn_fronts ADD COLUMN IF NOT EXISTS template VARCHAR(64) NOT NULL DEFAULT '';",
    #   test_path — ПЕР-ФРОНТ инбаунд origin (ПУТЬ), через который тоннелить ТЕСТ
    #   (фронт «в тесте»). Пусто → как раньше: СВОБОДА-вход origin. Задан → тест-
    #   контейнер идёт через КОНКРЕТНЫЙ инбаунд origin по этому пути (в т.ч.
    #   служебный/тестовый БЕЗ маркера `| #id`), а клиент довешивается на него при
    #   провижне — так можно обкатать CDN-фронт на существующем сервере, не поднимая
    #   отдельный. Невалидный путь (нет такого инбаунда) → fail-soft на СВОБОДА-вход.
    #   См. stores/bypass.testing_front_containers + xray_api.get_origin_exit_links.
    "ALTER TABLE cdn_fronts ADD COLUMN IF NOT EXISTS test_path VARCHAR(255) NOT NULL DEFAULT '';",
    #   test_uuid — ФИКСИРОВАННЫЙ UUID тест-клиента для фронта «в тесте». Задан →
    #   тест-контейнер в подписке использует ЕГО (а НЕ UUID устройства), и клиент на
    #   тест-инбаунд НЕ довешивается (extra_keep_paths для этого фронта не шлём) →
    #   на тест-инбаунде остаётся РОВНО ОДИН клиент (этот UUID), владелец добавляет
    #   его в панели вручную. Пусто → UUID устройства + довес на инбаунд (прежнее).
    "ALTER TABLE cdn_fronts ADD COLUMN IF NOT EXISTS test_uuid VARCHAR(36) NOT NULL DEFAULT '';",
    #   РОЛИ фронта (SUB_CDN_ROLES_ENABLED). role_bypass — фронт участвует в обходе
    #   (АВТО-дубли/СВОБОДА); деф. TRUE = прежнее поведение (все боевые фронты шли в
    #   обход). role_sub — фронт отдаётся как ХОСТ URL подписки (домен в /sub-ссылке
    #   вместо sihavpn.site; CDN фронтит origin→master, Часть 2). Фронт может иметь
    #   обе роли. testing ортогонален (тест-контейнеры, не в ротации ролей).
    "ALTER TABLE cdn_fronts ADD COLUMN IF NOT EXISTS role_bypass BOOLEAN NOT NULL DEFAULT TRUE;",
    "ALTER TABLE cdn_fronts ADD COLUMN IF NOT EXISTS role_sub    BOOLEAN NOT NULL DEFAULT FALSE;",
    #   devices.cdn_front_id — закреплённый round-robin фронт ОБХОДА (профиль клиента
    #   не прыгает между refresh'ами). FK — ПОСЛЕ создания cdn_fronts (порядок важен).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS cdn_front_id INTEGER REFERENCES cdn_fronts(id) ON DELETE SET NULL;",
    #   devices.sub_front_id — закреплённый round-robin фронт ПОДПИСКИ (role_sub):
    #   домен хоста URL /sub. Назначается при создании ключа и при «Обновить ключ»
    #   (ссылка всё равно меняется, QR перегенерируется). NULL → URL на мастере
    #   (sihavpn.site), прежнее поведение. См. Часть 2 (новый путь подписки).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS sub_front_id INTEGER REFERENCES cdn_fronts(id) ON DELETE SET NULL;",
    #   cdn_front_plans — пер-тарифная привязка role_sub-фронта (хост ссылки
    #   подписки): через какой CDN-фронт слать /sub-ссылку для тарифа. Как
    #   edge_domain_plans: фронт БЕЗ строк здесь доступен ВСЕМ тарифам, со строками —
    #   только перечисленным. Касается ТОЛЬКО роли role_sub (выбор хоста подписки);
    #   role_bypass (АВТО/СВОБОДА) этим не гейтится. См. stores/bypass.fronts_for_plan.
    """
    CREATE TABLE IF NOT EXISTS cdn_front_plans (
        front_id INTEGER NOT NULL REFERENCES cdn_fronts(id) ON DELETE CASCADE,
        plan_id  INTEGER NOT NULL REFERENCES plans(id)      ON DELETE CASCADE,
        PRIMARY KEY (front_id, plan_id)
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_cdn_front_plans_plan ON cdn_front_plans(plan_id);",
    #   transaction_items: детализация пауз/возобновлений (не только списаний).
    #   hours — за сколько часов остатка дня списано (pro-rata, возобновление);
    #   amount_num — сумма по конкретному устройству (₽, отрицательная = списание).
    "ALTER TABLE transaction_items ADD COLUMN IF NOT EXISTS hours INTEGER;",
    "ALTER TABLE transaction_items ADD COLUMN IF NOT EXISTS amount_num NUMERIC(10, 2);",
    #   devices.is_debug — «ничейный» debug-ключ, созданный из админки для
    #   проверки выдачи /sub по тарифу/приложению/ОС/UA. Провижен как обычное
    #   устройство (живые ссылки), но: НЕ биллится (billing/autodelete его
    #   пропускают), НЕ истекает, освобождён от IP-лимита в /sub. См.
    #   api/admin/debug_keys.py + device_service.add_device(is_debug=True).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS is_debug BOOLEAN NOT NULL DEFAULT FALSE;",
    #   devices.debug_config — пер-ключ ЭКСПЕРИМЕНТАЛЬНЫЙ конфиг debug-ключа
    #   (правится в Админке → Debug-ключи). Применяется ТОЛЬКО к этому ключу в /sub
    #   (обычных не касается; /sub для debug обходит кэш → видно мгновенно). Ключи:
    #   {"disable_geo_strip": bool, "container_override": {inbounds/log/policy}}.
    #   NULL = нет эксперимента. См. xray_json.sanitize_debug_config, api/admin/debug_keys.
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS debug_config JSONB;",
    #   devices.client_uuid — РАЗДЕЛЕНИЕ vless-id и URL (анти-ТСПУ, окт-2026,
    #   SHORT_UUID_MIGRATE_EXISTING). NULL = vless-id на нодах == device_id (легаси/новые
    #   короткие). Задан = короткий HEX12 vless-id на нодах ПОСЛЕ ленивой миграции
    #   существующего длинного device_id, при этом device_id/URL остаётся длинным (клиент не
    #   переимпортирует). Эффективный vless-id = COALESCE(client_uuid, id). «Обновить ключ»
    #   (update_device_key) сбрасывает client_uuid=NULL (device_id становится новым коротким
    #   vless-id). См. stores/short_uuid.py, device_service.migrate_node_uuid.
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS client_uuid VARCHAR(36);",
    #   devices.activated_at — ЛЕНИВАЯ АКТИВАЦИЯ подписки (эпик окт-2026):
    #   NULL = «ожидает активации» (создана и провижена на xray, но НЕ оплачена —
    #   списание отложено до ПЕРВОГО /sub), NOT NULL = активна (оплачена/запущена).
    #   DEFAULT NOW() (НЕ дропаем): (1) разово проставляет ВСЕМ существующим
    #   устройствам (уже активны); (2) любой INSERT БЕЗ явного activated_at (старый
    #   код в окно деплоя, ротация ключа update_device_key, add_debug_device) →
    #   NOW() = активна (нет дыры деплоя). PENDING создаёт ТОЛЬКО новый add_device
    #   при флаге ON — он пишет ЯВНЫЙ NULL ($10), а явный NULL перебивает DEFAULT.
    #   Идемпотентно (IF NOT EXISTS). Гейт поведения — DEFERRED_ACTIVATION_ENABLED
    #   (business_settings, дефолт False). См. stores/activation.py +
    #   device_service.activate_device + web /sub-хук.
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS activated_at TIMESTAMPTZ DEFAULT NOW();",
    "CREATE INDEX IF NOT EXISTS idx_devices_pending ON devices(id) WHERE activated_at IS NULL;",
    # Разрешённые hwid на одну обход-подписку (cap = devices.user_count).
    # Мульти-юзер лимит по xHWID (не по IP): расширение HWID-замка проекта 1→N.
    """
    CREATE TABLE IF NOT EXISTS device_hwids (
        device_id   VARCHAR(36) NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
        hwid        VARCHAR(64) NOT NULL,
        first_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (device_id, hwid)
    );
    """,
    # GRANT'ы для siha_user (если роль заведена) — по образцу блока выше.
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON cdn_fronts      TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON cdn_front_plans TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON device_hwids    TO siha_user;
            GRANT USAGE, SELECT ON SEQUENCE cdn_fronts_id_seq TO siha_user;
        END IF;
    END$$;
    """,
    # ── HWID slot-management (окт-2026): метаданные подключений + блок/кулдаун ──
    # device_hwids получает app/os/model/version/last_seen (раньше их не было — gate
    # писал только (device_id,hwid)). Нужно для ЛК-экрана «Подключённые приложения».
    "ALTER TABLE device_hwids ADD COLUMN IF NOT EXISTS app_name VARCHAR(50);",
    "ALTER TABLE device_hwids ADD COLUMN IF NOT EXISTS device_os VARCHAR(50);",
    "ALTER TABLE device_hwids ADD COLUMN IF NOT EXISTS device_model VARCHAR(128);",
    "ALTER TABLE device_hwids ADD COLUMN IF NOT EXISTS app_version VARCHAR(32);",
    "ALTER TABLE device_hwids ADD COLUMN IF NOT EXISTS os_version VARCHAR(32);",
    "ALTER TABLE device_hwids ADD COLUMN IF NOT EXISTS last_seen TIMESTAMPTZ;",
    # Подневные (одиночный hwid в devices.hwid) — версия приложения + версия ОС
    # + last_seen. os_version берётся из заголовка x-ver-os (окт-2026).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS app_version VARCHAR(32);",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS os_version VARCHAR(32);",
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS hwid_last_seen TIMESTAMPTZ;",
    # Пер-УСТРОЙСТВО блок HWID: «Удалить» (кулдаун blocked_until ~1ч — даём
    # привязать другое устройство, старое пока не вернётся) / «Заблокировать»
    # (permanent — навсегда). Блокирует ТОЛЬКО это устройство (НЕ глобально —
    # это не hwid_blacklist, который про чарджбэки).
    """
    CREATE TABLE IF NOT EXISTS device_hwid_blocks (
        device_id     VARCHAR(36) NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
        hwid          VARCHAR(64) NOT NULL,
        blocked_until TIMESTAMPTZ,
        permanent     BOOLEAN NOT NULL DEFAULT FALSE,
        reason        VARCHAR(16) NOT NULL DEFAULT 'manual',
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (device_id, hwid)
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_device_hwid_blocks_dev ON device_hwid_blocks(device_id);",
    # Снапшот метаданных подключения в момент блокировки — чтобы вкладка
    # «Блокировки» в ЛК показывала «app / модель / OS», а не голый hwid
    # (его юзеру не показываем, окт-2026).
    "ALTER TABLE device_hwid_blocks ADD COLUMN IF NOT EXISTS app_name VARCHAR(50);",
    "ALTER TABLE device_hwid_blocks ADD COLUMN IF NOT EXISTS device_os VARCHAR(50);",
    "ALTER TABLE device_hwid_blocks ADD COLUMN IF NOT EXISTS device_model VARCHAR(128);",
    "ALTER TABLE device_hwid_blocks ADD COLUMN IF NOT EXISTS app_version VARCHAR(32);",
    "ALTER TABLE device_hwid_blocks ADD COLUMN IF NOT EXISTS os_version VARCHAR(32);",
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON device_hwid_blocks TO siha_user;
        END IF;
    END$$;
    """,
    # ── П.6: In-app уведомления в ЛК ──
    # kind:
    #   'ad'       — реклама/промо, показываем всем активным юзерам, есть quota
    #                (max_views / max_unique_users) чтобы гасить дорогой промо.
    #   'info'     — сервисное («профилактика 03:00»), обычно без quota
    #                и с expires_at (после — не показываем).
    #   'personal' — адресное для одного юзера (target_user_id обязателен).
    # max_views — глобальный счётчик показов (просмотр = одна строка в
    #             notification_views); достигли лимита → не показываем.
    # max_unique_users — сколько разных user_id максимум должны увидеть.
    # target_user_id — обязателен для personal, NULL для ad/info.
    """
    CREATE TABLE IF NOT EXISTS notifications (
        id                BIGSERIAL PRIMARY KEY,
        kind              VARCHAR(16) NOT NULL CHECK (kind IN ('ad','info','personal')),
        title             VARCHAR(200) NOT NULL,
        body              TEXT NOT NULL DEFAULT '',
        target_user_id    BIGINT REFERENCES users(user_id) ON DELETE CASCADE,
        max_views         INTEGER,
        max_unique_users  INTEGER,
        expires_at        TIMESTAMP,
        is_active         BOOLEAN NOT NULL DEFAULT TRUE,
        created_at        TIMESTAMP NOT NULL DEFAULT NOW(),
        created_by        VARCHAR(64) NOT NULL DEFAULT 'admin',
        CHECK (kind <> 'personal' OR target_user_id IS NOT NULL)
    );
    """,
    # Показ юзеру. UNIQUE(notification_id, user_id) — второе открытие одним
    # юзером не должно инкрементить counter. Клик «Закрыть» пишет
    # dismissed_at — «пометил как прочитанное», больше не всплывает.
    """
    CREATE TABLE IF NOT EXISTS notification_views (
        notification_id  BIGINT NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
        user_id          BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        viewed_at        TIMESTAMP NOT NULL DEFAULT NOW(),
        dismissed_at     TIMESTAMP,
        PRIMARY KEY (notification_id, user_id)
    );
    """,
    # ── Беклог 8.2: Port Hopping для Hysteria (per-inbound) ──
    # port_hop_range = 'START-END' (напр. '20000-30000'), hop_interval = сек.
    # Применяются только к hysteria2-URI (mport / hop_interval).
    "ALTER TABLE inbound_host_overrides ADD COLUMN IF NOT EXISTS port_hop_range VARCHAR(32);",
    "ALTER TABLE inbound_host_overrides ADD COLUMN IF NOT EXISTS hop_interval INTEGER;",
    # ── Клиентская КОНФИГУРАЦИЯ подключения инбаунда (JSON-подписка) ──
    # client_stream_json — полный streamSettings-override клиентской конфигурации
    #   ТОЛЬКО этого инбаунда (NULL = нода-дефолт). Правится в админке (Inbounds →
    #   «Конфигурация подключения»), применяется в /sub ВЕРБАТИМ за флагом
    #   SUB_INBOUND_CLIENT_STREAM_ENABLED (идентичность ноды подставляется поверх).
    # client_template — ЛЕГАСИ (абстракция общих шаблонов убрана; колонку оставляем,
    #   set_client_stream всегда пишет NULL). Новые установки — колонка просто пустая.
    "ALTER TABLE inbound_host_overrides ADD COLUMN IF NOT EXISTS client_template VARCHAR(64);",
    "ALTER TABLE inbound_host_overrides ADD COLUMN IF NOT EXISTS client_stream_json TEXT;",
    # ── Правка подключения в ШАБЛОНЕ (по маркеру @tpl<id>) ──
    # connection_templates.client_stream_json — клиентская правка streamSettings ШАБЛОНА:
    #   источник истины для ВСЕХ инбаундов этого шаблона (резолв по @tpl, не по транспорту →
    #   нет двусмысленности при двух инбаундах одного транспорта). NULL/'' = нет правки.
    # inbound_host_overrides.client_stream_mode — пер-инбаунд режим наследования:
    #   'manual' (своя правка client_stream_json), 'template' (брать правку шаблона живьём),
    #   'default' (нода-дефолт, игнор шаблона), NULL = легаси (manual если client_stream_json
    #   задан, иначе наследуем шаблон при @tpl). Резолв — conn_templates.resolve_client_stream.
    "ALTER TABLE connection_templates ADD COLUMN IF NOT EXISTS client_stream_json TEXT;",
    "ALTER TABLE inbound_host_overrides ADD COLUMN IF NOT EXISTS client_stream_mode VARCHAR(16);",
    # ── Беклог 8.3: Smart Routing Phase 2 (rebalance + GC) ──
    # assigned_server_ids хранит текущий резолв Smart Routing для устройства.
    # Позволяет ночному rebalance-cron дёшево сравнить с новым резолвом
    # (без опроса xray) — если совпадает, ничего не трогаем; если нет,
    # считаем diff и по нему решаем какие серверы добавить/удалить.
    # NULL = устройство создано ДО 8.3, при первом rebalance backfill'ится.
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS assigned_server_ids INTEGER[];",
    # last_rebalanced_at — метка когда прошёл последний rebalance (авто/ручной).
    # NULL = ещё ни разу, идёт в очередь ночного cron'а как «стал плохо» приоритетным.
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS last_rebalanced_at TIMESTAMP;",
    # ── Беклог 8.3.3: Pull-based GC (Zero-Downtime rebalance) ──
    # synced_server_ids — «фактическое» состояние: на каких серверах клиент
    # реально живёт (по факту последнего pull подписки из VPN-приложения).
    # Обновляется в /sub/{device_id} когда клиент физически подтянул новый
    # список ссылок. Rebalance меняет ТОЛЬКО assigned_server_ids (целевое
    # состояние); удаление со старых серверов происходит отложенно в /sub,
    # когда мы уверены что VPN-клиент уже переключился на новые узлы.
    # Backfill: для существующих устройств synced := assigned (не рвём
    # текущее соединение при первом rebalance после деплоя 8.3.3).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS synced_server_ids INTEGER[];",
    "UPDATE devices SET synced_server_ids = assigned_server_ids "
    "WHERE synced_server_ids IS NULL AND assigned_server_ids IS NOT NULL;",
    # ── transaction_items ──
    # Разбивка суммы транзакции по устройствам (только для type='expense'
    # с title='Списание за день'). ЛК/бот разворачивают карточку списания,
    # показывая какие именно устройства участвовали и сколько с каждого.
    # Плоское `description` («12 устр., тариф 3037.31₽/день …») этого не
    # передавало. Пишется одним CTE в billing.py вместе с transactions.
    #
    # ON DELETE CASCADE: если транзакцию удалили (админ-force delete), items
    # уходят вместе — иначе orphan-строки будут висеть без родителя.
    # device_id NULL допускается для legacy случаев (устройство удалено уже
    # после списания). device_short/name/plan_name/price_per_day — денормализация:
    # если тариф позже переименовали или устройство удалено, historical view
    # остаётся стабильным.
    """
    CREATE TABLE IF NOT EXISTS transaction_items (
        id             SERIAL PRIMARY KEY,
        transaction_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
        device_id      VARCHAR(36),
        device_short   CHAR(4),
        device_name    VARCHAR(255),
        plan_id        INTEGER,
        plan_name      VARCHAR(100),
        price_per_day  DECIMAL(10, 2) NOT NULL,
        created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """,
    # Поддержка Ф3: страховка на случай таблицы, созданной промежуточной версией.
    "ALTER TABLE support_sessions ADD COLUMN IF NOT EXISTS last_dispatch_at TIMESTAMPTZ;",
    # Поддержка: анти-спам нуджей «вам ответили в поддержке» + «обращение закрыто».
    # client_last_read_at — когда клиент последний раз читал/открывал чат (web-история
    # или вовлечённость в бот поддержки) → сброс анти-спама. tg_nudge_at/web_nudge_at —
    # когда слали нудж в ВПН-бот / создавали колокольчик (один на период непрочитанного).
    # web_notif_id — id текущего колокольчика (гасим при чтении чата).
    "ALTER TABLE support_threads ADD COLUMN IF NOT EXISTS client_last_read_at TIMESTAMPTZ;",
    "ALTER TABLE support_threads ADD COLUMN IF NOT EXISTS tg_nudge_at TIMESTAMPTZ;",
    "ALTER TABLE support_threads ADD COLUMN IF NOT EXISTS web_nudge_at TIMESTAMPTZ;",
    "ALTER TABLE support_threads ADD COLUMN IF NOT EXISTS web_notif_id BIGINT;",
    # Поддержка: вложения (скриншоты/файлы) — TG file_id + тип (photo|video|document).
    "ALTER TABLE support_messages ADD COLUMN IF NOT EXISTS file_id VARCHAR(256);",
    "ALTER TABLE support_messages ADD COLUMN IF NOT EXISTS file_type VARCHAR(12);",
    # Веб-аплоад: оригинальное имя файла (для Content-Disposition/подписи) и размер.
    "ALTER TABLE support_messages ADD COLUMN IF NOT EXISTS file_name VARCHAR(256);",
    "ALTER TABLE support_messages ADD COLUMN IF NOT EXISTS file_size BIGINT;",
    # ── Реестр публичных доменов (эпик «разделение доменов/IP», окт-2026) ──
    # Домены, через которые клиент заходит к сервису: site (лендинг+веб-ЛК),
    # tg_app (ЛК как Telegram Mini App), sub (подписка /<SUB_PATH>/), cdn (обход).
    # Каждый домен указывает A-записями на НЕСКОЛЬКО целевых IP (ноды из админки +
    # мастер) → блок одного IP не роняет доступ (ноды проксируют на мастер, как
    # origin set-sub-proxy). A-записи: cloudflare → можно автоматизировать (CF API);
    # selectel → ВРУЧНУЮ (API нет, админка лишь показывает нужные). Серты ставятся
    # НА целевые серверы кнопкой (acme/LE) — отдельным live-infra шагом.
    # ⚠️ НЕ путать с domain_pool (внутренние per-inbound host-оверрайды) и cdn_fronts
    # (CDN-фронты обхода) — это РАЗНЫЕ сущности.
    """
    CREATE TABLE IF NOT EXISTS edge_domains (
        id           SERIAL PRIMARY KEY,
        name         VARCHAR(255) NOT NULL UNIQUE,
        purpose      VARCHAR(16)  NOT NULL DEFAULT 'sub'
                     CHECK (purpose IN ('site','tg_app','sub','cdn')),
        dns_provider VARCHAR(16)  NOT NULL DEFAULT 'manual'
                     CHECK (dns_provider IN ('selectel','cloudflare','manual')),
        proxied      BOOLEAN      NOT NULL DEFAULT FALSE,
        enabled      BOOLEAN      NOT NULL DEFAULT TRUE,
        notes        VARCHAR(255),
        created_at   TIMESTAMP    NOT NULL DEFAULT NOW()
    );
    """,
    # Целевые IP домена (= желаемые A-записи). server_id NULL → мастер; ip — текст
    # (IPv4/IPv6; нода может иметь несколько IP, храним явный выбранный).
    """
    CREATE TABLE IF NOT EXISTS edge_domain_targets (
        id         SERIAL PRIMARY KEY,
        domain_id  INTEGER NOT NULL REFERENCES edge_domains(id) ON DELETE CASCADE,
        server_id  INTEGER REFERENCES servers(id) ON DELETE CASCADE,
        ip         VARCHAR(45) NOT NULL,
        created_at TIMESTAMP   NOT NULL DEFAULT NOW(),
        UNIQUE (domain_id, ip)
    );
    """,
    # Пер-тарифные галочки (purpose sub/cdn): через какой домен слать ссылку
    # подписки для тарифа. НЕТ строк для домена → домен доступен ВСЕМ тарифам (дефолт).
    """
    CREATE TABLE IF NOT EXISTS edge_domain_plans (
        domain_id INTEGER NOT NULL REFERENCES edge_domains(id) ON DELETE CASCADE,
        plan_id   INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        PRIMARY KEY (domain_id, plan_id)
    );
    """,
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON edge_domains        TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON edge_domain_targets TO siha_user;
            GRANT SELECT, INSERT, UPDATE, DELETE ON edge_domain_plans   TO siha_user;
            GRANT USAGE, SELECT ON SEQUENCE edge_domains_id_seq        TO siha_user;
            GRANT USAGE, SELECT ON SEQUENCE edge_domain_targets_id_seq TO siha_user;
        END IF;
    END$$;
    """,
    # master_cert_dir: пер-домен путь каталога серта НА МАСТЕРЕ (certbot при
    # пересоздании даёт суффикс -0001 → дефолт /etc/letsencrypt/live/<domain> не
    # совпадает). Пусто → дефолт-шаблон EDGE_CERT_MASTER_TMPL. Читается при раздаче
    # серта на ноды (fullchain.pem + privkey.pem в этом каталоге).
    "ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS master_cert_dir VARCHAR(255);",
    # cname_target: опциональная цель CNAME (вместо A-записей) для CF-домена — напр.
    # cdn-домен, фронтящий внешний CDN (указывает на edge-хост провайдера). Задан →
    # CF-пуш ведёт ОДИН CNAME (A-записи несовместимы с CNAME на одном имени → сносятся).
    # Пусто → A-записи по целям (как раньше). Только для dns_provider='cloudflare'.
    "ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS cname_target VARCHAR(255);",
    # serve_lk: домен отдаётся для ССЫЛКИ ЛК в боте (кнопка «Личный кабинет»). Бот
    # round-robin'ит хост ссылки по доменам с этим флагом (гейт LK_EDGE_DOMAINS_ENABLED),
    # иначе CABINET_BASE_URL. Флаг ТАКЖЕ велит edge-блоку/master-блоку домена проксировать
    # маршруты ЛК (/cabinet,/auth/,/api/) ПОВЕРХ его назначения — у sub-домена добавляет
    # кабинет к пути подписки, НЕ открывая лендинг/админку. site/tg_app уже проксируют '/'.
    "ALTER TABLE edge_domains ADD COLUMN IF NOT EXISTS serve_lk BOOLEAN DEFAULT FALSE;",
    # devices.sub_edge_domain_id — закреплённый round-robin edge-домен ПОДПИСКИ
    # (purpose=sub) для устройства: тариф с ≥2 sub-доменами раздаёт ссылку /sub по
    # ним round-robin (sticky по клиенту; «Обновить ключ» сбрасывает в NULL). Имеет
    # приоритет над cdn_fronts.role_sub; нет sub-доменов тарифа → легаси. FK на
    # edge_domains (ON DELETE SET NULL → при удалении домена устройство переназначится).
    # ⚠️ после CREATE TABLE edge_domains (иначе FK не создастся).
    "ALTER TABLE devices ADD COLUMN IF NOT EXISTS sub_edge_domain_id INTEGER "
    "REFERENCES edge_domains(id) ON DELETE SET NULL;",
    # ── Токены заведения нод (2.2): пер-токен метка + тумблер «ставить backend SSH-ключ».
    # Сами токены = каталоги раздачи /var/www/appaz-deploy/<TOKEN>/ на мастере; здесь
    # ТОЛЬКО метаданные (label + enroll_ssh), чтобы админка показывала и публиковала их.
    # Секреты (CF/TG/pubkey) тут НЕ храним — они в /etc/appaz/node-deploy-secrets.env.
    """
    CREATE TABLE IF NOT EXISTS node_tokens (
        token      VARCHAR(64) PRIMARY KEY,
        label      VARCHAR(100),
        enroll_ssh BOOLEAN   NOT NULL DEFAULT TRUE,
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    );
    """,
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON node_tokens TO siha_user;
        END IF;
    END$$;
    """,
    # ── Пароль на токен заведения ноды (ноя-2026). password_hash — bcrypt (NULL = без
    # пароля); password_set_at — когда активирован. Когда задан, поднятие ноды требует
    # пароль: bootstrap спрашивает → мастер верифицирует → выдаёт тикет → enroll требует
    # тикет (stores/node_token_auth). Установка/сброс/снятие — через email-подтверждение
    # (таблица ниже).
    "ALTER TABLE node_tokens ADD COLUMN IF NOT EXISTS password_hash   TEXT;",
    "ALTER TABLE node_tokens ADD COLUMN IF NOT EXISTS password_set_at TIMESTAMPTZ;",
    # ── Пер-токен BASE_URL раздачи (ноя-2026). Полная база раздачи для ЭТОГО токена
    # (напр. https://hrump.cfd/appaz-deploy) вместо глобального APPAZ_PUBLISH_BASE_URL.
    # Зачем: бек с заблокированным IP не достучится до мастера напрямую — для его токена
    # ставим deploy-домен (A-записи = IP зарубежных нод, проксируют на мастер), и команда
    # ноды + нода→мастер API идут через него. Пусто/NULL → глобальный APPAZ_PUBLISH_BASE_URL
    # и EDGE_MASTER_ADDR (обратная совместимость). MASTER_API_HOST выводится из host этой базы.
    "ALTER TABLE node_tokens ADD COLUMN IF NOT EXISTS base_url TEXT;",
    # Одноразовые email-ссылки подтверждения (set/reset/remove пароля токена). id — секрет
    # ссылки (капабилити); new_hash — заранее посчитанный bcrypt нового пароля (NULL у
    # remove); активируется кликом (used_at), TTL по expires_at.
    """
    CREATE TABLE IF NOT EXISTS node_token_pw_confirms (
        id          TEXT PRIMARY KEY,
        token       VARCHAR(64) NOT NULL,
        kind        VARCHAR(16) NOT NULL,
        new_hash    TEXT,
        expires_at  TIMESTAMPTZ NOT NULL,
        used_at     TIMESTAMPTZ,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_nt_pw_confirms_expires "
    "ON node_token_pw_confirms(expires_at);",
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON node_token_pw_confirms TO siha_user;
        END IF;
    END$$;
    """,
    # ── Реестр публичных IP мастера с флагами (ноя-2026, stores/master_ips.py) ──
    # Несколько IPv4 у мастера (старый заблокирован → докупили новый). inbound —
    # гейт для авто-A-записей (не для файрвола), outbound — выход в интернет,
    # routing — на будущее (пер-IP маршрутизация).
    """
    CREATE TABLE IF NOT EXISTS master_ips (
        ip         VARCHAR(45) PRIMARY KEY,
        inbound    BOOLEAN   NOT NULL DEFAULT TRUE,
        outbound   BOOLEAN   NOT NULL DEFAULT TRUE,
        routing    JSONB     NOT NULL DEFAULT '{}'::jsonb,
        note       VARCHAR(200) NOT NULL DEFAULT '',
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    );
    """,
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON master_ips TO siha_user;
        END IF;
    END$$;
    """,
]

INDEXES = [
    # ── Поддержка (Фаза 1) ──
    # Поиск треда по топику форума (ответ владельца) и по клиенту (входящее).
    # Частичные UNIQUE = «один ОТКРЫТЫЙ тред на человека» (tg/user/web), NULL'ы
    # не конфликтуют. uq_open_user форсит слияние веб+TG в один тред (Ф2).
    "CREATE INDEX IF NOT EXISTS idx_support_threads_forum ON support_threads(forum_chat_id, forum_thread_id);",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_support_threads_open_tg ON support_threads(tg_user_id) WHERE status = 'open' AND tg_user_id IS NOT NULL;",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_support_threads_open_user ON support_threads(user_id) WHERE status = 'open' AND user_id IS NOT NULL;",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_support_threads_open_web ON support_threads(web_session) WHERE status = 'open' AND web_session IS NOT NULL;",
    # Ф2: история сообщений треда (веб-виджет: порядок по id внутри треда).
    "CREATE INDEX IF NOT EXISTS idx_support_messages_thread ON support_messages(thread_id, id);",
    # Ф3: сессии — активная сессия треда, очередь unassigned, слоты оператора.
    "CREATE INDEX IF NOT EXISTS idx_support_sessions_thread ON support_sessions(thread_id, id);",
    "CREATE INDEX IF NOT EXISTS idx_support_sessions_status ON support_sessions(status);",
    "CREATE INDEX IF NOT EXISTS idx_support_sessions_operator ON support_sessions(operator_id) WHERE status = 'assigned';",
    "CREATE INDEX IF NOT EXISTS idx_support_sessions_optopic ON support_sessions(operator_topic_id) WHERE operator_topic_id IS NOT NULL;",
    "CREATE INDEX IF NOT EXISTS idx_support_operators_active ON support_operators(active) WHERE active = TRUE;",
    "CREATE INDEX IF NOT EXISTS idx_users_magic_token ON users(magic_token);",
    "CREATE INDEX IF NOT EXISTS idx_users_is_deleted ON users(is_deleted) WHERE is_deleted = FALSE;",
    "CREATE INDEX IF NOT EXISTS idx_users_is_inactive ON users(is_inactive) WHERE is_inactive = TRUE;",
    "CREATE INDEX IF NOT EXISTS idx_devices_user_id ON devices(user_id);",
    "CREATE INDEX IF NOT EXISTS idx_transactions_user_id ON transactions(user_id);",
    "CREATE INDEX IF NOT EXISTS idx_transactions_type_created ON transactions(type, created_at);",
    # История в ЛК/админе: WHERE user_id=X ORDER BY created_at DESC LIMIT N.
    # Без композитного индекса Postgres по idx_transactions_user_id читает
    # все строки юзера и сортирует в памяти — за годы истории и активного
    # юзера с 100k транзакций это заметный tail latency. С этим индексом
    # LIMIT берётся из начала индекса без сортировки.
    "CREATE INDEX IF NOT EXISTS idx_transactions_user_created ON transactions(user_id, created_at DESC);",
    # Фильтры «Пополнения / Списания / Действия» в модалках истории:
    # WHERE user_id=X AND type=Y ORDER BY created_at DESC. Композитный
    # (user_id, type, created_at) покрывает и WHERE, и ORDER BY.
    "CREATE INDEX IF NOT EXISTS idx_transactions_user_type_created ON transactions(user_id, type, created_at DESC);",
    # Sprint 3.D: ускоряет REFRESH user_topup_stats (gaps-and-islands по income-датам).
    "CREATE INDEX IF NOT EXISTS idx_transactions_income_user_date ON transactions(user_id, (created_at::date)) WHERE type = 'income';",
    # Sprint 2.D: для финансовой отчётности по amount_num
    "CREATE INDEX IF NOT EXISTS idx_transactions_user_amount ON transactions(user_id, amount_num) WHERE amount_num IS NOT NULL;",
    # Блок D: детали списания разворачиваются по transaction_id при клике.
    "CREATE INDEX IF NOT EXISTS idx_transaction_items_txn ON transaction_items(transaction_id);",
    "CREATE INDEX IF NOT EXISTS idx_servers_sort ON servers(sort_order, id);",
    "CREATE INDEX IF NOT EXISTS idx_domain_pool_sort ON domain_pool(sort_order, id);",
    "CREATE INDEX IF NOT EXISTS idx_overrides_server ON inbound_host_overrides(server_id);",
    "CREATE INDEX IF NOT EXISTS idx_routing_rules_active ON routing_rules(kind, is_active);",
    "CREATE INDEX IF NOT EXISTS idx_device_ip_log_device ON device_ip_log(device_id);",
    # Телеметрия: лента админки читает ORDER BY created_at DESC; drill-down по
    # конкретному sub_id (какой токен как часто дёргают, с каких IP/UA).
    "CREATE INDEX IF NOT EXISTS idx_sub_telemetry_created ON subscription_telemetry(created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_sub_telemetry_sub_id ON subscription_telemetry(sub_id, created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_bot_buttons_menu ON bot_buttons(menu, row, position);",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_ts ON audit_log(ts DESC);",
    "CREATE INDEX IF NOT EXISTS idx_audit_log_action ON audit_log(action, ts DESC);",
    # Sprint 4.A: воркер сначала ищет ready-to-run задачи (scheduled_at <= NOW()
    # AND NOT dead) — partial index покрывает ровно эти строки.
    "CREATE INDEX IF NOT EXISTS idx_xray_pending_ready ON xray_pending_ops(scheduled_at) WHERE dead = FALSE;",
    "CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(user_id);",
    "CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status);",
    "CREATE INDEX IF NOT EXISTS idx_payments_created ON payments(created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_traffic_device_time ON device_traffic_snapshots(device_id, captured_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_traffic_server_time ON device_traffic_snapshots(server_id, captured_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_traffic_user_time ON device_traffic_snapshots(user_id, captured_at DESC);",
    # ── Блок C: индексы новых таблиц ──
    "CREATE INDEX IF NOT EXISTS idx_tariff_access_user ON tariff_access(user_id);",
    "CREATE INDEX IF NOT EXISTS idx_tariff_access_plan ON tariff_access(plan_id);",
    "CREATE INDEX IF NOT EXISTS idx_devices_history_user ON devices_history(user_id);",
    "CREATE INDEX IF NOT EXISTS idx_devices_history_deleted_at ON devices_history(deleted_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_users_login ON users(login) WHERE login IS NOT NULL;",
    # ── П.6: индексы под inbox-запрос ──
    # Inbox читает WHERE is_active AND (expires_at IS NULL OR expires_at > NOW())
    # ORDER BY created_at DESC — partial index на активные + не-истёкшие.
    "CREATE INDEX IF NOT EXISTS idx_notifications_active_created ON notifications(created_at DESC) WHERE is_active = TRUE;",
    # Personal-уведомления фильтруются по target_user_id — отдельный индекс.
    "CREATE INDEX IF NOT EXISTS idx_notifications_target_user ON notifications(target_user_id) WHERE target_user_id IS NOT NULL;",
    # notification_views ищется двумя путями: по user_id (сколько прочитал),
    # по notification_id (для stats: COUNT(*) и COUNT(DISTINCT user_id)).
    "CREATE INDEX IF NOT EXISTS idx_notif_views_user ON notification_views(user_id);",
    "ALTER TABLE device_traffic_snapshots ADD COLUMN IF NOT EXISTS user_id BIGINT REFERENCES users(user_id) ON DELETE CASCADE;",
    # Бэкфилл user_id из текущих devices — только для строк где ещё NULL.
    """
    UPDATE device_traffic_snapshots s
       SET user_id = d.user_id
      FROM devices d
     WHERE d.id = s.device_id AND s.user_id IS NULL;
    """,
    # FK на device_id — нужен ON UPDATE CASCADE для update_device_key.
    """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname = 'device_traffic_snapshots_device_id_fkey'
                     AND confupdtype != 'c') THEN
            ALTER TABLE device_traffic_snapshots
                DROP CONSTRAINT device_traffic_snapshots_device_id_fkey;
            ALTER TABLE device_traffic_snapshots
                ADD CONSTRAINT device_traffic_snapshots_device_id_fkey
                FOREIGN KEY (device_id) REFERENCES devices(id)
                ON DELETE CASCADE ON UPDATE CASCADE;
        END IF;
    END
    $$;
    """,
    # ── П.13: индексы под hot-path'ы промокодов ──
    # Кулдаун-запрос активации: WHERE user_id=$1 AND activated_at > NOW()-6h.
    # Обычный composite index с DESC поддержит SELECT ... ORDER BY activated_at
    # DESC LIMIT 1 (последняя активация юзера).
    "CREATE INDEX IF NOT EXISTS idx_promo_activations_user_time ON user_promo_activations(user_id, activated_at DESC);",
    # Cleanup-запрос: WHERE expires_at IS NOT NULL AND expires_at < NOW().
    # Partial на expires_at IS NOT NULL — не тащим в индекс безлимитные коды.
    "CREATE INDEX IF NOT EXISTS idx_promo_expires ON promo_codes(expires_at) WHERE expires_at IS NOT NULL;",
    # ── Реестр публичных доменов (эпик разделения доменов/IP) ──
    "CREATE INDEX IF NOT EXISTS idx_edge_domain_targets_domain ON edge_domain_targets(domain_id);",
    "CREATE INDEX IF NOT EXISTS idx_edge_domain_plans_plan ON edge_domain_plans(plan_id);",
]


# ──────────── Sprint 3.D: materialized view для админ-списка пользователей ────────────
# Тяжёлый агрегат (count/sum доходов + gaps-and-islands по streak + devices×plans)
# раньше пересчитывался на каждый запрос /admin/api/users. Теперь — раз в час
# через arq cron (refresh_user_topup_stats). UNIQUE INDEX обязателен для
# REFRESH MATERIALIZED VIEW CONCURRENTLY.
MVIEWS = [
    """
    CREATE MATERIALIZED VIEW IF NOT EXISTS user_topup_stats AS
    WITH inc AS (
        SELECT user_id,
               COUNT(*) AS topup_count,
               COALESCE(SUM(NULLIF(regexp_replace(amount, '[^0-9.]', '', 'g'), '')::numeric), 0) AS topup_total
        FROM transactions WHERE type = 'income' GROUP BY user_id
    ),
    days AS (
        SELECT DISTINCT user_id, created_at::date AS d FROM transactions WHERE type = 'income'
    ),
    islands AS (
        SELECT user_id, d - (ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY d))::int AS grp
        FROM days
    ),
    streak AS (
        SELECT user_id, MAX(c) AS topup_streak
        FROM (SELECT user_id, grp, COUNT(*) AS c FROM islands GROUP BY user_id, grp) s
        GROUP BY user_id
    ),
    dev AS (
        SELECT d.user_id,
               COUNT(*) AS device_count,
               COALESCE(SUM(p.price_per_day), 0) AS daily_cost
        FROM devices d
        LEFT JOIN plans p ON p.id = d.plan_id
        GROUP BY d.user_id
    )
    SELECT u.user_id,
           COALESCE(inc.topup_count, 0)         AS topup_count,
           COALESCE(inc.topup_total, 0)::float8 AS topup_total,
           COALESCE(streak.topup_streak, 0)     AS topup_streak,
           COALESCE(dev.device_count, 0)        AS device_count,
           COALESCE(dev.daily_cost, 0)::float8  AS daily_cost
    FROM users u
    LEFT JOIN inc    ON inc.user_id    = u.user_id
    LEFT JOIN streak ON streak.user_id = u.user_id
    LEFT JOIN dev    ON dev.user_id    = u.user_id;
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_topup_stats_user_id ON user_topup_stats(user_id);",
    # ── Блок C.2: суммарный трафик по юзеру ──
    # Используется в админ-вкладке «Пользователи» (колонка «Трафик» + сортировка).
    # REFRESH MATERIALIZED VIEW CONCURRENTLY запускается из workers/cleanup.py
    # раз в сутки (в 04:05 МСК). Свежий снапшот трафика приезжает раз в 2ч
    # через collect_traffic, но пересчёт суммы делаем не на каждом снапшоте
    # (тяжёлый full-scan) — раз в сутки достаточно для админской колонки.
    #
    # Retention 60 дней: `workers/cleanup.py` перед DELETE старых snapshot'ов
    # агрегирует их дельты в devices.lifetime_traffic_up/down_bytes. Тогда
    # MV читает СУММУ из двух источников:
    #   • свежие snapshots (последние 60 дней) — точная детализация
    #   • lifetime bytes в devices — архив всего что было удалено
    # Юзер продолжает видеть корректную «всего X ГБ» даже после cleanup'а.
    #
    # DO block: пересоздаём MV если старое определение не содержит
    # `lifetime_traffic` (было только SUM(delta) без архива). Идемпотентно:
    # уже мигрированный MV пропустится. `WITH NO DATA` — MV создаётся
    # пустым, REFRESH заполнит (миллионы строк — секунды после retention).
    """
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_matviews
             WHERE matviewname = 'user_traffic_total'
               AND definition ILIKE '%lifetime_traffic%'
        ) THEN
            DROP MATERIALIZED VIEW IF EXISTS user_traffic_total CASCADE;
            CREATE MATERIALIZED VIEW user_traffic_total AS
            WITH recent AS (
                SELECT user_id,
                       COALESCE(SUM(delta_up_bytes), 0)::bigint   AS up,
                       COALESCE(SUM(delta_down_bytes), 0)::bigint AS down,
                       MAX(captured_at)                           AS last_captured_at
                  FROM device_traffic_snapshots
                 WHERE user_id IS NOT NULL
                 GROUP BY user_id
            ),
            archived AS (
                SELECT user_id,
                       COALESCE(SUM(lifetime_traffic_up_bytes), 0)::bigint   AS up,
                       COALESCE(SUM(lifetime_traffic_down_bytes), 0)::bigint AS down
                  FROM devices
                 WHERE user_id IS NOT NULL
                 GROUP BY user_id
            ),
            merged AS (
                SELECT user_id, up, down, last_captured_at FROM recent
                UNION ALL
                SELECT user_id, up, down, NULL::timestamp FROM archived
            )
            SELECT user_id,
                   COALESCE(SUM(up), 0)::bigint         AS up_bytes,
                   COALESCE(SUM(down), 0)::bigint       AS down_bytes,
                   COALESCE(SUM(up + down), 0)::bigint  AS total_bytes,
                   MAX(last_captured_at)                AS last_captured_at
              FROM merged
             GROUP BY user_id
            WITH NO DATA;
            CREATE UNIQUE INDEX idx_user_traffic_total_user_id
                ON user_traffic_total(user_id);
            REFRESH MATERIALIZED VIEW user_traffic_total;
        END IF;
    END $$;
    """,
]


async def _create_schema(conn) -> None:
    for stmt in SCHEMA:
        await conn.execute(stmt)
    for stmt in ALTERS:
        await conn.execute(stmt)
    for stmt in INDEXES:
        await conn.execute(stmt)
    for stmt in MVIEWS:
        await conn.execute(stmt)
    log.info("Схема, индексы и mviews созданы")


async def _seed_plans(conn) -> None:
    """Первичный бутстрап тарифа Standard ТОЛЬКО когда тарифов нет вообще + привязка
    устройств с plan_id=NULL к существующему тарифу. Идемпотентно.

    ВАЖНО: раньше здесь был `INSERT ... ON CONFLICT (name) DO UPDATE RETURNING id`,
    который выполнялся на КАЖДОМ прогоне миграции. Два побочных эффекта:
      • PostgreSQL инкрементит SERIAL-последовательность ДО проверки конфликта →
        `plans_id_seq` рос на +1 за каждый запуск sihamigrate (отсюда id тарифов
        за 70 при 5 реальных тарифах);
      • при переименовании сид-тарифа (Standard → «стандарт») следующий прогон не
        находил 'Standard' и СОЗДАВАЛ пустой тариф заново (фантомный STANDARD).
    Теперь вставляем ТОЛЬКО если тарифов нет; на проде с ≥1 тарифом — ничего не
    вставляем (последовательность не трогаем, фантом не создаём)."""
    target_id = await conn.fetchval(
        "SELECT id FROM plans ORDER BY is_active DESC, sort_order ASC, id ASC LIMIT 1")
    if target_id is None:
        target_id = await conn.fetchval(
            """INSERT INTO plans (name, price_per_day, description, is_active, sort_order)
               VALUES ('Standard', $1, 'Стандартный тариф — день одного устройства', TRUE, 0)
               RETURNING id""",
            config.PRICE_PER_DEVICE,
        )
    result = await conn.execute(
        """UPDATE devices
              SET plan_id = $1,
                  plan_changed_at = COALESCE(plan_changed_at, created_at)
            WHERE plan_id IS NULL""",
        target_id,
    )
    moved = int(result.split()[-1]) if result and result.startswith("UPDATE") else 0
    log.info("Тарифы: базовый тариф id=%s, привязано устройств: %s", target_id, moved)


async def _seed_servers(conn) -> None:
    count = await conn.fetchval("SELECT COUNT(*) FROM servers")
    if count or not config.SERVERS:
        log.info("Серверы: пропуск (в БД %s, в .env %s)", count, len(config.SERVERS))
        return
    log.info("Переношу %s сервер(ов) из .env в БД", len(config.SERVERS))
    # Sprint 1.B: пароль шифруем перед INSERT'ом — на pass-through (key не задан)
    # crypto.encrypt() вернёт plain, поведение не изменится.
    from core import crypto

    for i, s in enumerate(config.SERVERS):
        await conn.execute(
            """INSERT INTO servers (name, scheme, host, port, base_path, login, password, is_active, sort_order)
               VALUES ($1,$2,$3,$4,$5,$6,$7,TRUE,$8)""",
            s["name"], s["scheme"], s["host"], s["port"],
            s["base_path"], s["login"], crypto.encrypt(s["password"]), i,
        )


async def _seed_domain_pool(conn) -> None:
    """Однократная миграция: переносим записи из старой bypass_ips в новую
    domain_pool, если последняя ещё пустая. Чтобы админ не терял свои домены."""
    count = await conn.fetchval("SELECT COUNT(*) FROM domain_pool")
    if count:
        log.info("domain_pool: пропуск (в БД %s записей)", count)
        return
    legacy = await conn.fetch(
        "SELECT value, label, is_active, sort_order FROM bypass_ips ORDER BY sort_order, id"
    )
    if not legacy:
        log.info("domain_pool: исходных bypass_ips нет, начинаем с пустой таблицы")
        return
    log.info("Переношу %s запис(ей) из bypass_ips в domain_pool", len(legacy))
    for r in legacy:
        await conn.execute(
            """INSERT INTO domain_pool (host, port, label, is_active, sort_order)
               VALUES ($1, NULL, $2, $3, $4)""",
            r["value"], r["label"] or "", r["is_active"], r["sort_order"],
        )


async def _seed_bot_content(conn) -> None:
    for key, d in bc.DEFAULT_MESSAGES.items():
        await conn.execute(
            """INSERT INTO bot_messages (key, title, text, placeholders) VALUES ($1,$2,$3,$4)
               ON CONFLICT (key) DO NOTHING""",
            key, d["title"], d["text"], d["placeholders"],
        )
    log.info("Сообщения бота: загружено %s ключ(ей)", len(bc.DEFAULT_MESSAGES))

    # One-shot (дек-2026): «Инструкция» стала ПОШАГОВЫМ мастером (устройство →
    # приложение → шаг 1/2/3), поэтому первые два экрана получили новые тексты.
    # Перезаписываем ТОЛЬКО если в БД лежит прежний дефолт (правки владельца
    # через админку не трогаем). Новые ключи `instruction_step1..3` /
    # `instruction_no_sub` приедут обычным сеялочным INSERT выше.
    _OLD_INSTRUCTION = {
        "instruction": (
            "📖 <b>Как подключиться</b>\n\n"
            "1. Установите приложение — выберите его ниже и нажмите «Скачать».\n"
            "2. В боте: «📱 Подписки» → нужная подписка → «📲 Подключить».\n"
            "3. Нажмите «➕ Добавить в …» — подписка добавится сама "
            "(или отсканируйте QR-код).\n"
            "4. В приложении включите подключение и выберите страну.\n\n"
            "Что-то не работает? Обновите подписку в приложении и "
            "подключитесь снова.\n\n"
            "👇 Выберите приложение, чтобы скачать его и посмотреть шаги:"
        ),
        "instruction_app": (
            "📱 <b>{app}</b>\n\n"
            "1. Скачайте приложение кнопкой ниже и установите.\n"
            "2. Вернитесь в бот: «📱 Подписки» → нужная подписка → "
            "«📲 Подключить» → «➕ Добавить в {app}».\n"
            "3. В приложении включите подключение и выберите страну.\n\n"
            "Подписки ещё нет? Оформите её в разделе «📱 Подписки»."
        ),
    }
    # One-shot (дек-2026): кнопку «➕ Добавить» на шаге 2 владелец убрал —
    # остаётся только копирование ссылки, поэтому прежний текст шага не
    # соответствует экрану. Перезаписываем, только если он не правился.
    _OLD_INSTRUCTION["instruction_step2"] = (
        "🔗 <b>Шаг 2. Добавьте подписку</b>\n\n"
        "Под сообщением — ваши подписки.\n"
        "«➕ Добавить» — подписка уедет в <b>{app}</b> сама.\n"
        "«📋» — ссылка скопируется, в приложении нажмите «Вставить»."
    )
    for _key, _old in _OLD_INSTRUCTION.items():
        _res = await conn.execute(
            """UPDATE bot_messages
                  SET text = $1, title = $2, placeholders = $3
                WHERE key = $4 AND text = $5""",
            bc.DEFAULT_MESSAGES[_key]["text"],
            bc.DEFAULT_MESSAGES[_key]["title"],
            bc.DEFAULT_MESSAGES[_key]["placeholders"],
            _key, _old,
        )
        if _res and _res.startswith("UPDATE 1"):
            log.info("%s: обновлён на новый дефолт (мастер инструкции)", _key)

    # One-shot апгрейд: обновляем `welcome` только если текст всё ещё
    # старый дефолтный (не редактировался админом через UI). После
    # первого миграционного запуска условие перестанет срабатывать.
    # Это позволяет выкатить новый приветственный стиль без затирания
    # правок админа.
    _OLD_WELCOME_TEXT = (
        "Добро пожаловать в <b>SihaVPN</b>, {full_name}!\n\n"
        "🚀 Высокая скорость без ограничений\n"
        "🔓 Полный доступ ко всем сайтам\n\n"
        "🎁 <b>Получи бонусное пополнение счёта:</b>\n"
        "▫️ <b>{bonus_subscribe} бонусных рублей</b> — подпишись на наш канал\n"
        "📣 Канал: <a href='{channel_url}'>SihaVPN_news</a>\n\n"
        "👇 Выбери действие в меню ниже:"
    )
    upd = await conn.execute(
        """UPDATE bot_messages
              SET text = $1, placeholders = $2
            WHERE key = 'welcome' AND text = $3""",
        bc.DEFAULT_MESSAGES["welcome"]["text"],
        bc.DEFAULT_MESSAGES["welcome"]["placeholders"],
        _OLD_WELCOME_TEXT,
    )
    if upd and upd.startswith("UPDATE 1"):
        log.info("welcome: обновлён на новый дефолт (не был отредактирован)")

    # One-shot: если админ отредактировал welcome через UI и в тексте нет
    # канонического «универсального приветствия» (обязательного по CLAUDE.md),
    # дописываем его СВЕРХУ, сохраняя кастомный текст админа. Идемпотентно: как
    # только «Ассаламу» появилось в тексте — условие больше не срабатывает.
    # Формулировка — «универсальная» (…мир вашему дому и добра!), а не welcome-
    # специфичная (…добро пожаловать…): тело админа уже содержит своё «Добро
    # пожаловать», второй раз не дублируем.
    _WELCOME_UNIVERSAL_GREETING = (
        "Ассаламу 1алайкум — если это приветствие вам близко. "
        "И в любом случае — мир вашему дому и добра! 🛡️"
    )
    grt = await conn.execute(
        """UPDATE bot_messages
              SET text = $1 || E'\n\n' || text
            WHERE key = 'welcome'
              AND position('Ассаламу' in text) = 0""",
        _WELCOME_UNIVERSAL_GREETING,
    )
    if grt and grt.startswith("UPDATE 1"):
        log.info("welcome: дописано универсальное приветствие сверху")

    # One-shot: убираем «sihavpn.site»-вставки из nudge-TG-текстов (в
    # уведомлениях теперь inline-кнопки, плюс меню-кнопки «Сайт»/«ЛК» — ссылка
    # в теле бесполезна). Сбрасываем на новый дефолт ТОЛЬКО если в БД ещё старый
    # текст со ссылкой (админские правки через UI не трогаем). Новый текст —
    # из bc.DEFAULT_MESSAGES (уже без ссылки).
    _OLD_NUDGE_TG = {
        "nudge_has_balance_tg": (
            "👋 <b>Так и не попробовал SihaVPN?</b>\n\n"
            "На балансе <b>{balance}₽</b> — этого хватит на {days} дней "
            "работы самого дешёвого тарифа ({min_price}₽/день).\n\n"
            "Добавь первое устройство одной кнопкой в боте или в личном "
            "кабинете — займёт минуту.\n\n"
            "🛡 <a href=\"{cabinet_url}\">sihavpn.site</a>"
        ),
        "nudge_no_balance_tg": (
            "🎁 <b>Хочешь попробовать SihaVPN бесплатно?</b>\n\n"
            "Позови друга по своей реферальной ссылке. За его первое "
            "пополнение тебе начислится бонус <b>{ref_bonus}₽</b>, "
            "плюс {ref_percent}% с каждого его пополнения — навсегда.\n\n"
            "Или пополни баланс на любую сумму:\n"
            "🛡 <a href=\"{cabinet_url}\">sihavpn.site</a>"
        ),
        "nudge_stopped_tg": (
            "💤 <b>Подписка на паузе</b>\n\n"
            "Твои {n_devices} устройств ждут пополнения — стоимость "
            "<b>{daily_cost}₽/день</b>.\n\n"
            "Пополни на <a href=\"{cabinet_url}\">sihavpn.site</a> "
            "и подключение восстановится автоматически — ключ "
            "переустанавливать не нужно."
        ),
    }
    for _k, _old in _OLD_NUDGE_TG.items():
        _new = bc.DEFAULT_MESSAGES[_k]
        _u = await conn.execute(
            """UPDATE bot_messages SET text = $1, placeholders = $2
                WHERE key = $3 AND text = $4""",
            _new["text"], _new["placeholders"], _k, _old,
        )
        if _u and _u.startswith("UPDATE 1"):
            log.info("bot_messages: %s — убрана ссылка sihavpn.site", _k)

    # Кнопки: добавляем только те (menu, action), которых ещё нет в БД.
    # Уже существующие (в т.ч. отредактированные через админку) не трогаем.
    existing = await conn.fetch("SELECT menu, action FROM bot_buttons")
    existing_set = {(r["menu"], r["action"]) for r in existing}
    added = 0
    for menu, action, text, row, pos in bc.DEFAULT_BUTTONS:
        if (menu, action) in existing_set:
            continue
        await conn.execute(
            """INSERT INTO bot_buttons (menu, action, text, kind, row, position, enabled)
               VALUES ($1,$2,$3,'action',$4,$5,TRUE)""",
            menu, action, text, row, pos,
        )
        added += 1
    if added:
        log.info("Кнопки бота: добавлено новых %s (всего теперь %s)",
                 added, len(existing_set) + added)
    else:
        log.info("Кнопки бота: новых нет (в БД %s)", len(existing_set))


async def main() -> None:
    log.info("Подключение к %s@%s/%s", config.DB_USER, config.DB_HOST, config.DB_NAME)
    conn = await db.connect()
    try:
        await _create_schema(conn)
        await _seed_plans(conn)
        await _seed_servers(conn)
        await _seed_domain_pool(conn)
        await _seed_bot_content(conn)
        log.info("✅ Миграция завершена успешно")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
