"""Provider settings stored outside the deployment. Secrets are write-only in the API."""
import base64
import hashlib
import re
import secrets
from urllib.parse import urlsplit
from cryptography.fernet import Fernet
import json

from core import owner, git_account, service_creds


# Field definitions also drive the form. A password field never goes back over HTTP.
FROM = ("Отправитель", "email")
KEY = ("Секретный ключ", "password")
TOKEN = ("Токен бота", "password")
BOT = ("Имя бота без @", "text")
MAIL = ("resend", "smtp", "unisender")
CATALOG = {
    "cloudflare": ("Cloudflare API · ноды", {"CF_ACCOUNT_ID": ("Account ID", "text"),
                                             "CF_INSTALL_TOKEN": ("API Token", "password")}),
    "install-log": ("Telegram · установка нод", {"INSTALL_BOT_TOKEN": TOKEN, "INSTALL_CHAT_ID": ("Chat ID", "text")}),
    "install-proxy": ("3proxy · установка нод", {"PROXY_LOGIN": ("Логин", "text"),
                                                 "PROXY_PASSWORD": ("Пароль", "password")}),
    "git": ("Git / GitHub", git_account.FIELDS),
    "google": ("Google OAuth", {"GOOGLE_CLIENT_ID": ("Client ID", "password"),
                                 "GOOGLE_CLIENT_SECRET": ("Client Secret", "password")}),
    "resend": ("Resend", {"SMTP_FROM": FROM, "RESEND_API_KEY": KEY}),
    "smtp": ("SMTP", {"SMTP_HOST": ("Сервер", "text"), "SMTP_PORT": ("Порт TLS 465 или STARTTLS 587", "number"),
                      "SMTP_FROM": FROM, "SMTP_USER": ("Логин", "text"), "SMTP_PASS": ("Пароль", "password")}),
    "unisender": ("UniSender Go", {"SMTP_FROM": FROM, "UNISENDER_API_KEY": KEY}),
    "platega": ("Platega", {"PLATEGA_MERCHANT_ID": ("Merchant ID", "password"), "PLATEGA_API_KEY": KEY}),
    "lava": ("Lava", {"LAVA_SHOP_ID": ("Shop ID", "password"), "LAVA_SECRET_KEY": KEY,
                      "LAVA_WEBHOOK_SECRET": ("Секрет уведомлений", "password")}),
    "bot": ("Telegram · основной", {"BOT_TOKEN": TOKEN}),
    "support": ("Telegram · поддержка", {"SUPPORT_BOT_TOKEN": TOKEN,
                                         "SUPPORT_FORUM_CHAT_ID": ("ID группы поддержки", "text")}),
}
CUSTOM = ("Другой API", {"name": ("Название", "text"), "endpoint": ("Адрес API (HTTPS)", "url"),
                         "token": ("Ключ доступа", "password")})
FIELDS = {k for kind, (_, fields) in CATALOG.items() if kind not in ("git", "cloudflare", "install-log", "install-proxy") for k in fields}
FIELDS.update(("SMTP_USE_TLS", "SMTP_USE_STARTTLS", "SUPPORT_TG_ENABLED", "ADMIN_EMAIL"))


