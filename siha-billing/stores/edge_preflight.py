"""edge_preflight.py — pre-flight проверка нод edge-домена (эпик доменов/IP).

Перед постановкой A-записей нод в DNS (round-robin) проверяем, что КАЖДАЯ
нода-цель реально отдаёт edge-домен правильно: верный серт (SNI edge-домена, а не
маскировка) + запрос доходит до мастера (не 502/не петля). Делается curl'ом С
МАСТЕРА — ровно как проверяли руками:
    curl --resolve <domain>:443:<ip> https://<domain><probe>
Ловит мульти-IP/битый-серт (SSL fail) и петлю/недоступность (502/timeout) ДО того,
как клиенты попадут на сломанную ноду — «чтобы не падали тикеты».

Чистые (тест=бой): `probe_path`, `classify_probe`, `summarize`. Сетевой ран
(subprocess curl, bounded concurrency) — `run_preflight`.
"""
from __future__ import annotations

import asyncio

from stores.edge_proxy import proxy_location

# curl exit codes, которые трактуем как проблему с сертом/TLS (а не 502/недоступ).
_CURL_SSL_RC = (35, 51, 53, 54, 58, 59, 60, 77, 83)   # connect/verify/cert/name/pinning
_CURL_NETWORK_RC = (6, 7, 28)                          # resolve/connect/timeout


def probe_path(purpose: str, sub_path: str) -> str:
    """Путь для проб-запроса по назначению домена. site/tg_app → '/';
    sub/cdn → '/<SUB_PATH>/__preflight' (мастер вернёт 404 на несуществующее
    устройство — это ОК: главное, что ответил мастер, а не нода/маскировка)."""
    loc = proxy_location(purpose, sub_path)
    return loc if loc == "/" else loc + "__preflight"


def classify_probe(returncode: int, http_code: int) -> tuple[str, str]:
    """(status, человекочитаемая причина) из кода возврата curl + HTTP-кода.

    status:
      ok          — цепочка нода→мастер жива (серт верный, мастер ответил);
      cert_fail   — TLS/серт не для этого домена (мульти-IP/битый серт);
      proxy_fail  — 502/503/504: нода не достучалась до мастера (петля/мастер лёг);
      unreachable — порт закрыт/таймаут/не резолвится;
      http_other  — ответ есть, но код неожиданный (5xx кроме 502-504).
    Любой валидный HTTP 2xx/3xx/4xx = ok (мастер ответил → цепочка доказана)."""
    if returncode == 0:
        if 200 <= http_code < 500:
            return "ok", f"HTTP {http_code}"
        if http_code in (502, 503, 504):
            return "proxy_fail", f"HTTP {http_code} — нода не достучалась до мастера (петля/мастер лёг)"
        return "http_other", f"HTTP {http_code}"
    if returncode in _CURL_SSL_RC:
        return "cert_fail", "серт не для этого домена (SNI mismatch) — мульти-IP/битый серт"
    if returncode in _CURL_NETWORK_RC:
        return "unreachable", "нет ответа (не резолвится/порт закрыт/таймаут)"
    return "unreachable", f"curl rc={returncode}"


def summarize(results) -> dict:
    """Сводка: {total, ok, fail, all_ok}. all_ok — все цели ok (можно ставить A-записи)."""
    total = len(results)
    ok = sum(1 for r in results if r.get("status") == "ok")
    return {"total": total, "ok": ok, "fail": total - ok,
            "all_ok": total > 0 and ok == total}


def sort_results(results) -> list:
    """Проблемные — вперёд (чтобы сразу видеть сломанные ноды), мастер последним среди ok."""
    return sorted(results, key=lambda r: (r.get("status") == "ok",
                                          bool(r.get("is_master")), r.get("ip") or ""))


async def _probe_one(domain: str, ip: str, path: str, *, timeout: int,
                     curl: str = "curl") -> tuple[int, int]:
    """Один curl --resolve <domain>:443:<ip> → (returncode, http_code). Не бросает."""
    argv = [curl, "-sS", "-o", "/dev/null", "-w", "%{http_code}",
            "--resolve", f"{domain}:443:{ip}", f"https://{domain}{path}",
            "--max-time", str(int(timeout))]
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout + 4)
    except TimeoutError:
        if proc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        return 28, 0
    except Exception:  # noqa: BLE001 — нет curl и т.п.
        return -1, 0
    rc = proc.returncode if proc.returncode is not None else -1
    try:
        code = int((out or b"").decode("ascii", "ignore").strip() or "0")
    except ValueError:
        code = 0
    return rc, code


async def run_preflight(domain: str, targets, *, purpose: str, sub_path: str,
                        timeout: int = 6, concurrency: int = 10, verify_target=None) -> list[dict]:
    """Проверить КАЖДУЮ цель (`targets` — [{ip, server_id, is_master, name?}]) curl'ом
    с мастера. Параллельно (ограничение `concurrency`). Возвращает список результатов
    с classify. Чистого состояния не держит; сеть — единственный сайд-эффект."""
    from stores.node_orchestrator import run_bulk
    path = probe_path(purpose, sub_path) if verify_target is None else None

    async def _one(t: dict) -> dict:
        if verify_target is not None:
            try:
                async with asyncio.timeout(timeout):
                    await verify_target(t)
                return dict(t, ok=True, status="ok", reason="TLS и адрес отправителя проверены")
            except ValueError as exc:
                return dict(t, ok=False, status="proxy_fail", reason=str(exc))
        rc, code = await _probe_one(domain, t["ip"], path, timeout=timeout)
        status, reason = classify_probe(rc, code)
        return {"ip": t["ip"], "server_id": t.get("server_id"),
                "is_master": bool(t.get("is_master")), "name": t.get("name") or "",
                "status": status, "reason": reason, "http_code": code, "rc": rc}

    results = await run_bulk(list(targets), _one, operation="edge-preflight",
                             limit=max(1, min(10, concurrency)),
                             failure=lambda t, reason: dict(t, ok=False, status="proxy_fail", reason=reason))
    return sort_results(list(results))
