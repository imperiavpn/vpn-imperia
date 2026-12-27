"""Pure reconciliation rules for local DNS simulation."""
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

def records_to_delete(existing) -> list[dict]:
    """ТОЛЬКО A/CNAME-записи имени (при удалении edge-домена снимаем их, но НЕ трогаем
    TXT/MX/AAAA/NS и прочее на том же имени — чтобы удаление домена не снесло чужое).
    Чистая (тест=бой: `delete_domain_records` снимает ровно этот набор)."""
    return [r for r in (existing or []) if (r.get("type") or "A") in ("A", "CNAME")]
