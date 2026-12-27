"""Поддержка (sihasupport) — тикеты-треды «клиент ↔ форум». ФАЗА 1.

Один TG-бот ↔ форум-супергруппа владельца. Каждый клиент = один ТРЕД (топик в
форуме) = архив со всей историей. Клиент пишет боту в ЛС → сообщения копируются в
его топик; владелец пишет в топике → уходит клиенту в ЛС. Оркестрация (Telegram-
вызовы create_forum_topic/send_message) — в `bot/support_bot.py`; ЭТОТ модуль
Telegram НЕ трогает (БД + чистые функции → тестируемо без сети, тест=бой).

«Тред vs сессия»: тред — на человека (архив, Ф1). Сессии (эпизоды для операторов) —
Фаза 3, тут их ещё нет; поля person_kind/web_session/user_id заложены в схему сразу,
чтобы Ф2 (веб) и Ф3 (операторы) встали без миграции-репэйнта.
"""
from __future__ import annotations

import html as _html
import secrets as _secrets
from datetime import UTC as _UTC, timedelta as _timedelta

# Лимиты Telegram: имя топика форума ≤ 128 симв.; тело сообщения ≤ 4096
# (оставляем запас под экранирование/обрезку-маркер).
_TOPIC_NAME_MAX = 128
_MSG_MAX = 4000

# Веб-livechat (Ф2): лимиты формы «представиться» анонима.
_NAME_MAX = 64
_CONTACT_MAX = 128

# Redis-каналы реле веб-livechat — ЕДИНЫЙ источник имён для web.py и бота
# (иначе рассинхрон канала = сообщения в никуда). web → TO_FORUM_CHANNEL → бот
# постит в топик; ответ владельца → web_reply_channel(thread) → SSE в браузер.
TO_FORUM_CHANNEL = "support.to_forum"


def web_reply_channel(thread_id: int) -> str:
    return f"support.web_reply:{int(thread_id)}"


# ─────────────── Чистые функции (тест = бой) ───────────────
def display_name(first_name=None, username=None, user_short=None,
                 tg_user_id=None) -> str:
    """Человекочитаемое имя клиента. Приоритет: имя → @username → #user_short →
    tg:<id> → 'Клиент'. Чистая."""
    for v in (first_name,
              (f"@{username}" if username else None),
              (f"#{user_short}" if user_short else None),
              (f"tg:{tg_user_id}" if tg_user_id else None)):
        s = str(v).strip() if v is not None else ""
        if s:
            return s
    return "Клиент"


def topic_title(ticket_no: int, name: str) -> str:
    """Название топика форума: «Тикет #<N> · <имя>», обрезано до лимита Telegram
    (128). Префикс «Тикет #N · » сохраняем всегда, режем только имя. Чистая."""
    prefix = f"Тикет #{int(ticket_no)} · "
    room = max(0, _TOPIC_NAME_MAX - len(prefix))
    nm = " ".join(str(name or "Клиент").split())      # схлопнуть пробелы/переводы строк
    if len(nm) > room:
        nm = nm[:max(0, room - 1)].rstrip() + "…"
    return (prefix + nm)[:_TOPIC_NAME_MAX]


def safe_tg_text(raw, limit: int = _MSG_MAX) -> str:
    """Экранирует пользовательский текст под parse_mode=HTML (анти-инъекция тегов)
    и обрезает до limit. None/пусто → ''. Обрезаем ДО экранирования, чтобы не
    разрубить HTML-сущность пополам. Чистая."""
    s = "" if raw is None else str(raw)
    if len(s) > limit:
        s = s[:limit - 1].rstrip() + "…"
    return _html.escape(s, quote=False)


def thread_header(profile: dict) -> str:
    """HTML-шапка первого поста в топике (кто написал). profile — dict с любыми из
    ключей name/username/tg_user_id/user_short/balance. Строим только из
    присутствующих. Чистая (тест=бой)."""
    p = profile or {}
    nm = display_name(p.get("name"), p.get("username"),
                      p.get("user_short"), p.get("tg_user_id"))
    lines = [f"🆕 <b>{_html.escape(str(nm))}</b>"]
    meta = []
    if p.get("username"):
        meta.append(f"@{_html.escape(str(p['username']))}")
    if p.get("tg_user_id"):
        meta.append(f"tg:<code>{int(p['tg_user_id'])}</code>")
    if p.get("user_short"):
        meta.append(f"#{_html.escape(str(p['user_short']))}")
    if meta:
        lines.append(" · ".join(meta))
    if p.get("balance") is not None:
        try:
            lines.append(f"Баланс: <b>{float(p['balance']):.2f}₽</b>")
        except (TypeError, ValueError):
            pass
    return "\n".join(lines)


# ─────────────── Веб-livechat (Ф2): чистые функции ───────────────
def new_web_session() -> str:
    """Случайный идентификатор веб-сессии поддержки (кука анонима; для
    залогиненного — тоже маркер «у треда есть веб-канал»). 32 hex ≤ VARCHAR(64)."""
    return _secrets.token_hex(16)


def clean_web_intro(name, contact) -> tuple[bool, str, str, str]:
    """Валидирует форму «представиться» анонима. Возвращает
    (ok, name, contact, err). Схлопывает пробелы, режет до лимитов. Имя и
    контакт обязательны (аноним без контакта — некому отвечать при закрытой
    вкладке). Чистая (тест=бой)."""
    nm = " ".join(str(name or "").split())[:_NAME_MAX]
    ct = " ".join(str(contact or "").split())[:_CONTACT_MAX]
    if len(nm) < 2:
        return False, nm, ct, "Укажите имя (хотя бы 2 символа)."
    if len(ct) < 3:
        return False, nm, ct, "Укажите контакт для связи (Telegram / email / телефон)."
    return True, nm, ct, ""


