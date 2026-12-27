"""Отправка писем — три бэкенда:
  1) Resend.com — простой REST API через HTTPS:443 (не блокируется VDS).
  2) UniSender Go — российский REST API через HTTPS:443.
  3) SMTP — обычный smtplib (порт 465/587). Часто блокируется VDS-провайдерами.

Приоритет: Resend → UniSender → SMTP. Берётся первый настроенный.

Если ничего не настроено — функции бросают MailError, и UI корректно
сообщает «Email-регистрация ещё не подключена».
"""

import logging
from email.message import EmailMessage

import aiosmtplib
import httpx

from core import config


log = logging.getLogger(__name__)


class MailError(Exception):
    pass


def _smtp_configured() -> bool:
    return bool(config.SMTP_HOST and config.SMTP_USER and config.SMTP_PASS)


def _resend_configured() -> bool:
    return bool(config.RESEND_API_KEY)


def _unisender_configured() -> bool:
    return bool(config.UNISENDER_API_KEY)


def is_configured() -> bool:
    return _resend_configured() or _unisender_configured() or _smtp_configured()


def active_backend() -> str:
    if _resend_configured():
        return "resend"
    if _unisender_configured():
        return "unisender"
    if _smtp_configured():
        return "smtp"
    return "none"


def _check_configured() -> None:
    if not is_configured():
        raise MailError("Email-отправка не настроена — обратитесь в поддержку.")


def build_message(to_email: str, subject: str, body: str, *, from_addr: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = f"{config.SMTP_FROM_NAME} <{from_addr}>"
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)
    return msg


def _build_message(to_email: str, subject: str, body: str) -> EmailMessage:
    return build_message(to_email, subject, body, from_addr=config.SMTP_FROM or config.SMTP_USER)


async def _send(msg: EmailMessage) -> None:
    """Отправляет письмо через aiosmtplib. Поднимает MailError при ошибках.
    Полную причину логируем — в UI-ответ кладём только тип ошибки."""
    _check_configured()
    # use_tls и start_tls взаимоисключающие в aiosmtplib. Берём один.
    kwargs = {
        "hostname": config.SMTP_HOST,
        "port": config.SMTP_PORT,
        "username": config.SMTP_USER,
        "password": config.SMTP_PASS,
        "timeout": 20.0,
    }
    if config.SMTP_USE_STARTTLS:
        kwargs["start_tls"] = True
    else:
        kwargs["use_tls"] = config.SMTP_USE_TLS
    try:
        await aiosmtplib.send(msg, **kwargs)
    except aiosmtplib.SMTPAuthenticationError as e:
        log.error("SMTP auth failed (host=%s user=%s): %s",
                  config.SMTP_HOST, config.SMTP_USER, e)
        raise MailError(
            "SMTP не принял пароль. Проверьте SMTP_USER/SMTP_PASS в .env "
            "(для Mail.ru/Yandex нужен пароль для приложений, не основной)."
        ) from e
    except aiosmtplib.SMTPConnectError as e:
        log.error("SMTP connect failed (host=%s:%s tls=%s): %s",
                  config.SMTP_HOST, config.SMTP_PORT, config.SMTP_USE_TLS, e)
        raise MailError(
            f"Не удалось подключиться к SMTP-серверу {config.SMTP_HOST}:{config.SMTP_PORT}. "
            "Проверьте host/port/SMTP_USE_TLS и доступность сети."
        ) from e
    except aiosmtplib.SMTPException as e:
        log.error("SMTP protocol error (to=%s): %r", msg["To"], e)
        raise MailError(f"SMTP-ошибка: {e}") from e
    except (OSError, TimeoutError) as e:
        log.error("SMTP network error (host=%s:%s): %r",
                  config.SMTP_HOST, config.SMTP_PORT, e)
        raise MailError(
            f"Сеть до SMTP-сервера недоступна ({type(e).__name__}). "
            "Проверьте файрвол / DNS / правильность хоста."
        ) from e


async def _send_via_resend(to_email: str, subject: str, body: str) -> None:
    """Resend.com REST API (HTTPS:443). Бесплатно 100 писем/день."""
    from_addr = config.SMTP_FROM or "onboarding@resend.dev"
    from_full = f"{config.SMTP_FROM_NAME} <{from_addr}>"
    payload = {
        "from": from_full,
        "to": [to_email],
        "subject": subject,
        "text": body,
    }
    try:
        from core import http_client

        client = await http_client.get_external_client()
        r = await client.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {config.RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload, timeout=20.0,
        )
    except (httpx.HTTPError, OSError) as e:
        log.error("Resend network error: %r", e)
        raise MailError(f"Сеть до Resend недоступна: {type(e).__name__}") from e
    if r.status_code >= 400:
        log.error("Resend %s: %s", r.status_code, r.text[:400])
        try:
            err = r.json().get("message") or r.text[:200]
        except Exception:
            err = r.text[:200]
        raise MailError(f"Resend отклонил письмо (HTTP {r.status_code}): {err}")


