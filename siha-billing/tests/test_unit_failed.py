"""Алерт о падении systemd-юнита — чистая часть (тест=бой).

Боевой случай дек-2026: sihageo-update падал каждую ночь полтора месяца
(в drop-in юнита была прописана прокси-нода, которой давно нет), гео-базы
протухли на 45 дней, и никто этого не видел — у ночных юнитов не было
никакого уведомления о падении.
"""
import html

from scripts.unit_failed import (format_unit_failure, format_unit_probe,
                                format_unit_recovered, is_probe, next_state)


def test_includes_unit_name_and_reason():
    t = format_unit_failure("sihageo-update.service", "exit-code", ["[err] упало"])
    assert "sihageo-update.service" in t
    assert "exit-code" in t
    assert "[err] упало" in t


def test_empty_log_says_so_and_does_not_crash():
    t = format_unit_failure("sihacleanup.service", "timeout", [])
    assert "sihacleanup.service" in t
    assert "journalctl" in t
    assert "<pre>" not in t          # пустой блок не рисуем


def test_blank_result_omits_reason_line():
    t = format_unit_failure("x.service", "", ["строка"])
    assert "Причина systemd" not in t


def test_log_lines_are_escaped_not_injected():
    """В журнал попадает вывод чужих программ — он не должен ломать HTML TG."""
    t = format_unit_failure("x.service", "exit-code", ["<b>bold</b> & 'q'"])
    assert "<b>bold</b> &" not in t.split("<pre>")[1]
    assert html.escape("<b>bold</b> & 'q'") in t


def test_unit_name_is_escaped_too():
    t = format_unit_failure("<evil>.service", "exit-code", ["ok"])
    assert "<evil>" not in t
    assert "&lt;evil&gt;" in t


def test_keeps_only_tail_of_long_log():
    t = format_unit_failure("x.service", "exit-code", [f"line{i}" for i in range(50)])
    assert "line49" in t
    assert "line0\n" not in t        # старые строки отброшены


def test_very_long_line_is_truncated():
    t = format_unit_failure("x.service", "exit-code", ["z" * 5000])
    assert len(t) < 1000


def test_missing_unit_name_does_not_crash():
    assert "неизвестный юнит" in format_unit_failure("", "", [])


# ──────────────────────────────────────────────────────────────────────────
# «Задача снова работает»: владелец должен узнать не только о падении, но и о
# том, что чинить больше нечего (как у алертов пополнения).
# ──────────────────────────────────────────────────────────────────────────

_H = 3600.0


def test_recovered_names_unit_and_duration():
    t = format_unit_recovered("sihageo-update.service", 1_000_000.0, 3,
                              1_000_000.0 + _H + 300)
    assert "sihageo-update.service" in t
    assert "снова работает" in t
    assert "1 ч 05 мин" in t
    assert "3" in t                  # сколько раз падала


def test_recovered_after_single_failure_does_not_count_attempts():
    t = format_unit_recovered("x.service", 1_000_000.0, 1, 1_000_060.0)
    assert "падала раз" not in t     # одно падение — лишняя строка не нужна


def test_recovered_without_known_start_does_not_crash():
    t = format_unit_recovered("x.service", 0, 0, 1_000_000.0)
    assert "x.service" in t
    assert "Сбой длился" not in t


def test_recovered_escapes_unit_name():
    assert "<b>x</b>" not in format_unit_recovered("<b>x</b>.service", 0, 0, 0)


def test_first_failure_remembers_when_it_started():
    st = next_state(None, 1_000_000.0)
    assert st == {"since": 1_000_000.0, "fails": 1}


def test_repeat_failure_keeps_start_and_counts():
    st = next_state({"since": 1_000_000.0, "fails": 1}, 1_090_000.0)
    assert st["since"] == 1_000_000.0        # начало сбоя не сдвигаем
    assert st["fails"] == 2


def test_broken_state_file_is_treated_as_first_failure():
    st = next_state({"since": "мусор", "fails": None}, 1_000_000.0)
    assert st == {"since": 1_000_000.0, "fails": 1}


# ──────────────────────────────────────────────────────────────────────────
# Проверка доставки руками. Ловушка дек-2026: у НЕсуществующего юнита systemd
# отдаёт Result=success (дефолт свойства), поэтому «тестовый» запуск уходил в
# ветку «успех без истории сбоя» и МОЛЧАЛ — владелец решил, что алерты не
# работают. Решает LoadState, а не Result.
# ──────────────────────────────────────────────────────────────────────────


def test_unknown_unit_is_a_delivery_probe():
    assert is_probe("not-found") is True
    assert is_probe("NOT-FOUND") is True


def test_real_unit_is_not_a_probe():
    assert is_probe("loaded") is False
    assert is_probe("masked") is False      # замаскированный юнит существует
    assert is_probe("") is False            # systemctl не ответил — не выдумываем


def test_probe_text_names_unit_and_says_delivery_works():
    t = format_unit_probe("test.service")
    assert "test.service" in t
    assert "Доставка работает" in t


def test_probe_text_escapes_unit_name():
    assert "<b>x</b>" not in format_unit_probe("<b>x</b>.service")