def web_intro_header(name: str, contact: str = "", profile: dict | None = None) -> str:
    """HTML-шапка первого поста веб-треда в форуме владельца. Показывает имя,
    контакт и (если залогинен) профиль+баланс + бейдж «веб-чат». ВЛАДЕЛЕЦ видит
    всё — редакция контактов для операторов делается отдельно в Ф3. Чистая."""
    p = profile or {}
    nm = name or display_name(p.get("name"), p.get("username"),
                              p.get("user_short"), p.get("tg_user_id"))
    lines = [f"🌐 <b>{_html.escape(str(nm))}</b> <i>(веб-чат)</i>"]
    if contact:
        lines.append(f"Контакт: <code>{_html.escape(str(contact))}</code>")
    meta = []
    if p.get("user_short"):
        meta.append(f"#{_html.escape(str(p['user_short']))}")
    if p.get("username"):
        meta.append(f"@{_html.escape(str(p['username']))}")
    if meta:
        lines.append(" · ".join(meta))
    if p.get("balance") is not None:
        try:
            lines.append(f"Баланс: <b>{float(p['balance']):.2f}₽</b>")
        except (TypeError, ValueError):
            pass
    return "\n".join(lines)


def reply_targets(thread: dict) -> dict:
    """Куда доставлять сообщение КЛИЕНТУ (ответ владельца / зеркало). tg — есть
    tg_user_id (ЛС в TG). web — есть веб-канал: либо `web_session` (аноним открыл
    виджет), либо `user_id` (ЗАЛОГИНЕННЫЙ — у него всегда есть ЛК-виджет, SSE
    авторизуется по user_id, поэтому зеркалим и туда, даже если web_session к
    треду ещё не привязан). Тред может быть ОБА (залогинен + привязан TG) → шлём
    в оба канала. Незарегистрированный TG-юзер (нет user_id/web_session) → только
    TG. Чистая (тест=бой)."""
    t = thread or {}
    return {"tg": bool(t.get("tg_user_id")),
            "web": bool(t.get("web_session") or t.get("user_id"))}


def web_session_applies(uid) -> bool:
    """Учитывать ли резолв по `web_session` (куке браузера). ТОЛЬКО для АНОНИМА
    (uid is None). ⚠️ Фикс утечки окт-2026: залогиненному анонимный тред по куке
    НЕ приклеиваем — иначе на ОБЩЕМ браузере/устройстве чужой аноним-контент
    (видео/сообщения) достался бы тому, кто залогинился следом (и наоборот). У
    залогиненного свой тред по user_id, веб-канал работает через user_id-SSE
    (reply_targets.web), web_session ему не нужен. Чистая (тест=бой)."""
    return uid is None


def _as_utc(dt):
    """Нормализовать datetime к aware-UTC (naive → UTC). None → None. Чистая."""
    if dt is None:
        return None
    return dt.replace(tzinfo=_UTC) if dt.tzinfo is None else dt


def should_nudge(*, last_nudge_at, client_read_at, last_other_at=None) -> bool:
    """Слать ли НОВЫЙ нудж клиенту «вам ответили в поддержке» (анти-спам). Нудж —
    один на ПЕРИОД НЕПРОЧИТАННОГО: пока клиент не прочитал/не переоткрыл чат, сколько
    бы оператор ни писал — шлём один раз. Шлём (True), если:
      • ещё не слали (`last_nudge_at` is None), ИЛИ
      • клиент прочитал/открыл чат ПОСЛЕ нашего нуджа (`client_read_at` >
        `last_nudge_at`) → период закрылся, новый ответ снова непрочитан, ИЛИ
      • клиенту пришло ДРУГОЕ сообщение в бот ПОСЛЕ нуджа (`last_other_at` >
        `last_nudge_at`) → наш нудж уехал вверх, напоминаем заново (только TG-канал).
    Иначе нудж ещё «висит» непрочитанным → False. Чистая (тест=бой), tz-safe."""
    ln = _as_utc(last_nudge_at)
    if ln is None:
        return True
    cr = _as_utc(client_read_at)
    if cr is not None and cr > ln:
        return True
    lo = _as_utc(last_other_at)
    if lo is not None and lo > ln:
        return True
    return False


def pick_primary_thread(a: dict, b: dict) -> tuple[dict, dict]:
    """Из ДВУХ открытых тредов ОДНОГО человека (создан анонимно по web_session и
    отдельно по user_id/TG — частичные UNIQUE не ловят дубль через разные ключи)
    выбрать главный (хранить) и второстепенный (влить в главный и закрыть).
    Правило ранга (меньше = важнее): тред с топиком форума (реальный архив) важнее
    бестопикового; при равенстве — где больше сообщений (`msg_count`); тай-брейк —
    меньший id (исходный тикет). Возвращает (primary, secondary). Чистая — решение
    отдельно от БД, чтобы покрыть тестом (тест=бой; реальный мерж зовёт ЭТО)."""
    def rank(t: dict) -> tuple:
        return (
            0 if t.get("forum_thread_id") else 1,     # есть топик → раньше
            -int(t.get("msg_count") or 0),            # больше сообщений → раньше
            int(t.get("id") or 0),                    # старше (меньший id) → раньше
        )
    return (a, b) if rank(a) <= rank(b) else (b, a)


def message_public(row: dict) -> dict:
    """Строка support_messages → публичный JSON для виджета (без внутренних id
    форума/сессии). created_at → ISO-строка. Чистая."""
    r = row or {}
    ca = r.get("created_at")
    return {
        "id": r.get("id"),
        "direction": r.get("direction"),
        "sender_role": r.get("sender_role"),
        "text": r.get("text") or "",
        "file_type": r.get("file_type"),       # photo|video|document|None
        "file_name": r.get("file_name"),       # для подписи/скачивания (document)
        "file_size": r.get("file_size"),       # байт (для «имя · 12 КБ»)
        "created_at": ca.isoformat() if hasattr(ca, "isoformat") else ca,
    }