async def _send_via_unisender(to_email: str, subject: str, body: str) -> None:
    """UniSender Go REST API (HTTPS:443). Российский сервис, работает в РФ."""
    from_addr = config.SMTP_FROM
    if not from_addr:
        raise MailError("Для UniSender Go нужен SMTP_FROM (подтверждённый email).")
    payload = {
        "message": {
            "recipients": [{"email": to_email}],
            "subject": subject,
            "from_email": from_addr,
            "from_name": config.UNISENDER_FROM_NAME,
            "body": {"plaintext": body},
        }
    }
    try:
        from core import http_client

        client = await http_client.get_external_client()
        r = await client.post(
            "https://go1.unisender.ru/ru/transactional/api/v1/email/send.json",
            headers={
                "X-API-KEY": config.UNISENDER_API_KEY,
                "Content-Type": "application/json",
            },
            json=payload, timeout=20.0,
        )
    except (httpx.HTTPError, OSError) as e:
        log.error("UniSender network error: %r", e)
        raise MailError(f"Сеть до UniSender недоступна: {type(e).__name__}") from e
    if r.status_code >= 400:
        log.error("UniSender %s: %s", r.status_code, r.text[:400])
        try:
            err = r.json().get("message") or r.text[:200]
        except Exception:
            err = r.text[:200]
        raise MailError(f"UniSender отклонил письмо (HTTP {r.status_code}): {err}")


async def send_verification_code(to_email: str, code: str) -> None:
    subject = "Код подтверждения VPN Imperia"
    body = (
        f"Здравствуйте!\n\n"
        f"Ваш код подтверждения: {code}\n\n"
        f"Введите его на странице регистрации в течение 15 минут.\n"
        f"Если вы не регистрировались — просто проигнорируйте это письмо.\n\n"
        f"— Команда VPN Imperia"
    )
    _check_configured()
    backend = active_backend()
    if backend == "resend":
        await _send_via_resend(to_email, subject, body)
    elif backend == "unisender":
        await _send_via_unisender(to_email, subject, body)
    else:  # smtp
        msg = _build_message(to_email, subject, body)
        await _send(msg)
    log.info("Verification code sent to %s via %s", to_email, backend)


async def send_node_token_pw_confirm(to_email: str, link: str, kind: str) -> None:
    """Ссылка подтверждения смены пароля ТОКЕНА ЗАВЕДЕНИЯ НОДЫ (set/reset/remove).
    Клик по ссылке активирует действие. Отдельный шаблон — чтобы владелец понимал,
    что подтверждает (не вход, не регистрация). Ссылка живёт 24ч."""
    what = {
        "set": "установку пароля на токен заведения ноды",
        "reset": "сброс пароля токена заведения ноды",
        "remove": "СНЯТИЕ пароля с токена заведения ноды",
    }.get(kind, "смену пароля токена заведения ноды")
    subject = "VPN Imperia — подтверждение пароля токена заведения ноды"
    body = (
        f"Запрошено подтверждение: {what}.\n\n"
        f"Чтобы подтвердить, откройте ссылку (действует 24 часа):\n"
        f"{link}\n\n"
        f"Если это были не вы — просто проигнорируйте письмо, действие не применится.\n\n"
        f"— VPN Imperia admin"
    )
    _check_configured()
    backend = active_backend()
    if backend == "resend":
        await _send_via_resend(to_email, subject, body)
    elif backend == "unisender":
        await _send_via_unisender(to_email, subject, body)
    else:
        msg = _build_message(to_email, subject, body)
        await _send(msg)
    log.info("Node-token pw confirm (%s) sent to %s via %s", kind, to_email, backend)


async def send_admin_login_code(to_email: str, code: str, ip: str) -> None:
    """Sprint 1.D.4: код для 2-factor admin login с IP из VAINAHTELECOM подсети.
    Отдельный шаблон письма чтобы было видно — это попытка входа в админку,
    а не регистрация. Если письмо приходит когда вы НЕ заходили — кто-то
    знает ваш пароль и сидит в той же подсети."""
    subject = "Вход в админ-панель VPN Imperia — код подтверждения"
    body = (
        f"Попытка входа в админ-панель VPN Imperia.\n\n"
        f"IP-адрес: {ip}\n"
        f"Код подтверждения: {code}\n\n"
        f"Код действует 5 минут.\n\n"
        f"Если это были не вы — кто-то знает ваш ADMIN_PASSWORD\n"
        f"и подключился из подсети VAINAHTELECOM. Срочно смените пароль.\n\n"
        f"— VPN Imperia admin"
    )
    _check_configured()
    backend = active_backend()
    if backend == "resend":
        await _send_via_resend(to_email, subject, body)
    elif backend == "unisender":
        await _send_via_unisender(to_email, subject, body)
    else:
        msg = _build_message(to_email, subject, body)
        await _send(msg)
    log.info("Admin login code sent to %s via %s (IP=%s)", to_email, backend, ip)
