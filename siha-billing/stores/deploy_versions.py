"""Чистая логика выбора версий для отката из админки (ноя-2026).

Источник версий — git-теги `prod-ok-*` (их ставит `scripts/ops/deploy.sh` на каждый
успешный деплой) + «закреплённые» ⭐ (файл `.deploy/pinned`, имена тегов). Правила:
  • в списке отката показываем ПОСЛЕДНИЕ `keep` версий (по дате, свежие сверху) +
    ВСЕ закреплённые (даже если они старше последних keep);
  • закреплённые ⭐ НИКОГДА не удаляются из архива; незакреплённые старше последних
    `keep` — кандидаты на удаление (`prune_targets`);
  • откатиться можно ТОЛЬКО на версию из показанного списка (`target_allowed`) —
    произвольный ref из веба запрещён (иначе checkout чужого кода = RCE).

Здесь только чистые решения (тест=бой) — ни git, ни подпроцессов, ни IO.
Боевой путь (`stores/deploy_ops.py`) читает git и зовёт эти функции.
"""
from __future__ import annotations


def normalize_pinned(raw) -> list[str]:
    """Имена закреплённых тегов из `.deploy/pinned` (текст по строкам/запятым ИЛИ
    список) → дедуп, strip, пустые выкинуты, порядок сохранён. None/мусор → []."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.replace(",", "\n").split("\n")
    elif isinstance(raw, list | tuple | set):
        parts = list(raw)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        s = str(p).strip()
        if s and not s.startswith("#") and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def select_versions(entries, pinned, keep: int = 5) -> list[dict]:
    """Какие версии показать для отката. entries — список dict с ключом `tag`
    (+любые метаданные: sha/subject/date), УЖЕ отсортированный свежие-сверху.
    Возвращает подмножество entries (в том же порядке), помеченное `pinned: bool`:
    первые `keep` ПЛЮС все закреплённые. Дедуп по tag. keep<0 → 0."""
    keep = max(0, int(keep))
    pinned_set = set(normalize_pinned(pinned))
    out: list[dict] = []
    seen: set[str] = set()
    for idx, e in enumerate(entries or []):
        tag = str(e.get("tag", "")).strip()
        if not tag or tag in seen:
            continue
        is_pinned = tag in pinned_set
        if idx < keep or is_pinned:
            seen.add(tag)
            item = dict(e)
            item["pinned"] = is_pinned
            out.append(item)
    return out


def prune_targets(tags, pinned, keep: int = 5) -> list[str]:
    """Какие теги УДАЛИТЬ из архива: незакреплённые, что старше последних `keep`.
    tags — имена тегов свежие-сверху. Закреплённые НИКОГДА не попадают в удаление.
    keep<0 → 0 (но закреплённые всё равно сохраняются)."""
    keep = max(0, int(keep))
    pinned_set = set(normalize_pinned(pinned))
    out: list[str] = []
    seen: set[str] = set()
    kept_unpinned = 0
    for t in (tags or []):
        tag = str(t).strip()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        if tag in pinned_set:
            continue                       # закреплённое — не трогаем
        if kept_unpinned < keep:
            kept_unpinned += 1             # в пределах последних keep — оставляем
        else:
            out.append(tag)                # старше keep и не закреплено — удалить
    return out


def target_allowed(target, shown) -> bool:
    """Можно ли откатиться на `target`: он должен быть тегом из показанного списка
    (`select_versions`). shown — список dict (с `tag`) ИЛИ множество/список имён.
    Пусто/не-строка → False. Граница безопасности: только версии из списка."""
    t = ("" if target is None else str(target)).strip()
    if not t:
        return False
    names: set[str] = set()
    for s in (shown or []):
        if isinstance(s, dict):
            names.add(str(s.get("tag", "")).strip())
        else:
            names.add(str(s).strip())
    return t in names
