"""Построитель per-app deep-link'ов + (по возможности) шифрование ссылки
подписки под конкретное приложение.

``build_app_link(app_id, sub_url, os=None) -> AppLink`` — единая точка. На выходе:
  • ``deeplink``    — кастомная схема для кнопки «Добавить»/https-бриджа
                      (``incy://…`` / ``happ://…`` / ``v2raytun://…``) или None,
                      если у приложения нет подходящего deeplink'а (HAPP-фолбэк);
  • ``qr_payload``  — что кодировать в QR (deeplink, либо сырой sub_url);
  • ``encrypted``   — удалось ли зашифровать (для пометки «🔒» в UI);
  • ``method``      — 'crypt1' / 'crypt5' / 'crypt' / 'import' / 'plain'.

ГЛАВНОЕ ТРЕБОВАНИЕ — **никогда не падать**: каждый крипто-энкодер обёрнут
try/except и при любой недоступности (нет ключа / API лежит / таймаут /
неверный формат) тихо откатывается на обычную import-ссылку (или сырой QR у
HAPP). Наружу исключения не выходят.

Форматы (см. docs/apps/**):
  • INCY  — plain ``incy://import/{sub_url}``; crypt1 ``incy://crypt1/{b64url(iv‖ct‖tag)}``
            AES-256-GCM, ключ K1 публичный (npm @incy/link-encoder), локально, без API.
  • HAPP  — plain-deeplink'а нет; crypt5 ``happ://crypt5/…`` через внешний
            ``crypto.happ.su/api-v2.php`` (кэш в Redis); фолбэк — сырой QR.
  • v2raytun — plain ``v2raytun://import/{sub_url}``; crypt ``v2raytun://crypt/{ENC}``
            RSA-4096 (ключ в доке), формат обёртки НЕ описан → за флагом,
            по умолчанию import.
"""

import base64
import json
import logging
import os as _os
from dataclasses import asdict, dataclass

from core import config

log = logging.getLogger(__name__)


@dataclass
class AppLink:
    deeplink: str | None
    qr_payload: str
    encrypted: bool
    method: str


