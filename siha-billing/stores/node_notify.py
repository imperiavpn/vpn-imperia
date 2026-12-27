"""Чистая валидация запросов реле TG-уведомлений для нод appaz-vpn.

Bridge-нода (CDN-origin в РФ) без прямого доступа к api.telegram.org шлёт TG
через мастер: POST /api/node-notify (api/web.py) → мастер форвардит в Telegram
через свой PROXY_URL. Здесь — ТОЛЬКО чистые проверки входа (тест=бой,
tests/test_node_notify.py); боевой путь в web.py зовёт validate_relay_request
перед форвардом и дополнительно проверяет существование директории раздачи
токена (os.path.isdir) + рейт-лимит в Redis.

Эшелонированная защита:
  • deploy-токен — здесь только ФОРМАТ (hex, анти-path-traversal в os.path.join);
    существование директории <APPAZ_DEPLOY_DIR>/<token> = реальный гейт (web.py).
  • bot_token / chat_id — строгий формат (не форвардим мусор в TG API).
  • text — срезаем управляющие символы и длину (TG-лимит 4096, берём с запасом).
  • parse_mode — whitelist известных режимов, иначе plain (не форвардим мусор).
"""
import re

# Deploy-токен = имя директории раздачи на мастере (publish.sh PUBLISH_DIR).
# Генерится как неугадываемый hex-сегмент; ограничиваем hex, чтобы
# os.path.join(APPAZ_DEPLOY_DIR, token) физически не мог выйти за пределы
# каталога (ни '/', ни '.', ни '..'). Длина — с запасом под разные генераторы.
_RE_RELAY_TOKEN = re.compile(r"^[0-9a-fA-F]{8,64}$")
# Токен бота Telegram: <bot_id digits>:<secret [A-Za-z0-9_-]>.
_RE_BOT_TOKEN = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{20,}$")
# chat_id — целое (отрицательное для групп/супергрупп).
_RE_CHAT_ID = re.compile(r"^-?\d{1,20}$")
_PARSE_MODES = ("", "MarkdownV2", "Markdown", "HTML")

MAX_TEXT_LEN = 4000  # TG-лимит 4096; берём с запасом


def valid_relay_token(token: str) -> bool:
    """Формат deploy-токена ноды (hex). Защита от path-traversal при
    os.path.join(APPAZ_DEPLOY_DIR, token) — настоящий гейт (isdir) в web.py."""
    return bool(token) and bool(_RE_RELAY_TOKEN.match(token))


def valid_bot_token(bot_token: str) -> bool:
    """Формат токена бота Telegram: <digits>:<secret>."""
    return bool(bot_token) and bool(_RE_BOT_TOKEN.match(bot_token))


def valid_chat_id(chat_id: str) -> bool:
    """chat_id — целое (может быть отрицательным для групп)."""
    return bool(chat_id) and bool(_RE_CHAT_ID.match(chat_id))


def sanitize_text(text: str) -> str:
    """Срезать управляющие символы (кроме \\n и \\t) и длину. Телеграм принимает
    текст в теле; нам нужно лишь не форвардить бинарь/CRLF-инъекцию и влезть в
    лимит. Возвращает пустую строку для пустого/мусорного входа."""
    if not text:
        return ""
    out = []
    for ch in text:
        if ch in ("\n", "\t"):
            out.append(ch)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            continue  # прочие управляющие символы — выбрасываем
        else:
            out.append(ch)
    return "".join(out).strip()[:MAX_TEXT_LEN]


def normalize_parse_mode(parse_mode: str) -> str:
    """Разрешаем только известные режимы Telegram; иначе — пусто (plain)."""
    pm = (parse_mode or "").strip()
    return pm if pm in _PARSE_MODES else ""


def validate_relay_request(token, bot_token, chat_id, text, parse_mode=""):
    """Главная проверка запроса реле. Возвращает (ok, reason, clean):
      • ok     — bool, прошло ли;
      • reason — короткий машинный код (bad_token / bad_bot_token / bad_chat_id /
                 empty_text / ok) для ответа и лога, БЕЗ утечки секретов;
      • clean  — при ok=True готовые для форварда поля {chat_id, text, parse_mode}.
    Токен здесь только по формату — существование директории проверяет web.py."""
    token = (token or "").strip()
    bot_token = (bot_token or "").strip()
    chat_id = (chat_id or "").strip()
    if not valid_relay_token(token):
        return (False, "bad_token", {})
    if not valid_bot_token(bot_token):
        return (False, "bad_bot_token", {})
    if not valid_chat_id(chat_id):
        return (False, "bad_chat_id", {})
    clean_text = sanitize_text(text or "")
    if not clean_text:
        return (False, "empty_text", {})
    return (True, "ok", {
        "chat_id": chat_id,
        "text": clean_text,
        "parse_mode": normalize_parse_mode(parse_mode),
    })
