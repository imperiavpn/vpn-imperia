"""Партнёрка: конвертация pending реф-заработка партнёров RUB → USDT (эпик).

Раз в сутки (`sihapartner-convert.timer`) берёт accrual'ы `partner_earnings` в статусе
`pending` СТАРШЕ `PARTNER_CONVERT_DELAY_DAYS` дней (окно отката — если реферал вернёт
платёж внутри окна, accrual ещё pending и снимется чарджбэком/возвратом; после конвертации
уже НЕ откатывается) и по курсу Rapira переводит их в `converted` (фиксируем rate + USDT).

Курс берём ОДИН раз за прогон (`rapira.get_usdt_rub_rate`); если недоступен — прогон
пропускаем (деньги не теряются, следующий прогон доберёт). Конвертация суммы — через
чистую `rapira.rub_to_usdt` (тест=бой), запись — батч-UPDATE с гардом `state='pending'`
(если строку успели снять параллельным откатом — пропускаем).

Feature-flag: `PARTNER_CONVERT_ENABLED=false` (дефолт) → dry-run (только считаем).
"""
from __future__ import annotations

from core.log_setup import configure_logging
import asyncio
import logging
from decimal import Decimal

from core import config, db, rapira

configure_logging(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("partner_convert")

_BATCH = 1000


async def _fetch_eligible(conn, delay_days: int, limit: int) -> list:
    """pending accrual'ы старше delay_days (окно отката прошло)."""
    return await conn.fetch(
        """SELECT id, amount_rub::float8 AS amount_rub
             FROM partner_earnings
            WHERE state = 'pending'
              AND accrued_at <= NOW() - ($1 || ' days')::interval
            ORDER BY id
            LIMIT $2""",
        str(int(delay_days)), int(limit),
    )


async def _convert_batch(conn, rate: float, rows: list) -> int:
    """Сконвертировать пачку строк по курсу rate (RUB за 1 USDT) через чистую
    rub_to_usdt; батч-UPDATE с гардом state='pending' (пропускаем снятые откатом)."""
    ids: list[int] = []
    usdts: list[Decimal] = []
    for r in rows:
        usdt = rapira.rub_to_usdt(float(r["amount_rub"]), rate)
        if usdt <= 0:
            continue
        ids.append(int(r["id"]))
        usdts.append(Decimal(str(usdt)))
    if not ids:
        return 0
    res = await conn.execute(
        """UPDATE partner_earnings AS pe
              SET state = 'converted', rate_rub_usdt = $1,
                  amount_usdt = v.usdt, converted_at = NOW()
             FROM (SELECT UNNEST($2::bigint[]) AS id,
                          UNNEST($3::numeric[]) AS usdt) v
            WHERE pe.id = v.id AND pe.state = 'pending'""",
        Decimal(str(rate)), ids, usdts,
    )
    # asyncpg возвращает "UPDATE <n>"
    try:
        return int(str(res).split()[-1])
    except (ValueError, IndexError):
        return len(ids)


async def main() -> None:
    pool = await db.get_pool()
    try:
        enabled = bool(config.PARTNER_CONVERT_ENABLED)
        dry_run = not enabled
        delay_days = int(config.PARTNER_CONVERT_DELAY_DAYS)

        async with pool.acquire() as conn:
            pending_n = await conn.fetchval(
                """SELECT COUNT(*) FROM partner_earnings
                    WHERE state = 'pending'
                      AND accrued_at <= NOW() - ($1 || ' days')::interval""",
                str(delay_days),
            )
        pending_n = int(pending_n or 0)
        if pending_n == 0:
            log.info("partner_convert: нет pending старше %sд — нечего конвертировать",
                     delay_days)
            return

        if dry_run:
            log.info("partner_convert DRY-RUN: сконвертировали бы %s accrual'ов старше %sд "
                     "(set PARTNER_CONVERT_ENABLED=true)", pending_n, delay_days)
            return

        rate = await rapira.get_usdt_rub_rate()
        if not rate or rate <= 0:
            log.warning("partner_convert: курс Rapira недоступен — прогон пропущен "
                        "(%s accrual'ов ждут, доберём в следующий раз)", pending_n)
            return

        total = 0
        while True:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    rows = await _fetch_eligible(conn, delay_days, _BATCH)
                    if not rows:
                        break
                    n = await _convert_batch(conn, float(rate), rows)
                    total += n
            if len(rows) < _BATCH:
                break
        log.info("partner_convert done: сконвертировано %s accrual'ов по курсу %.2f RUB/USDT",
                 total, float(rate))
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
