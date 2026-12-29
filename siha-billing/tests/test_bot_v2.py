"""Бот v2: раскатка на своих, оферта, баннер, экран оплаты (чистые правила)."""


def test_rollout_on_empty_means_nobody():
    from core.utils import rollout_on
    assert rollout_on("", 1, 2) is False
    assert rollout_on(None, 1) is False


def test_rollout_on_all():
    from core.utils import rollout_on
    assert rollout_on("all", 7) is True
    assert rollout_on("*", None) is True
    assert rollout_on(" ALL ", 7) is True


def test_rollout_on_matches_any_id():
    """Владелец вписывает тот номер, что видит: tg_id ИЛИ user_id."""
    from core.utils import rollout_on
    assert rollout_on("301", 301, 55512345) is True       # user_id
    assert rollout_on("55512345", 301, 55512345) is True  # tg_id
    assert rollout_on("301, 999", 42, 77) is False
    assert rollout_on("301", None, None) is False


def test_method_picker_uses_same_rule():
    from stores.payments import method_picker_on
    assert method_picker_on(301, "301") is True
    assert method_picker_on(301, "") is False
    assert method_picker_on(None, "all") is True


def test_legal_urls():
    from bot.bot_content import legal_urls
    assert legal_urls("https://siha.site/") == (
        "https://siha.site/terms", "https://siha.site/privacy")
    assert legal_urls("") == ("", "")


def test_banner_kind():
    from bot.bot_content import banner_kind
    assert banner_kind("https://x/y.gif") == "animation"
    assert banner_kind("/media/landing/a.MP4") == "animation"
    assert banner_kind("https://x/y.png?v=2") == "photo"
    assert banner_kind("https://x/y.webp") == "photo"
    assert banner_kind("") == ""
    assert banner_kind("https://x/page") == ""


def test_pay_expire_seconds():
    """Срок жизни кнопки «Оплатить»: из ответа провайдера, иначе дефолт."""
    from stores.payments import pay_expire_seconds
    assert pay_expire_seconds("00:15:00") == 900
    assert pay_expire_seconds("01:00:00") == 3600
    assert pay_expire_seconds("", 15) == 900
    assert pay_expire_seconds(None, 5) == 300
    assert pay_expire_seconds("мусор", 15) == 900
    assert pay_expire_seconds("00:00:05") == 60        # кламп снизу
    assert pay_expire_seconds("99:00:00") == 6 * 3600  # кламп сверху
    assert pay_expire_seconds("600") == 600            # голые секунды


def test_home_only_rows():
    """v2: нижнее меню — одна кнопка «Главное меню» (она уже есть в меню)."""
    from bot.bot_content import home_only_rows
    rows = [[{"action": "main_menu", "text": "🏠 Главное меню"},
             {"action": "cabinet", "text": "👤 ЛК"}],
            [{"action": "balance", "text": "💰 Баланс"}]]
    assert home_only_rows(rows) == [[{"action": "main_menu", "text": "🏠 Главное меню"}]]


def test_home_only_rows_keeps_menu_without_home():
    """Кнопки «Главное меню» нет → меню остаётся как было (не оставляем
    юзера с клавиатурой без выхода)."""
    from bot.bot_content import home_only_rows
    rows = [[{"action": "balance", "text": "💰 Баланс"}]]
    assert home_only_rows(rows) == rows


def test_banner_url_default_and_off():
    """Пусто → бренд-баннер, off → ничего, свой адрес → как задан."""
    from bot import bot_content as bc
    base = "https://sihavpn.site"
    assert bc.banner_url("", base) == f"{base}/api/brand/bot-banner.mp4"
    assert bc.banner_url(None, base + "/") == f"{base}/api/brand/bot-banner.mp4"
    assert bc.banner_url("off", base) == ""
    assert bc.banner_url("-", base) == ""
    assert bc.banner_url("https://cdn.example/x.gif", base) == "https://cdn.example/x.gif"
    # нет CABINET_BASE_URL → баннера нет (не собираем битый адрес)
    assert bc.banner_url("", "") == ""


def test_banner_kind_of_default_banner():
    """Дефолтный баннер — mp4 → уходит как animation (зацикленная анимация)."""
    from bot import bot_content as bc
    assert bc.banner_kind(bc.banner_url("", "https://sihavpn.site")) == "animation"


def test_pay_expire_line_shows_concrete_deadline():
    """Срок ссылки — КОНКРЕТНОЕ время, а не «ограниченное время»."""
    from datetime import UTC, datetime
    from bot import bot_content as bc
    now = datetime(2026, 12, 4, 21, 30, 0, tzinfo=UTC)
    assert bc.pay_expire_line(15 * 60, now) == "⏳ Ссылка действует до <b>21:45 UTC</b> (~15 мин)."
    # час и больше — часы+минуты, а не «90 мин»
    assert bc.pay_expire_line(90 * 60, now) == "⏳ Ссылка действует до <b>23:00 UTC</b> (~1 ч 30 мин)."
    # мусор/ноль не дают «до 21:30» — минимум минута (кламп как у pay_expire_seconds)
    assert "21:31" in bc.pay_expire_line(0, now)


def test_pay_button_label_is_single_exit():
    """Одна кнопка выхода с экрана оплаты (отдельной «Отменить оплату» нет)."""
    from bot import bot_content as bc
    label = bc.pay_button_label()
    assert "Главное меню" in label and "отменить оплату" in label.lower()


def test_banner_url_carries_content_version():
    """Адрес НАШЕГО баннера несёт ?v=<хеш>: Telegram кэширует по URL,
    без версии пересобранный ролик не дошёл бы до клиентов."""
    from bot import bot_content as bc
    u = bc.banner_url("", "https://x.test/", "abc123")
    assert u == "https://x.test/api/brand/bot-banner.mp4?v=abc123"
    assert bc.banner_kind(u) == "animation"          # ?v= не ломает выбор метода
    # версии нет (файла нет на диске) → прежний адрес, баннер всё равно уйдёт
    assert bc.banner_url("", "https://x.test") == "https://x.test/api/brand/bot-banner.mp4"
    # чужой адрес из настройки не трогаем, «off» — по-прежнему без баннера
    assert bc.banner_url("https://cdn.test/my.gif", "https://x.test", "abc") == "https://cdn.test/my.gif"
    assert bc.banner_url("off", "https://x.test", "abc") == ""


