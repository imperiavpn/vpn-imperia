"""Поддержка (sihasupport) — чистые функции тикетов-тредов (Фаза 1). Тест=бой:
бот зовёт ровно эти функции для имён/шапки/экранирования."""
from datetime import UTC, datetime, timedelta

from core.rate_limits import RULES
from stores import support_store as ss


# ─────────── display_name: приоритет имя → @username → #short → tg:id ───────────
def test_display_name_priority():
    assert ss.display_name("Иван", "ivan", "A1B2C3D", 42) == "Иван"
    assert ss.display_name(None, "ivan", "A1B2C3D", 42) == "@ivan"
    assert ss.display_name(None, None, "A1B2C3D", 42) == "#A1B2C3D"
    assert ss.display_name(None, None, None, 42) == "tg:42"
    assert ss.display_name(None, None, None, None) == "Клиент"


def test_display_name_skips_blank():
    # Пустое/пробельное имя не выбирается — падаем на @username.
    assert ss.display_name("   ", "ivan", None, None) == "@ivan"


# ─────────── topic_title: «Тикет #N · Имя», ≤128, префикс сохраняется ───────────
def test_topic_title_basic():
    assert ss.topic_title(42, "Иван") == "Тикет #42 · Иван"


def test_topic_title_collapses_whitespace():
    assert ss.topic_title(1, "Мой\n\n  iPhone") == "Тикет #1 · Мой iPhone"


def test_topic_title_truncates_keeping_prefix():
    t = ss.topic_title(7, "Я" * 300)
    assert len(t) <= 128
    assert t.startswith("Тикет #7 · ")
    assert t.endswith("…")


# ─────────── safe_tg_text: экранирование HTML + обрезка ───────────
def test_safe_tg_text_escapes_html():
    assert ss.safe_tg_text("<b>hi</b> & <x>") == "&lt;b&gt;hi&lt;/b&gt; &amp; &lt;x&gt;"


def test_safe_tg_text_truncates():
    out = ss.safe_tg_text("a" * 5000, limit=100)
    assert len(out) <= 100
    assert out.endswith("…")


def test_safe_tg_text_none_empty():
    assert ss.safe_tg_text(None) == ""
    assert ss.safe_tg_text("") == ""


# ─────────── thread_header: собирается только из присутствующих полей ───────────
def test_thread_header_full():
    h = ss.thread_header({"name": "Иван", "username": "ivan", "tg_user_id": 42,
                          "user_short": "A1B2C3D", "balance": 150.5})
    assert "Иван" in h
    assert "@ivan" in h
    assert "tg:<code>42</code>" in h
    assert "#A1B2C3D" in h
    assert "150.50₽" not in h


def test_thread_header_minimal_no_balance_line():
    h = ss.thread_header({"tg_user_id": 42})
    assert "tg:<code>42</code>" in h
    assert "Баланс" not in h


def test_thread_header_escapes_name():
    h = ss.thread_header({"name": "<b>x</b>", "tg_user_id": 1})
    assert "<b>x</b>" not in h
    assert "&lt;b&gt;x&lt;/b&gt;" in h


# ─────────── rate-limit правило зарегистрировано (бот на него опирается) ───────────
def test_support_rate_rule_registered():
    assert "support_tg_msg" in RULES
    assert RULES["support_tg_msg"].fail_mode == "open"


# ═══════════════ Фаза 2: веб-livechat ═══════════════
# ─────────── clean_web_intro: имя+контакт обязательны, режутся по лимиту ───────────
def test_clean_web_intro_ok():
    ok, nm, ct, err = ss.clean_web_intro("  Иван  ", "@ivan")
    assert ok and nm == "Иван" and ct == "@ivan" and err == ""


def test_clean_web_intro_requires_name():
    ok, _, _, err = ss.clean_web_intro("", "@ivan")
    assert not ok and "имя" in err.lower()


def test_clean_web_intro_requires_contact():
    ok, _, _, err = ss.clean_web_intro("Иван", "")
    assert not ok and "контакт" in err.lower()


def test_clean_web_intro_truncates():
    ok, nm, ct, _ = ss.clean_web_intro("Я" * 200, "x" * 400)
    assert ok and len(nm) <= 64 and len(ct) <= 128


def test_clean_web_intro_collapses_whitespace():
    ok, nm, ct, _ = ss.clean_web_intro("Иван\n\n  Петров", "mail@\nx.ru")
    assert ok and nm == "Иван Петров" and ct == "mail@ x.ru"


