"""Чистая логика чистки клиентов на нодах (short_uuid, ноя-2026).

Задача (`scripts/cleanup_node_ids.py`): пройти по нодам и:
  1. снести ВСЕ `<email>(old)` клиенты (длинный id, оставленный для не-обновивших
     участников мульти-подписки) — ПРИНУДИТЕЛЬНО;
  2. у МИГРИРОВАННОГО устройства (`client_uuid` задан = короткий), висящего на ноде
     под ДЛИННЫМ id, пере-повесить под коротким (как `heal_short_uuid_nodes.py`);
  3. НЕмигрированное устройство (длинный id, `client_uuid=NULL`) НЕ мигрируем силой
     (это оборвало бы клиента с длинным id в приложении) — а если оно БЕЗДЕЙСТВУЕТ
     (нет онлайна / создано давно И нет будущего оплаченного периода) — удаляем.

🔒 Трогаем ТОЛЬКО emails per-device формата `^[0-9A-F]{7}_[0-9A-F]{4}$` и их `(old)`-
вариант. Всё прочее (`lifeline`/`bridge-vision`/`TEST`/любой ручной клиент) → `other`
→ не трогаем. Так skip-список выполняется ПО ПОСТРОЕНИЮ, а не перечислением.

Только чистые решения (тест=бой) — ни git, ни панелей, ни БД.
"""
from __future__ import annotations

import re

# Per-device email = user_short(7 hex) + '_' + device_short(4 hex), регистр любой.
_DEVICE_EMAIL = re.compile(r"^[0-9A-Fa-f]{7}_[0-9A-Fa-f]{4}$")
_OLD_EMAIL = re.compile(r"^([0-9A-Fa-f]{7}_[0-9A-Fa-f]{4})\(old\)$")


def classify_email(email) -> str:
    """'device' | 'old' | 'other'. 'other' — спец/ручной клиент (lifeline/bridge-vision/
    TEST/прочее) → НЕ трогаем."""
    e = str(email or "").strip()
    if _OLD_EMAIL.match(e):
        return "old"
    if _DEVICE_EMAIL.match(e):
        return "device"
    return "other"


def canonical_of_old(email) -> str:
    """'<canon>(old)' → '<canon>'. Не (old) → ''."""
    m = _OLD_EMAIL.match(str(email or "").strip())
    return m.group(1) if m else ""


def effective_id(device_id, client_uuid) -> str:
    """Эффективный vless-id на ноде = client_uuid (после миграции) либо device_id."""
    cu = str(client_uuid or "").strip()
    return cu or str(device_id or "").strip()


def node_client_action(email, node_id, device) -> str:
    """Что делать с клиентом (email, node_id) на НОДЕ. device — запись БД по
    каноническому email (dict с device_id/client_uuid) ИЛИ None.
      • 'skip'       — не per-device email → не трогаем;
      • 'delete_old' — email = '<canon>(old)' → снести с ноды (принудительно);
      • 'orphan'     — per-device email, но устройства в БД нет → только отчёт;
      • 'ok'         — node_id уже = эффективный id (идемпотентно);
      • 'heal'       — МИГРИРОВАННОЕ (client_uuid задан), но node_id ≠ короткого →
                       пере-повесить под коротким;
      • 'drift'      — иной рассинхрон у немигрированного (отчёт, не трогаем авто)."""
    kind = classify_email(email)
    if kind == "other":
        return "skip"
    if kind == "old":
        return "delete_old"
    if not device:
        return "orphan"
    eff = effective_id(device.get("device_id"), device.get("client_uuid"))
    if str(node_id) == eff:
        return "ok"
    if str(device.get("client_uuid") or "").strip():
        return "heal"
    return "drift"


