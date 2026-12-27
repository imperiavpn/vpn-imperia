"""Проверка «байт-в-байт»: меняет ли клиентская правка конфигурации инбаундов
итоговую JSON-подписку РЕАЛЬНОГО устройства.

Что делает: для устройства `VERIFY_DEVICE` (его `device_short`/`short_id`/`id`)
собирает JSON-контейнеры подписки ДВАЖДЫ и сравнивает:
  • «off»  — как БЕЗ фичи (из URI убран приватный `_sihastream`);
  • «on»   — с применением сохранённых правок инбаундов (флаг
             SUB_INBOUND_CLIENT_STREAM_ENABLED форсится ВКЛ В ЭТОМ процессе —
             прод-флаг и business_settings НЕ трогаются).

Итог:
  • «БАЙТ-В-БАЙТ ОДИНАКОВО» → ни у одного инбаунда этого устройства нет сохранённой
    правки (так и должно быть, пока ты сам не правил «Конфигурацию подключения» в
    разделе Inbounds);
  • показан diff → это РОВНО те изменения, что дадут твои правки инбаундов
    (ожидаемо после того, как ты что-то поменял сам).

⚠️ Делает ОДИН проход провижна на панели (как обычный /sub для этого
устройства) — безопасно/идемпотентно для уже существующего устройства.
Прод-флаг не меняет: форс ВКЛ живёт только в этом процессе.

Запуск (prod), через sihabackfill@ (нужен credstore + сеть к панелям):
  sudo cp siha-billing/scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  sudo systemctl set-environment VERIFY_DEVICE=A1B2        # device_short / short_id / id
  # (опц.) VERIFY_KIND=happ|incy|generic  — клиент для рендера, деф. happ
  sudo systemctl start sihabackfill@verify_inbound_client_stream
  journalctl -u sihabackfill@verify_inbound_client_stream --since "2 min ago" --no-pager
  sudo systemctl unset-environment VERIFY_DEVICE
"""

import asyncio
import difflib
import json
import logging
import os
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db  # noqa: E402
from panel import xray_api, xray_json  # noqa: E402
from stores import users_store  # noqa: E402


logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("verify_inbound_client_stream")

_PARAM = "_sihastream"


def _strip(uri: str) -> str:
    """Убрать приватный `_sihastream` из URI (эмуляция «правок инбаунда нет»)."""
    try:
        p = urllib.parse.urlparse(uri)
        q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
             if k != _PARAM]
        return urllib.parse.urlunparse(p._replace(query=urllib.parse.urlencode(q)))
    except Exception:
        return uri


def _canon(cfg_list) -> str:
    return json.dumps(cfg_list, ensure_ascii=False, indent=2, sort_keys=True)


async def main() -> None:
    key = (os.environ.get("VERIFY_DEVICE") or "").strip()
    kind = (os.environ.get("VERIFY_KIND") or "happ").strip() or "happ"
    if not key:
        log.error("Не задан VERIFY_DEVICE (device_short / short_id / id). См. docstring.")
        return
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT d.id, d.device_short, d.short_id, d.assigned_server_ids,
                          u.user_short, COALESCE(p.sub_format,'plain') AS sub_format
                     FROM devices d JOIN users u ON u.user_id = d.user_id
                     LEFT JOIN plans p ON p.id = d.plan_id
                    WHERE d.device_short = $1 OR d.short_id = $1 OR d.id = $1
                    LIMIT 1""", key)
        if not row:
            log.error("Устройство %r не найдено (ищу по device_short/short_id/id).", key)
            return
        device_id = row["id"]
        email = users_store.email_for_device(row["user_short"], row["device_short"])
        raw = row["assigned_server_ids"]
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = []
        j_filter = {int(x) for x in (raw or [])} or None
        log.info("Устройство %s (short=%s, sub_format=%s), серверы=%s, kind=%s",
                 device_id, row["device_short"], row["sub_format"],
                 sorted(j_filter) if j_filter else "ALL", kind)
        if row["sub_format"] != "json":
            log.warning("У тарифа sub_format=%s (не json) — правки инбаундов влияют "
                        "только на JSON-подписку. Проверка всё равно корректна "
                        "(сравниваем сборку), но на выдачу этого устройства не влияет.",
                        row["sub_format"])

        # Форсим фичу ВКЛ только в этом процессе (прод-флаг/business_settings не трогаем).
        config.SUB_INBOUND_CLIENT_STREAM_ENABLED = True  # type: ignore[attr-defined]

        groups_on = await xray_api.get_client_links_grouped(
            device_id, email, servers_filter=j_filter, apply_client_stream=True)
        if not groups_on:
            log.error("Пустой набор серверов/ссылок — нечего сравнивать "
                      "(устройство без JSON-серверов?).")
            return
        groups_off = [(s, [_strip(u) for u in uris]) for s, uris in groups_on]

        cfg_on = xray_json.build_subscription(groups_on, kind)
        cfg_off = xray_json.build_subscription(groups_off, kind)
        s_on, s_off = _canon(cfg_on), _canon(cfg_off)

        if s_on == s_off:
            log.info("✅ БАЙТ-В-БАЙТ ОДИНАКОВО: у инбаундов этого устройства нет "
                     "сохранённых правок конфигурации — выдача как прежде. (Изменится "
                     "только когда ты сам правишь «Конфигурацию подключения» инбаунда.)")
        else:
            diff = "\n".join(difflib.unified_diff(
                s_off.splitlines(), s_on.splitlines(),
                fromfile="БЕЗ правок (нода-дефолт)", tofile="С правками инбаундов",
                lineterm=""))
            log.warning("⚠ ЕСТЬ РАЗНИЦА — это ровно то, что дают твои правки инбаундов:\n%s",
                        diff[:8000])
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