# ─────────── new_web_session: уникальный hex ≤64 ───────────
def test_new_web_session_shape():
    a, b = ss.new_web_session(), ss.new_web_session()
    assert a != b and len(a) == 32 and all(c in "0123456789abcdef" for c in a)


# ─────────── reply_targets: куда доставлять ответ владельца ───────────
def test_reply_targets_tg_only():
    assert ss.reply_targets({"tg_user_id": 42}) == {"tg": True, "web": False}


def test_reply_targets_web_only():
    assert ss.reply_targets({"web_session": "abc"}) == {"tg": False, "web": True}


def test_reply_targets_both():
    t = ss.reply_targets({"tg_user_id": 42, "web_session": "abc"})
    assert t == {"tg": True, "web": True}


def test_reply_targets_logged_in_user_gets_web():
    # Залогиненный (user_id) — веб-капабл БЕЗ web_session: у него всегда есть
    # ЛК-виджет (SSE по user_id). Это чинит баг «ответ ушёл только в TG».
    assert ss.reply_targets({"user_id": 7}) == {"tg": False, "web": True}
    # TG-тред зарегистрированного юзера (tg + user_id) → ОБА канала (синк ЛК↔TG).
    assert ss.reply_targets({"tg_user_id": 42, "user_id": 7}) == {"tg": True, "web": True}


def test_reply_targets_empty():
    assert ss.reply_targets({}) == {"tg": False, "web": False}


# ─────────── web_intro_header: имя/контакт/баланс, escape, бейдж ───────────
def test_web_intro_header_full():
    h = ss.web_intro_header("Иван", "@ivan",
                            {"user_short": "A1B2C3D", "balance": 99.0})
    assert "Иван" in h and "веб-чат" in h
    assert "@ivan" in h  # контакт-строка (владельцу видно)
    assert "#A1B2C3D" in h and "99.00₽" not in h


def test_web_intro_header_escapes():
    h = ss.web_intro_header("<b>x</b>", "<i>c</i>")
    assert "<b>x</b>" not in h and "&lt;b&gt;x&lt;/b&gt;" in h
    assert "&lt;i&gt;c&lt;/i&gt;" in h


def test_web_intro_header_no_contact_no_balance():
    h = ss.web_intro_header("Иван")
    assert "Иван" in h and "Контакт" not in h and "Баланс" not in h


# ─────────── web_message_cap: обрезка без HTML-escape ───────────
def test_web_message_cap_no_escape():
    # Веб рендерит textContent — escape тут НЕ нужен (делается на постинге в TG).
    assert ss.web_message_cap("<b>hi</b>") == "<b>hi</b>"


def test_web_message_cap_truncates():
    out = ss.web_message_cap("a" * 5000, limit=100)
    assert len(out) <= 100 and out.endswith("…")


def test_web_message_cap_none_empty():
    assert ss.web_message_cap(None) == "" and ss.web_message_cap("   ") == ""


# ─────────── tg_reply_with_context: префикс-подсказка, если клиент писал из веба ───────────
_PFX = "💬 Ответ на ваше сообщение с сайта:"


def test_tg_reply_prefix_when_last_was_web():
    out = ss.tg_reply_with_context("привет", "web", _PFX)
    assert out == f"{_PFX}\n\nпривет"


def test_tg_reply_no_prefix_when_last_was_tg():
    assert ss.tg_reply_with_context("привет", "tg", _PFX) == "привет"


def test_tg_reply_no_prefix_when_no_inbound():
    assert ss.tg_reply_with_context("привет", None, _PFX) == "привет"


def test_tg_reply_no_prefix_when_prefix_empty():
    # Пустой префикс (владелец отключил подсказку) → текст как есть даже для веба.
    assert ss.tg_reply_with_context("привет", "web", "") == "привет"


def test_tg_reply_truncates_keeping_prefix():
    out = ss.tg_reply_with_context("a" * 5000, "web", _PFX, limit=100)
    assert len(out) <= 100 and out.startswith(_PFX) and out.endswith("…")


# ─────────── first_unread_id: разделитель «непрочитано» в виджете ───────────
_T0 = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)


def _m(mid, direction, minutes):
    return {"id": mid, "direction": direction, "created_at": _T0 + timedelta(minutes=minutes)}


def test_first_unread_none_when_never_read():
    # prev_read_at None (легаси-тред/только TG) → границы не знаем → листаем вниз.
    msgs = [_m(1, "in", 0), _m(2, "out", 1)]
    assert ss.first_unread_id(msgs, None) is None