def test_banner_caption_fits_one_message_or_two():
    """Баннер и текст экрана — ОДНИМ сообщением, но подпись к медиа у
    Telegram вдвое+ короче обычного сообщения: не влезло → шлём двумя."""
    from bot import bot_content as bc

    assert bc.BANNER_CAPTION_LIMIT == 1024
    assert bc.banner_caption_fits("Добро пожаловать в SihaVPN! 🛡️")
    assert bc.banner_caption_fits("x" * 1024)
    assert not bc.banner_caption_fits("x" * 1025)
    # пусто/пробелы → подписи нет, баннер уходит сам по себе
    assert not bc.banner_caption_fits(None)
    assert not bc.banner_caption_fits("   ")
    # эмодзи Telegram считает как ДВЕ единицы (UTF-16) — 512 эмодзи = ровно лимит
    assert bc.banner_caption_fits("🛡️" * 256)          # 256×2 суррогата + 256 VS16
    assert bc.banner_caption_fits("🚀" * 512)
    assert not bc.banner_caption_fits("🚀" * 513)


def test_offer_and_welcome_texts_fit_banner_caption():
    """Боевые дефолты оферты и приветствия ДОЛЖНЫ влезать в подпись —
    иначе экран снова распадётся на два сообщения."""
    from bot import bot_content as bc

    from stores.project_settings import expand
    offer = expand(bc.DEFAULT_MESSAGES["offer_prompt"]["text"]).format(
        full_name="Имя Фамилия",
        terms_url="https://example.test/terms",
        privacy_url="https://example.test/privacy",
    )
    assert bc.banner_caption_fits(offer)
    assert bc.banner_caption_fits(
        expand(bc.DEFAULT_MESSAGES["welcome"]["text"]).format(full_name="Имя Фамилия"))


def test_screen_media_slots_cover_menu_and_wizard():
    """Форма админки берёт экраны ОТТУДА ЖЕ, где бот (`ACTIONS` + мастер):
    второго списка экранов не держим, иначе он разъедется с ботом."""
    from bot import bot_content as bc
    slots = bc.screen_media_slots()
    keys = [s["key"] for s in slots]
    assert keys[0] == "*"                       # общее правило — первым
    assert len(keys) == len(set(keys))          # без дублей
    for k in ("instruction", "instruction_step1", "instruction_step2",
              "instruction_step3", "main_menu", "balance", "devices"):
        assert k in keys, k
    assert all(s.get("title") for s in slots)   # у каждого экрана есть название
    # Названия экранов меню — из ACTIONS (один источник).
    by_key = {s["key"]: s["title"] for s in slots}
    assert by_key["balance"] == bc.ACTIONS["balance"]


def test_normalize_screen_media_cleans_form_input():
    """Карта из формы: неизвестный экран и негодный адрес — отвергаем (чтобы
    «сохранено» не означало «без эффекта»), пусто — ключа нет, off — без медиа."""
    from bot import bot_content as bc
    clean, bad = bc.normalize_screen_media({
        "instruction_step1": "/media/bot/a.mp4",
        "*": "https://cdn.test/x.gif",
        "balance": "OFF", "plans": "none", "devices": "-",
        "main_menu": "", "cabinet": "   ",
        "нет_такого": "/media/bot/a.mp4",
        "rules": "javascript:alert(1)",
        "help": "/media/bot/with space.png",
    })
    assert clean == {"instruction_step1": "/media/bot/a.mp4",
                     "*": "https://cdn.test/x.gif",
                     "balance": "off", "plans": "off", "devices": "off"}
    assert set(bad) == {"нет_такого", "rules", "help"}
    # Не-словарь / пусто → пустая карта (ключ из business_settings удалится).
    assert bc.normalize_screen_media(None) == ({}, [])
    assert bc.normalize_screen_media([1, 2]) == ({}, [])
    # Записанное значение читается боевым резолвером как есть.
    import json
    raw = json.dumps(clean)
    assert bc.screen_media_url(raw, "balance", "d") == ""
    assert bc.screen_media_url(raw, "instruction_step1", "d") == "/media/bot/a.mp4"


def test_media_upload_spec_bot_allows_video():
    """Медиа экранов бота грузится файлом: mp4/gif разрешены, потолок выше
    картинок лендинга; svg Telegram не показывает — его в раздел bot не пускаем."""
    from core import utils
    ext, limit = utils.media_upload_spec("bot")
    assert ext.get("video/mp4") == "mp4" and ext.get("image/gif") == "gif"
    assert "image/svg+xml" not in ext
    assert limit > utils.media_upload_spec("landing")[1]
    img, img_limit = utils.media_upload_spec("landing")
    assert "video/mp4" not in img and img_limit == utils.MEDIA_IMG_MAX
    # Чужой раздел → как landing (белый список, путь на диске).
    assert utils.media_upload_spec("../../etc") == (img, img_limit)
    # Раздача /media/<kind>/<имя> знает те же типы (один источник).
    assert utils.media_content_type("a.mp4") == "video/mp4"
    assert utils.media_content_type("a.PNG") == "image/png"
    assert utils.media_content_type("a.exe") == ""
    assert utils.media_content_type("") == ""


