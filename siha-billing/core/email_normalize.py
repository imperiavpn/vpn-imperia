"""REG-049: канонизация email для антифрод-блока «один человек = один аккаунт».

Логика: john.doe+spam@gmail.com и johndoe@googlemail.com → одна канон-форма.
Правила в email_rules.json (редактируется через админку → Файлы). При
первой загрузке кэшируется в RAM до рестарта; live-reload не делаем
намеренно — изменение правил влияет на UNIQUE-инвариант canonical_email
в БД, должно быть осознанным актом администратора с рестартом сервисов.

Для тестов используйте reload_rules() — сбрасывает кэш.
"""

from __future__ import annotations

import json
import logging
import os
import threading

log = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_RULES_PATH = os.path.join(BASE_DIR, "email_rules.json")

# Fallback если файл отсутствует / битый. Минимум разумного: gmail-dots +
# plus-aliases. Логируем warning чтобы админ заметил и положил файл.
_FALLBACK_RULES = {
    "default": {"ignore_dots": False, "ignore_plus": True},
    "domain_aliases": {"googlemail.com": "gmail.com"},
    "domain_rules": {
        "gmail.com": {"ignore_dots": True, "ignore_plus": True},
    },
}

_cache_lock = threading.Lock()
_cached_rules: dict | None = None
_cached_path: str | None = None


def _rules_path() -> str:
    """EMAIL_RULES_PATH из env (опционально), иначе дефолт рядом с config.py."""
    return os.environ.get("EMAIL_RULES_PATH") or DEFAULT_RULES_PATH


def _load_rules() -> dict:
    path = _rules_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        # Минимальная валидация структуры — отдельные поля не обязательны.
        if not isinstance(data, dict):
            raise ValueError("root is not a dict")
        return data
    except FileNotFoundError:
        log.warning("email_rules.json не найден по пути %s — fallback rules", path)
        return _FALLBACK_RULES
    except (json.JSONDecodeError, ValueError) as e:
        log.error("email_rules.json битый (%s): %s — fallback rules", path, e)
        return _FALLBACK_RULES


def get_rules() -> dict:
    """Возвращает кэш правил, инициализирует при первом вызове."""
    global _cached_rules, _cached_path
    with _cache_lock:
        path = _rules_path()
        if _cached_rules is None or _cached_path != path:
            _cached_rules = _load_rules()
            _cached_path = path
        return _cached_rules


def reload_rules() -> dict:
    """Принудительно перечитывает email_rules.json. Используется в тестах
    и при ручном reload через админку (если когда-нибудь добавим endpoint)."""
    global _cached_rules, _cached_path
    with _cache_lock:
        _cached_rules = None
        _cached_path = None
    return get_rules()


def _domain_rule(rules: dict, domain: str) -> dict:
    """Объединённое правило для домена: default ← domain_rules[domain]."""
    default = (rules.get("default") or {})
    per_domain = (rules.get("domain_rules") or {}).get(domain, {})
    return {
        "ignore_dots": bool(per_domain.get("ignore_dots", default.get("ignore_dots", False))),
        "ignore_plus": bool(per_domain.get("ignore_plus", default.get("ignore_plus", False))),
    }


def get_canonical_email(email: str) -> str:
    """Канонизация email согласно email_rules.json.

    Шаги:
      1. lowercase + trim.
      2. split на local@domain.
      3. domain_aliases: ya.ru → yandex.ru, googlemail.com → gmail.com.
      4. ignore_plus: 'john+spam' → 'john'.
      5. ignore_dots: 'j.o.h.n' → 'john'.

    Невалидный вход (нет '@', пустой local/domain) — возвращаем lowercased
    исходник без модификаций. UNIQUE по такому значению все равно сработает
    как обычный case-insensitive match, и api_auth_register всё равно
    дополнительно валидирует через _email_ok().

    Не делает hostname-IDN / RFC-5321 нормализацию — это вне scope антифрод.
    Все наши юзеры пишут email в ASCII-форме.
    """
    if not email:
        return ""
    s = email.strip().lower()
    if "@" not in s:
        return s
    local, _, domain = s.partition("@")
    if not local or not domain:
        return s

    rules = get_rules()
    aliases = rules.get("domain_aliases") or {}
    domain = aliases.get(domain, domain)

    rule = _domain_rule(rules, domain)
    if rule["ignore_plus"]:
        local = local.split("+", 1)[0]
    if rule["ignore_dots"]:
        local = local.replace(".", "")
    if not local:
        # Деграднутый случай (полностью точки/плюсы) — пусть БД сама
        # отклонит при INSERT (NOT NULL / format check), не падаем здесь.
        return s
    return f"{local}@{domain}"


def extract_domain(email: str) -> str:
    """Достаёт домен из email в lowercase. '' если невалидно."""
    if not email or "@" not in email:
        return ""
    _, _, domain = email.strip().lower().partition("@")
    return domain