def test_first_unread_picks_first_out_after_read():
    # Читали в 10:05; ответ поддержки (out) в 10:10 — непрочитан, его-то и ищем.
    read = _T0 + timedelta(minutes=5)
    msgs = [_m(1, "in", 0), _m(2, "out", 3), _m(3, "in", 6), _m(4, "out", 10), _m(5, "out", 12)]
    # msg#2 (out @3мин) уже прочитан (до read), msg#4 — первый после read.
    assert ss.first_unread_id(msgs, read) == 4


def test_first_unread_ignores_client_own_messages():
    # Свои сообщения клиента (direction 'in') непрочитанными не считаются,
    # даже если они новее read.
    read = _T0 + timedelta(minutes=5)
    msgs = [_m(1, "in", 10), _m(2, "in", 11)]
    assert ss.first_unread_id(msgs, read) is None


def test_first_unread_none_when_all_read():
    read = _T0 + timedelta(minutes=20)
    msgs = [_m(1, "out", 1), _m(2, "out", 5)]
    assert ss.first_unread_id(msgs, read) is None


def test_first_unread_empty_or_bad():
    assert ss.first_unread_id([], _T0) is None
    assert ss.first_unread_id(None, _T0) is None


# ─────────── message_public: строка журнала → публичный JSON ───────────
class _Dt:
    def isoformat(self):
        return "2026-10-05T12:00:00+00:00"


def test_message_public_shape():
    pub = ss.message_public({"id": 7, "direction": "out", "sender_role": "owner",
                             "text": "привет", "created_at": _Dt()})
    assert pub == {"id": 7, "direction": "out", "sender_role": "owner",
                   "text": "привет", "file_type": None, "file_name": None,
                   "file_size": None, "created_at": "2026-10-05T12:00:00+00:00"}


def test_message_public_with_file():
    # Вложение: виджет рендерит по file_type+id через /api/support/file/<id>.
    pub = ss.message_public({"id": 9, "direction": "in", "sender_role": "client",
                             "text": "🖼 Скриншот", "file_type": "photo",
                             "file_name": "bug.png", "file_size": 1234,
                             "created_at": _Dt()})
    assert pub["file_type"] == "photo" and pub["file_name"] == "bug.png"
    assert pub["file_size"] == 1234 and pub["id"] == 9


# ─────────── Ф2 rate-rules зарегистрированы ───────────
def test_support_web_rate_rules_registered():
    assert "support_web_msg" in RULES and RULES["support_web_msg"].fail_mode == "open"
    assert "support_web_open_ip" in RULES
    # Открытие тикета — строгое (≈3/час): capacity маленький.
    assert RULES["support_web_open_ip"].capacity <= 5


# ─────────── media_of: вложение (скриншот/файл) из TG-сообщения ───────────
# Заглушки имитируют форму aiogram Message (бот зовёт ss.media_of(message) —
# тест=бой). Чистая функция читает атрибуты getattr'ом, aiogram не нужен.
class _Sz:
    def __init__(self, file_id):
        self.file_id = file_id


class _Msg:
    def __init__(self, *, photo=None, document=None, video=None, caption=None,
                 text=None):
        self.photo = photo
        self.document = document
        self.video = video
        self.caption = caption
        self.text = text


def test_media_of_photo_largest_size():
    # Фото → крупнейший размер (последний в списке) + метка «🖼 Скриншот».
    fid, ftype, disp = ss.media_of(_Msg(photo=[_Sz("small"), _Sz("big")]))
    assert fid == "big" and ftype == "photo" and disp == "🖼 Скриншот"


def test_media_of_photo_with_caption():
    fid, ftype, disp = ss.media_of(_Msg(photo=[_Sz("big")], caption="  вот баг  "))
    assert fid == "big" and ftype == "photo" and disp == "🖼 Скриншот: вот баг"


def test_media_of_document():
    fid, ftype, disp = ss.media_of(_Msg(document=_Sz("doc123"), caption="лог"))
    assert fid == "doc123" and ftype == "document" and disp == "📎 Файл: лог"


def test_media_of_text_only():
    # Нет фото/файла → пусто (бот трактует как текстовое сообщение).
    assert ss.media_of(_Msg(text="привет")) == (None, None, "")


def test_media_of_photo_wins_over_document():
    # Фото+файл в одном сообщении (редко) → приоритет фото.
    fid, ftype, _ = ss.media_of(_Msg(photo=[_Sz("p")], document=_Sz("d")))
    assert fid == "p" and ftype == "photo"


def test_media_of_video():
    fid, ftype, disp = ss.media_of(_Msg(video=_Sz("vid1"), caption="экран"))
    assert fid == "vid1" and ftype == "video" and disp == "🎞 Видео: экран"