def test_screen_media_url_default_and_exceptions():
    """ЧИСТАЯ (тест=бой): медиа экрана меню — дефолт-баннер, исключения в карте.

    Владелец хотел картинку в меню ПОСТОЯННО, поэтому дефолт — наш баннер,
    а карта `BOT_SCREEN_MEDIA` нужна только для исключений (своя картинка /
    `off` на экран, `{"*":"off"}` — выключить всё без деплоя).
    """
    from bot import bot_content as bc
    dflt = "https://site.test/api/brand/bot-banner.mp4?v=abc1234567"
    # Карты нет / битый JSON / не-объект → везде дефолт (fail-soft).
    assert bc.screen_media_url("", "main_menu", dflt) == dflt
    assert bc.screen_media_url(None, "balance", dflt) == dflt
    assert bc.screen_media_url("{сломано", "main_menu", dflt) == dflt
    assert bc.screen_media_url("[1,2]", "main_menu", dflt) == dflt
    assert bc.screen_media_url("   ", "main_menu", dflt) == dflt
    # kill-switch и исключение по экрану.
    assert bc.screen_media_url('{"*":"off"}', "main_menu", dflt) == ""
    assert bc.screen_media_url('{"balance":"off"}', "balance", dflt) == ""
    assert bc.screen_media_url('{"balance":"off"}', "main_menu", dflt) == dflt
    assert bc.screen_media_url('{"balance":"NONE"}', "balance", dflt) == ""
    # Своя картинка: на экран и на всё сразу; ключ экрана важнее `*`.
    assert bc.screen_media_url('{"main_menu":"/media/pay/m.png"}',
                               "main_menu", dflt) == "/media/pay/m.png"
    assert bc.screen_media_url('{"*":"/media/pay/all.png"}',
                               "devices", dflt) == "/media/pay/all.png"
    assert bc.screen_media_url('{"*":"off","main_menu":"/media/pay/m.png"}',
                               "main_menu", dflt) == "/media/pay/m.png"
    assert bc.screen_media_url('{"*":"/media/pay/all.png","plans":"off"}',
                               "plans", dflt) == ""
    # Пустая строка в карте = «не задано» → дефолт; метод отправки — banner_kind.
    assert bc.screen_media_url('{"main_menu":""}', "main_menu", dflt) == dflt
    assert bc.banner_kind(bc.screen_media_url("", "main_menu", dflt)) == "animation"
    assert bc.banner_kind(bc.screen_media_url('{"*":"/media/pay/a.png"}',
                                              "main_menu", dflt)) == "photo"


def test_instruction_button_is_v2_only_and_goes_to_top():
    """Кнопка «📖 Инструкция» — ТОЛЬКО у бота v2 и в ВЕРХНЕЙ части меню.

    Раздельное версионирование: в `bot_buttons`/`DEFAULT_BUTTONS` кнопки быть
    НЕ должно (сеялка sihamigrate показала бы её всем юзерам) — её дописывает
    `with_instruction_rows` при показе меню, под гейтом `_bot_v2`.
    """
    from bot import bot_content as bc
    assert not [a for (m, a, _t, _r, _p) in bc.DEFAULT_BUTTONS
                if m == "main" and a == "instruction"]
    rows = [
        [{"action": "main_menu", "text": "🏠"}, {"action": "cabinet", "text": "👤"}],
        [{"action": "balance", "text": "💰"}, {"action": "devices", "text": "📱"}],
        [{"action": "plans", "text": "🏷"}, {"action": "rules", "text": "📋"}],
    ]
    out = bc.with_instruction_rows(rows)
    assert [b["action"] for b in out[1]] == ["balance", "devices", "instruction"]
    # Исходные ряды не мутируем (чистая функция).
    assert [b["action"] for b in rows[1]] == ["balance", "devices"]
    # Ряд уже полный → отдельная строка сразу после первой (всё ещё верх меню).
    full = [rows[0], [{"action": f"a{i}", "text": str(i)} for i in range(3)]]
    out2 = bc.with_instruction_rows(full)
    assert [b["action"] for b in out2[1]] == ["instruction"]
    # Кнопка уже есть (админ добавил сам, когда версионирование снимут) → без дубля.
    assert bc.with_instruction_rows(out) == out
    # Короткое меню (один ряд) не падает.
    assert bc.with_instruction_rows([rows[0]])[1][0]["action"] == "instruction"
    assert bc.with_instruction_rows([])[0][0]["action"] == "instruction"


def test_instruction_screen_texts_fit_banner_caption():
    """Экран инструкции — текст из админки, влезающий в подпись к медиа.

    Владелец искал инструкцию в меню и не находил. Текст держим в пределах
    подписи к медиа (1024 UTF-16), иначе экран с картинкой распадётся на два
    сообщения.
    """
    from bot import bot_content as bc
    for key in ("instruction", "instruction_app"):
        d = bc.DEFAULT_MESSAGES[key]
        assert d["text"].strip()
        assert bc.banner_caption_fits(d["text"].replace("{app}", "v2RayTun"))
    # Комплаенс-словарь: в клиентском тексте нет запрещённых слов.
    low = (bc.DEFAULT_MESSAGES["instruction"]["text"]
           + bc.DEFAULT_MESSAGES["instruction_app"]["text"]).lower()
    for bad in ("обход", "блокиров", "шифров", "глушилк", "безлимит"):
        assert bad not in low, bad


def test_instruction_button_gated_by_bot_v2_in_source():
    """Боевой путь кнопки — под гейтом v2 (обычных юзеров не касается).

    Проверяем источник, а не живое меню: `inline_menu_kb` ходит в БД, а
    правило («кнопку дописываем только при `_bot_v2`») должно быть видно
    тестом — именно оно держит раздельное версионирование.
    """
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "bot" / "bot.py").read_text()
    assert "bc.with_instruction_rows(" in src, "боевой путь не зовёт чистое правило"
    # Вставка — в act_main_menu, на УЖЕ собранных рядах (они могут прийти и из
    # разметки [[…|cmd:…]] текста главного меню, тогда bot_buttons не читается).
    assert ("if config.BOT_INSTRUCTION_BUTTON and await _bot_v2(message.from_user.id):"
            "\n        rows = _instruction_kb_rows(rows)") in src


def test_instruction_kb_rows_handles_text_markup_menu():
    """Ряды из разметки текста (InlineKeyboardButton) тоже получают кнопку.

    Главное меню владельца собирается из `[[…|cmd:…]]` в тексте `main_menu`,
    поэтому вставка работает на готовых InlineKeyboardButton и не трогает
    существующие кнопки (они переиспользуются как есть, а не пересобираются).
    """
    import importlib.util
    import pytest
    if not (importlib.util.find_spec("qrcode") and importlib.util.find_spec("aiogram")):
        pytest.skip("qrcode/aiogram not installed locally")
    from aiogram.types import InlineKeyboardButton
    from bot import bot as bot_mod

    b = lambda t, a: InlineKeyboardButton(text=t, callback_data=f"cmd:{a}")  # noqa: E731
    rows = [[b("🏠", "main_menu"), b("👤", "cabinet")],
            [b("💰", "balance"), b("📱", "devices")]]
    out = bot_mod._instruction_kb_rows(rows)
    assert [x.callback_data for x in out[1]] == ["cmd:balance", "cmd:devices",
                                                "cmd:instruction"]
    assert out[0][0] is rows[0][0]           # прежние кнопки не пересобраны
    assert bot_mod._instruction_kb_rows(out) == out   # без дубля