# ──────────── helpers ────────────
def _b64url_nopad(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _sorted_compact_json(payload: dict) -> str:
    """Компактный JSON с отсортированными по алфавиту ключами — байт-в-байт как
    ``sortedCompactJson`` в @incy/link-encoder (иначе crypt1 не совпадёт).
    ``ensure_ascii=False`` повторяет поведение JS ``JSON.stringify`` (не эскейпит
    не-ASCII)."""
    keys = sorted(payload.keys())
    parts = [
        json.dumps(k, separators=(",", ":"), ensure_ascii=False)
        + ":"
        + json.dumps(payload[k], separators=(",", ":"), ensure_ascii=False)
        for k in keys
    ]
    return "{" + ",".join(parts) + "}"


# ──────────── INCY ────────────
def _incy_import(sub_url: str) -> str:
    # incy://import/{data} — авто-детект подписки (docs/apps/incy/deep-links.md).
    return f"incy://import/{sub_url}"


def _incy_crypt1(sub_url: str) -> str | None:
    """Локальный AES-256-GCM crypt1. Возвращает ``incy://crypt1/…`` или None
    (тогда вызывающий откатывается на import). K1 сверен с published fingerprint;
    выход байт-в-байт совпадает с npm-пакетом."""
    try:
        key_b64 = config.INCY_CRYPT1_KEY_B64
        if not key_b64:
            return None
        key = base64.b64decode(key_b64)
        if len(key) != 32:
            log.warning("incy crypt1: ключ K1 не 32 байта (%d) — фолбэк", len(key))
            return None
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        payload: dict = {"url": sub_url, "v": 1}
        provider = (config.APP_LINK_PROVIDER_NAME or "").strip()
        if provider:
            payload["n"] = provider[:128]
        plaintext = _sorted_compact_json(payload).encode("utf-8")
        iv = _os.urandom(12)
        ct_tag = AESGCM(key).encrypt(iv, plaintext, None)  # ct‖tag(16)
        return "incy://crypt1/" + _b64url_nopad(iv + ct_tag)
    except Exception as e:
        log.warning("incy crypt1 fail: %s — фолбэк на import", e)
        return None


def _build_incy(sub_url: str, crypto: bool | None = None) -> AppLink:
    use_crypto = config.APP_LINK_INCY_CRYPT1_ENABLED if crypto is None else crypto
    if use_crypto:
        enc = _incy_crypt1(sub_url)
        if enc:
            return AppLink(enc, enc, True, "crypt1")
    link = _incy_import(sub_url)
    return AppLink(link, link, False, "import")


# ──────────── v2raytun ────────────
def _v2raytun_import(sub_url: str) -> str:
    return f"v2raytun://import/{sub_url}"


def _v2raytun_crypt(sub_url: str) -> str | None:
    """Локальный RSA-4096 crypt. ФОРМАТ ОБЁРТКИ в доке не описан — реализуем
    наиболее вероятный (PKCS1v15 + стандартный base64). Включать только после
    проверки на живом клиенте (v2raytun iOS 2.4.2+). Ошибка → None (фолбэк)."""
    try:
        pem = config.V2RAYTUN_CRYPT_PUBKEY
        if not pem:
            return None
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.serialization import load_pem_public_key

        pub = load_pem_public_key(pem.encode("utf-8"))
        ct = pub.encrypt(sub_url.encode("utf-8"), padding.PKCS1v15())
        return "v2raytun://crypt/" + base64.b64encode(ct).decode("ascii")
    except Exception as e:
        log.warning("v2raytun crypt fail: %s — фолбэк на import", e)
        return None


def _build_v2raytun(sub_url: str, crypto: bool | None = None) -> AppLink:
    use_crypto = config.APP_LINK_V2RAYTUN_CRYPT_ENABLED if crypto is None else crypto
    if use_crypto:
        enc = _v2raytun_crypt(sub_url)
        if enc:
            return AppLink(enc, enc, True, "crypt")
    link = _v2raytun_import(sub_url)
    return AppLink(link, link, False, "import")


# ──────────── HAPP ────────────
def _parse_happ_response(text: str) -> str | None:
    """Достаёт ``happ://…`` из ответа crypto.happ.su. Формат ответа официально
    не зафиксирован → парсим оборонительно: сырой ``happ://`` текст, либо JSON
    (строка/словарь) с полем-ссылкой. Иначе None (фолбэк на сырой QR)."""
    text = (text or "").strip()
    if not text:
        return None
    if text.startswith("happ://"):
        return text
    try:
        data = json.loads(text)
    except Exception:
        return None
    if isinstance(data, str) and data.startswith("happ://"):
        return data
    if isinstance(data, dict):
        # Имя ключа официально не зафиксировано (реальный ответ crypto.happ.su —
        # {"encrypted_link":"happ://crypt5/…"}), поэтому берём первое строковое
        # значение, начинающееся с happ:// — устойчиво к переименованию ключа.
        for v in data.values():
            if isinstance(v, str) and v.startswith("happ://"):
                return v
    return None


async def _happ_crypt5(sub_url: str) -> str | None:
    """``happ://crypt5/…`` через внешний API. Любая ошибка → None.
    Кэширование — во внешнем слое build_app_link_cached (по device_id), чтобы
    ссылка перегенерировалась при ротации ключа."""
    try:
        import httpx

        from core.http_client import RoutedClient
        async with RoutedClient("happ",timeout=config.HAPP_CRYPTO_TIMEOUT_SEC) as client:
            resp = await client.post(config.HAPP_CRYPTO_API_URL, json={"url": sub_url})
            resp.raise_for_status()
            link = _parse_happ_response(resp.text)
        if not link:
            log.warning("happ crypt5: не распознал ответ API — фолбэк на сырой QR")
            return None
        return link
    except Exception as e:
        log.warning("happ crypt5 api fail: %s — фолбэк на сырой QR",type(e).__name__)
        return None


async def _build_happ(sub_url: str, crypto: bool | None = None) -> AppLink:
    use_crypto = config.APP_LINK_HAPP_CRYPT5_ENABLED if crypto is None else crypto
    if use_crypto:
        enc = await _happ_crypt5(sub_url)
        if enc:
            return AppLink(enc, enc, True, "crypt5")
    # У HAPP нет plain-import-deeplink'а → сырой sub_url в QR, deeplink=None
    # (в UI вместо кнопки «Добавить» — подсказка «скопируйте ссылку»).
    return AppLink(None, sub_url, False, "plain")


# ──────────── публичный API ────────────
async def _beta():
    """Never use a stale enabled flag for an external transmission."""
    import asyncio
    from core import db
    try:
        async with asyncio.timeout(2):
            pool=await db.get_pool()
            return bool(await pool.fetchval("SELECT links_beta FROM billing_settings WHERE id=1"))
    except Exception as exc:
        log.error("Link policy unavailable: %s",type(exc).__name__)
        return False


def _plain(app_id,sub_url):
    if app_id=="incy":
        return _build_incy(sub_url,False)
    if app_id=="v2raytun":
        return _build_v2raytun(sub_url,False)
    return AppLink(None,sub_url,False,"plain")


def _import_format(app_id: str) -> str:
    """Resolve the current app registry before choosing a supported import format."""
    from stores import project_settings
    catalog = project_settings.current("apps")
    if catalog is None:
        return app_id
    return catalog["apps"].get(app_id, {}).get("encoder", "plain")


async def build_app_link(app_id: str, sub_url: str, os: str | None = None,
                         crypto: bool | None = None) -> AppLink:
    """Строит ссылку/QR под приложение. Никогда не бросает — при любой ошибке
    отдаёт безопасный фолбэк (обычная import-ссылка или сырой sub_url).

    crypto: None → как в бизнес-флагах APP_LINK_*_ENABLED (боевое поведение);
    True/False → форсировать крипто/обычную ссылку (для debug-превью в админке)."""
    app_id = _import_format(app_id)
    if crypto is False or not await _beta():
        return _plain(app_id,sub_url)
    try:
        if app_id == "incy":
            return _build_incy(sub_url, crypto)
        if app_id == "v2raytun":
            return _build_v2raytun(sub_url, crypto)
        if app_id == "happ":
            return await _build_happ(sub_url, crypto)
    except Exception as e:
        log.warning("build_app_link(%s) неожиданно упал: %s — сырой QR", app_id, e)
    # Неизвестный app_id или защита-от-всего: сырой sub_url в QR, без deeplink.
    return AppLink(None, sub_url, False, "plain")


async def build_app_link_cached(device_id: str, app_id: str, sub_url: str,
                                os: str | None = None) -> AppLink:
    """Как build_app_link, но с общим кэшем по (device_id, app_id) в Redis
    (стор sub_cache) — не шифруем/не дёргаем crypto-API на каждый показ (бот и
    сайт делят кэш). У подписок со слотами кэш дополнительно привязан к хешу
    текущей ссылки, так как внутренний device_id не меняется при её отзыве.

    HAPP transient-фолбэк (method='plain' — API был недоступен) НЕ кэшируем,
    чтобы при следующем показе повторить попытку к API. Никогда не бросает."""
    if not await _beta():
        return _plain(_import_format(app_id),sub_url)
    try:
        from stores import sub_cache, project_settings

        if sub_url.rsplit("/",1)[-1].startswith("s") and "." in sub_url.rsplit("/",1)[-1]:
            import hashlib
            app_id_cache=app_id+"-"+hashlib.sha256(sub_url.encode()).hexdigest()[:24]
        else:
            app_id_cache=app_id
        if project_settings.revision():
            app_id_cache += f"-{_import_format(app_id)}-{project_settings.revision()}"
        cached = await sub_cache.get_cached_applink(device_id, app_id_cache)
        if cached:
            try:
                return AppLink(**cached)
            except Exception:
                log.warning("Invalid cached app link")
    except Exception as e:
        log.debug("applink cache read fail (%s/%s): %s", device_id, app_id, e)

    link = await build_app_link(app_id, sub_url, os)

    if link.method != "plain":
        try:
            from stores import sub_cache

            await sub_cache.set_cached_applink(device_id, app_id_cache, asdict(link))
        except Exception as e:
            log.debug("applink cache write fail (%s/%s): %s", device_id, app_id, e)
    return link