# ─────────── Веб-аплоад: категория / потолок / метка / Redis-ключ ───────────
def test_upload_category_by_extension():
    # Расширение приоритетнее MIME (браузер часто шлёт octet-stream для логов).
    assert ss.upload_category("application/octet-stream", "screenshot.PNG") == "photo"
    assert ss.upload_category("application/octet-stream", "clip.mp4") == "video"
    assert ss.upload_category("application/octet-stream", "server.log") == "document"
    assert ss.upload_category("application/octet-stream", "data.json") == "document"


def test_upload_category_by_mime_fallback():
    # Нет/неизвестное расширение → решаем по MIME.
    assert ss.upload_category("image/jpeg", "noext") == "photo"
    assert ss.upload_category("video/webm", "noext") == "video"
    assert ss.upload_category("application/pdf", "noext") == "document"


def test_upload_category_rejects_unsafe():
    # SVG (inline-XSS), html, exe и пустое — не пропускаем.
    assert ss.upload_category("image/svg+xml", "x.svg") is None
    assert ss.upload_category("text/html", "x.html") is None
    assert ss.upload_category("application/x-msdownload", "x.exe") is None
    assert ss.upload_category("", "") is None


def test_upload_cap_bytes():
    assert ss.upload_cap_bytes("photo", image_mb=5, file_mb=5, video_mb=20) == 5 * 1024 * 1024
    assert ss.upload_cap_bytes("video", image_mb=5, file_mb=5, video_mb=20) == 20 * 1024 * 1024
    assert ss.upload_cap_bytes("document", image_mb=5, file_mb=7, video_mb=20) == 7 * 1024 * 1024


def test_web_upload_label():
    assert ss.web_upload_label("photo") == "🖼 Скриншот"
    assert ss.web_upload_label("video") == "🎞 Видео"
    assert ss.web_upload_label("document", "errors.log") == "📎 Файл: errors.log"
    # Картинка без имени — без «: name» (имя там не нужно).
    assert ss.web_upload_label("photo", "x.png") == "🖼 Скриншот"


def test_upload_blob_key():
    assert ss.upload_blob_key(42) == "support:upload:42"


# ─────────── is_topic_deleted_error: пересоздать топик, если владелец удалил ───────────
def test_is_topic_deleted_error():
    # Реальный текст от Telegram (из прод-логов).
    assert ss.is_topic_deleted_error(
        "Telegram server says - Bad Request: message thread not found")
    assert ss.is_topic_deleted_error("TOPIC_DELETED")
    # Не про удалённый топик — не триггерим пересоздание.
    assert not ss.is_topic_deleted_error("Bad Request: chat not found")
    assert not ss.is_topic_deleted_error("Forbidden: bot was blocked by the user")
    assert not ss.is_topic_deleted_error(None)


def test_support_web_upload_rule_registered():
    assert "support_web_upload" in RULES
    assert RULES["support_web_upload"].fail_mode == "open"


# ─────────── бэкофилл архив-форума из журнала (/sync, само-исцеление) ───────────
def test_forum_archive_line_role_prefix():
    # Клиент — без префикса (как и живой постинг клиентских сообщений).
    assert ss.forum_archive_line(
        {"direction": "in", "sender_role": "client", "text": "привет"},
        limit=4000) == "привет"
    # Оператор и владелец — с префиксом роли.
    assert ss.forum_archive_line(
        {"direction": "out", "sender_role": "operator", "text": "помогу"},
        limit=4000) == "👤 <i>Оператор:</i> помогу"
    assert ss.forum_archive_line(
        {"direction": "out", "sender_role": "owner", "text": "решено"},
        limit=4000).startswith("💬 <i>Владелец:</i> ")


def test_forum_archive_line_escapes_html():
    # Текст идёт в parse_mode=HTML → спецсимволы должны экранироваться (анти-инъекция).
    out = ss.forum_archive_line(
        {"direction": "in", "sender_role": "client", "text": "<b>x</b> & y"},
        limit=4000)
    assert "<b>x</b>" not in out and "&lt;b&gt;" in out and "&amp;" in out


def test_forum_archive_caption_prefix_and_trim():
    cap = ss.forum_archive_caption(
        {"direction": "out", "sender_role": "operator", "text": "см. скрин"})
    assert cap == "👤 Оператор: см. скрин"
    # Клиентское медиа — без префикса; обрезка под лимит подписи.
    long = ss.forum_archive_caption(
        {"direction": "in", "sender_role": "client", "text": "a" * 2000}, limit=1024)
    assert len(long) == 1024 and long[0] == "a"


def test_delivery_mark():
    assert ss.delivery_mark(True) == "✓ доставлено"
    assert "НЕ доставлено" in ss.delivery_mark(False)


