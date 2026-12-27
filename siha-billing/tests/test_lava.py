"""LAVA Business API — чистое ядро (подпись, тело счёта, разбор колбэка).

Второй провайдер приёма платежей (docs/integrations/lava-api.md). Тест=бой:
боевой путь (`create_payment` ветка lava + `/api/payment/webhook/lava`) зовёт
ровно эти функции.

⚠️ Формат ТЕЛА вебхука и имя заголовка с подписью в доступной документации НЕ
описаны — поэтому разбор толерантный (snake/camel/обёртка `data`), а подпись
ищется среди известных заголовков. Тесты фиксируют именно эту толерантность.
"""
import hashlib
import hmac

import pytest

from stores import payments
from stores.payments import (
    STATUS_CANCELED,
    STATUS_CHARGEBACKED,
    STATUS_CONFIRMED,
    STATUS_PENDING,
    lava_body_text,
    lava_invoice_payload,
    lava_order_id,
    lava_sign,
    lava_status_data,
    lava_status_payload,
    map_any_status,
    map_lava_status,
    method_code_int,
    parse_lava_webhook,
    parse_methods,
    verify_lava_signature,
)

_KEY = "secret-key"


def _sig(body: str, key: str = _KEY) -> str:
    return hmac.new(key.encode(), body.encode(), hashlib.sha256).hexdigest()


# ─────────── подпись ───────────

def test_lava_sign_matches_doc_algorithm():
    """HMAC-SHA256(тело, секретный ключ) → hex, как в доке Lava."""
    body = '{"sum":100,"orderId":"siha-301-abc"}'
    assert lava_sign(body, _KEY) == _sig(body)


def test_lava_sign_is_over_exact_string():
    """Подписывается ИМЕННО отправляемая строка: пересобрал JSON — подпись другая
    (частая ошибка из доки → 401)."""
    assert lava_sign('{"a":1,"b":2}', _KEY) != lava_sign('{"b":2,"a":1}', _KEY)
    assert lava_sign('{"a": 1}', _KEY) != lava_sign('{"a":1}', _KEY)


def test_lava_sign_without_key_is_not_crash():
    assert lava_sign("x", None) == lava_sign("x", "")


# ─────────── тело счёта ───────────

def test_invoice_payload_fields():
    body = lava_invoice_payload(user_id=301, amount=100.456, shop_id="shop-uuid",
                                order_id="siha-301-abc", service="sbp",
                                hook_url="https://site/api/payment/webhook/lava",
                                success_url="https://site/payment/success",
                                fail_url="https://site/payment/failed")
    assert body["sum"] == 100.46 and body["orderId"] == "siha-301-abc"
    assert body["shopId"] == "shop-uuid"
    assert body["includeService"] == ["sbp"]          # способ выбрали У НАС
    assert body["customFields"] == "user:301"         # плательщик для self-heal
    assert body["hookUrl"].endswith("/api/payment/webhook/lava")


def test_invoice_payload_without_service_shows_all():
    """Способ не задан → includeService не шлём (Lava покажет все методы проекта)."""
    body = lava_invoice_payload(user_id=1, amount=50, shop_id="s", order_id="o",
                                service=None, hook_url="h", success_url="s2", fail_url="f")
    assert "includeService" not in body


def test_order_id_is_unique_and_carries_user():
    a, b = lava_order_id(301), lava_order_id(301)
    assert a != b and a.startswith("siha-301-")


# ─────────── статусы ───────────

@pytest.mark.parametrize("raw,expected", [
    ("success", STATUS_CONFIRMED),
    ("fail", STATUS_CANCELED),
    ("expired", STATUS_CANCELED),
    ("refund", STATUS_CHARGEBACKED),      # возврат по оплаченному = chargeback у нас
    ("created", STATUS_PENDING),
    ("SUCCESS", STATUS_CONFIRMED),        # регистр не важен
    ("нечто", STATUS_PENDING),            # неизвестное НЕ начисляет
    ("", STATUS_PENDING), (None, STATUS_PENDING),
])
def test_map_lava_status(raw, expected):
    assert map_lava_status(raw) == expected


# ─────────── разбор колбэка ───────────

def test_parse_webhook_snake_case():
    got = parse_lava_webhook({"invoice_id": "inv-1", "order_id": "siha-301-abc",
                              "status": "success", "amount": "100.50",
                              "custom_fields": "user:301"})
    assert got == {"invoice_id": "inv-1", "order_id": "siha-301-abc",
                   "status": "success", "amount": 100.5, "user_id": 301}


def test_parse_webhook_camel_case_and_data_envelope():
    got = parse_lava_webhook({"data": {"invoiceId": "inv-2", "orderId": "o-2",
                                       "status": "fail", "sum": 10,
                                       "customFields": "user:7"}})
    assert got["invoice_id"] == "inv-2" and got["order_id"] == "o-2"
    assert got["status"] == "fail" and got["amount"] == 10.0 and got["user_id"] == 7


