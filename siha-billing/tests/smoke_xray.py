"""Smoke-тест полного цикла add → attach → detach → links → del на ОДНОМ
3x-ui сервере. Цель — быстро проверить совместимость интеграции после
апгрейда панели (особенно v3.2.0 → v3.2.5).

Использование:

    # Сервер берётся из БД проекта (нужны .env: DB_*/CABINET_*)
    python tests/smoke_xray.py --server-id 1
    python tests/smoke_xray.py --server-name "Frankfurt"

    # Прямые параметры (БД проекта не нужна — только httpx)
    python tests/smoke_xray.py --host 1.2.3.4 --api-token <TOKEN>
    python tests/smoke_xray.py --host 1.2.3.4 --login admin --password admin

Скрипт самостоятельный — не использует pytest. Тестовый клиент создаётся
с email вида `smoke_<unix_ts>` и удаляется в finally, даже если посередине
что-то упало.

Опции:
    --keep         не удалять тестового клиента (для ручной проверки)
    --verbose      печатать URL'ы и streamSettings hysteria-инбаундов
    --tariff NAME  название tariff для _eligible_inbounds (по умолчанию Standard)
    --skip-overrides не пробовать загрузить inbound overrides из БД проекта
    --log-level    DEBUG/INFO/WARNING/ERROR
"""

import argparse
import asyncio
import logging
import os
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Подгружаем реальный .env проекта (если есть). На бекенде systemd подгружает
# его для сервисов через EnvironmentFile=, но в интерактивном shell он не
# подхватывается автоматически — поэтому тесту, запускаемому руками, нужно
# сделать это самому. Без этого config.py упадёт на DB_PASS / BOT_TOKEN, а
# при --server-id будет ConnectionRefusedError из asyncpg.
_ENV_FILE = ROOT / ".env"
if _ENV_FILE.exists():
    try:
        from dotenv import load_dotenv  # type: ignore[import-not-found]

        load_dotenv(_ENV_FILE)
    except ImportError:
        pass

# Заглушки только для запуска через --host на чистой машине без .env проекта.
# setdefault не перезатирает реальные значения, подгруженные из .env выше.
os.environ.setdefault("BOT_TOKEN", "smoke-test")
os.environ.setdefault("DB_PASS", "smoke-test")

import httpx  # noqa: E402

from panel.xray_api import (  # noqa: E402
    MODE_LEGACY,
    MODE_V32,
    _apply_overrides_to_links,
    _base_url,
    _detect_mode,
    _detect_panel_version,
    _eligible_inbounds,
    _fetch_inbounds,
    _has_vless_tcp_reality,
    _index_inbounds,
    _is_v325_plus,
    _parse_json_field,
    _v32_add,
    _v32_attach,
    _v32_delete,
    _v32_detach,
    _v32_get,
    _v32_get_links,
    _v32_update_flow,
    get_auth_kwargs,
)

log = logging.getLogger("smoke_xray")


# ───────────── Reporter ─────────────
class Reporter:
    """Печатает [OK]/[WARN]/[FAIL] в одну колонку, считает фейлы."""

    def __init__(self) -> None:
        self.failed = 0
        self.warned = 0
        self.steps = 0
        self.t0 = time.time()

    def step(self, title: str) -> None:
        self.steps += 1
        print(f"\n[{self.steps:>2}] {title}")

    def ok(self, msg: str = "") -> None:
        print(f"     OK   {msg}".rstrip())

    def warn(self, msg: str) -> None:
        self.warned += 1
        print(f"     WARN {msg}")

    def fail(self, msg: str) -> None:
        self.failed += 1
        print(f"     FAIL {msg}")

    def info(self, msg: str) -> None:
        print(f"     ..   {msg}")

    def summary(self) -> int:
        dt = time.time() - self.t0
        status = "FAILED" if self.failed else ("OK with warnings" if self.warned else "OK")
        print(
            f"\n=== Result: {status} — {self.steps} checks, "
            f"{self.failed} failed, {self.warned} warned ({dt:.1f}s) ==="
        )
        return 1 if self.failed else 0


# ───────────── URL helpers ─────────────
def _parse_url(url: str) -> tuple[urllib.parse.ParseResult | None, str]:
    try:
        p = urllib.parse.urlparse(url)
    except (ValueError, AttributeError) as e:
        return None, f"parse error: {e}"
    if not p.scheme:
        return p, "missing scheme"
    if not p.hostname:
        return p, "missing hostname"
    if not p.port:
        return p, "missing port"
    return p, ""


