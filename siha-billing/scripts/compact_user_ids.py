#!/usr/bin/env python3
"""REG-031: компактификация user_id на 1, 2, 3, ... + перевод user_short
в plain hex (000001A). Однократно при остановленных сервисах.

ПРЕДУПРЕЖДЕНИЕ
--------------
Этот скрипт меняет primary key всех записей в users — операция
радикальная и необратимая (без бэкапа). До запуска:
  1. ОСТАНОВИТЕ все сервисы:
       sudo systemctl stop sihaweb sihabot sihaadmin sihaworker@1 sihaworker@2
  2. СДЕЛАЙТЕ БЭКАП БД:
       sudo -u postgres pg_dump sihavpn > backup-before-compact-$(date +%s).sql
  3. ПОДТВЕРДИТЕ что нет активных соединений к sihavpn (кроме psql):
       sudo -u postgres psql -d sihavpn -c "SELECT count(*) FROM pg_stat_activity WHERE datname='sihavpn';"

После запуска:
  - Все active сессии в ЛК (cookie) станут невалидными — юзеры выкинутся
    и должны войти заново через /start или login.
  - VPN-клиенты на 3x-ui панелях будут переименованы (старый email
    = old_user_short_device_short удаляется, новый — добавляется).
    Синхронизация идёт через xray_pending_ops очередь, которую workers
    drain'ят после старта.

УСТАНОВКА И ЗАПУСК
------------------
  cd /opt/vpn_billing/backend
  sudo -u root ./venv/bin/python scripts/compact_user_ids.py --dry-run
  # → покажет mapping без записи

  sudo -u root ./venv/bin/python scripts/compact_user_ids.py --apply
  # → применит компактификацию

  sudo systemctl start sihaadmin sihaweb sihabot sihaworker@1 sihaworker@2
  # workers drain'ят xray_pending_ops автоматически (~30 сек)

ТРЕБУЕТ SUPERUSER подключение к Postgres — скрипт делает
`SET session_replication_role = replica` чтобы отключить FK-проверки
на время двухпроходного UPDATE. По умолчанию подключается через
`sudo -u postgres psql` (PEER auth); --dsn для override.

АЛГОРИТМ
--------
  1. SELECT всех user_id из users ORDER BY user_id ASC.
  2. Mapping: old_user_id → 1, 2, 3, ...
  3. SET session_replication_role = replica.
  4. Пасс 1: UPDATE users + все FK-таблицы — переход на отрицательные
     ID (old → -old). Гарантирует что во время пасса 2 не будет
     PK-конфликта (старые ID освобождены).
  5. Пасс 2: UPDATE users + все FK-таблицы — переход с отрицательных
     на новые (- old → new).
  6. UPDATE users SET user_short = format(user_id, '07X').
  7. setval('users_user_id_seq', max(new_id)+1) — sequence начнёт после.
  8. Enqueue xray_pending_ops: для каждого устройства remove(old_email)
     + add(new_email, client_uuid, tariff).
  9. Очистка Redis entry-tokens / session epochs (все равно невалидны).
  10. COMMIT.
"""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

import asyncpg

# scripts/ — подкаталог проекта.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("compact_user_ids")


# Все таблицы где user_id ссылается на users.user_id. Источник: migrate.py
# REFERENCES users(user_id). NB: device_ip_log НЕ в списке — у него FK на
# devices.id, колонки user_id нет (опечатка прошлой версии скрипта).
# invited_by — self-reference users (BIGINT без FK constraint, обновляем как user_id).
# REG-033: проверка существования колонки до UPDATE — защита от опечаток.
USER_ID_TABLES = [
    # (table, column, nullable?)
    ("transactions", "user_id", False),
    ("payments", "user_id", False),
    ("devices", "user_id", True),
    ("device_traffic_snapshots", "user_id", True),
    ("notification_log", "user_id", False),
    ("tariff_access", "user_id", False),
    ("identity_history", "user_id", True),
    ("users", "invited_by", True),
]