def test_parse_webhook_id_only():
    """Минимум: `id` + `status` (так выглядит статус-ответ Lava)."""
    got = parse_lava_webhook({"id": "inv-3", "status": "success"})
    assert got["invoice_id"] == "inv-3" and got["order_id"] == ""
    assert got["amount"] == 0.0 and got["user_id"] is None


@pytest.mark.parametrize("body", [
    None, "строка", 5, {}, {"status": "success"},            # нет ни одного id
    {"id": "inv"},                                            # нет статуса
])
def test_parse_webhook_garbage_is_none(body):
    """Непонятный колбэк не трогает деньги (роут отвечает 200 и пишет в журнал)."""
    assert parse_lava_webhook(body) is None


def test_parse_webhook_bad_amount_is_zero():
    got = parse_lava_webhook({"id": "i", "status": "success", "amount": "сто"})
    assert got["amount"] == 0.0


# ─────────── подпись вебхука ───────────

def test_verify_signature_accepts_known_headers():
    raw = '{"id":"inv","status":"success"}'
    for header in ("Signature", "X-Signature", "X-Api-Signature", "X-Hook-Signature"):
        assert verify_lava_signature({header: _sig(raw)}, raw, (_KEY,)) is True


def test_verify_signature_case_insensitive_hex_and_bearer():
    raw = '{"id":"inv"}'
    assert verify_lava_signature({"signature": _sig(raw).upper()}, raw, (_KEY,)) is True
    assert verify_lava_signature({"Authorization": "Bearer " + _sig(raw)}, raw, (_KEY,)) is True


def test_verify_signature_tries_both_keys():
    """Проверяем и «дополнительным», и секретным ключом: в доке не сказано, каким
    именно подписывается вебхук."""
    raw = '{"id":"inv"}'
    assert verify_lava_signature({"Signature": _sig(raw, "additional")}, raw,
                                 ("additional", _KEY)) is True


def test_verify_signature_rejects_wrong_and_missing():
    raw = '{"id":"inv"}'
    assert verify_lava_signature({"Signature": "deadbeef"}, raw, (_KEY,)) is False
    assert verify_lava_signature({}, raw, (_KEY,)) is False
    # Ключ не настроен → подпись проверить нечем → НЕ начисляем
    assert verify_lava_signature({"Signature": _sig(raw)}, raw, (None, "")) is False
    # Тело подменили — подпись считается по сырому телу
    assert verify_lava_signature({"Signature": _sig(raw)}, raw + " ", (_KEY,)) is False


# ─────────── реестр: способ на LAVA ───────────

def test_registry_accepts_lava_word_codes():
    """У LAVA код способа — слово (PayServiceEnum), и это НЕ число для Platega."""
    got = parse_methods([{"id": "sbp", "title": "СБП", "provider": "lava", "code": "sbp"},
                         {"id": "card", "title": "Карта", "provider": "lava", "code": "card"}])
    assert [m["code"] for m in got] == ["sbp", "card"]
    assert [method_code_int(m) for m in got] == [None, None]


# ─────────── сериализация тела (подпись считается по НЕЙ) ───────────

def test_body_text_matches_doc_example():
    """Как в примере доки Lava: дефолтный json.dumps (пробелы после `,` и `:`,
    юникод экранирован) — подписывается и отправляется ОДНА и та же строка."""
    body = {"sum": 100.0, "orderId": "order_1", "shopId": "x"}
    assert lava_body_text(body) == '{"sum": 100.0, "orderId": "order_1", "shopId": "x"}'


def test_body_text_escapes_unicode():
    """В comment у нас кириллица: экранируем, как PHP json_encode/Python json.dumps
    в примерах Lava (если они проверяют подпись по пересобранному JSON — сойдётся)."""
    text = lava_body_text({"comment": "Пополнение"})
    assert "\\u041f" in text and "Пополнение" not in text


def test_body_text_signature_is_over_sent_string():
    body = {"sum": 1, "orderId": "o"}
    text = lava_body_text(body)
    assert lava_sign(text, _KEY) == _sig(text)


# ─────────── опрос статуса счёта (боевой баг ноя-2026) ───────────

def test_status_payload_prefers_invoice_id():
    """Дока: shopId + invoiceId ЛИБО orderId."""
    assert lava_status_payload(shop_id="s", invoice_id="inv", order_id="ord") == {
        "shopId": "s", "invoiceId": "inv"}
    assert lava_status_payload(shop_id="s", order_id="ord") == {
        "shopId": "s", "orderId": "ord"}
    assert lava_status_payload(shop_id="s") == {"shopId": "s"}


def test_status_data_unwraps_envelope():
    assert lava_status_data({"data": {"status": "expired"}, "status": 200}) == {"status": "expired"}
    assert lava_status_data({"status": "expired"}) == {"status": "expired"}   # голый объект
    assert lava_status_data(None) == {} and lava_status_data("x") == {}