# ───────────── Source loading ─────────────
async def _load_server_from_args(args) -> dict | None:
    if args.server_id or args.server_name:
        # лениво — иначе не получится без .env
        from core import db

        from stores.server_store import get_server, list_servers

        pool = await db.get_pool()
        async with pool.acquire() as conn:
            if args.server_id:
                return await get_server(conn, args.server_id)
            for s in await list_servers(conn):
                if s["name"] == args.server_name:
                    return s
        return None

    if not args.host:
        return None
    return {
        "id": 0,
        "name": args.host,
        "scheme": args.scheme,
        "host": args.host,
        "port": args.port,
        "base_path": args.base_path,
        "login": args.login or "",
        "password": args.password or "",
        "api_token": args.api_token or "",
        "client_host": args.client_host or "",
        "is_active": True,
    }


async def _safe_get_overrides(skip: bool) -> dict:
    if skip:
        return {}
    try:
        from stores.inbound_overrides_store import get_map

        return await get_map()
    except Exception as e:
        log.warning("Не удалось получить overrides (нет БД?): %s — использую пустой dict", e)
        return {}


# ───────────── Smoke flow ─────────────
async def run_smoke(server: dict, *, keep: bool, verbose: bool, tariff: str,
                    skip_overrides: bool) -> int:
    r = Reporter()
    # Формат email теперь повторяет per-device pattern {USER_SHORT}_{DEVICE_SHORT}
    # (7 + _ + 4 hex uppercase). Используем суффикс из timestamp, чтобы не
    # пересекаться с боевыми клиентами и с предыдущими прогонами.
    ts_suffix = f"{int(time.time()) & 0xFFFFFFF:07X}"  # 7 hex digits
    email = f"{ts_suffix}_TEST"
    base_url = _base_url(server)
    server_name = server.get("name") or server.get("host") or "<server>"

    print(f"=== Smoke test: {server_name} ({base_url}) ===")
    print(f"=== Test client email: {email} ===")

    async with httpx.AsyncClient(verify=False) as client:
        # 1. Auth
        r.step("Authentication")
        auth = await get_auth_kwargs(client, server)
        if not auth:
            r.fail("get_auth_kwargs вернул None — логин/пароль или API token не сработали")
            return r.summary()
        r.ok("Bearer token" if server.get("api_token") else "session cookie (login/password)")

        # 2. Mode detection
        r.step("API mode detection")
        mode = await _detect_mode(client, base_url, auth, server)
        r.ok(f"mode = {mode}")
        if mode == MODE_LEGACY:
            r.warn("Сервер в legacy режиме — оставшиеся проверки (v3.2 client API) пропускаются.")
            return r.summary()
        assert mode == MODE_V32

        # 3. Panel version
        r.step("Panel version detection")
        version = await _detect_panel_version(client, base_url, auth, server)
        if version is None:
            r.warn(
                "Версия не определена — оба эндпоинта (/server/status и "
                "/server/getPanelUpdateInfo) не отдали распознаваемую версию. "
                "Логика пойдёт по дефолту (< v3.2.5)."
            )
            v325 = False
        else:
            vstr = "v" + ".".join(str(x) for x in version)
            v325 = _is_v325_plus(version)
            r.ok(f"{vstr}  (v3.2.5+? {v325})")

        # 4. Inbounds list
        r.step("/panel/api/inbounds/list")
        inbounds = await _fetch_inbounds(client, base_url, auth, server_name)
        if not inbounds:
            r.fail("Список inbound'ов пуст")
            return r.summary()
        eligible = _eligible_inbounds(inbounds, tariff)
        r.ok(f"всего: {len(inbounds)}, подходящих: {len(eligible)}")
        if not eligible:
            r.fail("Нет eligible inbound'ов — клиента некуда добавлять")
            return r.summary()

        if verbose:
            _print_hysteria_diagnostics(inbounds)

        # Делим eligible на Reality vs non-Reality, чтобы покрыть flow transitions:
        #   add non-Reality   → flow=""
        #   attach Reality    → flow=xtls-rprx-vision  (3.2.5+ only)
        #   detach Reality    → flow=""
        # Если такого разделения нет — fallback на half/half.
        reality_ids, nonreality_ids = _split_by_reality(eligible)
        if reality_ids and nonreality_ids:
            first_batch = nonreality_ids
            second_batch = reality_ids
            r.info(f"split: non-Reality {first_batch} → +Reality {second_batch} → -Reality")
        else:
            ids = sorted({int(inb["id"]) for inb in eligible})
            if len(ids) >= 2:
                half = max(1, len(ids) // 2)
                first_batch, second_batch = ids[:half], ids[half:]
            else:
                first_batch, second_batch = ids, []
            if reality_ids:
                r.info("eligible — только Reality, flow ожидается = xtls-rprx-vision на всех шагах")
            else:
                r.info("eligible — без Reality, flow ожидается = пустой на всех шагах")

        by_id = {int(inb["id"]): inb for inb in eligible}

        added = False
        try:
            # 5. add (только на первую половину)
            r.step(f"/panel/api/clients/add  (inbounds: {first_batch})")
            ok, err = await _v32_add(
                client, base_url, auth, email, first_batch, client_uuid=None,
                eligible_inbounds=[by_id[i] for i in first_batch],
                version=version,
            )
            if not ok:
                r.fail(f"add failed: {err}")
                return r.summary()
            added = True
            r.ok(f"клиент создан на {len(first_batch)} inbound(ах)")

            # 6. get → проверка inboundIds + flow
            r.step("/panel/api/clients/get  (после add)")
            expected_flow = _expected_flow([by_id[i] for i in first_batch], v325)
            ok = await _check_get(r, client, base_url, auth, email,
                                  expect_ids=first_batch, expect_flow=expected_flow)
            if not ok:
                return r.summary()

            # 7-10: attach + flow_sync + check, detach + flow_sync + check (если есть second_batch)
            if second_batch:
                r.step(f"/panel/api/clients/{{email}}/attach  (inbounds: {second_batch})")
                ok, err = await _v32_attach(client, base_url, auth, email, second_batch)
                if not ok:
                    r.fail(f"attach failed: {err}")
                    return r.summary()
                r.ok(f"привязан к ещё {len(second_batch)} inbound(ам)")

                attached_inbounds = [by_id[i] for i in first_batch + second_batch]
                if v325:
                    r.step("/panel/api/clients/update/{email}  (flow sync после attach)")
                    target_flow = "xtls-rprx-vision" if _has_vless_tcp_reality(attached_inbounds) else ""
                    ok, err = await _v32_update_flow(client, base_url, auth, email,
                                                     target_flow, inbounds=inbounds)
                    if not ok:
                        r.fail(f"update_flow failed: {err}")
                        return r.summary()
                    r.ok(f"flow = {target_flow!r}")

                r.step("/panel/api/clients/get  (после attach + flow sync)")
                expected_flow = _expected_flow(attached_inbounds, v325)
                ok = await _check_get(
                    r, client, base_url, auth, email,
                    expect_ids=sorted(set(first_batch) | set(second_batch)),
                    expect_flow=expected_flow,
                )
                if not ok:
                    return r.summary()

                r.step(f"/panel/api/clients/{{email}}/detach  (inbounds: {second_batch})")
                ok, err = await _v32_detach(client, base_url, auth, email, second_batch)
                if not ok:
                    r.fail(f"detach failed: {err}")
                    return r.summary()
                r.ok(f"отвязан от {len(second_batch)} inbound(ов)")

                remaining_inbounds = [by_id[i] for i in first_batch]
                if v325:
                    r.step("/panel/api/clients/update/{email}  (flow sync после detach)")
                    target_flow = "xtls-rprx-vision" if _has_vless_tcp_reality(remaining_inbounds) else ""
                    ok, err = await _v32_update_flow(client, base_url, auth, email,
                                                     target_flow, inbounds=inbounds)
                    if not ok:
                        r.fail(f"update_flow failed: {err}")
                        return r.summary()
                    r.ok(f"flow = {target_flow!r}")

                r.step("/panel/api/clients/get  (после detach + flow sync)")
                expected_flow = _expected_flow(remaining_inbounds, v325)
                ok = await _check_get(r, client, base_url, auth, email,
                                      expect_ids=first_batch, expect_flow=expected_flow)
                if not ok:
                    return r.summary()
            else:
                r.warn("Только 1 eligible inbound — шаги attach/detach пропущены.")

            # 11. links
            r.step("/panel/api/clients/links/{email}")
            links, err = await _v32_get_links(client, base_url, auth, email)
            if err:
                r.fail(f"links failed: {err}")
                return r.summary()
            if not links:
                r.fail("links вернул пустой массив — на v3.2.5 это может быть симптомом "
                       "ужесточённой валидации (subId/identifiers).")
                return r.summary()
            r.ok(f"получено {len(links)} URL(ов)")
            if verbose:
                for u in links:
                    r.info(u)

            # 12. URL parsing
            r.step("URL parsing")
            bad = []
            for u in links:
                p, msg = _parse_url(u)
                if msg:
                    bad.append((u, msg))
            if bad:
                for u, m in bad:
                    r.fail(f"{u!r}: {m}")
            else:
                schemes = sorted({_parse_url(u)[0].scheme for u in links})
                r.ok(f"все {len(links)} URL(ов) валидны (schemes: {schemes})")

            # 13. URL ↔ inbound matching
            r.step("URL ↔ inbound matching (_index_inbounds)")
            by_key = _index_inbounds(inbounds)
            unmatched = []
            for u in links:
                p, _ = _parse_url(u)
                if p is None or not p.port:
                    continue
                key = (p.port, p.scheme.lower())
                if key not in by_key:
                    unmatched.append((u, f"no inbound for {key}"))
            if unmatched:
                for u, m in unmatched:
                    r.warn(f"{u!r}: {m}")
                r.warn(
                    "На v3.2.5 это может быть симптомом «Listen/bind IP exclusion "
                    "from subscription links» — формат URL изменился, твоя индексация "
                    "по (port, scheme) пролетает."
                )
            else:
                r.ok(f"все {len(links)} URL(ов) матчатся к inbound(ам) по (port, scheme)")

            # 14. Overrides apply
            r.step("Overrides application (_apply_overrides_to_links)")
            overrides = await _safe_get_overrides(skip_overrides)
            patched = _apply_overrides_to_links(links, server, inbounds, overrides)
            if len(patched) != len(links):
                r.fail(f"количество URL изменилось после overrides: {len(links)} → {len(patched)}")
            else:
                bad_patched = [u for u in patched if _parse_url(u)[1]]
                if bad_patched:
                    for u in bad_patched:
                        r.fail(f"невалидный URL после overrides: {u!r}")
                else:
                    diff = sum(1 for a, b in zip(links, patched, strict=False) if a != b)
                    r.ok(f"все URL валидны, override применился к {diff} ссылке(ам) (из {len(links)})")
                    if verbose and diff:
                        for a, b in zip(links, patched, strict=False):
                            if a != b:
                                r.info(f"before: {a}")
                                r.info(f"after:  {b}")

            # 15. del
            r.step("/panel/api/clients/del/{email}")
            if keep:
                r.warn("--keep: пропускаю удаление, клиент остаётся на сервере")
            else:
                ok, err = await _v32_delete(client, base_url, auth, email)
                if not ok:
                    r.fail(f"delete failed: {err}")
                else:
                    added = False
                    r.ok("клиент удалён")

            # 16. verify deletion
            if not keep:
                r.step("/panel/api/clients/get  (проверка удаления)")
                client_obj, _ids, err = await _v32_get(client, base_url, auth, email)
                if err:
                    # на v3.2.5+ может вернуть 404/ошибку вместо None — оба ок
                    r.ok(f"get вернул ошибку (это норма после delete): {err}")
                elif client_obj is not None:
                    r.fail(f"клиент всё ещё существует после delete: {client_obj}")
                else:
                    r.ok("get вернул None — клиент действительно удалён")

        finally:
            if added and not keep:
                # подстраховка — если упали где-то между add и del, чистим
                try:
                    await _v32_delete(client, base_url, auth, email)
                    print(f"     ..   cleanup: удалил {email}")
                except Exception as e:
                    print(f"     WARN cleanup failed for {email}: {e}")

    return r.summary()


async def _check_get(r: Reporter, client: httpx.AsyncClient, base_url: str,
                     auth: dict, email: str, *, expect_ids: list[int],
                     expect_flow: str | None = None) -> bool:
    """Делает /clients/get и сверяет inboundIds + flow с ожидаемым.
    expect_flow=None → flow не проверяем (на 3.2.0-3.2.4 он всегда "").
    Печатает в reporter и возвращает True если можно идти дальше."""
    client_obj, inbound_ids, err = await _v32_get(client, base_url, auth, email)
    if err:
        r.fail(f"get failed: {err}")
        return False
    if client_obj is None:
        r.fail("get вернул None — клиента не существует")
        return False
    got = sorted(int(i) for i in inbound_ids)
    want = sorted(int(i) for i in expect_ids)
    uuid_field = client_obj.get("id") or client_obj.get("uuid")
    sub_id = client_obj.get("subId")
    got_flow = (client_obj.get("flow") or "").strip()
    if got != want:
        r.fail(f"inboundIds не совпадают: ожидали {want}, получили {got}")
        return False
    if expect_flow is not None and got_flow != expect_flow:
        r.fail(f"flow не совпадает: ожидали {expect_flow!r}, получили {got_flow!r}")
        return False
    flow_part = f", flow={got_flow!r}" if expect_flow is not None else ""
    r.ok(f"inboundIds={got}, uuid={uuid_field!r}, subId={sub_id!r}{flow_part}")
    return True


def _split_by_reality(inbounds: list[dict]) -> tuple[list[int], list[int]]:
    """(reality_ids, nonreality_ids) — оба отсортированы, без дубликатов.
    Reality = VLESS+TCP+Reality (только эта комбинация требует flow=vision)."""
    reality, nonreality = set(), set()
    for inb in inbounds:
        iid = int(inb["id"])
        proto = (inb.get("protocol") or "").lower()
        stream = _parse_json_field(inb.get("streamSettings"))
        is_reality = (proto == "vless"
                      and stream.get("network") == "tcp"
                      and stream.get("security") == "reality")
        (reality if is_reality else nonreality).add(iid)
    return sorted(reality), sorted(nonreality)


def _expected_flow(inbounds: list[dict], v325: bool) -> str | None:
    """На 3.2.5+: 'xtls-rprx-vision' если есть VLESS+TCP+Reality, иначе ''.
    На 3.2.0-3.2.4: None (мы flow не выставляем, проверка не нужна)."""
    if not v325:
        return None
    return "xtls-rprx-vision" if _has_vless_tcp_reality(inbounds) else ""


def _print_hysteria_diagnostics(inbounds: list[dict]) -> None:
    """Распечатать streamSettings hysteria-инбаундов — для ручной проверки
    изменений формата в v3.2.5 (релиз: «Hysteria locked to QUIC transport with TLS»)."""
    hys = [inb for inb in inbounds
           if (inb.get("protocol") or "").lower().startswith("hysteria")]
    if not hys:
        return
    print("\n--- Hysteria inbound diagnostics (manual review of v3.2.5 format changes) ---")
    for inb in hys:
        print(f"  id={inb.get('id')} port={inb.get('port')} protocol={inb.get('protocol')!r}")
        print(f"    streamSettings = {inb.get('streamSettings')!r}")


# ───────────── CLI ─────────────
def _parse_cli() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    g_src = ap.add_argument_group("server source (выбрать один способ)")
    g_src.add_argument("--server-id", type=int, help="ID сервера в БД проекта")
    g_src.add_argument("--server-name", help="Имя сервера в БД проекта")
    g_src.add_argument("--host", help="Хост панели (без scheme и порта)")

    g = ap.add_argument_group("прямые параметры (если без --server-id/--server-name)")
    g.add_argument("--port", type=int, default=2053)
    g.add_argument("--scheme", default="https", choices=["http", "https"])
    g.add_argument("--base-path", default="", help="basePath панели (без слешей)")
    g.add_argument("--login", default="")
    g.add_argument("--password", default="")
    g.add_argument("--api-token", default="")
    g.add_argument("--client-host", default="", help="hostname для подстановки в URL")

    ap.add_argument("--keep", action="store_true",
                    help="не удалять тестового клиента (для ручной проверки)")
    ap.add_argument("--verbose", action="store_true",
                    help="печатать URL'ы и streamSettings hysteria")
    ap.add_argument("--tariff", default="Standard",
                    help="tariff для _eligible_inbounds (по умолчанию Standard)")
    ap.add_argument("--skip-overrides", action="store_true",
                    help="не загружать inbound overrides из БД")
    ap.add_argument("--log-level", default="WARNING",
                    help="DEBUG/INFO/WARNING/ERROR")
    return ap.parse_args()


async def _main_async(args: argparse.Namespace) -> int:
    server = await _load_server_from_args(args)
    if server is None:
        print(
            "ERROR: не нашёл сервер — укажи --server-id / --server-name или --host",
            file=sys.stderr,
        )
        return 2
    return await run_smoke(
        server,
        keep=args.keep,
        verbose=args.verbose,
        tariff=args.tariff,
        skip_overrides=args.skip_overrides,
    )


def main() -> int:
    args = _parse_cli()
    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    sys.exit(main())
