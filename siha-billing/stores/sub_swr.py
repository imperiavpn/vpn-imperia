"""Чистая логика stale-while-revalidate для кэша /sub (Phase 3, ноя-2026).

Модель: запись кэша `sub:resp:{device_id}` живёт ДОЛГО (до `max_life`, страховка от
непокрытого флашем дрейфа) и служит «последним хорошим» телом. На /sub:
  • нет записи                         → 'miss'  — холодная сборка (ждём панели);
  • запись свежая (возраст < fresh_ttl, не помечена stale) → 'fresh' — отдаём сразу,
    панель НЕ трогаем (горячий путь);
  • запись несвежая (возраст ≥ fresh_ttl ИЛИ помечена stale soft-флашем)   → 'stale'
    — пробуем пересобрать; при неудаче/нагрузке отдаём ЭТО же тело (serve-stale).

Статус-события (пауза/стоп/чарджбэк) делают ЖЁСТКИЙ флаш (удаление записи → 'miss' →
пере-оценка статуса → stub), а НЕ мягкий — иначе отключённый клиент получил бы рабочий
конфиг из last-good. Здесь — только чистые решения (тест=бой), без Redis/IO.
"""
from __future__ import annotations


def swr_state(entry: dict | None, now: float, fresh_ttl: int) -> str:
    """'miss' | 'fresh' | 'stale' для записи кэша /sub. entry — dict из
    get_cached_response (с built_at/stale) либо None. Легаси-запись без built_at
    (до Phase 3) считаем 'stale' (обновим один раз). fresh_ttl<0 → трактуем как 0."""
    if not entry or entry.get("access") in ("DENIED","DECOY","LIFELINE"):
        return "miss"
    if entry.get("stale"):
        return "stale"
    built = entry.get("built_at")
    if built is None:
        return "stale"
    try:
        age = float(now) - float(built)
    except (TypeError, ValueError):
        return "stale"
    return "stale" if age >= max(0, fresh_ttl) else "fresh"


def build_complete(expected_ids, got_ids) -> bool:
    """Полна ли пересборка — получили ссылки со ВСЕХ ожидаемых серверов.
      • expected_ids None (легаси/все серверы)  → полна, если получили хоть что-то;
      • expected пусто (фетчить нечего)          → полна;
      • иначе                                    → expected ⊆ got.
    Нужна для адаптивного TTL и решения serve-stale (частичная сборка на длинный TTL
    заморозила бы пропавшую ноду на сутки)."""
    got = {int(x) for x in (got_ids or [])}
    if expected_ids is None:
        return bool(got)
    expected = {int(x) for x in expected_ids}
    if not expected:
        return True
    return expected.issubset(got)


def rebuild_ttl(complete: bool, long_ttl: int, retry_ttl: int) -> int:
    """TTL записи после пересборки: полна → длинный (живём на событиях), частична →
    короткий ретрай-окно (само-лечение пропавшей ноды, но без долбёжки каждый запрос).
    Пол — 5с."""
    return max(5, int(long_ttl) if complete else int(retry_ttl))


def warm_admit(inflight: int, max_concurrency: int) -> bool:
    """Можно ли запустить ЕЩЁ одну фоновую пересборку кэша /sub (Phase 3e).
    Жёсткий потолок одновременных фоновых задач НА ВОРКЕР — защита на 100к: при
    массовом флаше кэша не плодим тысячи задач/коннектов к панелям. Лимит исчерпан →
    False (клиент уже получил last-good; обновится на следующем опросе). max<=0 →
    фон выключен (всегда False). Чистая (тест=бой)."""
    try:
        mx = int(max_concurrency)
        cur = int(inflight)
    except (TypeError, ValueError):
        return False
    if mx <= 0:
        return False
    return cur < mx
