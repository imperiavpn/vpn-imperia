-- REG-043 — подготовка состояния для прогона тестов 7b.2..12.
--
-- ЧТО ДЕЛАЕТ (идемпотентно — можно запускать перед каждым тестом):
--   1. Резолвит user_id обоих тестовых юзеров по tg_id.
--   2. Линкует реферала к инвайтеру (invited_by).
--   3. Сбрасывает все реферальные флаги реферала в FALSE/0.
--   4. Обнуляет balance_bonus инвайтера (чтобы видеть +N₽ от CPA/RevShare).
--   5. Ставит реферала balance_main = 200₽ (чтобы хватало на add_device).
--   6. Чистит дедупликацию notification_log по реферальным kind'ам —
--      чтобы повторный пуш инвайтеру прошёл при следующем триггере.
--   7. Показывает финальное состояние (один SELECT на оба user'а).
--
-- ЧТО НЕ ДЕЛАЕТ:
--   * Не создаёт юзеров. Оба TG-аккаунта должны уже существовать в users —
--     то есть открыть бота /start хотя бы раз. Это даёт реальный user_short,
--     корректную identity_history и не ломает xray-email.
--   * Не имитирует Platega webhook. Для TEST-7b.10..12 нужно реальное
--     пополнение через ЛК (Platega test-mode) ИЛИ через админку
--     «Sync payment». Скрипт только готовит почву.
--   * Не делает soft_delete для TEST-7b.13/14. Для них — удалить тестового
--     юзера через админку (/admin → пользователь → «Удалить» → soft_delete),
--     потом он делает /start в боте (TEST-7b.13) или регистрируется через
--     /?ref=... (TEST-7b.14).
--
-- ЗАПУСК:
--   sudo -u postgres psql -d sihavpn \
--     -v INVITER_TG=11111111 \
--     -v REFERRAL_TG=22222222 \
--     -f scripts/test_referral_v2_setup.sql
--
-- Узнать tg_id своего тестового аккаунта: @userinfobot в Telegram.

\set ON_ERROR_STOP on
\echo
\echo '=== REG-043 test setup ==='
\echo
-- Если INVITER_TG / REFERRAL_TG не переданы через -v, psql оставит
-- :INVITER_TG как литерал → ::BIGINT упадёт с понятной ошибкой
-- «invalid input syntax for type bigint: ":INVITER_TG"». Этого достаточно.

-- Проверка что оба юзера найдены.
DO $$
DECLARE
    inv_id BIGINT;
    ref_id BIGINT;
BEGIN
    SELECT user_id INTO inv_id FROM users WHERE tg_id = :INVITER_TG::BIGINT;
    SELECT user_id INTO ref_id FROM users WHERE tg_id = :REFERRAL_TG::BIGINT;
    IF inv_id IS NULL THEN
        RAISE EXCEPTION 'INVITER_TG=% не найден в users — открыть бота /start первым',
            :INVITER_TG;
    END IF;
    IF ref_id IS NULL THEN
        RAISE EXCEPTION 'REFERRAL_TG=% не найден в users — открыть бота /start первым',
            :REFERRAL_TG;
    END IF;
    IF inv_id = ref_id THEN
        RAISE EXCEPTION 'INVITER и REFERRAL — это один и тот же юзер (user_id=%)', inv_id;
    END IF;
END$$;

-- ── 1. Линкуем реферала к инвайтеру ─────────────────────────────────
UPDATE users SET invited_by = (SELECT user_id FROM users WHERE tg_id = :INVITER_TG::BIGINT)
WHERE tg_id = :REFERRAL_TG::BIGINT;

-- ── 2. Сбрасываем реферальные флаги реферала ────────────────────────
UPDATE users
SET referral_first_device_bonus_given = FALSE,
    referral_first_topup_bonus_given  = FALSE,
    referral_activated_notified       = FALSE,
    referral_revshare_total           = 0
WHERE tg_id = :REFERRAL_TG::BIGINT;

-- ── 3. Балансы ──────────────────────────────────────────────────────
UPDATE users SET balance_bonus = 0 WHERE tg_id = :INVITER_TG::BIGINT;
UPDATE users
SET balance_main  = 200,
    balance_bonus = 0
WHERE tg_id = :REFERRAL_TG::BIGINT;

-- ── 4. Чистим дедупликацию уведомлений ──────────────────────────────
-- Реферальные пуши инвайтеру дедуплицируются через
-- notification_log(user_id, kind, ref_key). Чтобы повторный прогон теста
-- триггерил пуш заново, удаляем записи по нашим kind'ам, где либо инвайтер
-- = user_id, либо реферал = ref_key (CPA/registered/activated держат
-- ref_key = referral_user_id; revshare держит ref_key = provider_payment_id
-- — его не чистим, потому что один платёж = одна выплата by design).
DELETE FROM notification_log
WHERE kind IN ('ref_registered', 'ref_activated', 'ref_cpa_device', 'ref_cpa_topup')
  AND (
       user_id = (SELECT user_id FROM users WHERE tg_id = :INVITER_TG::BIGINT)
    OR ref_key = (SELECT user_id::text FROM users WHERE tg_id = :REFERRAL_TG::BIGINT)
  );

-- ── 5. Финальное состояние ──────────────────────────────────────────
\echo
\echo '--- State after setup ---'
SELECT 'INVITER' AS role,
       user_id, user_short, tg_id,
       balance_main::text || ' / bonus ' || balance_bonus::text AS balance,
       invited_by
FROM users WHERE tg_id = :INVITER_TG::BIGINT
UNION ALL
SELECT 'REFERRAL',
       user_id, user_short, tg_id,
       balance_main::text || ' / bonus ' || balance_bonus::text,
       invited_by
FROM users WHERE tg_id = :REFERRAL_TG::BIGINT;

\echo
\echo '--- Referral flags (ref) ---'
SELECT referral_first_device_bonus_given AS cpa_dev,
       referral_first_topup_bonus_given  AS cpa_topup,
       referral_activated_notified       AS activated,
       referral_revshare_total           AS revshare_total
FROM users WHERE tg_id = :REFERRAL_TG::BIGINT;

\echo
\echo '--- Promo mode in app ---'
\echo 'Проверь PROMO_MODE в .env (sudo grep -i PROMO_MODE /etc/sihavpn/.env)'
\echo 'PROMO_MODE=false → тесты 7b.9..12 (CPA topup, RevShare, activation).'
\echo 'PROMO_MODE=true  → тесты 7b.5..8  (CPA device, повышенный welcome, no RevShare).'
\echo
\echo 'Setup OK. Прогон следующего теста по TESTING.md секция 7b.'
\echo