@pytest.mark.parametrize("provider,raw,expected", [
    # Суть бага: истёкший/неудавшийся счёт LAVA читался по таблице Platega
    # и оставался pending — платёж висел «ожидает» навсегда.
    ("lava", "expired", STATUS_CANCELED),
    ("lava", "fail", STATUS_CANCELED),
    ("lava", "success", STATUS_CONFIRMED),
    ("lava", "created", STATUS_PENDING),
    ("LAVA", "expired", STATUS_CANCELED),         # регистр провайдера не важен
    ("platega", "CONFIRMED", STATUS_CONFIRMED),
    ("platega", "CANCELED", STATUS_CANCELED),
    ("platega", "expired", STATUS_PENDING),       # у Platega такого статуса нет
    ("", "CONFIRMED", STATUS_CONFIRMED),          # пусто → Platega (легаси-строки)
    ("lava", None, STATUS_PENDING),
])
def test_map_any_status_uses_provider_table(provider, raw, expected):
    assert map_any_status(provider, raw) == expected


def test_invoice_expire_is_sent_and_optional():
    """Срок жизни счёта: без него LAVA держит 5 часов, и неоплаченный платёж
    выпадает из окна авто-реконсайла."""
    body = lava_invoice_payload(user_id=1, amount=100, shop_id="s", order_id="o",
                                service=None, hook_url="h", success_url="s2",
                                fail_url="f", expire_min=15)
    assert body["expire"] == 15
    body0 = lava_invoice_payload(user_id=1, amount=100, shop_id="s", order_id="o",
                                 service=None, hook_url="h", success_url="s2", fail_url="f")
    assert "expire" not in body0          # 0 → их дефолт


# ─────────── журнал входящих вебхуков ───────────

@pytest.mark.asyncio
async def test_journal_webhook_writes_headers_and_body(monkeypatch):
    """Каждый колбэк оставляет след в «Журнале ошибок»: имена заголовков (по ним
    видно, каким пришла подпись) + тело (формат вебхука LAVA в доке не описан)."""
    import core.error_log as error_log

    calls: list[dict] = []

    async def fake_log(message, **kw):
        calls.append({"message": message, **kw})

    monkeypatch.setattr(error_log, "log_error", fake_log)
    monkeypatch.setattr(payments.config, "PAYMENT_WEBHOOK_LOG_ENABLED", True, raising=False)
    await payments.journal_webhook(
        "lava", "принят: статус 'success' → confirmed",
        headers={"Signature": "abc", "Content-Type": "application/json"},
        raw_body='{"status":"success"}', extra={"ip": "1.2.3.4"})

    assert len(calls) == 1
    rec = calls[0]
    assert rec["source"] == "lava" and rec["level"] == "info"
    assert "LAVA: вебхук" in rec["message"]
    assert rec["context"]["headers"] == ["Content-Type", "Signature"]
    assert rec["context"]["body"] == '{"status":"success"}'
    assert rec["context"]["ip"] == "1.2.3.4"


@pytest.mark.asyncio
async def test_journal_webhook_respects_flag(monkeypatch):
    """Флаг выключен → в журнал не пишем (чтобы не вытеснять реальные ошибки)."""
    import core.error_log as error_log

    calls: list = []

    async def fake_log(message, **kw):
        calls.append(message)

    monkeypatch.setattr(error_log, "log_error", fake_log)
    monkeypatch.setattr(payments.config, "PAYMENT_WEBHOOK_LOG_ENABLED", False, raising=False)
    await payments.journal_webhook("lava", "принят", headers={}, raw_body="{}")
    assert calls == []


# ─────────── адрес, на который провайдер шлёт вебхук ───────────

def test_webhook_base_url_prefers_dedicated_key(monkeypatch):
    """Домен ЛК может вести на зарубежные edge-ноды, куда провайдер не достучится,
    поэтому адрес вебхука задаётся отдельно."""
    monkeypatch.setattr(payments.config, "CABINET_BASE_URL", "https://sihavpn.site", raising=False)
    monkeypatch.setattr(payments.config, "PAYMENT_WEBHOOK_BASE_URL",
                        "https://www.sihavpn.site/", raising=False)
    assert payments.webhook_base_url() == "https://www.sihavpn.site"
    assert payments.lava_hook_url() == "https://www.sihavpn.site/api/payment/webhook/lava"


def test_webhook_base_url_falls_back_to_cabinet(monkeypatch):
    """Ключ пуст → прежнее поведение (домен ЛК)."""
    monkeypatch.setattr(payments.config, "CABINET_BASE_URL", "https://sihavpn.site", raising=False)
    monkeypatch.setattr(payments.config, "PAYMENT_WEBHOOK_BASE_URL", "", raising=False)
    assert payments.lava_hook_url() == "https://sihavpn.site/api/payment/webhook/lava"