def first_unread_id(messages, prev_read_at):
    """Id первого НЕпрочитанного сообщения ОТ ПОДДЕРЖКИ — для разделителя
    «непрочитано» в виджете-клиенте.

    Непрочитанное = сообщение `direction='out'` (ответ поддержки/оператора) с
    `created_at` ПОЗЖЕ `prev_read_at` — момента прошлого чтения/открытия чата
    клиентом (`support_threads.client_last_read_at`, снимок ДО текущего stamp'а).
    Клиент вставляет разделитель перед этим сообщением и скроллит к нему; None →
    непрочитанного нет → листаем вниз.

    `prev_read_at is None` (чтение ни разу не фиксировалось — легаси-тред или
    клиент писал только из TG) → None: границы не знаем, безопаснее листать вниз,
    чем раскручивать всю историю к первому ответу. `messages` — хронологический
    (id ASC) список строк support_messages (created_at = datetime). Чистая, тест=бой."""
    if prev_read_at is None:
        return None
    for m in messages or []:
        m = m or {}
        if m.get("direction") != "out":
            continue
        ca = m.get("created_at")
        if ca is not None and ca > prev_read_at:
            return m.get("id")
    return None


def media_of(message) -> tuple[str | None, str | None, str]:
    """Вложение из TG-сообщения → (file_id, file_type, display_text). Чистая: НЕ
    импортирует aiogram, читает атрибуты через getattr (тест=бой с заглушкой).
    file_type: 'photo' (крупнейший размер `photo[-1]`) | 'video' | 'document'.
    display_text — метка для журнала/веба/архива («🖼 Скриншот»/«🎞 Видео»/«📎 Файл»
    + подпись, если она есть). Нет медиа → (None, None, '')."""
    cap = (getattr(message, "caption", None) or "").strip()
    _suf = (f": {cap}" if cap else "")
    photo = getattr(message, "photo", None)
    if photo:
        return photo[-1].file_id, "photo", "🖼 Скриншот" + _suf
    vid = getattr(message, "video", None)
    if vid is not None:
        return vid.file_id, "video", "🎞 Видео" + _suf
    doc = getattr(message, "document", None)
    if doc is not None:
        return doc.file_id, "document", "📎 Файл" + _suf
    return None, None, ""


def web_message_cap(raw, limit: int = _MSG_MAX) -> str:
    """Режет текст веб-сообщения до лимита (БЕЗ HTML-escape — веб рендерит как
    textContent, экранирование под TG делает safe_tg_text на постинге в форум).
    None/пусто → ''. Чистая."""
    s = "" if raw is None else str(raw).strip()
    if len(s) > limit:
        s = s[:limit - 1].rstrip() + "…"
    return s


# ─────────────── Веб-аплоад вложений (Ф2) ───────────────
# Хранилище = Telegram (у нас только file_id). Разрешённые типы — по РАСШИРЕНИЮ
# (надёжнее MIME: браузер часто шлёт octet-stream для .log/.conf), MIME — фолбэк.
# Картинки — только безопасные растровые (SVG исключён: inline-SVG = XSS-вектор).
_UP_IMG_EXT = {"png", "jpg", "jpeg", "gif", "webp"}
_UP_VID_EXT = {"mp4", "webm", "mov", "m4v"}
_UP_DOC_EXT = {"txt", "log", "json", "csv", "pdf", "yaml", "yml",
               "conf", "ini", "xml", "har", "zip"}
UPLOAD_BLOB_TTL_SEC = 600          # TTL хэндовера байтов web→бот в Redis (секунды)


def _ext_of(filename) -> str:
    name = (filename or "").strip().lower()
    dot = name.rfind(".")
    if dot < 0 or dot == len(name) - 1:
        return ""
    ext = name[dot + 1:]
    return ext if ext.isalnum() else ""


def upload_category(mime, filename) -> str | None:
    """Категория загружаемого файла → 'photo' | 'video' | 'document' | None (тип не
    разрешён). Приоритет — расширение имени, затем MIME. Чистая (тест=бой)."""
    ext = _ext_of(filename)
    if ext in _UP_IMG_EXT:
        return "photo"
    if ext in _UP_VID_EXT:
        return "video"
    if ext in _UP_DOC_EXT:
        return "document"
    m = (str(mime or "").split(";")[0]).strip().lower()
    if m in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
        return "photo"
    if m.startswith("video/"):
        return "video"
    # Документы — ЯВНЫЙ allowlist (НЕ весь text/*: text/html = XSS-вектор).
    if m in {"text/plain", "text/csv", "application/json", "application/pdf",
             "application/zip", "application/xml"}:
        return "document"
    return None


def upload_cap_bytes(category: str, *, image_mb: int, file_mb: int,
                     video_mb: int) -> int:
    """Потолок размера (в байтах) для категории. Чистая."""
    mb = {"photo": image_mb, "video": video_mb,
          "document": file_mb}.get(category, file_mb)
    return int(mb) * 1024 * 1024


def web_upload_label(category: str, filename: str = "") -> str:
    """Метка вложения для журнала/архива/веб-истории. Для файла — с именем. Чистая."""
    base = {"photo": "🖼 Скриншот", "video": "🎞 Видео",
            "document": "📎 Файл"}.get(category, "📎 Файл")
    nm = " ".join(str(filename or "").split())
    return f"{base}: {nm}" if (nm and category == "document") else base


def upload_blob_key(msg_id: int) -> str:
    """Redis-ключ хэндовера байтов веб-аплоада (web пишет base64 → бот читает/шлёт
    в Telegram → DEL). По id сообщения. Чистая."""
    return f"support:upload:{int(msg_id)}"


def is_topic_deleted_error(err_text) -> bool:
    """True, если ошибка Telegram означает «топик форума удалён/не существует» —
    тогда бот ПЕРЕСОЗДАЁт топик треда и повторяет отправку (владелец мог снести
    топик вручную, а `forum_thread_id` в БД остался). Чистая (тест=бой)."""
    s = str(err_text or "").lower()
    return ("message thread not found" in s
            or "topic_deleted" in s
            or "topic deleted" in s
            or "message_thread_not_found" in s)


