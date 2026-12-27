"""Что реально уехало клиентам в /sub (ТОЛЬКО ЧТЕНИЕ кэша Redis + БД).

Печатает по устройству: формат, тип клиента, контейнеры (локации в карточке),
число proxy-outbound'ов и их протоколы, ПЕРВЫЙ outbound, наличие
observatory/балансировщика и какие `fingerprint` уехали.

⚠️ Как на самом деле считается ПИНГ в карточке (проверено боем ноя-2026):
меряет САМ КЛИЕНТ, а не наш observatory. observatory нужен БАЛАНСИРОВЩИКУ
(выбрать живой/быстрый outbound внутри локации) — его отсутствие при
`single_outbound` / пуле подключений / парном пуле / СВОБОДЕ пинг в карточке
НЕ убирает: такие локации пинг показывают. Боевое исключение одно — **vanilla
v2raytun в мультитранспортной локации меряет пинг по `outbounds[0]`**: мёртвый
ПЕРВЫЙ outbound → «н/д» на всей локации, хотя остальные её транспорты живы
(форки INCY/HAPP так не делают). Поэтому в выводе первый outbound помечен `★`.

Запуск:
    sudo systemctl start sihabackfill@diag_sub_cache
    journalctl -u sihabackfill@diag_sub_cache --since "2 min ago" --no-pager
Переменные (необязательно):
    SHOW=20  — сколько устройств печатать подробно (деф. 20)
    ONLY_NO_OBS=1 — только контейнеры без observatory (нет балансировщика)
    MAX=500  — сколько ключей кэша просмотреть (деф. 2000)
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db  # noqa: E402
from stores import sub_cache  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("diag_sub_cache")

_PROXY_PROTOS = {"vless", "vmess", "trojan", "shadowsocks", "hysteria", "wireguard"}

_SQL_DEV = """
SELECT d.id, d.device_short, d.user_id, u.user_short,
       COALESCE(p.name, '—') AS plan_name,
       COALESCE(p.sub_format, 'plain') AS sub_format,
       COALESCE(p.billing_period, 'day') AS billing_period,
       COALESCE(p.built_in_reserve, FALSE) AS auto_reserve,
       COALESCE(p.cdn_standalone, FALSE) AS svoboda,
       COALESCE(d.assigned_server_ids, '{}')::text AS assigned
  FROM devices d
  JOIN users u ON u.user_id = d.user_id
  LEFT JOIN plans p ON p.id = d.plan_id
 WHERE d.id = ANY($1::text[])
