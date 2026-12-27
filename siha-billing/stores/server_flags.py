"""Флаги серверов — управляемый на мастере список клиентских имён карточек.

«Флаг» = отображаемое имя карточки сервера (эмодзи+страна, напр. «🇳🇱 Нидерланды»).
Владелец ведёт список в админке (вкладка «Флаги серверов»); при поднятии ноды скрипт
тянет его с мастера (токен-gated `/api/node/server-flags`), показывает НОМЕРАМИ, и
выбранное становится `servers.display_name` через enroll-exit.

Здесь — ЧИСТЫЕ хелперы (нормализация, выбор по номеру; тест=бой) + тонкий async-CRUD."""
from __future__ import annotations


def normalize_label(s) -> str:
    """Нормализовать метку флага: трим, схлоп пробелов, кап 128. Пусто → ''."""
    return " ".join(str(s or "").split())[:128]


def flag_emoji(label) -> str:
    """Ведущий ЭМОДЗИ метки (флаг-эмодзи или любой символ-эмодзи), напр. «🇳🇱 Нидерланды» → «🇳🇱».
    Берём первый токен до пробела и считаем эмодзи, если его первый код ≥ 0x2100 (выше латиницы/
    кириллицы — эмодзи/региональные индикаторы/дингбаты). Текст без эмодзи → ''. Чистая."""
    tok = (normalize_label(label).split(" ", 1) or [""])[0]
    return tok if tok and ord(tok[0]) >= 0x2100 else ""


def flag_code(label) -> str:
    """2-буквенный КОД страны из флаг-эмодзи метки (региональные индикаторы → буквы), напр.
    «🇳🇱 …» → «NL», «🇱🇻 …» → «LV». Не флаг (📄 и т.п.) / не 2 буквы → ''. Чистая (для `[flag-tag]`)."""
    out = []
    for ch in flag_emoji(label):
        o = ord(ch)
        if 0x1F1E6 <= o <= 0x1F1FF:          # 🇦..🇿 региональные индикаторы
            out.append(chr(o - 0x1F1E6 + ord("A")))
    return "".join(out) if len(out) == 2 else ""


def pick_flag(flags: list, choice) -> str | None:
    """Выбрать метку по 1-based номеру из списка (как видит пользователь в меню ноды).
    `flags` — список dict с ключом label ИЛИ список строк. Нечисло/вне диапазона → None.
    Чистая: нода шлёт номер, но имя РЕЗОЛВИТ мастер (анти-инъекция произвольного текста —
    display_name берётся ТОЛЬКО из управляемого списка)."""
    s = str(choice if choice is not None else "").strip()
    if not s.isdigit():
        return None
    i = int(s)
    if i < 1 or i > len(flags or []):
        return None
    item = flags[i - 1]
    label = item.get("label") if isinstance(item, dict) else item
    return normalize_label(label) or None


def menu_lines(flags: list) -> list[str]:
    """Строки нумерованного меню для ноды: ['1) 🇳🇱 Нидерланды', ...]. Чистая."""
    out = []
    for i, item in enumerate(flags or [], 1):
        label = item.get("label") if isinstance(item, dict) else item
        out.append(f"{i}) {normalize_label(label)}")
    return out


# ───────────────────────────── async CRUD ─────────────────────────────
async def list_flags(conn) -> list[dict]:
    rows = await conn.fetch(
        "SELECT id, label, sort_order FROM server_flags ORDER BY sort_order, id")
    return [dict(r) for r in rows]


async def add_flag(conn, label: str, sort_order: int = 0) -> int:
    lbl = normalize_label(label)
    if not lbl:
        raise ValueError("пустая метка флага")
    return await conn.fetchval(
        "INSERT INTO server_flags (label, sort_order) VALUES ($1, $2) RETURNING id",
        lbl, int(sort_order or 0))


async def update_flag(conn, flag_id: int, label: str, sort_order: int = 0) -> None:
    lbl = normalize_label(label)
    if not lbl:
        raise ValueError("пустая метка флага")
    await conn.execute(
        "UPDATE server_flags SET label = $2, sort_order = $3 WHERE id = $1",
        int(flag_id), lbl, int(sort_order or 0))


async def delete_flag(conn, flag_id: int) -> None:
    await conn.execute("DELETE FROM server_flags WHERE id = $1", int(flag_id))