def tg_reply_with_context(text, last_inbound_channel, web_prefix,
                          limit: int = 4096) -> str:
    """Текст ответа владельца для доставки в TG-ЛС. Если последнее ВХОДЯЩЕЕ
    клиента было из ВЕБА (в TG его нет), добавляем префикс-подсказку, чтобы клиент
    понял, на что ответ («💬 Ответ на ваше сообщение с сайта:»). Иначе — текст как
    есть (в TG выше видно сообщение клиента). Обрезаем под лимит TG, сохраняя
    префикс. Пустой `web_prefix` → подсказку не добавляем. Чистая (тест=бой)."""
    body = "" if text is None else str(text)
    prefix = " ".join(str(web_prefix or "").split())
    if last_inbound_channel == "web" and prefix:
        room = max(0, limit - len(prefix) - 2)          # 2 = два перевода строки
        if len(body) > room:
            body = body[:max(0, room - 1)].rstrip() + "…"
        return f"{prefix}\n\n{body}"
    return body[:limit]


# ═══════════════ Фаза 3: операторы / сессии — чистые функции ═══════════════
def session_topic_title(session_id: int) -> str:
    """Название топика сессии в ГРУППЕ оператора. БЕЗ имени клиента (приватность:
    оператор не должен знать, кто это). Чистая."""
    return f"Сессия #{int(session_id)}"


def thread_header_operator(profile: dict | None, session_id: int | None = None) -> str:
    """РЕДАКТИРОВАННАЯ шапка для группы оператора. Приватность (жёсткое требование):
    БЕЗ имени / @username / tg_id / почты — по ним оператор мог бы связаться с
    клиентом в обход (увод/продажа данных). Показываем только номер сессии, баланс
    и внутренний НЕ-контактный `user_short`. Полная шапка (с контактами) — только в
    форуме владельца (`web_intro_header`/`thread_header`). Чистая (тест=бой)."""
    p = profile or {}
    lines = []
    if session_id is not None:
        lines.append(f"🎫 <b>Сессия #{int(session_id)}</b>")
    if p.get("user_short"):
        lines.append(f"Клиент <code>#{_html.escape(str(p['user_short']))}</code>")
    if p.get("balance") is not None:
        try:
            lines.append(f"Баланс: <b>{float(p['balance']):.2f}₽</b>")
        except (TypeError, ValueError):
            pass
    lines.append("<i>Контактные данные клиента скрыты</i>")
    return "\n".join(lines)


def has_free_slot(active_count: int, max_slots: int) -> bool:
    """Есть ли у оператора свободный слот (активных сессий < потолка). Чистая."""
    return int(active_count) < max(1, int(max_slots))


def _dispatch_key(op: dict):
    """Ключ сортировки «отдохнувший первым»: кто дольше не брал заявку — раньше.
    Никогда не бравший (`last_active_at IS NULL`) — самый отдохнувший."""
    la = op.get("last_active_at")
    if la is None:
        return (0, int(op.get("tg_user_id") or 0))
    ts = la.timestamp() if hasattr(la, "timestamp") else float(la)
    return (1, ts)


def pick_dispatch_targets(free_operators: list, *, first_k: int,
                          elapsed_min: float, escalate_after_min: float) -> list:
    """Кому из свободных операторов слать «Принять?» СЕЙЧАС. До эскалации —
    `first_k` самым отдохнувшим; после `escalate_after_min` мин без принятия —
    ВСЕМ свободным. `free_operators` — уже отфильтрованные по свободному слоту
    (dict с tg_user_id + last_active_at). Возвращает список tg_user_id. Чистая."""
    ordered = sorted(free_operators or [], key=_dispatch_key)
    ids = [op.get("tg_user_id") for op in ordered if op.get("tg_user_id") is not None]
    if float(elapsed_min) >= float(escalate_after_min):
        return ids                                   # эскалация — всем свободным
    return ids[:max(1, int(first_k))]


def should_autoclose(session: dict, now, idle_hours: int) -> bool:
    """Пора ли авто-закрыть сессию: взята (assigned), оператор ОТВЕТИЛ ПОСЛЕДНИМ
    (мяч на стороне клиента) и клиент молчит ≥ idle_hours. Если клиент написал
    после ответа оператора — НЕ закрываем (ждёт ответа). Чистая (тест=бой)."""
    s = session or {}
    if s.get("status") != "assigned":
        return False
    orl = s.get("operator_last_reply_at")
    if orl is None:
        return False                                 # оператор ещё не отвечал
    clm = s.get("client_last_msg_at")
    if clm is not None and clm > orl:
        return False                                 # клиент написал последним
    return (now - orl) >= _timedelta(hours=int(idle_hours))


def should_start_new_session(open_session: dict | None, now,
                             gap_hours: int) -> bool:
    """Начинать ли НОВУЮ сессию на входящее клиента. Да, если открытой сессии нет
    ИЛИ открытая «протухла» — клиент молчал ≥ gap_hours (эпизод фактически
    завершён, страховка если sweep ещё не закрыл). Чистая (тест=бой)."""
    if not open_session:
        return True
    last = (open_session.get("client_last_msg_at")
            or open_session.get("assigned_at")
            or open_session.get("opened_at"))
    if last is None:
        return False
    return (now - last) >= _timedelta(hours=int(gap_hours))


def operator_visible(operator_session_id, msg_session_id) -> bool:
    """Видит ли оператор сообщение: только если оно из ЕГО ТЕКУЩЕЙ сессии.
    Повторное обращение = новая сессия → старую переписку оператор не видит.
    Чистая (тест=бой)."""
    if operator_session_id is None or msg_session_id is None:
        return False
    return int(msg_session_id) == int(operator_session_id)


# ─────────────── БД: треды ───────────────
async def profile_by_tg(conn, tg_user_id: int) -> dict | None:
    """Профиль платформенного юзера по Telegram ID — для шапки + привязки user_id.
    None = незарегистрированный (пишет боту, но в users его нет — это ок)."""
    r = await conn.fetchrow(
        """SELECT user_id, user_short, username,
                  (COALESCE(balance_main, 0) + COALESCE(balance_bonus, 0))::float8
                      AS balance
             FROM users WHERE tg_id = $1""",
        int(tg_user_id),
    )
    return dict(r) if r else None


