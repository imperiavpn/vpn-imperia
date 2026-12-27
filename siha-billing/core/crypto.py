"""Sprint 1.B: Fernet-шифрование чувствительных строк в Postgres.

Сейчас используется для:
  • servers.password / servers.api_token — пароли xray-панелей. До этого
    хранились в plaintext: если pg_dump утечёт (бэкап, забытый dump.sql,
    misconfigured PgBouncer) — атакующий получает админ-доступ ко всем
    VPN-нодам. С Fernet pg_dump показывает только base64-cipher.

Ключ:
  SERVERS_FERNET_KEY в .env (URL-safe base64, 32 байта).
  Генерация: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`

  Поставить в .env, перезапустить сервисы, выполнить миграцию:
  `python scripts/encrypt_server_passwords.py`

Совместимость:
  • Если SERVERS_FERNET_KEY пустой/не задан — модуль работает в pass-through
    режиме (возвращает строку как есть). Никаких ошибок, не ломает текущую
    установку.
  • encrypt() помечает результат префиксом `f1:`. decrypt() решает по
    префиксу — расшифровать или вернуть как plain (для записей до
    миграции).

Ротация ключа:
  Простая ротация ключа сейчас не поддержана — нужен mass-decrypt+re-encrypt
  цикл. Если потребуется, добавлю SERVERS_FERNET_KEY_OLD как fallback при
  decrypt'е.
"""

import logging

from core import config


log = logging.getLogger(__name__)

_PREFIX = "f1:"
_fernet = None


def _get_fernet():
    """Lazy-init Fernet объект. Возвращает None если ключ не задан —
    тогда encrypt/decrypt работают в pass-through режиме."""
    global _fernet
    if _fernet is not None:
        return _fernet
    key = getattr(config, "SERVERS_FERNET_KEY", None)
    if not key:
        return None
    try:
        from cryptography.fernet import Fernet
        _fernet = Fernet(key.encode() if isinstance(key, str) else key)
        log.info("Fernet ready (SERVERS_FERNET_KEY)")
        return _fernet
    except Exception as e:
        log.error("Не смог инициализировать Fernet (проверь SERVERS_FERNET_KEY): %s", e)
        return None


def encrypt(plain: str | None) -> str | None:
    """Шифрует строку. Возвращает 'f1:<base64-cipher>' либо plain если
    ключ не задан / пустая строка / уже зашифрована."""
    if not plain:
        return plain
    if plain.startswith(_PREFIX):
        return plain  # уже зашифровано — не двойное шифрование
    f = _get_fernet()
    if f is None:
        return plain
    try:
        token = f.encrypt(plain.encode("utf-8")).decode("ascii")
        return f"{_PREFIX}{token}"
    except Exception as e:
        log.warning("encrypt fail: %s — возвращаю plain", e)
        return plain


def decrypt(value: str | None) -> str | None:
    """Расшифровывает строку с префиксом 'f1:'. Без префикса — возвращает
    как есть (для записей до миграции). fail-soft: при ошибке Fernet
    (битый key/cipher) — log + возвращает «»."""
    if not value:
        return value
    if not value.startswith(_PREFIX):
        return value  # plain — pre-migration record
    f = _get_fernet()
    if f is None:
        # cipher есть, но ключа нет — нельзя расшифровать. Возвращаем «»
        # чтобы xray_api увидел отсутствие пароля и не пытался auth'иться
        # с битым значением.
        log.error("Cipher есть, но SERVERS_FERNET_KEY не задан — auth не сработает")
        return ""
    try:
        return f.decrypt(value[len(_PREFIX):].encode("ascii")).decode("utf-8")
    except Exception as e:
        log.error("decrypt fail (битый key или cipher?): %s", e)
        return ""


def is_configured() -> bool:
    """True если SERVERS_FERNET_KEY валидно настроен."""
    return _get_fernet() is not None
