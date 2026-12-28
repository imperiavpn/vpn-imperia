"""Marker grammar from the original node agent."""
import re

_MARK_EXIT = re.compile(r"^#(\d+)(?:\D|$)")
_MARK_DIRECTIVE = re.compile(r"^(only|double|pool)(?:-|$)")
_MARK_TPL_TAIL = re.compile(r"\s*\|\s*@tpl\d+.*$")
_SUB_PATH_RE = re.compile(r"^[A-Za-z0-9]{8}$")

def parse_conn_marker(remark) -> dict:
    """remark инбаунда → {"name", "kind", "exit_id"}.
      kind: 'exit' (| #id, exit_id заполнен) | 'only' | 'double' | 'pool' | 'normal'.
    Директива — часть после ПОСЛЕДНЕЙ '|'. Регистр 'only'/'double' игнорируем.
    Терпим к 3x-ui-суффиксу "-<email>" на конце фрагмента (см. коммент выше).
    Маркер шаблона `| @tpl<id>` (fp-метка) срезаем — он не директива.
    Нет валидной директивы → kind='normal', name = remark без @tpl-хвоста."""
    s = (remark or "").strip()
    s = (_MARK_TPL_TAIL.sub("", s).strip() or s)   # убрать fp-метку шаблона (ортогональна)
    head, sep, tail = s.rpartition("|")
    if not sep:
        return {"name": s, "kind": "normal", "exit_id": None}
    name = head.strip()
    directive = tail.strip()
    m = _MARK_EXIT.match(directive)
    if m:
        return {"name": name or s, "kind": "exit", "exit_id": int(m.group(1))}
    md = _MARK_DIRECTIVE.match(directive.lower())
    if md:
        return {"name": name or s, "kind": md.group(1), "exit_id": None}
    # '|' есть, но директива не распознана — считаем частью имени (обычный).
    return {"name": s, "kind": "normal", "exit_id": None}

def valid_sub_path(s: str) -> str:
    """Валидный путь подписки (Часть 2): РОВНО 8 букв/цифр, без символов/слэшей.
    Нормализует (strip), не подходит → '' (→ отдаём легаси /sub). Чистая, тест=бой."""
    s = (s or "").strip()
    return s if _SUB_PATH_RE.match(s) else ""