def test_instruction_action_registered_in_bot():
    """Экран инструкции доступен и кнопкой меню (reply), и [[…|cmd:instruction]]."""
    import importlib.util
    import pytest
    if not (importlib.util.find_spec("qrcode") and importlib.util.find_spec("aiogram")):
        pytest.skip("qrcode/aiogram not installed locally")
    from bot import bot as bot_mod
    assert bot_mod.ACTION_HANDLERS["instruction"] is bot_mod.act_instruction
    # Шаг 0 — выбор устройства: набор ОС из apps.json (единый источник), ряды
    # сбалансированы общей `payments.method_button_rows` — в хвосте никогда
    # не остаётся одна растянутая кнопка (одна бывает только при одной ОС).
    rows = bot_mod._howto_os_rows()
    total = sum(len(r) for r in rows)
    assert total >= 1
    if total > 1:
        assert all(len(r) >= 2 for r in rows)
    for r in rows:
        for b in r:
            assert b.callback_data.startswith("hw:a:")
    # Шаг 1 — приложения выбранной ОС; дальше едет индекс ОС и app_id.
    app_rows = bot_mod._howto_app_rows(0, bot_mod.app_registry.os_keys()[0])
    assert app_rows and all(
        b.callback_data.startswith("hw:s:1:0:") for r in app_rows for b in r)


def test_howto_os_index_is_failsoft():
    """Индекс ОС из callback: мусор/устаревший индекс → первая ОС, не падение."""
    import importlib.util
    import pytest
    if not (importlib.util.find_spec("qrcode") and importlib.util.find_spec("aiogram")):
        pytest.skip("qrcode/aiogram not installed locally")
    from bot import bot as bot_mod
    first = bot_mod._howto_devices()[0]
    assert bot_mod._howto_os_by_idx("0") == first
    assert bot_mod._howto_os_by_idx("99") == first
    assert bot_mod._howto_os_by_idx("abc") == first
    # Своего списка кнопок нет → платформы apps.json (прежнее поведение).
    assert first["os"] == bot_mod.app_registry.os_keys()[0]


def test_howto_wizard_is_v2_only_in_source():
    """Страж раздельного версионирования: мастер инструкции — только бот v2.

    Вне гейта действие `instruction` ведёт себя так, будто его нет (главное
    меню), а навигация мастера молча игнорируется.
    """
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "bot" / "bot.py").read_text()
    assert ("    if not await _bot_v2(message.from_user.id):\n"
            "        await act_main_menu(message, bot)\n"
            "        return") in src
    assert ("    if not await _bot_v2(callback.from_user.id):\n"
            "        await callback.answer()\n"
            "        return") in src


def test_howto_step_texts_fit_banner_caption():
    """Тексты шагов уходят ПОДПИСЬЮ к картинке → должны влезать в 1024 ед. UTF-16
    (иначе экран распадётся на два сообщения) и соблюдать комплаенс-словарь."""
    from bot import bot_content as bc
    banned = ("обход", "блокиров", "шифров", "глушилк", "безлимит", "LTE")
    for key in ("instruction", "instruction_app", "instruction_step1",
                "instruction_step2", "instruction_step3", "instruction_no_sub"):
        text = bc.DEFAULT_MESSAGES[key]["text"]
        assert bc.banner_caption_fits(text), key
        low = text.lower()
        for w in banned:
            assert w.lower() not in low, (key, w)


def test_sub_copy_label_shows_slots_and_fits():
    """Подпись кнопки копирования: «занято/всего тариф — Скопировать», длинное
    имя тарифа урезается (действие в подписи остаётся целым)."""
    from bot import bot_content as bc
    assert bc.sub_copy_label(1, 1, "Free") == "1/1 Free — Скопировать"
    long_name = "Т" * 200
    out = bc.sub_copy_label(0, 3, long_name)
    assert out.startswith("0/3 ") and out.endswith(" — Скопировать")
    assert len(out) <= 60
    # cap клампит used (слотов не может быть занято больше, чем есть).
    assert bc.sub_copy_label(9, 2, "", "A1B2C3D").startswith("2/2 ")
    # Нет ни тарифа, ни короткого ID — кнопка всё равно осмысленна.
    assert bc.sub_copy_label(1, 2) == "1/2 — Скопировать"


def test_sub_copy_label_with_add_button_is_short():
    """В ряду с кнопкой «➕ Добавить» подпись копирования короткая (иконка 📋),
    иначе две подписи в одном ряду не читаются на телефоне."""
    from bot import bot_content as bc
    assert bc.sub_copy_label(1, 2, "СВОБОДА", with_add=True) == "📋 1/2 СВОБОДА"
    # Без второй кнопки действие по-прежнему названо словом.
    assert bc.sub_copy_label(1, 2, "СВОБОДА") == "1/2 СВОБОДА — Скопировать"
    out = bc.sub_copy_label(0, 3, "Т" * 200, with_add=True)
    assert out.startswith("📋 0/3 ") and len(out) <= 60
    assert bc.sub_copy_label(1, 2, with_add=True) == "📋 1/2"
    assert bc.SUB_ADD_LABEL.startswith("➕")


def test_howto_step2_copies_encrypted_app_link():
    """Шаг 2 копирует ЗАШИФРОВАННУЮ под приложение ссылку (та же, что на карте
    подписки), а домен/путь берёт из ЕДИНОГО `device_service._sub_url` — а не
    сырой URL /sub и не собранный по месту адрес."""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "bot" / "bot.py").read_text()
    i = src.index("async def _howto_sub_rows(")
    body = src[i:src.index("async def _howto_screen(")]
    assert "app_links.build_app_link_cached(" in body
    assert "copy_text=CopyTextButton(text=link.qr_payload)" in body
    assert 'device_service._sub_url(d["id"], conn)' in body
    # Вторая кнопка ряда — существующий https-бридж (Telegram не пускает
    # кастомные схемы в кнопки), только если у ссылки есть deep-link.
    assert "/app/{app_id}/{sub_url.rsplit('/',1)[-1]}" in body
    assert "/app/{app_id}/{d['id']}" not in body
    assert "if has_add:" in body
    # Приложение/ОС приходят из мастера (шаг знает выбор юзера).
    assert "_howto_sub_rows(callback.from_user.id, app_id, os_key," in src


