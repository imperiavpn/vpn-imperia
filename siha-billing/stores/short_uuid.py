"""short_uuid.py — ленивая миграция существующих длинных device_id на короткий
HEX12 vless-id НА НОДАХ, БЕЗ смены URL подписки (ноль disruption).

Замысел (окт-2026, анти-ТСПУ). ТСПУ блокирует длинные UUID. Новые устройства уже
короткие (`SHORT_UUID_ENABLED`, device_id=HEX12). Существующие длинные мигрируем
ЛЕНИВО и НЕВИДИМО: на /sub-рефреше (cache-miss) меняем vless-id клиента НА НОДАХ
длинный→HEX12, а URL подписки (`device_id`) оставляем длинным. Клиент ничего не
замечает — он и так читает id из панельных ссылок ноды. Полный шорт URL позже,
когда юзер сам нажмёт «Обновить ключ» (`update_device_key`: device_id→HEX12 +
переимпорт).

Разделение (новая колонка `devices.client_uuid`):
  • `device_id`    = компонент URL подписки (может остаться длинным),
  • `client_uuid`  = vless-id на нодах (HEX12 после миграции; NULL = ещё device_id).
Эффективный vless-id = `client_uuid or device_id`. Нода — источник правды для
СУЩЕСТВУЮЩЕГО клиента (sync по email НЕ перезаписывает его id — см.
`_v32_sync_attachments`), поэтому /sub отдаёт то, что на ноде. `client_uuid` нужен,
чтобы ПЕРЕ-создание клиента (reconnect/reconcile/add) не вернуло длинный device_id.

Мульти-пользователь (N-HWID, `user_count>1`): перед сменой канонического клиента
на короткий держим старый ДЛИННЫЙ id живым под email «<email>(old)», чтобы ещё не
обновившиеся клиенты (другие устройства той же подписки) не отвалились. Владелец
удаляет `(old)`-клиентов вручную позже.

Все функции чистые (тест=бой).
"""
from __future__ import annotations

from core import utils as _utils


def effective_vless_id(device_id: str, client_uuid: str | None) -> str:
    """vless-id клиента на нодах: `client_uuid` (после миграции) либо `device_id`
    (легаси/новые короткие). Пустой/пробельный client_uuid → device_id."""
    cu = (client_uuid or "").strip()
    return cu or device_id


def needs_node_migration(device_id: str, client_uuid: str | None, *,
                         enabled: bool, is_debug: bool = False) -> bool:
    """Нужно ли лениво мигрировать vless-id на нодах длинный→HEX12.

    True ⇔ фича включена, это НЕ debug-ключ, client_uuid ещё не задан (не
    мигрирован) И device_id длинный (uuid4, не HEX12). Короткие (новые) и уже
    мигрированные (client_uuid задан) — пропускаем."""
    if not enabled or is_debug:
        return False
    if (client_uuid or "").strip():
        return False
    return not _utils.is_short_vless_id(device_id)


def migration_is_multi(user_count) -> bool:
    """>1 пользователь (N-HWID) → многопользовательская ветка: старый длинный id
    держим живым под email(old). 1 (или мусор) → single (in-place ротация)."""
    try:
        return int(user_count or 1) > 1
    except (TypeError, ValueError):
        return False


def email_old(email: str) -> str:
    """Email легаси-клиента (старый длинный id) на ноде при мульти-миграции:
    «<email>(old)». Держит длинный id живым, пока все не переедут; владелец
    удаляет вручную позже."""
    return f"{email}(old)"
