"""Страж: inline-JS личного кабинета должен быть СИНТАКСИЧЕСКИ валиден.

Боевой случай ноя-2026: в шаблоне ЛК (одна большая f-string) экранирование
кавычек схлопнулось — `setPayMethod(\\'' + id + '\\')` отрендерилось как
`setPayMethod('' + id + '')` (две пустые строки подряд) → `SyntaxError` в
браузере → НЕ исполнился ВЕСЬ скрипт ЛК, и «Пополнить» молча перестала
работать (`openTopupModal is not defined`). Ошибка невидима на бэкенде: HTML
отдаётся 200, тесты рендера проходят.

Поэтому проверяем сам JS: `node --check` каждого inline-блока. Node нет
(локально/в урезанном окружении) → остаётся дешёвая проверка на характерный
след схлопнувшегося экранирования.
"""
from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from api import web

_METHODS_JS = (
    '[{"id":"sbp","title":"СБП","emoji":"⚡"},'
    '{"id":"card","title":"Банковская карта","emoji":"💳"},'
    '{"id":"crypto","title":"Криптовалюта","emoji":"🪙"}]'
)


def _render(**extra) -> str:
    return web._render_cabinet(
        token="t", user_id=1, balance=10.0, balance_main=10.0, balance_bonus=0.0,
        days_left=1, header_status="", devices_list="", history_list="",
        history_counts={}, plans_list="", daily_cost=1.0, ref_url="https://x/y",
        price=1.0, support_email="a@b.c", min_topup=100, min_refund=100,
        max_main=1000, max_topup_now=1000, topup_presets_json="[100, 300]",
        is_email_only=False, sub_status="active", **extra)


def _inline_scripts(html: str) -> list[str]:
    return re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)


@pytest.mark.parametrize("pay_methods_js", ["[]", _METHODS_JS])
def test_cabinet_inline_js_is_valid(tmp_path, pay_methods_js):
    html = _render(pay_methods_js=pay_methods_js)
    blocks = _inline_scripts(html)
    assert blocks, "в ЛК не нашлось inline-скриптов — изменился шаблон?"

    node = shutil.which("node")
    for i, code in enumerate(blocks):
        # Дешёвый признак схлопнувшегося экранирования: пустые строки подряд.
        # Комментарии пропускаем — они про сам баг и содержат его образец.
        body = "\n".join(ln for ln in code.split("\n") if not ln.lstrip().startswith("//"))
        assert "('' +" not in body and "+ '')" not in body, (
            f"блок {i}: пустые строки подряд — похоже, экранирование кавычек "
            f"в f-string схлопнулось (см. docstring)")
        if node:
            f = tmp_path / f"blk{i}.js"
            f.write_text(code, encoding="utf-8")
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
            assert r.returncode == 0, f"блок {i} не парсится: {r.stderr[:400]}"


def test_pay_methods_buttons_render_without_quote_escaping():
    """Выбор способа строится через data-атрибут — кавычек внутри кавычек нет."""
    html = _render(pay_methods_js=_METHODS_JS)
    assert "setPayMethod(this.dataset.pm)" in html
    body = "\n".join(ln for ln in html.split("\n") if not ln.lstrip().startswith("//"))
    assert "setPayMethod('" not in body


def test_manage_users_is_a_slider_not_a_select():
    """Число устройств меняется ПОЛЗУНКОМ, а кнопка включается только при сдвиге.

    Боевая жалоба дек-2026: выпадающий список «Пользователи» люди не находили и
    не понимали. Теперь — «Устройства» + range-ползунок (ходит по ИНДЕКСАМ тиров
    сетки: она бывает непоследовательной) и кнопка, выключенная, пока выбран
    текущий тир.
    """
    html = _render()
    assert 'id="manage-users-range"' in html, "ползунок устройств пропал из ЛК"
    assert 'id="manage-users-select"' not in html, "вернулся старый выпадающий список"
    assert "fa-mobile-screen-button" in html and "> Устройства<" in html, (
        "блок должен называться «Устройства» (не «Пользователи»)")
    assert "Пользователи</div>" not in html
    # Кнопка гасится ровно тогда, когда менять нечего.
    assert "btn.disabled = same;" in html


def test_subscription_link_entry_points_say_what_they_do():
    """Вход в экран подписки назван действием («получить ссылку и QR»)."""
    html = _render()
    assert "Получить ссылку и QR-код" in html
    assert "Подключить ещё устройство" in html
    assert "Подписка и приложение" not in html, (
        "старое непонятное название вернулось в ЛК")