"""


def _profiles(entry: dict) -> list[dict]:
    """Тело кэша → список контейнеров (json-формат) или [] для plain."""
    body = entry.get("body") or ""
    if (entry.get("fmt") or "plain") != "json":
        return []
    try:
        data = json.loads(body)
    except Exception:                                        # noqa: BLE001
        try:                                   # на всякий: тело может быть base64
            data = json.loads(base64.b64decode(body).decode("utf-8"))
        except Exception:                                    # noqa: BLE001
            return []
    return data if isinstance(data, list) else [data]


def _describe(profile: dict) -> dict:
    """Чистая сводка по одному контейнеру."""
    obs = [k for k in ("burstObservatory", "observatory") if k in profile]
    outs = profile.get("outbounds") or []
    proxies = [o for o in outs if (o.get("protocol") or "").lower() in _PROXY_PROTOS]
    fps: list[str] = []
    for o in proxies:
        ss = o.get("streamSettings") or {}
        for sec in ("tlsSettings", "realitySettings"):
            fp = ((ss.get(sec) or {}).get("fingerprint") or "").strip()
            if fp:
                fps.append(fp)
    bal = (((profile.get("routing") or {}).get("balancers")) or [])
    return {
        "name": profile.get("remarks") or "?",
        "proxies": len(proxies),
        # v2raytun меряет пинг локации по ПЕРВОМУ outbound'у — он важен
        "first": (proxies[0].get("protocol") or "?").lower() if proxies else "",
        "protos": sorted({(o.get("protocol") or "?").lower() for o in proxies}),
        "observatory": obs[0] if obs else "",
        "balancer": bool(bal),
        "fps": fps,
    }


async def main() -> None:
    cap = int(os.environ.get("MAX") or 2000)
    show_n = int(os.environ.get("SHOW") or 20)
    only_no_obs = (os.environ.get("ONLY_NO_OBS") or "").strip() in ("1", "true", "yes")
    r = await sub_cache._get_redis()                         # noqa: SLF001
    keys: list[str] = []
    async for k in r.scan_iter(match="sub:resp:*", count=500):
        keys.append(k if isinstance(k, str) else k.decode())
        if len(keys) >= cap:
            break
    print(f"═══ Диагностика тел /sub из кэша (найдено записей: {len(keys)}) ═══")
    if not keys:
        print("Кэш пуст — ни одного закэшированного /sub (клиенты не обращались "
              "или кэш сброшен). Попроси клиента открыть приложение и повтори.")
        await db.close_pool()
        return

    rows: list[tuple[str, dict, list[dict]]] = []
    for key in keys:
        dev = key.split("sub:resp:", 1)[-1]
        try:
            raw = await r.get(key)
            entry = json.loads(raw) if raw else None
        except Exception as e:                               # noqa: BLE001
            print(f"   ⚠️ {dev}: запись не разобрана ({e})")
            continue
        if not entry:
            continue
        rows.append((dev, entry, [_describe(p) for p in _profiles(entry)]))

    # имена юзеров/тарифов — одним запросом
    meta: dict[str, dict] = {}
    try:
        pool = await db.get_pool()
        async with pool.acquire() as conn:
            for m in await conn.fetch(_SQL_DEV, [d for d, _, _ in rows]):
                meta[m["id"]] = dict(m)
    except Exception as e:                                   # noqa: BLE001
        print(f"⚠️ БД недоступна, печатаю без тарифов/юзеров: {e}")

    no_obs, plain, with_obs, printed = 0, 0, 0, 0
    for dev, entry, conts in rows:
        m = meta.get(dev) or {}
        head = (f"dev={m.get('device_short') or dev[:8]} user={m.get('user_short') or '?'} "
                f"тариф={m.get('plan_name') or '?'} fmt={entry.get('fmt')} "
                f"kind={entry.get('kind') or '-'} stale={entry.get('stale')}")
        if (entry.get("fmt") or "plain") != "json":
            plain += 1
            if not only_no_obs and printed < show_n:
                printed += 1
                print(f"\n• {head}\n   plain-подписка (base64 vless) — контейнеров нет, "
                      f"клиент сам строит профили из ссылок")
            continue
        bare = [c for c in conts if c["proxies"] and not c["observatory"]]
        if bare:
            no_obs += 1
        else:
            with_obs += 1
        if only_no_obs and not bare:
            continue
        if printed >= show_n:
            continue
        printed += 1
        print(f"\n• {head} контейнеров={len(conts)} assigned={m.get('assigned') or '?'}")
        for c in conts:
            note = ("" if c["observatory"] else
                    "  (без балансировщика: один outbound / пул / СВОБОДА)")
            print(f"   – «{c['name']}»: outbounds={c['proxies']} {c['protos']} "
                  f"★первый={c['first'] or '—'} observatory={c['observatory'] or 'НЕТ'} "
                  f"balancer={c['balancer']} fp={c['fps'] or '—'}{note}")

    print(f"\nИтого: json-подписок {no_obs + with_obs} (из них с контейнерами без "
          f"балансировщика: {no_obs}), plain: {plain}. Напечатано устройств: {printed} "
          f"(SHOW={show_n}).")
    print("Пинг в карточке меряет САМ клиент — «observatory=НЕТ» пинг не отключает. "
          "Если у мультитранспортной локации пинг «н/д» ТОЛЬКО в v2raytun — смотри "
          "★первый outbound: vanilla меряет по нему, и мёртвый первый гасит всю локацию.")
    await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
