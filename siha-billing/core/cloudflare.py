"""Тонкий клиент Cloudflare DNS API (эпик доменов/IP, 2.4-CF).

Автопуш A-записей edge-домена в Cloudflare: приводим A-мультизапись домена к
desired-IP реестра (`stores.edge_domains.desired_a_records`) — list/create/update/
delete. ТОЛЬКО для `dns_provider='cloudflare'` (у Selectel API нет → A-записи
вбиваются вручную). Токен — `config.CF_API_TOKEN` (credstore, Zone.DNS Edit).

Ядро ЧИСТОЕ и покрыто тестами (`zone_candidates`/`reconcile_a_records`/
`summary_line`); async-слой (httpx к api.cloudflare.com через общий
`get_external_client`) зовёт их же — план всегда считается `reconcile_a_records`
(тест=бой для диффа). dry_run по умолчанию; каждое изменение — отдельным вызовом,
ошибка одного не рвёт остальные (копим в errors).

⚠️ proxied — из карточки домена (`edge_domains.proxied`): для roundRobin по IP нод
нужен DNS-only (proxied=False, grey cloud), иначе CF встанет прокси и спрячет IP.
"""
from __future__ import annotations

import logging

from core import config
from core.http_client import get_external_client

log = logging.getLogger(__name__)

CF_API = "https://api.cloudflare.com/client/v4"
_TIMEOUT = 15.0


class CloudflareError(Exception):
    """Ошибка CF API (не-2xx или success=false) — с распарсенным сообщением CF."""


# ───────────────────────── Чистые функции (тест=бой) ─────────────────────────
def zone_candidates(domain: str) -> list[str]:
    """Кандидаты CF-зоны для домена, от САМОЙ специфичной к общей (метки с точкой).
    `cdn1.edge.invalid` → `['cdn1.edge.invalid', 'edge.invalid']`. Перебираем в CF, берём
    первую существующую (= зону, доступную токену) — без зашитого public-suffix.
    Одну TLD-метку не возвращаем (зоной быть не может)."""
    d = (domain or "").strip().strip(".").lower()
    if not d or "." not in d:
        return []
    labels = d.split(".")
    out: list[str] = []
    for i in range(len(labels) - 1):          # до предпоследней метки включительно
        cand = ".".join(labels[i:])
        if "." in cand:
            out.append(cand)
    return out


def reconcile_a_records(desired_ips, existing, *, proxied: bool) -> dict:
    """План приведения A-мультизаписи домена к desired. Каждый IP — ОТДЕЛЬНАЯ CF-
    запись (type A, одинаковый name, разный content). `existing` — текущие A-записи
    имени `[{id, content, proxied}]`. Матч по content (IP):
      • желаемый IP без записи            → create;
      • желаемый IP есть, proxied не тот  → update (PATCH proxied);
      • желаемый IP есть, proxied тот     → unchanged;
      • лишний IP (не в desired)          → delete (все записи этого content);
      • дубли того же желаемого IP         → delete лишних (оставляем одну).
    Возврат: {create:[ip], update:[{id,ip,proxied}], delete:[{id,content}],
    unchanged:[ip]}. Чистая (тест=бой: боевой пуш считает план ЭТОЙ функцией)."""
    want: list[str] = []
    seen: set[str] = set()
    for ip in (desired_ips or []):
        s = str(ip or "").strip()
        if s and s not in seen:
            seen.add(s)
            want.append(s)
    want_set = set(want)

    # A и CNAME несовместимы на одном имени → любой CNAME сносим (напр. домен
    # переключили с CNAME-режима обратно на A). existing может нести оба типа.
    create: list[str] = []
    update: list[dict] = []
    delete: list[dict] = [{"id": r.get("id"), "content": r.get("content")}
                          for r in (existing or []) if r.get("type") == "CNAME"]
    unchanged: list[str] = []

    groups: dict[str, list[dict]] = {}
    for r in (existing or []):
        if (r.get("type") or "A") != "A":
            continue
        c = str(r.get("content") or "").strip()
        if c:
            groups.setdefault(c, []).append(r)

    for ip in want:
        recs = groups.get(ip) or []
        if not recs:
            create.append(ip)
            continue
        keep = recs[0]
        if bool(keep.get("proxied")) != bool(proxied):
            update.append({"id": keep.get("id"), "ip": ip, "proxied": bool(proxied)})
        else:
            unchanged.append(ip)
        for extra in recs[1:]:                # дубли этого IP — снять лишние
            delete.append({"id": extra.get("id"), "content": ip})

    for c, recs in groups.items():            # записи с content не из desired
        if c not in want_set:
            for r in recs:
                delete.append({"id": r.get("id"), "content": c})

    return {"create": create, "update": update, "delete": delete, "unchanged": unchanged}


