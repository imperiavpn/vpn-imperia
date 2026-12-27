"""Тест чистого решения о серверах подписки `/sub` (`_sub_filter_decision`).

Баг, который закрываем поэтапно:
  • Plan #9: `/sub` («Обновить подписку») звал `resolve_servers_for_plan`
    (least-loaded) на КАЖДЫЙ запрос → новый пустой сервер перекидывал всех, кто
    рефрешнул подписку. Стало: отдаём ЗАКРЕПЛЁННЫЕ `assigned_server_ids`.
  • Plan #10: но `assigned` отдавался БУКВАЛЬНО → сервер, УБРАННЫЙ из тарифа,
    «висел» в подписке. Стало: `binding = assigned ∩ member` (member =
    `plan_member_servers`), отсекаем НЕ-членов.

КЛЮЧЕВОЕ (self-healing, req 3): критерий отсечения — ЧЛЕНСТВО в тарифе, а НЕ
доступность (is_active). Временно выключенный/недоступный сервер, который
ОСТАЁТСЯ членом тарифа, приходит в `member_ids` → в `binding` → НЕ отсекается из
assigned; он отфильтруется лишь на рендере, а когда поднимется — снова в выдаче.
Поэтому `plan_member_servers` идёт БЕЗ is_active-фильтра, а тут это проверяется
как «выключенный член остаётся в binding».

I/O-путь `/sub` без БД в CI не гоняем — как и весь `/sub`; здесь только чистая
ветвистость решения."""
from __future__ import annotations

from api.web import _sub_filter_decision, _sub_stub_lines


def test_sub_stub_lines_one_per_remark():
    # «Не работает»-заглушки для stopped/paused + админ-превью: vless на 127.0.0.1,
    # по одной строке на remark, remark в #-фрагменте (url-quoted).
    from urllib.parse import unquote
    lines = _sub_stub_lines(["⏸ на паузе", "пополните"])
    assert len(lines) == 2
    assert all(ln.startswith("vless://00000000-0000-0000-0000-000000000000@127.0.0.1:")
               for ln in lines)
    assert unquote(lines[0].split("#", 1)[1]) == "⏸ на паузе"   # remark в #-фрагменте
    assert ":1?" in lines[0] and ":2?" in lines[1]              # порт = индекс+1
    assert _sub_stub_lines([]) == []


def test_no_plan_returns_all():
    # Легаси-устройство без тарифа → все серверы (фильтр None), как раньше.
    assert _sub_filter_decision(None, None, None) == ("all", None, False)
    assert _sub_filter_decision(0, [1, 2], {1, 2}) == ("all", None, False)  # falsy plan_id


def test_empty_assigned_triggers_backfill():
    # Тариф есть, закрепления нет (легаси до Smart Routing) → закрепить один раз.
    assert _sub_filter_decision(5, None, {1, 2}) == ("backfill", None, False)
    assert _sub_filter_decision(5, [], {1, 2}) == ("backfill", None, False)


def test_all_members_present_used_as_is_no_change():
    # Все закреплённые — члены тарифа → отдаём их же, changed=False (ничего не
    # писать), least-loaded НЕ пересчитываем.
    assert _sub_filter_decision(5, [1, 3], {1, 3}) == ("use", {1, 3}, False)


def test_normalized_to_int_set():
    # Значения из БД (int[]) → set[int]; дубли схлопываются, порядок неважен.
    action, flt, changed = _sub_filter_decision(5, [3, 1, 3], {1, 3})
    assert action == "use"
    assert flt == {1, 3}
    assert changed is False


def test_removed_from_plan_is_pruned_changed():
    # Сервер 2 УБРАЛИ из тарифа (нет в member) → отсекаем, changed=True (зафиксить
    # + форснуть рефреш). Остаётся только 1.
    assert _sub_filter_decision(5, [1, 2], {1, 3}) == ("use", {1}, True)


def test_disabled_but_member_is_kept_selfhealing():
    # Сервер 2 временно ВЫКЛЮЧЕН/недоступен, но ОСТАЁТСЯ членом тарифа →
    # `member_ids` его содержит (plan_member_servers без is_active) → он в binding,
    # НЕ отсекается, changed=False. На рендере отфильтруется, но из assigned не
    # потеряется — когда поднимется, снова в выдаче (self-healing, req 3).
    assert _sub_filter_decision(5, [1, 2], {1, 2}) == ("use", {1, 2}, False)


def test_member_unknown_is_failsoft():
    # Членство не определить (сбой запроса → member=None, или тариф вовсе без
    # биндингов → пустой set): не отсекаем ничего, отдаём как есть, changed=False.
    assert _sub_filter_decision(5, [1, 2], None) == ("use", {1, 2}, False)
    assert _sub_filter_decision(5, [1, 2], set()) == ("use", {1, 2}, False)


def test_all_assigned_removed_triggers_rebackfill():
    # Все закреплённые серверы убрали из тарифа, но у тарифа есть другие члены →
    # пере-закрепить (устройству нужен хотя бы один сервер тарифа), changed=True.
    assert _sub_filter_decision(5, [1, 2], {3, 4}) == ("backfill", None, True)