def test_store_group_for_os_filters_platform():
    """Шаг 1 показывает кнопки скачивания ТОЛЬКО выбранной платформы."""
    from core import app_registry as ar
    apps = {"happ": {"title": "HAPP", "store": {
        "Android": "https://play.example/happ", "APK": "https://ex.ample/happ.apk",
        "iOS": "https://apps.example/happ", "Windows": "https://ex.ample/happ.exe"}}}
    layout = {"iOS": [{"app": "happ"}], "Android": [{"app": "happ"}],
              "Windows": [{"app": "happ"}]}
    orig = ar._load
    ar._load = lambda: (apps, layout)
    try:
        g = ar.store_group_for_os("happ", "Android")
        assert [o["label"] for o in g["options"]] == ["Google Play", "APK"]
        assert ar.store_group_for_os("happ", "Windows")["options"][0]["label"] == "Windows"
        assert ar.os_keys() == ["iOS", "Android", "Windows"]
        assert ar.os_label("Android") == "🤖 Android"
        # Платформы нет в store → кнопок скачивания не рисуем (а не чужие).
        apps["happ"]["store"].pop("Windows")
        assert ar.store_group_for_os("happ", "Windows") is None
    finally:
        ar._load = orig


# ─────────── Картинка на экранах меню (одно сообщение «медиа + подпись») ───────────

class _FakeBotApi:
    def __init__(self, log):
        self._log = log
        self._next_id = 100

    async def send_animation(self, chat_id, url, caption=None, reply_markup=None, **kw):
        self._log.append(("send_animation", url, caption, kw))
        self._next_id += 1
        return _FakeMsg(message_id=self._next_id, animation=object(), log=self._log)

    async def send_photo(self, chat_id, url, caption=None, reply_markup=None, **kw):
        self._log.append(("send_photo", url, caption, kw))
        self._next_id += 1
        return _FakeMsg(message_id=self._next_id, photo=object(), log=self._log)


class _FakeChat:
    id = 777


class _FakeMsg:
    """Минимальный двойник aiogram Message для проверки медиа-экранов."""

    def __init__(self, *, text=None, animation=None, photo=None, video=None,
                 document=None, message_id=1, log=None):
        self.text = text
        self.animation = animation
        self.photo = photo
        self.video = video
        self.document = document
        self.message_id = message_id
        self.chat = _FakeChat()
        self.log = log if log is not None else []
        self.bot = _FakeBotApi(self.log)

    async def answer(self, text, reply_markup=None, **kw):
        self.log.append(("answer", text, kw))
        return _FakeMsg(text=text, message_id=self.message_id + 1, log=self.log)

    async def edit_text(self, text, reply_markup=None, **kw):
        self.log.append(("edit_text", text, kw))
        return self

    async def edit_caption(self, caption=None, reply_markup=None, **kw):
        self.log.append(("edit_caption", caption, kw))
        return self

    async def edit_media(self, media=None, reply_markup=None, **kw):
        self.log.append(("edit_media", getattr(media, "media", None),
                         getattr(media, "caption", None), kw))
        return self

    async def delete(self):
        self.log.append(("delete",))


class _FakeUser:
    id = 42


def _bot_mod_or_skip():
    import importlib.util
    import pytest
    if not (importlib.util.find_spec("qrcode") and importlib.util.find_spec("aiogram")):
        pytest.skip("qrcode/aiogram not installed locally")
    from bot import bot as bot_mod
    return bot_mod


def test_screen_media_text_message_is_replaced_by_media_screen(monkeypatch):
    """Экран меню с картинкой = ОДНО сообщение (медиа + подпись + кнопки).

    Текстовое сообщение в медиа превратить нельзя (Telegram), поэтому экран
    пересоздаётся: сперва новое медиа, и только после успеха удаляется
    прежнее — иначе при сбое юзер остался бы без экрана.
    """
    import asyncio
    bot_mod = _bot_mod_or_skip()

    async def _media(screen, tg_id, override=""):
        return ("https://s/api/brand/bot-banner.mp4?v=a1", "animation")

    monkeypatch.setattr(bot_mod, "_screen_media", _media)
    log: list = []
    msg = _FakeMsg(text="прежний экран", log=log)
    proxy = bot_mod._EditProxy(msg, _FakeUser(), screen="main_menu")
    asyncio.run(proxy.answer("🏠 Меню", parse_mode="HTML",
                             disable_web_page_preview=True))
    kinds = [e[0] for e in log]
    assert kinds == ["send_animation", "delete"]
    # Подпись ушла вместе с медиа; disable_web_page_preview в подписи нет
    # (sendAnimation такого параметра не знает — иначе падение и потеря экрана).
    assert log[0][2] == "🏠 Меню"
    assert log[0][3] == {"parse_mode": "HTML"}


def test_screen_media_same_picture_edits_caption_other_edits_media(monkeypatch):
    """Навигация поверх картинки: та же → подпись, другая → editMessageMedia."""
    import asyncio
    bot_mod = _bot_mod_or_skip()
    url = "https://s/api/brand/bot-banner.mp4?v=a1"

    async def _media(screen, tg_id, override=""):
        return (url if screen == "main_menu" else "/media/pay/balance.png",
                "animation" if screen == "main_menu" else "photo")

    monkeypatch.setattr(bot_mod, "_screen_media", _media)
    log: list = []
    media_msg = _FakeMsg(animation=object(), message_id=5, log=log)
    bot_mod._remember_screen_media(media_msg.chat.id, media_msg.message_id, url)
    asyncio.run(bot_mod._EditProxy(media_msg, _FakeUser(),
                                   screen="main_menu").answer("🏠 Меню"))
    assert [e[0] for e in log] == ["edit_caption"]
    log.clear()
    asyncio.run(bot_mod._EditProxy(media_msg, _FakeUser(),
                                   screen="balance").answer("💰 Баланс"))
    assert [e[0] for e in log] == ["edit_media"]
    assert log[0][1] == "/media/pay/balance.png"