async def _column_exists(conn, table: str, column: str) -> bool:
    """REG-033: проверка наличия колонки. Защита от опечаток в USER_ID_TABLES."""
    return bool(await conn.fetchval(
        """SELECT 1 FROM information_schema.columns
           WHERE table_schema = current_schema()
             AND table_name = $1
             AND column_name = $2
           LIMIT 1""",
        table, column,
    ))


def derive_user_short(user_id: int) -> str:
    """REG-032: Knuth multiplicative — обратимое перемешивание для защиты
    от enumeration attack. Биекция на Z/2^28, коллизий нет."""
    scrambled = (int(user_id) * 158003017 + 123456789) % 268435456
    return f"{scrambled:07X}"


async def build_mapping(conn) -> dict[int, int]:
    rows = await conn.fetch(
        "SELECT user_id FROM users ORDER BY user_id ASC"
    )
    return {int(r["user_id"]): idx + 1 for idx, r in enumerate(rows)}


async def collect_devices_for_xray(conn) -> list[dict]:
    """Каждое устройство → (old_email, new_email, client_uuid, tariff).
    Возвращаем список для построения xray-операций после rename.
    Используется ПЕРЕД переименованием — old_user_short актуальный."""
    rows = await conn.fetch("""
        SELECT d.id AS client_uuid,
               u.user_id AS old_user_id,
               u.user_short AS old_user_short,
               d.device_short,
               COALESCE(p.name, 'Standard') AS tariff
          FROM devices d
          JOIN users u ON u.user_id = d.user_id
          LEFT JOIN plans p ON p.id = d.plan_id
         WHERE u.user_short IS NOT NULL
           AND d.device_short IS NOT NULL
    """)
    return [dict(r) for r in rows]


async def get_active_server_ids(conn) -> list[int]:
    rows = await conn.fetch(
        "SELECT id FROM servers WHERE is_active = TRUE"
    )
    return [int(r["id"]) for r in rows]