def reconcile_cname(target: str, existing, *, proxied: bool) -> dict:
    """План приведения имени к ОДНОМУ CNAME → `target`. `existing` — все записи
    имени (A и CNAME). CNAME и A несовместимы → ВСЕ A-записи сносим; из CNAME
    оставляем одну (на target), лишние удаляем. Матч без завершающей точки, lower.
    Возврат тот же формат, что `reconcile_a_records` (update: [{id,target,proxied}]).
    Чистая (тест=бой)."""
    tgt = str(target or "").strip().rstrip(".").lower()
    create: list[str] = []
    update: list[dict] = []
    delete: list[dict] = []
    unchanged: list[str] = []
    cnames = [r for r in (existing or []) if r.get("type") == "CNAME"]
    for r in (existing or []):                        # A несовместим с CNAME → снести
        if (r.get("type") or "A") == "A":
            delete.append({"id": r.get("id"), "content": r.get("content")})
    if not cnames:
        create.append(tgt)
    else:
        keep = cnames[0]
        cur = str(keep.get("content") or "").strip().rstrip(".").lower()
        if cur == tgt and bool(keep.get("proxied")) == bool(proxied):
            unchanged.append(tgt)
        else:
            update.append({"id": keep.get("id"), "target": tgt, "proxied": bool(proxied)})
        for extra in cnames[1:]:                      # лишние CNAME — снять
            delete.append({"id": extra.get("id"), "content": extra.get("content")})
    return {"create": create, "update": update, "delete": delete, "unchanged": unchanged}


def summary_line(result: dict) -> str:
    """Человекочитаемая сводка результата пуша (для алерта/аудита)."""
    if result.get("error"):
        return str(result["error"])
    plan = result.get("plan") or {}
    zone = result.get("zone") or "?"
    tail = " (dry-run)" if result.get("dry_run") else (" — применено" if result.get("applied") else "")
    return (f"Зона {zone}: создать {len(plan.get('create') or [])}, "
            f"обновить {len(plan.get('update') or [])}, "
            f"удалить {len(plan.get('delete') or [])}, "
            f"без изменений {len(plan.get('unchanged') or [])}{tail}")


# ───────────────────────── Async-слой (httpx к CF API) ───────────────────────
def _headers() -> dict:
    return {"Authorization": f"Bearer {config.CF_API_TOKEN or ''}",
            "Content-Type": "application/json"}


def _cf_json(resp, what: str) -> dict:
    """Разобрать ответ CF (`{success, errors, result}`). Не-2xx / success=false →
    CloudflareError с сообщением CF. 401/403 — явная подсказка про токен/скоуп."""
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        data = {}
    if resp.status_code // 100 != 2 or not data.get("success", False):
        errs = data.get("errors") or []
        msg = "; ".join(str(e.get("message") or e) for e in errs) if errs else f"HTTP {resp.status_code}"
        if resp.status_code in (401, 403):
            msg = f"{msg} (токен невалиден или без нужного скоупа Zone.DNS Edit / Zone.Read)"
        raise CloudflareError(f"{what}: {msg}")
    return data