def test_screen_media_long_text_stays_text_screen(monkeypatch):
    """Текст длиннее подписи (Правила/Политика) → прежний ТЕКСТОВЫЙ экран."""
    import asyncio
    bot_mod = _bot_mod_or_skip()
    called: list = []

    async def _media(screen, tg_id, override=""):
        called.append(screen)
        return ("https://s/api/brand/bot-banner.mp4?v=a1", "animation")

    monkeypatch.setattr(bot_mod, "_screen_media", _media)
    log: list = []
    msg = _FakeMsg(text="прежний", log=log)
    asyncio.run(bot_mod._EditProxy(msg, _FakeUser(), screen="rules")
                .answer("д" * 1500))
    # Медиа даже не спрашиваем — решает чистая banner_caption_fits.
    assert called == []
    assert [e[0] for e in log] == ["edit_text"]


def test_screen_media_no_media_keeps_previous_behaviour(monkeypatch):
    """Гейт выключен / `off` в карте → экран ведёт себя как раньше."""
    import asyncio
    bot_mod = _bot_mod_or_skip()

    async def _no_media(screen, tg_id, override=""):
        return None

    monkeypatch.setattr(bot_mod, "_screen_media", _no_media)
    log: list = []
    msg = _FakeMsg(text="прежний", log=log)
    asyncio.run(bot_mod._EditProxy(msg, _FakeUser(), screen="main_menu")
                .answer("🏠 Меню"))
    assert [e[0] for e in log] == ["edit_text"]


def test_edit_text_patch_updates_caption_on_media_screen():
    """`edit_text` на МЕДИА-сообщении правит ПОДПИСЬ (навигация вглубь).

    Иначе Telegram отвечает «there is no text in the message to edit» и экран
    (подписки/баланс/история) ломается — а вызовов edit_text в боте ~380,
    поэтому правило живёт в одной точке (патч метода aiogram).
    """
    import asyncio
    bot_mod = _bot_mod_or_skip()
    log: list = []
    media_msg = _FakeMsg(animation=object(), message_id=9, log=log)
    asyncio.run(bot_mod._msg_edit_text_media_aware(
        media_msg, "📱 Подписки", reply_markup=None, parse_mode="HTML",
        disable_web_page_preview=True))
    assert [e[0] for e in log] == ["edit_caption"]
    assert log[0][1] == "📱 Подписки"
    assert log[0][2] == {"parse_mode": "HTML"}
    # Длинный текст подписью не уходит → новое текстовое сообщение, медиа-экран
    # убираем, чтобы не остался дубль.
    log.clear()
    asyncio.run(bot_mod._msg_edit_text_media_aware(media_msg, "д" * 1500))
    assert [e[0] for e in log] == ["answer", "delete"]


# ───────── добавление подписки: сперва предложить существующую (бот v2) ─────────

def test_pick_slot_candidate_prefers_most_free_and_skips_paused():
    """Куда подключить новое устройство вместо ВТОРОЙ подписки: где свободных
    мест больше; приостановленную не предлагаем (её сперва надо оживить)."""
    from stores import hwid_connections as hw
    subs = [
        {"device_id": "a", "device_short": "AAA", "cap": 1, "used": 1, "paused": False},
        {"device_id": "b", "device_short": "BBB", "cap": 4, "used": 2, "paused": False},
        {"device_id": "c", "device_short": "CCC", "cap": 6, "used": 0, "paused": True},
    ]
    assert hw.pick_slot_candidate(subs)["device_id"] == "b"
    assert hw.pick_slot_candidate(subs)["free"] == 2
    # Нужно 3 места — у «b» только 2, приостановленную «c» не берём.
    assert hw.pick_slot_candidate(subs, 3) is None
    assert hw.pick_slot_candidate([]) is None


def test_pick_slot_candidate_counts_unconnected_subscription():
    """`used==0` — главный случай: подписка уже есть и не подключена, вторая не
    нужна (в отличие от напоминания `notify_free_slots`, где used>=1)."""
    from stores import hwid_connections as hw
    subs = [{"device_id": "x", "device_short": "XXX", "cap": 1, "used": 0,
             "paused": False}]
    got = hw.pick_slot_candidate(subs)
    assert got and got["free"] == 1
    assert hw.notify_free_slots(1, 0) is False   # напоминание — не шлём


def test_next_tier_upsell_is_difference_of_grid_prices():
    """Докупка места = разница тиров по сетке (та же формула, что списывает
    device_service.change_user_count — второй не заводим)."""
    from stores import bypass
    grid = {1: 200, 2: 350, 4: 480}
    assert bypass.next_tier_upsell(1, grid) == {"count": 2, "price": 350.0,
                                                "surcharge": 150.0}
    assert bypass.next_tier_upsell(2, grid) == {"count": 4, "price": 480.0,
                                                "surcharge": 130.0}
    # Нужно сразу 3 места → тир 4.
    assert bypass.next_tier_upsell(1, grid, 3)["count"] == 4
    # Сетка кончилась / пустая / нет цены текущего тира → предлагать нечего.
    assert bypass.next_tier_upsell(4, grid) is None
    assert bypass.next_tier_upsell(1, {}) is None
    assert bypass.next_tier_upsell(3, grid) is None
    assert bypass.next_tier_upsell(None, grid) == {"count": 2, "price": 350.0,
                                                   "surcharge": 150.0}


def test_add_suggest_texts_render_with_worker_keys():
    from bot import bot_content as bc
    from stores import hwid_connections as hw
    slot = bc.DEFAULT_MESSAGES["add_suggest_slot"]["text"].format(
        plan_name="Тариф", device_short="BBB", cap=4, used=2, free=2,
        free_phrase=hw.free_slots_phrase(2))
    assert "2 свободных места" in slot and "2 из 4" in slot
    tier = bc.DEFAULT_MESSAGES["add_suggest_tier"]["text"].format(
        plan_name="Тариф", device_short="BBB", cap=2, used=2,
        next_count=4, surcharge="130", new_price="200")
    assert "130₽" in tier and "200₽" in tier


def test_add_suggestion_is_v2_only_and_reuses_existing_screens():
    """Страж: предложение гейтится `_bot_v2` + своим тумблером, а кнопки ведут
    в СУЩЕСТВУЮЩИЕ экраны (подписка / смена числа пользователей), и «Всё равно
    новую» продолжает обычный флоу."""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "bot" / "bot.py").read_text()
    i = src.index("async def _maybe_suggest_existing")
    body = src[i:src.index("async def _show_suggestion")]
    assert 'getattr(config, "BOT_ADD_SUGGEST_EXISTING", True)' in body
    assert "await _bot_v2(callback.from_user.id, user_id)" in body
    assert "hwid_connections.pick_slot_candidate" in body
    assert "bypass.next_tier_upsell" in body
    assert "dev_sug:slot:" in body and "dev_sug:tier:" in body
    # Своих экранов не заводим — делегируем существующим обработчикам.
    assert "await cb_dev_qr(callback, callback.data.split" in src
    assert "await cb_dev_users(callback, callback.data.split" in src
    assert 'F.data == "dev_sug:new"' in src


