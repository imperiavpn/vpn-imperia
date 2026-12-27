"""Виджет веб-livechat поддержки (Ф2) — чистый рендер (без config/БД).

Проверяем: гейт (disabled → ''), ветки аноним/залогинен, выбор капчи
(Turnstile vs math), и что в разметке есть опорные id/эндпоинты, на которые
завязан JS и бэкенд (тест=бой: ломается разметка → ломается виджет)."""
from api import support_widget as sw


def test_disabled_renders_nothing():
    assert sw.render(enabled=False, logged_in=True) == ""
    assert sw.render(enabled=False, logged_in=False) == ""


def test_anon_has_intro_form_and_math_captcha():
    h = sw.render(enabled=True, logged_in=False, use_turnstile=False)
    assert 'id="siha-sup-intro"' in h
    assert 'id="siha-sup-name"' in h and 'id="siha-sup-contact"' in h
    assert 'id="siha-sup-cap-a"' in h          # math-капча
    assert "cf-turnstile" not in h
    assert "LOGGED=false" in h and "USE_TS=false" in h


def test_anon_with_turnstile():
    h = sw.render(enabled=True, logged_in=False, use_turnstile=True,
                  turnstile_sitekey="0xSITEKEY")
    assert "cf-turnstile" in h and "0xSITEKEY" in h
    assert 'id="siha-sup-cap-a"' not in h      # math-капчи нет, когда Turnstile
    assert "USE_TS=true" in h


def test_logged_in_no_intro_no_captcha():
    h = sw.render(enabled=True, logged_in=True)
    assert 'id="siha-sup-intro"' not in h      # форма-блок не рендерится
    assert "cf-turnstile" not in h
    assert "LOGGED=true" in h


def test_endpoints_and_anchors_present():
    for logged in (True, False):
        h = sw.render(enabled=True, logged_in=logged)
        assert "/api/support/open" in h
        assert "/api/support/message" in h
        assert "/api/support/history" in h
        assert "/api/support/stream" in h
        assert 'id="siha-sup-fab"' in h        # плавающая кнопка
        assert 'id="siha-sup-msgs"' in h       # контейнер сообщений


def test_csrf_double_submit_wired():
    # /api/support/* больше НЕ в CSRF-исключениях (сессионная кука SameSite=None
    # долетает cross-site → иначе возможна отправка/загрузка от имени юзера).
    # Виджет обязан читать siha_csrf, бутстрапить через /api/csrf и слать заголовок.
    for logged in (True, False):
        h = sw.render(enabled=True, logged_in=logged, upload_enabled=True)
        assert "function ensureCsrf" in h
        assert "function getCookie" in h
        assert "'siha_csrf'" in h
        assert "/api/csrf" in h                    # бутстрап токена
        assert "'X-CSRF-Token'" in h               # заголовок на POST
        # upload тоже защищён (сырое тело идёт тем же CSRF-гейтом)
        assert "function doUpload" in h


def test_js_braces_balanced():
    # Виджет вставляется как ЗНАЧЕНИЕ в .format()/f-string страниц — само по себе
    # это скобки не парсит, но грубо убедимся, что JS синтаксически не оборван.
    h = sw.render(enabled=True, logged_in=False, nudge_text="Есть вопрос?")
    assert h.count("{") == h.count("}")
    assert h.count("(") == h.count(")")


# ─────────── бабл-подсказка над кнопкой ───────────
def test_nudge_rendered_when_text():
    h = sw.render(enabled=True, logged_in=False, nudge_text="Есть вопрос? Напишите нам")
    assert 'id="siha-sup-nudge"' in h
    assert "Есть вопрос? Напишите нам" in h
    assert 'id="siha-sup-nudge-x"' in h  # крестик «скрыть»


def test_nudge_absent_when_empty():
    h = sw.render(enabled=True, logged_in=False, nudge_text="")
    assert 'id="siha-sup-nudge"' not in h
    h2 = sw.render(enabled=True, logged_in=True, nudge_text="   ")  # только пробелы
    assert 'id="siha-sup-nudge"' not in h2


def test_nudge_text_escaped():
    h = sw.render(enabled=True, logged_in=False, nudge_text="<b>x</b> & <s>")
    assert "<b>x</b>" not in h
    assert "&lt;b&gt;x&lt;/b&gt;" in h and "&amp;" in h


# ─────────── веб-аплоад: стейджинг с предпросмотром, paste, галерея ───────────
def test_upload_enabled_has_staging_ui():
    h = sw.render(enabled=True, logged_in=True, upload_enabled=True)
    assert 'id="siha-sup-fileinput"' in h          # поле выбора файла
    assert 'accept="image/*' in h                  # на телефоне — нативная галерея/камера
    assert 'id="siha-sup-preview"' in h            # полоса предпросмотра перед отправкой
    assert "/api/support/upload" in h
    for fn in ("function stageFile", "function uploadPending", "function renderPreview"):
        assert fn in h
    assert "addEventListener('paste'" in h         # Ctrl+V картинкой
    assert "im.onerror" in h                        # фолбэк «битой» картинки → ссылка


def test_upload_disabled_hides_staging_but_keeps_send():
    h = sw.render(enabled=True, logged_in=True, upload_enabled=False)
    assert 'id="siha-sup-preview"' not in h
    assert 'id="siha-sup-fileinput"' not in h
    assert "UP=false" in h
    assert "function flush" in h                    # отправка текста работает и без аплоада


def test_mobile_modal_ux():
    # Моб-UX: подложка (блок скролла позади), лифт панели над клавиатурой,
    # и скрытие кнопки/бабла, пока открыта чужая модалка кабинета/лендинга.
    h = sw.render(enabled=True, logged_in=True)
    assert 'id="siha-sup-backdrop"' in h              # подложка-оверлей
    for fn in ("function lockBg", "function unlockBg", "function adjustPanel",
               "function anyHostModalOpen", "function syncChrome"):
        assert fn in h
    assert "visualViewport" in h                        # лифт над клавиатурой
    assert "MutationObserver" in h                      # следим за хост-модалками
    assert "getElementById('backdrop')" in h            # сигнал модалки кабинета
    assert "auth-backdrop" in h                         # сигнал модалки лендинга
    assert "function hostModalBlocksFab" in h           # прячем кнопку/бабл только <768px
    assert "window.innerWidth<768" in h                 # на широких экранах кнопка остаётся
    assert "msgs.scrollTop+=(oldH-newH)" in h           # держим нижнюю границу контента при клавиатуре


def test_lightbox_present_even_without_upload():
    # Лайтбокс нужен и когда аплоад выключен: входящие картинки от поддержки
    # всё равно открываются по клику (крестик/Esc/клик по фону), не новой вкладкой.
    h = sw.render(enabled=True, logged_in=True, upload_enabled=False)
    assert 'id="siha-sup-lb"' in h                  # оверлей
    assert 'id="siha-sup-lb-img"' in h              # картинка
    assert 'id="siha-sup-lb-x"' in h                # крестик «закрыть»
    for fn in ("function openLB", "function closeLB"):
        assert fn in h
    assert "openLB(url)" in h                        # клик по картинке открывает лайтбокс
    assert "e.key==='Escape'" in h                   # Esc закрывает
    assert "a.target='_blank'" not in h              # картинка больше НЕ открывается новой вкладкой