async def _resolve_zone(client, domain: str) -> tuple[str, str] | None:
    """(zone_id, zone_name) первой зоны-кандидата, доступной токену; иначе None."""
    for cand in zone_candidates(domain):
        resp = await client.get(f"{CF_API}/zones", params={"name": cand},
                                headers=_headers(), timeout=_TIMEOUT)
        data = _cf_json(resp, f"zones?name={cand}")
        res = data.get("result") or []
        if res:
            return res[0]["id"], res[0].get("name") or cand
    return None


async def _list_records(client, zone_id: str, name: str) -> list[dict]:
    """ВСЕ записи имени в зоне (A и CNAME — для корректного переключения режимов),
    с пагинацией."""
    out: list[dict] = []
    page = 1
    while True:
        resp = await client.get(
            f"{CF_API}/zones/{zone_id}/dns_records",
            params={"name": name, "per_page": 100, "page": page},
            headers=_headers(), timeout=_TIMEOUT)
        data = _cf_json(resp, "dns_records.list")
        out.extend(data.get("result") or [])
        info = data.get("result_info") or {}
        if page >= int(info.get("total_pages") or 1):
            break
        page += 1
    return out


async def _create_a(client, zone_id: str, name: str, ip: str, proxied: bool) -> None:
    resp = await client.post(
        f"{CF_API}/zones/{zone_id}/dns_records", headers=_headers(), timeout=_TIMEOUT,
        json={"type": "A", "name": name, "content": ip, "proxied": bool(proxied), "ttl": 1})
    _cf_json(resp, f"create {ip}")


async def _update_a(client, zone_id: str, rec_id: str, ip: str, proxied: bool) -> None:
    # Меняем только proxied (content/ip у совпавшей записи уже верный). PATCH.
    resp = await client.patch(
        f"{CF_API}/zones/{zone_id}/dns_records/{rec_id}", headers=_headers(),
        timeout=_TIMEOUT, json={"proxied": bool(proxied)})
    _cf_json(resp, f"update {ip}")


async def _create_cname(client, zone_id: str, name: str, target: str, proxied: bool) -> None:
    resp = await client.post(
        f"{CF_API}/zones/{zone_id}/dns_records", headers=_headers(), timeout=_TIMEOUT,
        json={"type": "CNAME", "name": name, "content": target, "proxied": bool(proxied), "ttl": 1})
    _cf_json(resp, f"create CNAME→{target}")


async def _update_cname(client, zone_id: str, rec_id: str, target: str, proxied: bool) -> None:
    # CNAME-цель могла поменяться → PATCH content+proxied.
    resp = await client.patch(
        f"{CF_API}/zones/{zone_id}/dns_records/{rec_id}", headers=_headers(),
        timeout=_TIMEOUT, json={"content": target, "proxied": bool(proxied)})
    _cf_json(resp, f"update CNAME→{target}")


async def _delete_a(client, zone_id: str, rec_id: str, content: str = "") -> None:
    resp = await client.delete(
        f"{CF_API}/zones/{zone_id}/dns_records/{rec_id}", headers=_headers(), timeout=_TIMEOUT)
    _cf_json(resp, f"delete {content or rec_id}")