# ── Мастер инструкции: редактируемые карточки (core/howto.json) ──────────

def test_howto_set_key_prefers_specific_over_general():
    """Набор карточек: «ОС/приложение» важнее приложения, оно — важнее ОС, та — `*`."""
    from bot import bot_content as bc
    sets = {"*": [{"text": "all"}], "iOS": [{"text": "ios"}],
            "incy": [{"text": "incy"}], "iOS/incy": [{"text": "pair"}]}
    assert bc.howto_set_key(sets, "iOS", "incy") == "iOS/incy"
    assert bc.howto_set_key(sets, "Android", "incy") == "incy"
    assert bc.howto_set_key(sets, "iOS", "happ") == "iOS"
    assert bc.howto_set_key(sets, "Windows", "happ") == "*"
    assert bc.howto_set_key({"IOS/INCY": [{"text": "x"}]}, "iOS", "incy") == "IOS/INCY"
    # Пустой набор не выигрывает — падаем на следующий по приоритету.
    assert bc.howto_set_key({"iOS/incy": [], "*": [{"text": "a"}]}, "iOS", "incy") == "*"
    assert bc.howto_set_key(None, "iOS", "incy") == ""


def test_howto_steps_fallback_is_todays_wizard():
    """Файла нет / набор не подошёл → прежние три шага байт-в-байт."""
    from bot import bot_content as bc
    for cfg in (None, {}, {"sets": {}}, {"sets": {"Android": [{"text": "x"}]}}):
        steps = bc.howto_steps(cfg, "iOS", "incy")
        assert [s["id"] for s in steps] == ["step1", "step2", "step3"]
        assert [s["text_key"] for s in steps] == [
            "instruction_step1", "instruction_step2", "instruction_step3"]
        assert [s["blocks"] for s in steps] == [["stores"], ["subs_copy"], ["support"]]


def test_howto_steps_custom_set_for_os_and_app():
    """iOS+INCY — свои карточки: App Store, смена региона, подписки."""
    from bot import bot_content as bc
    cfg = {"sets": {"iOS/incy": [
        {"id": "install", "text": "Скачайте из App Store", "blocks": ["stores"],
         "buttons": [{"text": "🌍 Сменить регион", "url": "https://example.com/region"}]},
        {"id": "sub", "text": "Добавьте подписку", "blocks": ["subs"],
         "media": "/media/bot/ios_incy.mp4"},
    ]}}
    steps = bc.howto_steps(cfg, "iOS", "incy")
    assert len(steps) == 2
    assert steps[0]["buttons"] == [
        {"text": "🌍 Сменить регион", "url": "https://example.com/region"}]
    assert steps[1]["media"] == "/media/bot/ios_incy.mp4"
    # Android остаётся на дефолте — набор пер-пары его не касается.
    assert len(bc.howto_steps(cfg, "Android", "incy")) == 3


def test_howto_card_drops_unsafe_button_and_media():
    """Чужая схема в кнопке роняет весь экран (BUTTON_URL_INVALID) — отсекаем."""
    from bot import bot_content as bc
    card = bc.howto_card({"id": "a b", "blocks": ["stores", "wat"], "media": "javascript:1",
                          "buttons": [{"text": "x", "url": "javascript:alert(1)"},
                                      {"text": "", "url": "https://ok.example"},
                                      {"text": "ok", "url": "https://ok.example"}]}, 4)
    assert card["id"] == "step5"          # негодный id → позиционный
    assert card["blocks"] == ["stores"]   # неизвестный блок выкинут
    assert card["media"] == ""            # адрес не прошёл проверку
    assert card["buttons"] == [{"text": "ok", "url": "https://ok.example"}]
    assert bc.howto_card("не объект", 0) is None
    assert bc.howto_card({"media": "off"}, 0)["media"] == "off"


def test_howto_screen_name_keeps_default_media_keys():
    """Картинки, настроенные на instruction_step1..3, продолжают работать."""
    from bot import bot_content as bc
    assert bc.howto_screen_name({"id": "step1"}) == "instruction_step1"
    assert bc.howto_screen_name({"id": "instruction_app"}) == "instruction_app"
    assert bc.howto_screen_name({"id": "region"}) == "instruction_region"


def test_normalize_howto_rejects_unknown_set():
    """«Сохранено» не должно означать «без эффекта»: неизвестный набор — в ответ."""
    from bot import bot_content as bc
    known = [o["key"] for o in bc.howto_set_options(["iOS", "Android"], ["incy", "happ"])]
    assert "iOS/incy" in known and "*" in known
    clean, bad = bc.normalize_howto(
        {"sets": {"iOS/incy": [{"text": "a", "blocks": ["subs"]}],
                  "Symbian": [{"text": "b"}],
                  "Android": [{"text": ""}]}}, known)
    assert list(clean["sets"]) == ["iOS/incy"]
    assert sorted(bad) == ["Android", "Symbian"]   # пустая карточка = набор ни о чём
    assert bc.normalize_howto({}, known) == ({}, [])


def test_howto_wizard_renders_editable_cards():
    """Страж боевого пути: шаги мастера берутся из набора под (ОС, приложение),
    медиа — с самой карточки, навигация — по длине набора (а не по «1/2/3»)."""
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent.joinpath("bot", "bot.py").read_text()
    i = src.index("async def cb_howto(")
    body = src[i:i + 6000]
    assert 'steps = bc.howto_steps(bc.load_howto(), os_key, app_id, dev["key"])' in body
    assert 'card = steps[i - 1]' in body
    assert 'for block in card["blocks"]:' in body
    assert 'for b in card["buttons"]:' in body
    assert 'next_cb = f"hw:s:{i + 1}:{base}" if i < len(steps) else None' in body
    assert 'media=card["media"]' in body


