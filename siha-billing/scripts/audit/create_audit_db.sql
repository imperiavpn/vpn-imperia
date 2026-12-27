-- ============================================================================
-- create_audit_db.sql — ОПЦИОНАЛЬНАЯ изолированная БД для тестирования ветки
-- с исправлениями аудита.
--
-- ВАЖНО: она НЕ обязательна. Исправления аудита не меняют схему БД (ни новых
-- таблиц/колонок, ни DROP/RENAME/ALTER TYPE — `scripts/migrate.py` не тронут),
-- поэтому ветка полностью совместима с текущей базой, а main продолжает
-- работать с ней же. Этот скрипт — для тех, кто хочет «песочницу» и вообще не
-- пускать тестовую ветку к боевым данным.
--
-- Запуск (от суперюзера, вне рабочей БД):
--     psql -U postgres -f scripts/audit/create_audit_db.sql
--
-- Затем:
--   1) в `.env.audit` раскомментировать  DB_NAME=sihavpn_audit
--   2) прогнать миграции В НОВУЮ базу. На проде «правильный способ» —
--      systemd-юнит (CLAUDE.md запрещает вызывать migrate напрямую, т.к. без
--      credstore он падает на валидации секретов):
--
--         sudo systemctl start sihamigrate.service
--
--      Юнит читает `.env` + `.env.audit` из WorkingDirectory ветки, поэтому
--      DB_NAME=sihavpn_audit направит миграцию в песочницу, а НЕ в боевую базу.
--      На dev-локалке (секреты в .env) достаточно:
--
--         venv/bin/python -m scripts.migrate
--
-- Откат: DROP DATABASE sihavpn_audit;   -- боевая база не затрагивается
-- ============================================================================

-- Роль та же, что у боевой базы (см. DB_USER, дефолт siha_user) — отдельного
-- пользователя не создаём, чтобы не плодить кредов.
CREATE DATABASE sihavpn_audit
    WITH OWNER = siha_user
         ENCODING = 'UTF8'
         TEMPLATE = template0
         LC_COLLATE = 'C'
         LC_CTYPE = 'C';

COMMENT ON DATABASE sihavpn_audit IS
    'Песочница для ветки claude/tender-keller-bw1pz0 (исправления аудита). '
    'Боевая БД — sihavpn, её схема не изменялась.';

-- Примечание про «аддитивность»: если в будущем в этой ветке появятся
-- миграции, они обязаны оставаться backward-compatible — только ADD TABLE /
-- ADD COLUMN (nullable, без NOT NULL без DEFAULT). Никаких DROP COLUMN,
-- DROP TABLE, RENAME и смены типов: код из main должен работать с той же
-- базой без единой ошибки.