async def profile_by_user_id(conn, user_id: int) -> dict | None:
    """Профиль платформенного юзера по user_id — для редакт-шапки оператора
    (user_short + баланс), когда клиент пришёл из веба и tg_id неизвестен."""
    r = await conn.fetchrow(
        """SELECT user_short, username,
                  (COALESCE(balance_main, 0) + COALESCE(balance_bonus, 0))::float8
                      AS balance
             FROM users WHERE user_id = $1""",
        int(user_id),
    )
    return dict(r) if r else None


async def find_open_thread_by_tg(conn, tg_user_id: int) -> dict | None:
    r = await conn.fetchrow(
        "SELECT * FROM support_threads WHERE tg_user_id = $1 AND status = 'open' "
        "ORDER BY (forum_thread_id IS NULL), id LIMIT 1",
        int(tg_user_id),
    )
    return dict(r) if r else None


async def thread_by_forum_topic(conn, forum_chat_id: int,
                                forum_thread_id: int) -> dict | None:
    """Открытый тред по (форум, message_thread_id топика) — для ответа владельца."""
    r = await conn.fetchrow(
        "SELECT * FROM support_threads WHERE forum_chat_id = $1 "
        "AND forum_thread_id = $2 AND status = 'open'",
        int(forum_chat_id), int(forum_thread_id),
    )
    return dict(r) if r else None


async def create_thread(conn, *, tg_user_id, user_id, web_session, person_kind,
                        forum_chat_id, title) -> dict:
    """INSERT треда (forum_thread_id проставим после create_forum_topic). id =
    номер тикета. Частичный UNIQUE на (tg_user_id) WHERE status='open' защищает от
    дублей — вызывающий ловит UniqueViolation и перечитывает."""
    r = await conn.fetchrow(
        """INSERT INTO support_threads
             (person_kind, tg_user_id, user_id, web_session, forum_chat_id, title,
              status, created_at, last_msg_at)
           VALUES ($1, $2, $3, $4, $5, $6, 'open', NOW(), NOW())
           RETURNING *""",
        person_kind, tg_user_id, user_id, web_session, int(forum_chat_id), title,
    )
    return dict(r)


async def set_forum_topic(conn, thread_id: int, forum_thread_id: int,
                          title: str) -> None:
    """Закрепить созданный топик форума за тредом + финальное название (с номером)."""
    await conn.execute(
        "UPDATE support_threads SET forum_thread_id = $1, title = $2 WHERE id = $3",
        int(forum_thread_id), title, int(thread_id),
    )


async def touch_thread(conn, thread_id: int) -> None:
    await conn.execute(
        "UPDATE support_threads SET last_msg_at = NOW() WHERE id = $1",
        int(thread_id),
    )


async def stamp_client_read(conn, thread_id: int) -> int | None:
    """Отметить, что клиент прочитал/открыл чат (сброс анти-спама нуджей). Возвращает
    id колокольчика «вам ответили» (`web_notif_id`), который висел непрочитанным, —
    чтобы caller его погасил; и обнуляет его в треде. None → гасить нечего."""
    tid = int(thread_id)
    old = await conn.fetchval(
        "SELECT web_notif_id FROM support_threads WHERE id = $1", tid)
    await conn.execute(
        "UPDATE support_threads SET client_last_read_at = NOW(), web_notif_id = NULL "
        "WHERE id = $1", tid)
    return int(old) if old else None


async def mark_tg_nudge(conn, thread_id: int) -> None:
    """Зафиксировать время нуджа в ВПН-бот (анти-спам «один на период непрочитанного»)."""
    await conn.execute(
        "UPDATE support_threads SET tg_nudge_at = NOW() WHERE id = $1", int(thread_id))


async def mark_web_nudge(conn, thread_id: int, notif_id: int | None) -> None:
    """Зафиксировать время колокольчика-нуджа + его id (гасим при чтении чата)."""
    await conn.execute(
        "UPDATE support_threads SET web_nudge_at = NOW(), web_notif_id = $2 WHERE id = $1",
        int(thread_id), (int(notif_id) if notif_id else None))


# ─────────────── БД: веб-livechat (Ф2) ───────────────
async def find_open_thread_by_user(conn, user_id: int) -> dict | None:
    """Открытый тред залогиненного юзера (слияние веб+TG: TG-тред тоже несёт
    user_id, если юзер зарегистрирован → возвращаем ТОТ ЖЕ)."""
    r = await conn.fetchrow(
        "SELECT * FROM support_threads WHERE user_id = $1 AND status = 'open' "
        "ORDER BY (forum_thread_id IS NULL), id LIMIT 1",
        int(user_id),
    )
    return dict(r) if r else None


async def find_open_thread_by_web_session(conn, web_session: str) -> dict | None:
    """Открытый АНОНИМНЫЙ тред по куке браузера. `AND user_id IS NULL` (фикс утечки
    окт-2026): тред, принадлежащий АККАУНТУ (user_id задан), по web_session НЕ
    находится — иначе на общем браузере аноним нашёл бы чужой залогиненный тред."""
    r = await conn.fetchrow(
        "SELECT * FROM support_threads WHERE web_session = $1 AND status = 'open' "
        "AND user_id IS NULL "
        "ORDER BY (forum_thread_id IS NULL), id LIMIT 1",
        str(web_session),
    )
    return dict(r) if r else None


async def thread_by_id(conn, thread_id: int) -> dict | None:
    r = await conn.fetchrow("SELECT * FROM support_threads WHERE id = $1",
                            int(thread_id))
    return dict(r) if r else None


async def attach_web_session(conn, thread_id: int, web_session: str) -> None:
    """Пометить существующий (напр. TG) тред веб-каналом — чтобы ответы владельца
    шли и в браузер. НЕ затираем уже проставленный web_session (другая вкладка)."""
    await conn.execute(
        "UPDATE support_threads SET web_session = $1 "
        "WHERE id = $2 AND web_session IS NULL",
        str(web_session), int(thread_id),
    )