async def push_domain_a_records(domain: str, desired_ips, *, proxied: bool = False,
                                dry_run: bool = True) -> dict:
    """Привести A-записи `domain` в Cloudflare к `desired_ips`. Резолв зоны →
    текущие A → `reconcile_a_records` → (если не dry_run) применить. Возврат:
    {ok, domain, zone, dry_run, applied, proxied, plan:{create,update,delete,
    unchanged}, errors:[...], error?}. НЕ бросает — ошибки в полях."""
    base = {"domain": domain, "dry_run": bool(dry_run), "proxied": bool(proxied)}
    if not (config.CF_API_TOKEN or ""):
        return {"ok": False, **base, "error": "CF_API_TOKEN не задан (credstore, только sihaadmin)"}
    want = [str(ip).strip() for ip in (desired_ips or []) if str(ip).strip()]
    if not want:
        return {"ok": False, **base, "error": "нет целевых IP у домена"}
    client = await get_external_client()
    try:
        zone = await _resolve_zone(client, domain)
    except CloudflareError as e:
        return {"ok": False, **base, "error": str(e)}
    except Exception as e:  # noqa: BLE001 — сеть/таймаут
        return {"ok": False, **base, "error": f"сеть CF: {type(e).__name__}: {e}"}
    if not zone:
        return {"ok": False, **base,
                "error": f"CF-зона для {domain} не найдена (токен без доступа к зоне?)"}
    zone_id, zone_name = zone
    base["zone"] = zone_name
    try:
        existing = await _list_records(client, zone_id, domain)
    except CloudflareError as e:
        return {"ok": False, **base, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, **base, "error": f"сеть CF: {type(e).__name__}: {e}"}

    plan = reconcile_a_records(want, existing, proxied=proxied)
    plan_view = {"create": plan["create"],
                 "update": [u["ip"] for u in plan["update"]],
                 "delete": [d["content"] for d in plan["delete"]],
                 "unchanged": plan["unchanged"]}
    if dry_run:
        return {"ok": True, **base, "applied": False, "plan": plan_view}

    errors: list[str] = []
    for ip in plan["create"]:
        try:
            await _create_a(client, zone_id, domain, ip, proxied)
        except Exception as e:  # noqa: BLE001
            errors.append(f"create {ip}: {e}")
    for u in plan["update"]:
        try:
            await _update_a(client, zone_id, u["id"], u["ip"], proxied)
        except Exception as e:  # noqa: BLE001
            errors.append(f"update {u['ip']}: {e}")
    for d in plan["delete"]:
        try:
            await _delete_a(client, zone_id, d["id"], d["content"])
        except Exception as e:  # noqa: BLE001
            errors.append(f"delete {d['content']}: {e}")

    log.info("cf push A domain=%s zone=%s create=%s update=%s delete=%s errors=%s",
             domain, zone_name, len(plan["create"]), len(plan["update"]),
             len(plan["delete"]), len(errors))
    return {"ok": not errors, **base, "applied": True, "plan": plan_view, "errors": errors}


async def push_domain_cname(domain: str, target: str, *, proxied: bool = False,
                            dry_run: bool = True) -> dict:
    """Привести имя `domain` к ОДНОМУ CNAME → `target` (A-записи сносятся — CNAME и A
    несовместимы). Резолв зоны → все записи → `reconcile_cname` → (если не dry_run)
    применить. Формат ответа как у `push_domain_a_records` (plan.update — список
    целей). НЕ бросает."""
    base = {"domain": domain, "dry_run": bool(dry_run), "proxied": bool(proxied),
            "cname": (target or "").strip()}
    if not (config.CF_API_TOKEN or ""):
        return {"ok": False, **base, "error": "CF_API_TOKEN не задан (credstore, только sihaadmin)"}
    if not (target or "").strip():
        return {"ok": False, **base, "error": "пустая цель CNAME"}
    client = await get_external_client()
    try:
        zone = await _resolve_zone(client, domain)
    except CloudflareError as e:
        return {"ok": False, **base, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, **base, "error": f"сеть CF: {type(e).__name__}: {e}"}
    if not zone:
        return {"ok": False, **base,
                "error": f"CF-зона для {domain} не найдена (токен без доступа к зоне?)"}
    zone_id, zone_name = zone
    base["zone"] = zone_name
    try:
        existing = await _list_records(client, zone_id, domain)
    except CloudflareError as e:
        return {"ok": False, **base, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, **base, "error": f"сеть CF: {type(e).__name__}: {e}"}

    plan = reconcile_cname(target, existing, proxied=proxied)
    plan_view = {"create": plan["create"],
                 "update": [u["target"] for u in plan["update"]],
                 "delete": [d["content"] for d in plan["delete"]],
                 "unchanged": plan["unchanged"]}
    if dry_run:
        return {"ok": True, **base, "applied": False, "plan": plan_view}

    errors: list[str] = []
    for d in plan["delete"]:                   # сначала снять A (иначе CNAME не создать)
        try:
            await _delete_a(client, zone_id, d["id"], d["content"])
        except Exception as e:  # noqa: BLE001
            errors.append(f"delete {d['content']}: {e}")
    for tgt in plan["create"]:
        try:
            await _create_cname(client, zone_id, domain, tgt, proxied)
        except Exception as e:  # noqa: BLE001
            errors.append(f"create CNAME {tgt}: {e}")
    for u in plan["update"]:
        try:
            await _update_cname(client, zone_id, u["id"], u["target"], proxied)
        except Exception as e:  # noqa: BLE001
            errors.append(f"update CNAME {u['target']}: {e}")

    log.info("cf push CNAME domain=%s zone=%s target=%s create=%s update=%s delete=%s errors=%s",
             domain, zone_name, target, len(plan["create"]), len(plan["update"]),
             len(plan["delete"]), len(errors))
    return {"ok": not errors, **base, "applied": True, "plan": plan_view, "errors": errors}


