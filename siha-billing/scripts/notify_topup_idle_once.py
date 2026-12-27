"""Разовый прогон уведомления «пополнил, но устройство не подключается»
по ВСЕМ пополнявшим (all_mode, окно «через сутки» игнорируется) и с
принудительной отправкой (force) — независимо от NOTIFY_TOPUP_IDLE_ENABLED.

Назначение: один раз закрыть уже накопившиеся случаи ПОСЛЕ ручной проверки
корректности last_online (карточки админки). Дальше работает часовой/суточный
режим воркера с окном.

Запуск (через credstore-обёртку, НЕ прямой CLI):
  sudo systemctl start sihabackfill@notify_topup_idle_once
  journalctl -u sihabackfill@notify_topup_idle_once --since "1 min ago" --no-pager
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workers.notify_topup_idle import main  # noqa: E402


if __name__ == "__main__":
    asyncio.run(main(all_mode=True, force=True))