async def attach_user_id(conn, thread_id: int, user_id: int) -> None:
    """Привязать user_id к треду, созданному АНОНИМНО (web_session без user_id),
    когда тот же человек оказался залогинен — чтобы тред дальше находился и по
    user_id (слияние веб-анонима с ЛК). НЕ затираем уже проставленный user_id.
    Вызывается ТОЛЬКО когда у юзера нет другого открытого треда (иначе partial-
    UNIQUE uq_support_threads_open_user) — на всякий случай best-effort."""
    try:
        await conn.execute(
            "UPDATE support_threads SET user_id = $1 "
            "WHERE id = $2 AND user_id IS NULL",
            int(user_id), int(thread_id),
        )
    except Exception:  # noqa: BLE001 — гонка/конфликт UNIQUE: оставляем как есть
        pass


async def count_messages(conn, thread_id: int) -> int:
    """Число сообщений в треде (для выбора главного при слиянии дублей)."""
    return int(await conn.fetchval(
        "SELECT COUNT(*) FROM support_messages WHERE thread_id = $1",
        int(thread_id)) or 0)


async def merge_open_threads(conn, primary_id: int, secondary_id: int) -> None:
    """Слить дубль-тред `secondary` в главный `primary` (оба — один человек,
    открытые по разным ключам). БЕЗ потери данных: журнал и сессии перецепляются на
    главный, пустые ключи главного заполняются из второстепенного, второстепенный
    ЗАКРЫВАЕТСЯ. Порядок важен: сперва перецепить + ЗАКРЫТЬ secondary (уходит из
    частичных UNIQUE по open), и ТОЛЬКО потом объединить ключи в primary — иначе два
    открытых треда с одним user_id/web_session нарушат uq_support_threads_open_*.
    Идемпотентно: повторный вызов не находит открытым secondary → no-op на ключах,
    журнал уже перенесён. Главный топик форума сохраняется (архив)."""
    primary_id, secondary_id = int(primary_id), int(secondary_id)
    if primary_id == secondary_id:
        return
    await conn.execute(
        "UPDATE support_messages SET thread_id = $1 WHERE thread_id = $2",
        primary_id, secondary_id)
    await conn.execute(
        "UPDATE support_sessions SET thread_id = $1 WHERE thread_id = $2",
        primary_id, secondary_id)
    await conn.execute(
        "UPDATE support_threads SET status = 'closed' WHERE id = $1", secondary_id)
    await conn.execute(
        """UPDATE support_threads p SET
               tg_user_id  = COALESCE(p.tg_user_id,  s.tg_user_id),
               user_id     = COALESCE(p.user_id,     s.user_id),
               web_session = COALESCE(p.web_session, s.web_session),
               last_msg_at = GREATEST(COALESCE(p.last_msg_at, s.last_msg_at),
                                      COALESCE(s.last_msg_at, p.last_msg_at))
             FROM support_threads s
            WHERE p.id = $1 AND s.id = $2""",
        primary_id, secondary_id)


async def append_message(conn, *, thread_id: int, direction: str, text: str,
                         sender_role: str = "client", channel: str = "web",
                         tg_message_id: int | None = None,
                         session_id: int | None = None,
                         file_id: str | None = None,
                         file_type: str | None = None,
                         file_name: str | None = None,
                         file_size: int | None = None) -> dict:
    """Записать сообщение в журнал треда (история виджета + реплей SSE/оператору).
    file_id/file_type — вложение (TG file_id, тип photo|video|document); file_name/
    file_size — оригинальное имя и размер (веб-аплоад). Возвращает {id, created_at}."""
    r = await conn.fetchrow(
        """INSERT INTO support_messages
             (thread_id, session_id, direction, sender_role, channel, text,
              file_id, file_type, file_name, file_size, tg_message_id, created_at)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, NOW())
           RETURNING id, created_at""",
        int(thread_id), session_id, direction, sender_role, channel,
        text or "", file_id, file_type, file_name,
        (int(file_size) if file_size is not None else None), tg_message_id,
    )
    return dict(r)


async def history(conn, thread_id: int, limit: int = 50) -> list[dict]:
    """Последние `limit` сообщений треда в хронологическом порядке (для отрисовки
    при открытии виджета). Берём свежий хвост, отдаём по возрастанию id."""
    rows = await conn.fetch(
        """SELECT * FROM (
               SELECT id, direction, sender_role, text,
                      file_type, file_name, file_size, created_at
                 FROM support_messages
                WHERE thread_id = $1
                ORDER BY id DESC
                LIMIT $2
           ) t ORDER BY id ASC""",
        int(thread_id), int(limit),
    )
    return [dict(r) for r in rows]


async def thread_journal(conn, thread_id: int, limit: int = 1000) -> list[dict]:
    """Полный журнал треда (вкл. file_id) по возрастанию id — для бэкофилла
    архив-форума из durable-журнала (восстановление /sync и само-исцеление при
    пересоздании топика). В отличие от history() отдаёт file_id — нужно, чтобы
    пере-отправить медиа в форум по тому же file_id."""
    rows = await conn.fetch(
        """SELECT id, direction, sender_role, channel, text,
                  file_id, file_type, file_name, created_at
             FROM support_messages
            WHERE thread_id = $1
            ORDER BY id ASC
            LIMIT $2""",
        int(thread_id), int(limit),
    )
    return [dict(r) for r in rows]


def forum_archive_line(m: dict, *, limit: int) -> str:
    """Строка для бэкофилла ТЕКСТОВОГО сообщения в архив-форум из журнала
    (чистая, тест=бой). Префикс роли совпадает с живым постингом в форум:
    клиент — без префикса (как и живьём), оператор — «👤 Оператор:», владелец —
    «💬 Владелец:». Текст экранируется safe_tg_text (parse_mode=HTML)."""
    role = m.get("sender_role") or ""
    direction = m.get("direction") or ""
    body = safe_tg_text(m.get("text") or "", limit=limit)
    if role == "operator":
        return "👤 <i>Оператор:</i> " + body
    if role == "owner" or (direction == "out" and role not in ("client",)):
        return "💬 <i>Владелец:</i> " + body
    return body                                   # клиент — как живой постинг


