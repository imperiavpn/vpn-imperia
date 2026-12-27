"""Диагностика доставки TG-уведомления конкретному user_id.

Использование (через systemd — нужны credentials):
    sudo systemctl start sihatest-notify@<user_id>.service
    journalctl -u sihatest-notify@<user_id> --since '1 min ago' --no-pager | tail

Что делает:
  1. Через `stores.notifications.notify_user` (тот же путь что nudge / bonus /
     auto_delete) шлёт короткое диагностическое сообщение user_id из argv.
  2. `force=True` — минует already_sent-дедуп, чтобы можно было запускать
     сколько угодно раз подряд.
  3. Ref-key уникальный по timestamp — не пересекается с продовыми kind'ами.
  4. Печатает результат: {"status": "ok"|"skipped"|"failed", "channel": ...}
     и exit code 0 если TG-канал сработал (channel="tg"), иначе 1.

Не спамит юзеру — одно сообщение, максимально короткое. Если tg_id нет /
юзер is_inactive — не отправит, вернёт skipped/failed.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time

from core import config
from core import db
from stores import notifications


# Настраиваем INFO-уровень — иначе log.info из stores.notifications
# ("notify_user TG fail uid=...: ..." и др.) не появится в journal, и
# из результата diag непонятно, была ли TG-попытка вообще.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


async def main() -> int:
    if len(sys.argv) < 2:
        print("USAGE: python -m scripts.test_notify <user_id>", file=sys.stderr)
        return 2
    try:
        user_id = int(sys.argv[1])
    except ValueError:
        print(f"ERR: user_id должен быть целым, получено: {sys.argv[1]!r}",
              file=sys.stderr)
        return 2

    ref_key = f"test-diag-{int(time.time())}"
    # Реальный текст сильно похож на прод-сообщение (приветствие +
    # упоминание про подписку и бонус) — чтобы админ мог оценить как
    # выглядит настоящее уведомление, а не голый служебный текст.
    tg_text = (
        "🔧 <b>Диагностика доставки</b>\n\n"
        "Если ты видишь это сообщение — значит бот доставляет уведомления "
        "тебе корректно.\n\n"
        "Пример реального уведомления, которое получают юзеры без бонуса:\n"
        "— Подпишись на канал <a href='" + (config.CHANNEL_URL or '')
        + "'>SihaVPN_news</a>, чтобы получить welcome-бонус на баланс.\n\n"
        f"(тестовое сообщение от {config.MAIN_DOMAIN or 'sihavpn'} — можешь игнорировать)"
    )

    print(f"[test_notify] user_id={user_id} ref_key={ref_key}")
    try:
        # Отдельный pool, чтобы не конфликтовать с чем-то запущенным.
        await db.get_pool()
        result = await notifications.notify_user(
            user_id, "test_diagnostic", ref_key=ref_key,
            tg_text=tg_text,
            email_subject="",
            email_body="",
            category="transactional",
            force=True,
        )
        print(f"[test_notify] result={result}")
        if result.get("channel") == "tg" and result.get("status") == "ok":
            return 0
        return 1
    finally:
        try:
            await db.close_pool()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
