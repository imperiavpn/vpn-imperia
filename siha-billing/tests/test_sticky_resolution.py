"""Тест `server_store.sticky_resolution` — липкий резолв для ПРОПАГАЦИИ
конфигурации тарифа (не ребаланс нагрузки).

Механика (как было до отключения ночного ребаланса, но без ребаланса):
  • прямой plan_server отдаётся ВСЕГДА (добавил прямую ноду → у всех; убрал → нет);
  • сервер ПУЛА выбирается наименее нагруженный при add_device/update_key и
    СОХРАНЯЕТСЯ, пока он член пула (существующих не двигаем по нагрузке); переезд
    (least_loaded) только если выбранный член пула пропал / устройство осиротело.

Чистая функция без БД — боевой путь = тестовый (ресинк-job зовёт именно её)."""
from __future__ import annotations

from stores.server_store import sticky_resolution


def test_direct_always_served():
    # Прямые серверы отдаются всегда, даже если их нет в current_assigned.
    assert sticky_resolution([], [1, 2], []) == [1, 2]
    # добавили прямую ноду 3 → появляется независимо от текущего assigned
    assert set(sticky_resolution([1], [1, 3], [])) == {1, 3}


def test_pool_pick_is_sticky():
    # Устройство сидит на сервере 5 (член пула {5,6,7}); наименее нагружен 6.
    # Липко: остаёмся на 5, НЕ переезжаем на least_loaded 6.
    pools = [{"members": {5, 6, 7}, "least_loaded": 6}]
    assert sticky_resolution([5], [], pools) == [5]


def test_pool_new_member_does_not_move_existing():
    # В пул добавили новую (пустую) ноду 9 → least_loaded=9, но устройство на 5
    # (член пула) — НЕ перекидываем (иначе был бы баг переброса на пустой сервер).
    pools = [{"members": {5, 6, 9}, "least_loaded": 9}]
    assert sticky_resolution([5], [], pools) == [5]


def test_pool_repick_when_member_removed():
    # Выбранный сервер 5 убрали из пула (уже не член {6,7}) → берём least_loaded 6.
    pools = [{"members": {6, 7}, "least_loaded": 6}]
    assert sticky_resolution([5], [], pools) == [6]


def test_pool_pick_for_new_device():
    # Устройство новое / нет члена пула в assigned → least_loaded.
    pools = [{"members": {6, 7}, "least_loaded": 6}]
    assert sticky_resolution([], [], pools) == [6]


def test_direct_plus_pool_combined():
    # Тариф = прямой сервер 1 (всегда) + пул {5,6} (липкий выбор 5).
    pools = [{"members": {5, 6}, "least_loaded": 6}]
    assert sticky_resolution([5], [1], pools) == [1, 5]


def test_multiple_pools_each_independent():
    # Два пула: в первом липко держим 5, во втором член пропал → least_loaded 8.
    pools = [
        {"members": {5, 6}, "least_loaded": 6},
        {"members": {8, 9}, "least_loaded": 8},
    ]
    assert set(sticky_resolution([5], [1], pools)) == {1, 5, 8}


def test_empty_pool_skipped():
    # Пул без active-членов (least_loaded=None) — пропускаем, не падаем.
    pools = [{"members": set(), "least_loaded": None}]
    assert sticky_resolution([5], [1], pools) == [1]


def test_result_deduped_and_int():
    # Пересечение direct и pool-члена → без дублей; значения нормализованы в int.
    pools = [{"members": {1, 2}, "least_loaded": 2}]
    # 1 и прямой, и член пула, и в assigned → один раз.
    assert sticky_resolution(["1"], ["1"], pools) == [1]