def forum_archive_caption(m: dict, *, limit: int = 1024) -> str:
    """Подпись для бэкофилла МЕДИА в архив-форум (роль-префикс + текст, обрезка
    под лимит подписи Telegram). Экранирование не нужно (caption без parse_mode)."""
    role = m.get("sender_role") or ""
    direction = m.get("direction") or ""
    text = m.get("text") or ""
    if role == "operator":
        pref = "👤 Оператор: "
    elif role == "owner" or (direction == "out" and role != "client"):
        pref = "💬 Владелец: "
    else:
        pref = ""
    return (pref + text)[:limit]


def delivery_mark(delivered: bool) -> str:
    """Пометка доставки ответа оператора/владельца для архив-форума (чистая,
    тест=бой). Показывается строкой под зеркалом ответа, чтобы владелец видел,
    дошло ли клиенту, без лазанья в логи."""
    return "✓ доставлено" if delivered else "⚠️ НЕ доставлено клиенту"


async def message_for_proxy(conn, msg_id: int) -> dict | None:
    """Строка сообщения для прокси /api/support/file: thread_id (для проверки
    владения), file_id (для getFile), file_type/file_name (Content-Type/имя)."""
    r = await conn.fetchrow(
        "SELECT thread_id, file_id, file_type, file_name "
        "FROM support_messages WHERE id = $1", int(msg_id))
    return dict(r) if r else None


async def set_message_file(conn, msg_id: int, file_id: str,
                           file_type: str | None = None) -> None:
    """Проставить TG file_id сообщению после отправки байтов веб-аплоада в форум
    (до этого file_id=NULL). file_type оставляем как был, если не передан."""
    if file_type is None:
        await conn.execute(
            "UPDATE support_messages SET file_id = $1 WHERE id = $2",
            str(file_id), int(msg_id))
    else:
        await conn.execute(
            "UPDATE support_messages SET file_id = $1, file_type = $2 WHERE id = $3",
            str(file_id), file_type, int(msg_id))


async def last_inbound_channel(conn, thread_id: int) -> str | None:
    """Канал ПОСЛЕДНЕГО входящего сообщения клиента в треде ('web'|'tg') — чтобы
    при ответе владельца в TG понять, видит ли клиент там своё сообщение. None =
    входящих в журнале нет (чистый TG-тред без веб-капабилити ничего не пишет)."""
    return await conn.fetchval(
        "SELECT channel FROM support_messages "
        "WHERE thread_id = $1 AND direction = 'in' ORDER BY id DESC LIMIT 1",
        int(thread_id),
    )


# ─────────────── БД: операторы (Ф3) ───────────────
async def operator_by_tg(conn, tg_user_id: int) -> dict | None:
    r = await conn.fetchrow("SELECT * FROM support_operators WHERE tg_user_id = $1",
                            int(tg_user_id))
    return dict(r) if r else None


async def upsert_operator(conn, *, tg_user_id: int, name: str, role: str = "operator",
                          max_slots: int | None = None) -> dict:
    """Завести/обновить оператора (имя/роль/слоты). group_chat_id НЕ трогаем — он
    ловится отдельно на /register. Идемпотентно по PK."""
    r = await conn.fetchrow(
        """INSERT INTO support_operators (tg_user_id, name, role, max_slots, active)
             VALUES ($1, $2, $3, COALESCE($4, 5), TRUE)
           ON CONFLICT (tg_user_id) DO UPDATE
             SET name = EXCLUDED.name, role = EXCLUDED.role,
                 max_slots = COALESCE($4, support_operators.max_slots),
                 active = TRUE
           RETURNING *""",
        int(tg_user_id), name, role, max_slots,
    )
    return dict(r)


async def set_operator_group(conn, tg_user_id: int, group_chat_id: int) -> None:
    await conn.execute(
        "UPDATE support_operators SET group_chat_id = $1 WHERE tg_user_id = $2",
        int(group_chat_id), int(tg_user_id),
    )


async def set_operator_active(conn, tg_user_id: int, active: bool) -> None:
    await conn.execute(
        "UPDATE support_operators SET active = $1 WHERE tg_user_id = $2",
        bool(active), int(tg_user_id),
    )


async def touch_operator(conn, tg_user_id: int) -> None:
    await conn.execute(
        "UPDATE support_operators SET last_active_at = NOW() WHERE tg_user_id = $1",
        int(tg_user_id),
    )


async def operator_by_group(conn, group_chat_id: int) -> dict | None:
    r = await conn.fetchrow(
        "SELECT * FROM support_operators WHERE group_chat_id = $1", int(group_chat_id))
    return dict(r) if r else None


async def list_operators(conn) -> list[dict]:
    rows = await conn.fetch("SELECT * FROM support_operators ORDER BY created_at")
    return [dict(r) for r in rows]


async def free_operators(conn) -> list[dict]:
    """Активные операторы (роль operator) с настроенной группой и СВОБОДНЫМ слотом
    (активных сессий < max_slots). Отсортировано «отдохнувший первым» уже в
    pick_dispatch_targets; тут отдаём кандидатов с last_active_at/group_chat_id."""
    rows = await conn.fetch(
        """SELECT o.tg_user_id, o.group_chat_id, o.last_active_at, o.max_slots,
                  COALESCE(s.cnt, 0) AS active_cnt
             FROM support_operators o
             LEFT JOIN (SELECT operator_id, COUNT(*) AS cnt FROM support_sessions
                         WHERE status = 'assigned' GROUP BY operator_id) s
               ON s.operator_id = o.tg_user_id
            WHERE o.active = TRUE AND o.role = 'operator'
              AND o.group_chat_id IS NOT NULL
              AND COALESCE(s.cnt, 0) < o.max_slots""")
    return [dict(r) for r in rows]


# ─────────────── БД: сессии (Ф3) ───────────────
async def open_session_for_thread(conn, thread_id: int) -> dict | None:
    """Открытая (unassigned|assigned) сессия треда — последняя."""
    r = await conn.fetchrow(
        "SELECT * FROM support_sessions WHERE thread_id = $1 "
        "AND status IN ('unassigned','assigned') ORDER BY id DESC LIMIT 1",
        int(thread_id),
    )
    return dict(r) if r else None