def records_to_delete(existing) -> list[dict]:
    """ТОЛЬКО A/CNAME-записи имени (при удалении edge-домена снимаем их, но НЕ трогаем
    TXT/MX/AAAA/NS и прочее на том же имени — чтобы удаление домена не снесло чужое).
    Чистая (тест=бой: `delete_domain_records` снимает ровно этот набор)."""
    return [r for r in (existing or []) if (r.get("type") or "A") in ("A", "CNAME")]


async def delete_domain_records(domain: str, *, dry_run: bool = True) -> dict:
    """Снять ВСЕ A/CNAME-записи имени `domain` в Cloudflare (при удалении edge-домена:
    `push_domain_a_records([])` отказывается — «нет целевых IP», поэтому отдельная
    функция). Резолв зоны → все записи → удалить каждую. НЕ бросает — ошибки в полях.
    Возврат: {ok, domain, zone, dry_run, applied, plan:{delete:[content]}, errors}.
    `ok=True` и при ПУСТОМ наборе (нечего снимать = уже чисто = успех)."""
    base = {"domain": domain, "dry_run": bool(dry_run)}
    if not (config.CF_API_TOKEN or ""):
        return {"ok": False, **base, "error": "CF_API_TOKEN не задан (credstore, только sihaadmin)"}
    client = await get_external_client()
    try:
        zone = await _resolve_zone(client, domain)
    except CloudflareError as e:
        return {"ok": False, **base, "error": str(e)}
    except Exception as e:  # noqa: BLE001 — сеть/таймаут
        return {"ok": False, **base, "error": f"сеть CF: {type(e).__name__}: {e}"}
    if not zone:
        return {"ok": False, **base,
                "error": f"CF-зона для {domain} не найдена (токен без доступа к зоне?)"}
    zone_id, zone_name = zone
    base["zone"] = zone_name
    try:
        existing = await _list_records(client, zone_id, domain)
    except CloudflareError as e:
        return {"ok": False, **base, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, **base, "error": f"сеть CF: {type(e).__name__}: {e}"}
    victims = records_to_delete(existing)
    plan_view = {"delete": [str(r.get("content") or "") for r in victims]}
    if dry_run:
        return {"ok": True, **base, "applied": False, "plan": plan_view}
    errors: list[str] = []
    for r in victims:
        try:
            await _delete_a(client, zone_id, r.get("id"), r.get("content") or "")
        except Exception as e:  # noqa: BLE001
            errors.append(f"delete {r.get('content')}: {e}")
    log.info("cf delete-all domain=%s zone=%s removed=%s errors=%s",
             domain, zone_name, len(victims), len(errors))
    return {"ok": not errors, **base, "applied": True, "plan": plan_view, "errors": errors}