def test_howto_devices_let_owner_split_ios_and_macos():
    """Владелец может сделать iOS и macOS РАЗНЫМИ кнопками с общими приложениями."""
    from bot import bot_content as bc
    cfg = {"devices": [
        {"key": "Android", "title": "📱 Андроид", "os": "Android"},
        {"key": "iOS", "title": "🍎 iOS", "os": "iOS"},
        {"key": "macOS", "title": "💻 macOS", "os": "iOS"},
    ]}
    devs = bc.howto_devices(cfg, ["iOS", "Android", "Windows"])
    assert [d["title"] for d in devs] == ["📱 Андроид", "🍎 iOS", "💻 macOS"]
    assert devs[2]["os"] == "iOS"          # приложения и магазины — от iOS
    # Своего списка нет → платформы apps.json с эмодзи по умолчанию.
    assert bc.howto_devices(None, ["iOS", "Android"]) == [
        {"key": "iOS", "title": "🍎 iOS", "os": "iOS", "stores": []},
        {"key": "Android", "title": "📱 Android", "os": "Android", "stores": []}]
    assert bc.os_button_label("Windows") == "🖥 Windows"
    assert bc.os_button_label("macOS") == "💻 macOS"
    assert bc.os_button_label("Linux") == "🐧 Linux"
    assert bc.os_button_label("SteamOS").startswith("⬇️")


def test_howto_set_key_device_beats_os():
    """Набор кнопки важнее набора её ОС — иначе macOS получил бы шаги iPhone."""
    from bot import bot_content as bc
    sets = {"iOS": [{"text": "общий apple"}], "macOS": [{"text": "мак"}],
            "macOS/happ": [{"text": "мак happ"}]}
    assert bc.howto_set_key(sets, "iOS", "happ", "macOS") == "macOS/happ"
    assert bc.howto_set_key(sets, "iOS", "incy", "macOS") == "macOS"
    assert bc.howto_set_key(sets, "iOS", "incy", "iOS") == "iOS"
    # Своего набора у кнопки нет → падаем на набор её ОС.
    assert bc.howto_set_key({"iOS": [{"text": "a"}]}, "iOS", "happ", "macOS") == "iOS"


def test_howto_devices_from_form_keep_unique_keys():
    """Форма: пустые и дублирующие кнопки отбрасываем, подпись достроим сами."""
    from bot import bot_content as bc
    out = bc.normalize_howto_devices([
        {"key": "iOS", "title": "", "os": "iOS"},
        {"key": "ios", "title": "дубль", "os": "iOS"},
        {"title": "без ОС", "os": ""},
        {"key": "macOS", "title": "💻 macOS", "os": "iOS"},
    ])
    assert out == [{"key": "iOS", "title": "🍎 iOS", "os": "iOS"},
                   {"key": "macOS", "title": "💻 macOS", "os": "iOS"}]
    assert bc.normalize_howto_devices(None) == []


def test_howto_step2_default_is_copy_only():
    """Владелец убрал «➕ Добавить» — на шаге 2 остаётся копирование ссылки."""
    from bot import bot_content as bc
    step2 = next(c for c in bc.DEFAULT_HOWTO_STEPS if c["id"] == "step2")
    assert step2["blocks"] == ["subs_copy"]
    assert "subs_copy" in bc.HOWTO_BLOCKS and "subs" in bc.HOWTO_BLOCKS
    assert "Добавить" not in bc.DEFAULT_MESSAGES["instruction_step2"]["text"]


def test_howto_store_options_let_owner_pick_links():
    """iPhone — только App Store, Mac — App Store и dmg; пусто → как раньше."""
    from bot import bot_content as bc
    opts = [
        {"key": "iOS", "label": "App Store", "url": "https://a", "store_key": "App Store"},
        {"key": "Mac", "label": "dmg", "url": "https://d", "store_key": "MacOS dmg"},
        {"key": "Android", "label": "Google Play", "url": "https://g", "store_key": "Android"},
        {"key": "APK", "label": "APK", "url": "https://k", "store_key": "Android apk"},
    ]
    assert [o["label"] for o in bc.howto_store_options(opts, ["App Store"])] == ["App Store"]
    # Порядок — как перечислил владелец, матч без регистра и пробелов.
    assert [o["label"] for o in bc.howto_store_options(opts, ["dmg", "appstore"])] == [
        "dmg", "App Store"]
    # Можно назвать и сырым ключом из apps.json.
    assert [o["label"] for o in bc.howto_store_options(opts, ["Android apk"])] == ["APK"]
    # Чего у приложения нет — молча пропускаем, экран не ломаем.
    assert bc.howto_store_options(opts, ["Windows"]) == []
    # Пусто → None: бот берёт платформенную группу, как раньше.
    assert bc.howto_store_options(opts, []) is None
    assert bc.howto_store_options(opts, None) is None


def test_howto_devices_keep_store_choice_from_form():
    """Список ссылок кнопки доезжает из формы и не пишется, когда он пуст."""
    from bot import bot_content as bc
    out = bc.normalize_howto_devices([
        {"key": "iOS", "title": "🍎 iOS", "os": "iOS", "stores": ["App Store", " "]},
        {"key": "macOS", "title": "💻 macOS", "os": "iOS", "stores": []},
    ])
    assert out[0]["stores"] == ["App Store"]
    assert "stores" not in out[1]


# ───────── нижняя клавиатура в v2 (кнопки навигации) ─────────
# Боевой дек-2026: у юзера v2 нижних кнопок не было вовсе — экраны v2
# инлайновые (часто медиа), а у одного сообщения разметка либо inline-,
# либо reply-, поэтому носителя у клавиатуры не оставалось.
def test_menu_keyboard_mode_default_keeps_message():
    """Пусто/мусор → message: сообщение с клавиатурой остаётся, иначе кнопка
    не успевает появиться (владелец, дек-2026)."""
    from bot.bot_content import menu_keyboard_mode
    assert menu_keyboard_mode("") == "message"
    assert menu_keyboard_mode(None) == "message"
    assert menu_keyboard_mode("  MESSAGE ") == "message"
    assert menu_keyboard_mode("что-то своё") == "message"


def test_menu_keyboard_mode_explicit_modes():
    from bot.bot_content import menu_keyboard_mode
    assert menu_keyboard_mode("silent") == "silent"
    assert menu_keyboard_mode("off") == "off"
    assert menu_keyboard_mode("Off") == "off"