async def create_session(conn, thread_id: int) -> dict:
    """Новая сессия. opened_at = время ТРИГГЕРНОГО сообщения (последнее входящее —
    оно записано в журнал ДО создания сессии и в TG-, и в веб-пути), чтобы реплей
    оператору точно совпал с границей сессии: включил сообщение, создавшее заявку,
    и НЕ зацепил сообщения только что закрытой сессии (даже если клиент написал
    снова через секунды). Фолбэк NOW() — если входящих ещё нет."""
    r = await conn.fetchrow(
        """INSERT INTO support_sessions (thread_id, status, opened_at, client_last_msg_at)
             VALUES ($1, 'unassigned',
                     COALESCE((SELECT MAX(created_at) FROM support_messages
                                WHERE thread_id = $1 AND direction = 'in'), NOW()),
                     NOW())
           RETURNING *""",
        int(thread_id),
    )
    return dict(r)


async def claim_session(conn, session_id: int, operator_id: int) -> dict | None:
    """Атомарный claim: выигрывает ПЕРВЫЙ оператор. Проигравший получает None."""
    r = await conn.fetchrow(
        """UPDATE support_sessions
             SET operator_id = $1, status = 'assigned', assigned_at = NOW()
           WHERE id = $2 AND operator_id IS NULL AND status = 'unassigned'
           RETURNING *""",
        int(operator_id), int(session_id),
    )
    return dict(r) if r else None


async def set_session_topic(conn, session_id: int, operator_topic_id: int) -> None:
    await conn.execute(
        "UPDATE support_sessions SET operator_topic_id = $1 WHERE id = $2",
        int(operator_topic_id), int(session_id),
    )


async def mark_session_dispatched(conn, session_id: int) -> None:
    await conn.execute(
        "UPDATE support_sessions SET last_dispatch_at = NOW() WHERE id = $1",
        int(session_id))


async def session_by_id(conn, session_id: int) -> dict | None:
    r = await conn.fetchrow("SELECT * FROM support_sessions WHERE id = $1",
                            int(session_id))
    return dict(r) if r else None


async def assigned_session_of_thread(conn, thread_id: int) -> dict | None:
    r = await conn.fetchrow(
        "SELECT * FROM support_sessions WHERE thread_id = $1 AND status = 'assigned' "
        "ORDER BY id DESC LIMIT 1", int(thread_id))
    return dict(r) if r else None


async def session_by_operator_topic(conn, operator_id: int,
                                    operator_topic_id: int) -> dict | None:
    r = await conn.fetchrow(
        "SELECT * FROM support_sessions WHERE operator_id = $1 "
        "AND operator_topic_id = $2 AND status = 'assigned'",
        int(operator_id), int(operator_topic_id))
    return dict(r) if r else None


async def operator_active_count(conn, operator_id: int) -> int:
    return await conn.fetchval(
        "SELECT COUNT(*) FROM support_sessions "
        "WHERE operator_id = $1 AND status = 'assigned'", int(operator_id)) or 0


async def session_messages(conn, thread_id: int, opened_at, limit: int = 50) -> list[dict]:
    """Сообщения ТЕКУЩЕЙ сессии для реплея оператору при принятии (он видит ТОЛЬКО
    свою сессию). Окно строгое `created_at >= opened_at`: `opened_at` = время
    триггерного сообщения (см. `create_session`), поэтому реплей включает именно
    сообщение, создавшее заявку, и всё после, но НЕ сообщения прошлой (закрытой)
    сессии — даже если клиент написал снова через секунды. Приватность: старые
    сессии (до opened_at) НЕ видны."""
    rows = await conn.fetch(
        "SELECT direction, sender_role, text, file_id, file_type, created_at "
        "FROM support_messages WHERE thread_id = $1 AND created_at >= $2 "
        "ORDER BY id ASC LIMIT $3", int(thread_id), opened_at, int(limit))
    return [dict(r) for r in rows]


async def mark_operator_reply(conn, session_id: int) -> None:
    await conn.execute(
        "UPDATE support_sessions SET operator_last_reply_at = NOW() WHERE id = $1",
        int(session_id))


async def mark_client_msg(conn, session_id: int) -> None:
    await conn.execute(
        "UPDATE support_sessions SET client_last_msg_at = NOW() WHERE id = $1",
        int(session_id))


async def close_session(conn, session_id: int, reason: str) -> dict | None:
    r = await conn.fetchrow(
        """UPDATE support_sessions SET status = 'closed', closed_at = NOW(),
               close_reason = $2
           WHERE id = $1 AND status != 'closed' RETURNING *""",
        int(session_id), reason[:24])
    return dict(r) if r else None


async def sessions_to_autoclose(conn, idle_hours: int) -> list[dict]:
    """Взятые сессии, где оператор ответил последним и клиент молчит ≥ idle_hours."""
    rows = await conn.fetch(
        """SELECT * FROM support_sessions
            WHERE status = 'assigned' AND operator_last_reply_at IS NOT NULL
              AND (client_last_msg_at IS NULL
                   OR client_last_msg_at <= operator_last_reply_at)
              AND operator_last_reply_at < NOW() - make_interval(hours => $1)""",
        int(idle_hours))
    return [dict(r) for r in rows]


async def unassigned_sessions(conn) -> list[dict]:
    """Очередь непринятых сессий (FIFO по opened_at) — для добора при свободном слоте."""
    rows = await conn.fetch(
        "SELECT * FROM support_sessions WHERE status = 'unassigned' ORDER BY id ASC")
    return [dict(r) for r in rows]


async def threads_to_archive(conn, ttl_days: int) -> list[dict]:
    """Открытые треды старше ttl_days (по last_msg_at) — для ретеншн-sweep главного
    форума. ttl_days<=0 → пусто (хранить вечно)."""
    if int(ttl_days) <= 0:
        return []
    rows = await conn.fetch(
        """SELECT id, forum_chat_id, forum_thread_id FROM support_threads
            WHERE status = 'open' AND forum_thread_id IS NOT NULL
              AND last_msg_at < NOW() - make_interval(days => $1)""",
        int(ttl_days))
    return [dict(r) for r in rows]