# ─────────── pick_primary_thread: слияние дубль-тредов одного человека ───────────
def test_pick_primary_prefers_thread_with_forum_topic():
    # Тред с топиком форума (реальный архив) главнее бестопикового.
    a = {"id": 10, "forum_thread_id": 500, "msg_count": 1}
    b = {"id": 2, "forum_thread_id": None, "msg_count": 99}
    primary, secondary = ss.pick_primary_thread(a, b)
    assert primary["id"] == 10 and secondary["id"] == 2
    # Порядок аргументов не влияет на результат.
    primary2, secondary2 = ss.pick_primary_thread(b, a)
    assert primary2["id"] == 10 and secondary2["id"] == 2


def test_pick_primary_more_messages_when_both_have_topic():
    a = {"id": 5, "forum_thread_id": 100, "msg_count": 3}
    b = {"id": 6, "forum_thread_id": 200, "msg_count": 12}
    primary, _ = ss.pick_primary_thread(a, b)
    assert primary["id"] == 6          # больше сообщений


def test_pick_primary_tiebreak_lowest_id():
    # Оба с топиком, равное число сообщений → старший тикет (меньший id).
    a = {"id": 9, "forum_thread_id": 1, "msg_count": 4}
    b = {"id": 3, "forum_thread_id": 2, "msg_count": 4}
    primary, secondary = ss.pick_primary_thread(a, b)
    assert primary["id"] == 3 and secondary["id"] == 9


def test_pick_primary_handles_missing_fields():
    # Отсутствующие msg_count/forum_thread_id не роняют (дефолты 0/нет топика).
    a = {"id": 1}
    b = {"id": 2, "forum_thread_id": 7}
    primary, _ = ss.pick_primary_thread(a, b)
    assert primary["id"] == 2


# ─────────── should_nudge: анти-спам нуджей «вам ответили в поддержке» ───────────
from datetime import UTC as _UTC, datetime as _dt, timedelta as _tdelta

_T0 = _dt(2026, 10, 12, 12, 0, tzinfo=_UTC)


def test_should_nudge_first_time():
    # Ещё не слали → шлём.
    assert ss.should_nudge(last_nudge_at=None, client_read_at=None) is True
    assert ss.should_nudge(last_nudge_at=None, client_read_at=_T0) is True


def test_should_nudge_pending_suppressed():
    # Слали, клиент не читал и других сообщений не было → не спамим.
    assert ss.should_nudge(last_nudge_at=_T0, client_read_at=None) is False
    # Читал РАНЬШЕ нуджа (старое чтение) → всё ещё непрочитан → не шлём.
    assert ss.should_nudge(last_nudge_at=_T0,
                           client_read_at=_T0 - _tdelta(minutes=5)) is False


def test_should_nudge_rearm_on_read():
    # Клиент открыл/прочитал чат ПОСЛЕ нуджа → период закрылся → следующий ответ шлём.
    assert ss.should_nudge(last_nudge_at=_T0,
                           client_read_at=_T0 + _tdelta(minutes=1)) is True


def test_should_nudge_rearm_on_other_message():
    # В бот пришло ДРУГОЕ сообщение после нуджа (нудж уехал вверх) → напоминаем.
    assert ss.should_nudge(last_nudge_at=_T0, client_read_at=None,
                           last_other_at=_T0 + _tdelta(minutes=2)) is True
    # Другое сообщение было РАНЬШЕ нуджа → не влияет.
    assert ss.should_nudge(last_nudge_at=_T0, client_read_at=None,
                           last_other_at=_T0 - _tdelta(minutes=2)) is False


def test_should_nudge_tz_naive_mix():
    # naive last_nudge_at vs aware read (и наоборот) — не падаем, сравнение корректно.
    naive = _dt(2026, 10, 12, 12, 0)                 # трактуем как UTC
    assert ss.should_nudge(last_nudge_at=naive,
                           client_read_at=_T0 + _tdelta(minutes=1)) is True
    assert ss.should_nudge(last_nudge_at=_T0,
                           client_read_at=_dt(2026, 10, 12, 11, 59)) is False


# ── web_session_applies: резолв по куке ТОЛЬКО для анонима (фикс утечки окт-2026) ──
def test_web_session_applies_only_anonymous():
    # Аноним (uid None) → резолв по web_session применяется.
    assert ss.web_session_applies(None) is True
    # Залогиненный → НЕ применяется (анонимный тред по куке не приклеиваем).
    assert ss.web_session_applies(123) is False
    assert ss.web_session_applies(0) is False
