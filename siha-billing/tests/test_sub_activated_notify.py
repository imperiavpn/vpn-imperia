"""Тесты уведомления «Подписка активирована» (ленивая активация при /sub).

Контракт:
  • сумма списания показывается строкой «💳 Списано X₽» ПЕРЕД описанием приложения
    только когда реально списали (amount>0); для бесплатной/бонусной активации
    (amount<=0) строки нет — не пишем «Списано 0₽» (CLAUDE.md «тексты без лишнего»);
  • дефолтный шаблон _SUB_ACTIVATED_TG форматируется всеми ключами, которые
    прокидывает notify_subscription_activated ({device_short}/{charge}/{device}/
    {cap}/{amount}/{plan}) — иначе KeyError в проде при отправке.
"""
from __future__ import annotations

from stores.notifications import _SUB_ACTIVATED_TG, activation_charge_line


def test_charge_line_paid():
    # Платная активация → строка со списанием + разделитель перед приложением.
    assert activation_charge_line(15.5) == "💳 Списано 15.5₽\n\n"
    assert activation_charge_line(100) == "💳 Списано 100₽\n\n"


def test_charge_line_free_is_empty():
    # Бесплатно/бонус → ПУСТАЯ строка (не «Списано 0₽»).
    assert activation_charge_line(0) == ""
    assert activation_charge_line(0.0) == ""
    assert activation_charge_line(-5) == ""


def test_charge_line_bad_input_is_empty():
    assert activation_charge_line(None) == ""
    assert activation_charge_line("") == ""


def test_default_template_formats_paid():
    # Так же, как notify_subscription_activated: шаблон + все ключи.
    txt = _SUB_ACTIVATED_TG.format(
        device_short="ab12cd", plan="Базовый",
        device="HAPP · iPhone 12 · iOS 17",
        charge=activation_charge_line(30), amount="30", cap=2)
    assert "активирована" in txt
    assert "💳 Списано 30₽" in txt
    assert "Подключено 1 из 2." in txt
    # сумма идёт ПЕРЕД строкой приложения
    assert txt.index("Списано") < txt.index("📱")


def test_default_template_formats_free_no_charge():
    txt = _SUB_ACTIVATED_TG.format(
        device_short="ab12cd", plan="Пробный",
        device="v2RayTun · Pixel",
        charge=activation_charge_line(0), amount="0", cap=1)
    assert "Списано" not in txt            # бесплатно → без строки списания
    assert "Подключено 1 из 1." in txt
