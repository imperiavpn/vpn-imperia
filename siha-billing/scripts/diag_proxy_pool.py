"""ДИАГНОСТИКА пула прокси-нод (READ-ONLY, ноя-2026).

Зачем. Мастер (РФ) ходит к заблокированным хостам (Telegram, Platega) через 3proxy на
ноде. Руками это не проверить: `PROXY_URL` лежит в credstore (standalone-CLI его не
видит), а клиентский домен ноды часто указывает на CDN, а не на саму ноду — `curl` через
него падает, хотя прокси жив. Этот скрипт берёт ТО ЖЕ, что боевой код
(`stores/proxy_pool`): шаблон `PROXY_URL` из credstore, кандидатов из карточек нод
(`server_store.get_active_servers`), состояние из Redis — и честно пробует каждую ноду
живым запросом, печатая время и причину отказа.

Ничего НЕ меняет: sticky/bad в Redis не трогает, карточки нод не правит.

Что показывает:
  • шаблон `PROXY_URL` (пароль замаскирован) и флаги пула;
  • кандидатов (включённые НЕ-origin ноды) и какую ноду код выбрал бы СЕЙЧАС;
  • sticky (`proxypool:current`) и «плохие» (`proxypool:bad:*`) с причиной;
  • по каждой ноде: ✅/❌ + мс + причина (нет 3proxy / 407 чужие креды / нода мертва).

Запуск (prod, через systemd — нужен credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  sudo systemctl start sihabackfill@diag_proxy_pool
  journalctl -u sihabackfill@diag_proxy_pool --since "3 min ago" --no-pager
Опц.: DIAG_PROBE_ALL=0 — проверять только то, что выбрал бы код (быстро).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db, redis_store  # noqa: E402
from stores import proxy_pool, server_store  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("diag_proxy_pool")


async def main() -> None:
    probe_all = (os.environ.get("DIAG_PROBE_ALL", "1") or "1").strip().lower() not in ("0", "false")
    template = (getattr(config, "PROXY_URL", "") or "").strip()
    log.info("─" * 60)
    log.info("PROXY_URL = %s", proxy_pool.mask_proxy_url(template) or "(не задан!)")
    log.info("PROXY_POOL_ENABLED=%s  probe=%s  timeout=%.1fс  bad_ttl=%dс  probe_max=%d",
             getattr(config, "PROXY_POOL_ENABLED", False), proxy_pool._probe_url(),
             proxy_pool._probe_timeout(), proxy_pool._ttl(), proxy_pool._probe_max())
    if not template:
        log.error("PROXY_URL пуст → прокси не настроен вовсе (ни пул, ни легаси).")
        return

    await db.get_pool()                      # нужен server_store (карточки нод)
    try:
        servers = await server_store.get_active_servers()
        hosts = proxy_pool.pool_hosts(servers, template)
        tpl_host = proxy_pool.host_of(template)
        log.info("─" * 60)
        log.info("Кандидаты (включённые НЕ-origin ноды + хост PROXY_URL): %d", len(hosts))
        by_host = {(s.get("host") or "").strip().lower(): s for s in servers or []}
        for h in hosts:
            s = by_host.get(h)
            tag = "хост PROXY_URL (вне карточек)" if not s else \
                f"#{s.get('id')} {s.get('display_name') or s.get('name')}"
            log.info("    %-18s %s%s", h, tag, "  ← из PROXY_URL" if h == tpl_host and s else "")

        sticky, bad = "", {}
        try:
            r = await redis_store.get_redis()
            sticky = ((await r.get(proxy_pool._K_CURRENT)) or "").strip().lower()
            for h in hosts:
                why = await r.get(proxy_pool._K_BAD + h)
                if why:
                    bad[h] = why
        except Exception as e:                                        # noqa: BLE001
            log.warning("Redis недоступен (%r) — пул упадёт в фолбэк на PROXY_URL", e)
        log.info("sticky (proxypool:current) = %s", sticky or "(нет — выберется при первом запросе)")
        log.info("«плохих» нод: %d", len(bad))
        for h, why in bad.items():
            log.info("    %-18s %s", h, why)

        chosen = proxy_pool.choose_host(hosts, sticky, set(bad))
        log.info("Код выбрал бы СЕЙЧАС: %s",
                 chosen or "(все плохие → сырой PROXY_URL как есть)")

        log.info("─" * 60)
        order = proxy_pool.probe_order(hosts, sticky, set(bad)) if probe_all else \
            ([chosen] if chosen else [])
        if not probe_all:
            log.info("DIAG_PROBE_ALL=0 → проверяю только выбранную ноду")
        ok_hosts: list[str] = []
        for h in order:
            url = proxy_pool.proxy_url_for_host(template, h)
            t0 = time.perf_counter()
            ok, why = await proxy_pool.probe_host(url)
            took = (time.perf_counter() - t0) * 1000
            if ok:
                ok_hosts.append(h)
                log.info("    ✅ %-18s %6.0f мс  прокси работает", h, took)
            else:
                log.info("    ❌ %-18s %6.0f мс  %s", h, took, why)

        log.info("─" * 60)
        if ok_hosts:
            log.info("ИТОГ: живых прокси-нод %d из %d — %s", len(ok_hosts), len(order),
                     ", ".join(ok_hosts))
            if not getattr(config, "PROXY_POOL_ENABLED", False):
                log.info("  ⚠️ PROXY_POOL_ENABLED=false → мастер всё равно ходит ТОЛЬКО через "
                         "хост PROXY_URL (%s). Включить: business_settings → true.", tpl_host)
            elif chosen and chosen not in ok_hosts:
                log.info("  ⚠️ выбранная %s не отвечает — пул переключится на живую при "
                         "первом же сбое (mark_bad).", chosen)
        else:
            log.error("ИТОГ: НИ ОДНА нода не проксирует. Самое частое: 3proxy не поднят на "
                      "нодах, креды в PROXY_URL не совпадают с 3proxy (даст 407) или IP "
                      "мастера не в whitelist 3proxy. Мастер останется без прокси → "
                      "Telegram и Platega будут падать.")
        log.info("READ-ONLY — ничего не менял (sticky/bad не трогал).")
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