def node_id_state(node_id, device) -> str:
    """Состояние КАНОНИЧЕСКОГО клиента на ОДНОЙ ноде по его id там (`node_id` —
    то, что в панели `settings.clients[].id`; None = клиента на ноде нет):
      • 'missing' — на ноде нет;
      • 'short'   — node_id == короткий `client_uuid` (мигрировано верно);
      • 'long'    — node_id == длинный `device_id` (у МИГРИРОВАННОГО = ДРИФТ, у
                    немигрированного = норма);
      • 'other'   — id не совпал ни с коротким, ни с длинным (посторонний/странный).
    Чистая (тест=бой)."""
    if node_id is None:
        return "missing"
    nid = str(node_id).strip()
    did = str(device.get("device_id") or "").strip()
    cu = str(device.get("client_uuid") or "").strip()
    if cu and nid == cu:
        return "short"
    if did and nid == did:
        return "long"
    return "other"


def diag_device(device, assigned_sids, panel_by_sid, *, old_email_by_sid=None) -> dict:
    """Сводка по устройству across его assigned-нод (для диагностики). device —
    {device_id, client_uuid, user_count, email}. panel_by_sid — {sid: {email: id}}
    (None = нода недоступна, пропускаем). old_email_by_sid — не нужен (вычисляем из
    panel по email+'(old)'). Возвращает чистый dict со списками sid по состояниям +
    флаги `drift`/`incomplete`/`migrated`/`multi`. Ни IO, ни БД — тест=бой."""
    email = str(device.get("email") or "").strip()
    old_email = (email + "(old)") if email else ""
    cu = str(device.get("client_uuid") or "").strip()
    migrated = bool(cu)
    multi = _is_multi(device.get("user_count"))
    states: dict = {"short": [], "long": [], "missing": [], "other": [], "unreachable": []}
    old_sids: list = []
    for sid in sorted({int(x) for x in (assigned_sids or [])}):
        panel = (panel_by_sid or {}).get(sid)
        if panel is None:
            states["unreachable"].append(sid)
            continue
        st = node_id_state(panel.get(email), device)
        states[st].append(sid)
        if old_email and old_email in panel:
            old_sids.append(sid)
    # ДРИФТ = мигрированное устройство с длинным id на какой-либо доступной ноде.
    drift_sids = states["long"] if migrated else []
    reachable = len(states["short"]) + len(states["long"]) + len(states["other"]) + len(states["missing"])
    # Неполная миграция = мигрировано, но НЕ на всех доступных assigned коротко.
    incomplete = migrated and reachable > 0 and len(states["short"]) < reachable
    return {
        "email": email, "migrated": migrated, "multi": multi,
        "short_sids": states["short"], "long_sids": states["long"],
        "missing_sids": states["missing"], "other_sids": states["other"],
        "unreachable_sids": states["unreachable"], "old_sids": old_sids,
        "drift_sids": drift_sids, "incomplete": incomplete,
    }


def _is_multi(user_count) -> bool:
    try:
        return int(user_count) > 1
    except (TypeError, ValueError):
        return False


def should_delete_inactive(client_uuid, last_online_at, created_at, expires_at,
                           now, threshold_days: int = 30) -> bool:
    """Удалять ли НЕмигрированное БЕЗДЕЙСТВУЮЩЕЕ устройство. True ТОЛЬКО если:
      • не мигрировано (`client_uuid` пуст) — мигрированные тут не трогаем;
      • нет будущего оплаченного/бонусного периода (`expires_at` в прошлом/пусто) —
        чтобы не снести оплаченное;
      • «последняя активность» (онлайн, иначе дата создания — новое НЕ трогаем)
        старше `threshold_days`.
    Все даты — datetime, единообразно (aware/naive) у вызывающего."""
    if str(client_uuid or "").strip():
        return False
    if expires_at is not None and now is not None and expires_at > now:
        return False
    ref = last_online_at or created_at
    if ref is None or now is None:
        return False
    try:
        age_days = (now - ref).total_seconds() / 86400.0
    except (TypeError, ValueError, AttributeError):
        return False
    return age_days >= max(0, int(threshold_days))