def cipher():
    from core import config
    key = hashlib.sha256(b"imperia/services/v1\0" + config.ADMIN_SECRET.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def secret_fields(kind):
    if kind=="turnstile":
        return {"TURNSTILE_SECRET"}
    return {k for k, (_, field) in CATALOG.get(kind, CUSTOM)[1].items() if field == "password"}


def metadata(row):
    try:
        record = json.loads(row["data"])
        if record["version"] != 2 or not isinstance(record["credentials"], dict):
            raise ValueError
        return record
    except (ValueError, KeyError, TypeError):
        raise ValueError(service_creds.ERROR) from None


def decode(row):
    record = metadata(row)
    data = dict(record["values"])
    for key, ref in record["credentials"].items():
        data[key] = service_creds.read(row["kind"], key, ref)
    return data


def persist(c, kind, values, previous=None, refs=None):
    private = secret_fields(kind)
    links = {}
    for key in private:
        if key not in values:
            continue
        if refs and key in refs and previous.get(key) == values[key]:
            links[key] = refs[key]
        else:
            links[key] = service_creds.write(kind, key, values[key])
    record = {"version": 2, "credentials": links,
              "values": {k: v for k, v in values.items() if k not in private}}
    c.execute("""INSERT INTO integrations VALUES(?,0,?)
                 ON CONFLICT(kind) DO UPDATE SET data=excluded.data""", (kind, json.dumps(record).encode()))


def prune():
    # Collect only after commit, never before SQLite has made a replacement durable.
    with owner.db(True) as c:
        keep = {ref for row in c.execute("SELECT data FROM integrations")
                for ref in metadata(row)["credentials"].values()}
        service_creds.prune(keep)


def migrate():
    """Import the old Fernet rows once, preserving settings and enabled flags."""
    with owner.db(True) as c:
        for row in c.execute("SELECT * FROM integrations").fetchall():
            if row["data"].startswith(b"{"):
                metadata(row)
                continue
            values = json.loads(cipher().decrypt(row["data"]))
            persist(c, row["kind"], values)
            new = c.execute("SELECT * FROM integrations WHERE kind=?", (row["kind"],)).fetchone()
            if new["enabled"] != row["enabled"] or decode(new) != values:
                raise RuntimeError("Не удалось проверить перенос профиля.")
    prune()


def email(value):
    if not re.fullmatch(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,63}", value):
        raise ValueError("Проверьте адрес почты.")
    return value


def public(c):
    from core import service_routes
    result = []
    for row in c.execute("SELECT * FROM integrations ORDER BY rowid"):
        kind = row["kind"]
        if kind=="turnstile":
            continue  # managed exclusively by project security settings
        item = metadata(row)
        fields = CATALOG.get(kind, CUSTOM)[1]
        visible = {k: v for k, v in item["values"].items() if k in fields and fields[k][1] != "password"}
        status = {k: k in item["credentials"] for k in secret_fields(kind)}
        result.append(dict(kind=kind, route=service_routes.route(kind,c), enabled=bool(row["enabled"]), values=visible, secrets=status))
    return result


def custom_profile(kind):
    """Provide an enabled profile to a future adapter, without guessing its protocol."""
    with owner.db() as c:
        row = c.execute("SELECT * FROM integrations WHERE kind=? AND enabled", (kind,)).fetchone()
        return decode(row) if row and kind.startswith("custom-") else None


def update(c, kind, action, values):
    custom = kind == "custom" or bool(re.fullmatch("custom-[a-f0-9]{24}", kind))
    if (kind not in CATALOG and not custom) or action not in ("save", "enable", "disable", "delete", "clear"):
        raise ValueError("Неизвестный сервис или действие.")
    row = c.execute("SELECT * FROM integrations WHERE kind=?", (kind,)).fetchone()
    if kind == "custom" and action == "save":
        kind = "custom-" + secrets.token_hex(12)
    elif not row and (custom or action != "save"):
        raise ValueError("Сервис не найден.")
    if kind in MAIL and owner.current(c)["email"] and (action == "enable" or (row and row["enabled"])):
        raise ValueError("Сначала отключите подтверждение входа по почте.")
    if action == "delete":
        c.execute("DELETE FROM service_routes WHERE kind=?", (kind,))
        c.execute("DELETE FROM integrations WHERE kind=?", (kind,))
        return
    if action == "clear":
        field = values.get("field") if isinstance(values, dict) else None
        if not isinstance(field, str) or field not in secret_fields(kind):
            raise ValueError("Неизвестный секрет.")
        record = metadata(row)
        record["credentials"].pop(field, None)
        c.execute("UPDATE integrations SET enabled=0, data=? WHERE kind=?", (json.dumps(record).encode(), kind))
        return
    if action in ("enable", "disable"):
        if action == "enable" and not secret_fields(kind).issubset(decode(row)):
            raise ValueError("Задайте недостающие секреты перед включением.")
        if kind in MAIL and action == "enable":
            if c.execute("SELECT 1 FROM integrations WHERE enabled AND kind IN (?,?,?) AND kind<>?",
                         (*MAIL, kind)).fetchone():
                raise ValueError("Сначала отключите текущего почтового провайдера.")
        c.execute("UPDATE integrations SET enabled=? WHERE kind=?", (action == "enable", kind))
        return
    fields = CATALOG.get(kind, CUSTOM)[1]
    if not isinstance(values, dict) or set(values) - fields.keys():
        raise ValueError("Проверьте поля сервиса.")
    previous = decode(row) if row else {}
    data = {k:v for k,v in previous.items() if k not in ("BOT_USERNAME","SUPPORT_BOT_USERNAME")}
    if kind == "git":
        data = git_account.profile(values, data)
        fields = {}
    for key, (label, field) in fields.items():
        value = values.get(key, "")
        if not isinstance(value, str) or (value and not value.isprintable()):
            raise ValueError("Недопустимое значение.")
        if field == "password" and not value and key in data:
            continue
        if not value.strip() or len(value) > (2048 if field == "password" else 254):
            raise ValueError("Заполните поле «" + label + "».")
        if field != "password":
            value = value.strip()
        if field == "url":
            parts = urlsplit(value)
            if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                    or parts.query or parts.fragment or " " in value):
                raise ValueError("Укажите HTTPS-адрес без логина, параметров и ключей.")
        if field == "email":
            email(value)
        if key == "GOOGLE_CLIENT_ID" and not re.fullmatch(r"[a-zA-Z0-9_-]+\.apps\.googleusercontent\.com", value):
            raise ValueError("Укажите Client ID веб-приложения из Google Cloud.")
        if key == "GOOGLE_CLIENT_SECRET" and (len(value) < 12 or any(x.isspace() for x in value)):
            raise ValueError("Проверьте Client Secret веб-приложения.")
        if key == "SMTP_HOST":
            value = value.lower()
            if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", value):
                raise ValueError("Нужно полное доменное имя SMTP-сервера.")
        if key == "SMTP_PORT" and value not in ("465", "587"):
            raise ValueError("Поддерживаются 465 и 587.")
        if key.endswith("BOT_USERNAME") and not re.fullmatch(r"\w{2,29}bot", value, re.I | re.ASCII):
            raise ValueError("Укажите имя Telegram-бота без @.")
        if key.endswith("BOT_TOKEN") and not re.fullmatch(r"[0-9]+:[\w-]{25,}", value, re.ASCII):
            raise ValueError("Проверьте формат токена Telegram.")
        if key == "SUPPORT_FORUM_CHAT_ID" and not re.fullmatch(r"-?[1-9]\d{0,18}", value):
            raise ValueError("Проверьте ID группы.")
        data[key] = int(value) if key in ("SMTP_PORT", "SUPPORT_FORUM_CHAT_ID") else value
    if kind in ("cloudflare", "install-log", "install-proxy"):
        from core.node_cloudflare import validate
        validate(kind, data)
    persist(c, kind, data, previous, metadata(row)["credentials"] if row else {})
    return kind


def setting(key):
    if key in ("BOT_USERNAME","SUPPORT_BOT_USERNAME"):
        from stores import project_settings
        return project_settings.values()[key.lower()]
    with owner.db() as c:
        if key == "ADMIN_EMAIL":
            return owner.current(c)["email"]
        opts = {}
        for row in c.execute("SELECT * FROM integrations WHERE enabled"):
            if row["kind"] in ("git","cloudflare","install-log","install-proxy") or row["kind"] not in CATALOG:
                continue
            if key in CATALOG[row["kind"]][1] or key in ("SMTP_USE_TLS", "SMTP_USE_STARTTLS", "SUPPORT_TG_ENABLED"):
                opts.update(decode(row))
    if key == "SMTP_USE_TLS":
        return opts.get("SMTP_PORT", 465) == 465
    if key == "SMTP_USE_STARTTLS":
        return opts.get("SMTP_PORT") == 587
    if key == "SUPPORT_TG_ENABLED":
        return bool(opts.get("SUPPORT_BOT_TOKEN"))
    return opts.get(key, {"SMTP_PORT": 465, "SUPPORT_FORUM_CHAT_ID": 0}.get(key, ""))