async def apply_compact(conn, dry_run: bool) -> None:
    log.info("Считываю всех юзеров из users…")
    mapping = await build_mapping(conn)
    if not mapping:
        log.info("В таблице users 0 строк — нечего компактифицировать.")
        return
    # REG-033 pre-flight: проверяем что все таблицы в USER_ID_TABLES реально
    # имеют указанную колонку. Раньше упало посреди транзакции на опечатке
    # (device_ip_log — у него нет user_id, FK на devices.id).
    valid_tables = []
    for table, col, nullable in USER_ID_TABLES:
        if await _column_exists(conn, table, col):
            valid_tables.append((table, col, nullable))
        else:
            log.warning("Skip %s.%s — колонка не найдена в schema", table, col)
    log.info("Активных таблиц для UPDATE: %d из %d",
             len(valid_tables), len(USER_ID_TABLES))

    log.info("Юзеров для переиндексации: %d", len(mapping))
    log.info("Минимум old=%d → new=1", min(mapping))
    log.info("Максимум old=%d → new=%d",
             max(mapping), max(mapping.values()))

    # Превью изменений для DRY-RUN
    sample = list(mapping.items())[:5] + list(mapping.items())[-5:]
    for old, new in sample:
        log.info("  %d → %d (user_short %s)",
                 old, new, derive_user_short(new))

    if dry_run:
        log.info("DRY-RUN: ничего не записано. "
                 "Запустите --apply для применения.")
        return

    # Соберём данные для 3x-ui синхронизации ДО переименования.
    log.info("Собираю devices для xray-sync…")
    devices_for_xray = await collect_devices_for_xray(conn)
    server_ids = await get_active_server_ids(conn)
    log.info("Устройств %d, активных серверов %d",
             len(devices_for_xray), len(server_ids))

    async with conn.transaction():
        # Отключаем FK-checks и триггеры на сессии.
        # Требует SUPERUSER — миграция запускается под postgres.
        log.info("SET session_replication_role = replica")
        await conn.execute("SET session_replication_role = replica")

        # Маппинг → temp table для эффективного UPDATE FROM.
        log.info("Создаю temp-таблицу _user_id_map…")
        await conn.execute("""
            CREATE TEMP TABLE _user_id_map (
                old_user_id BIGINT PRIMARY KEY,
                new_user_id BIGINT NOT NULL UNIQUE
            ) ON COMMIT DROP
        """)
        await conn.executemany(
            "INSERT INTO _user_id_map (old_user_id, new_user_id) "
            "VALUES ($1, $2)",
            list(mapping.items()),
        )

        # ── ПАСС 1: old_user_id → -old_user_id (отрицательные temp).
        # Это гарантирует что во время пасса 2 не будет PK-конфликта,
        # даже если new_user_id одного юзера = старому user_id другого.
        # ВНИМАНИЕ: users.user_id (PK) обновляется ДО related таблиц —
        # session_replication_role=replica отключает FK-checks, поэтому OK.
        log.info("Пасс 1: переход на отрицательные temp ID…")
        n = await conn.execute("""
            UPDATE users u
               SET user_id = -u.user_id
              FROM _user_id_map m
             WHERE u.user_id = m.old_user_id
        """)
        log.info("  users.user_id (PK): %s", n)
        for table, col, nullable in valid_tables:
            null_filter = f"AND t.{col} IS NOT NULL" if nullable else ""
            n = await conn.execute(f"""
                UPDATE {table} t
                   SET {col} = -t.{col}
                  FROM _user_id_map m
                 WHERE t.{col} = m.old_user_id
                   {null_filter}
            """)
            log.info("  %s.%s: %s", table, col, n)

        # ── ПАСС 2: -old_user_id → new_user_id.
        log.info("Пасс 2: переход на новые компактные ID…")
        n = await conn.execute("""
            UPDATE users u
               SET user_id = m.new_user_id
              FROM _user_id_map m
             WHERE u.user_id = -m.old_user_id
        """)
        log.info("  users.user_id (PK): %s", n)
        for table, col, nullable in valid_tables:
            null_filter = f"AND t.{col} IS NOT NULL" if nullable else ""
            n = await conn.execute(f"""
                UPDATE {table} t
                   SET {col} = m.new_user_id
                  FROM _user_id_map m
                 WHERE t.{col} = -m.old_user_id
                   {null_filter}
            """)
            log.info("  %s.%s: %s", table, col, n)

        # ── user_short = Knuth multiplicative scramble (REG-032).
        # SQL-вариант той же формулы что в users_store.derive_user_short
        # — биекция, защита от enumeration.
        log.info("Обновляю user_short через Knuth multiplicative hash…")
        await conn.execute("""
            UPDATE users
               SET user_short = LPAD(
                       UPPER(TO_HEX((user_id * 158003017 + 123456789) % 268435456)),
                       7, '0')
        """)

        # ── Sequence: следующий nextval = max(new_id) + 1.
        # REG-034: sequence может не существовать (REG-029 миграция не
        # успела накатиться на старых развёртываниях). Если нет — создаём
        # сами + ставим DEFAULT + GRANT. Если есть — RESTART + setval.
        # Без sequence allocate_user_id упадёт при создании следующего юзера.
        max_new = max(mapping.values())
        seq_exists = bool(await conn.fetchval(
            """SELECT 1 FROM information_schema.sequences
               WHERE sequence_schema = current_schema()
                 AND sequence_name = 'users_user_id_seq'
               LIMIT 1"""
        ))
        if seq_exists:
            log.info("setval('users_user_id_seq', %d, TRUE) — следующий nextval = %d",
                     max_new, max_new + 1)
            # Стартовое MINVALUE могло быть 10^13 — снижаем его сначала.
            await conn.execute("""
                ALTER SEQUENCE users_user_id_seq
                      MINVALUE 1
                      RESTART WITH 1
            """)
            await conn.execute(
                "SELECT setval('users_user_id_seq', $1, TRUE)", max_new,
            )
        else:
            log.info("users_user_id_seq не существует — создаю (START = %d)",
                     max_new + 1)
            await conn.execute(f"""
                CREATE SEQUENCE users_user_id_seq AS BIGINT
                    START WITH {max_new + 1}
                    INCREMENT 1
                    MINVALUE 1
                    NO CYCLE
            """)
            await conn.execute(
                "ALTER TABLE users ALTER COLUMN user_id "
                "SET DEFAULT nextval('users_user_id_seq')"
            )
            # GRANT для приложения (siha_user) — без USAGE/SELECT nextval упадёт.
            # Идемпотентно через DO-блок: если роли нет — игнорируем.
            await conn.execute("""
                DO $$
                BEGIN
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'siha_user') THEN
                        GRANT USAGE, SELECT, UPDATE
                            ON SEQUENCE users_user_id_seq TO siha_user;
                    END IF;
                END$$
            """)
            # setval не нужен — мы уже стартовали с max_new+1.
            log.info("Sequence создан и привязан к users.user_id; "
                     "GRANT для siha_user выполнен.")

        # ── Enqueue xray re-register (remove old + add new).
        log.info("Enqueue xray_pending_ops для %d устройств × %d серверов…",
                 len(devices_for_xray), len(server_ids))
        re_register_count = 0
        for d in devices_for_xray:
            old_short = d["old_user_short"]
            new_uid = mapping.get(int(d["old_user_id"]))
            if new_uid is None:
                continue
            new_short = derive_user_short(new_uid)
            old_email = f"{old_short}_{d['device_short']}"
            new_email = f"{new_short}_{d['device_short']}"
            if old_email == new_email:
                continue
            for sid in server_ids:
                # remove(old) — silent OK если клиента нет.
                await conn.execute(
                    """INSERT INTO xray_pending_ops
                            (op_type, server_id, email, client_uuid,
                             old_uuid, tariff, last_error)
                       VALUES ('remove', $1, $2, NULL, NULL, NULL,
                               'compact_user_ids: remove old')""",
                    sid, old_email,
                )
                # add(new) — idempotent если клиент уже есть.
                await conn.execute(
                    """INSERT INTO xray_pending_ops
                            (op_type, server_id, email, client_uuid,
                             old_uuid, tariff, last_error)
                       VALUES ('add', $1, $2, $3, NULL, $4,
                               'compact_user_ids: add new')""",
                    sid, new_email, str(d["client_uuid"]), d["tariff"],
                )
                re_register_count += 1
        log.info("Залито в очередь: %d пар (remove+add)", re_register_count)

        log.info("SET session_replication_role = origin")
        await conn.execute("SET session_replication_role = origin")

    log.info("✅ Транзакция закоммичена. Компактификация выполнена.")
    log.info("После запуска сервисов arq-workers drain'ят xray_pending_ops.")


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="REG-031: компактификация user_id на 1..N (одноразово)."
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Показать mapping без записи. По умолчанию.")
    parser.add_argument("--apply", action="store_true",
                        help="Реально применить (требует подтверждения).")
    parser.add_argument("--dsn", default=None,
                        help="Postgres DSN (по умолчанию читается из config).")
    parser.add_argument("--yes", action="store_true",
                        help="Skip interactive confirm (для CI / non-tty).")
    args = parser.parse_args()

    if args.apply and not args.yes:
        # Интерактивное подтверждение — спасение от случайных запусков.
        print("⚠️  Будут переиндексированы ВСЕ user_id и user_short.")
        print("   Все active-сессии станут невалидны.")
        print("   3x-ui клиенты будут переименованы.")
        print()
        print("Подтвердите запуск (введите 'COMPACT'): ", end="", flush=True)
        ans = input().strip()
        if ans != "COMPACT":
            print("Отмена.")
            return 1

    dsn = args.dsn or (
        f"postgresql://{config.DB_USER}:{config.DB_PASS}"
        f"@{config.DB_HOST}:{config.DB_PORT}/{config.DB_NAME}"
    )
    conn = await asyncpg.connect(dsn=dsn, server_settings={"timezone":"UTC"})
    try:
        # Проверка прав: session_replication_role требует SUPERUSER.
        is_super = await conn.fetchval(
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
        )
        if not is_super:
            log.warning("Текущая роль не SUPERUSER. SET session_replication_role "
                        "может не сработать — есть риск FK violation. "
                        "Запустите от postgres: "
                        "sudo -u postgres ./venv/bin/python scripts/compact_user_ids.py --apply")
        await apply_compact(conn, dry_run=not args.apply)
        return 0
    except Exception as e:
        log.exception("Ошибка: %s", e)
        return 2
    finally:
        await conn.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
