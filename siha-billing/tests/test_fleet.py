import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.node_selection import score, select_nodes
from stores.agent_updates import AgentTarget, dispatch


def sample(traffic, clients=0, status="ready", enabled=True):
    return {"traffic": traffic, "clients": clients, "enabled": enabled, "status": status}


@pytest.mark.parametrize(("a", "b", "chosen"), [
    (sample(0, 9), sample(20), 1),
    (sample(40, 2), sample(40, 1), 2),
    (sample(None, 3), sample(9000, 2), 2),
    (sample(None), sample(None), 1),
    (sample(0, enabled=False), sample(100), 2),
    (sample(0, status="failed"), sample(100), 2),
    (sample(0, status="isolated"), sample(100), 2),
])
def test_score_selection(a, b, chosen):
    assert select_nodes({1: [2, 1]}, {1: a, 2: b}, {}) == {1: chosen}


def test_pluggable_score_stickiness_and_distinct_nodes():
    inventory = {1: sample(2), 2: sample(5), 3: sample(10)}
    assert score(inventory[1], inventory.values()) == (2, 0)
    assert select_nodes({1: [1, 2]}, inventory, {1: 2}) == {1: 2}
    assert select_nodes({1: [1, 2]}, inventory, {}, scorer=lambda n, peers: -n["traffic"]) == {1: 2}
    result = select_nodes({1: [1, 2], 2: [1, 3], 3: [1, 3], 4: []}, inventory, {})
    assert result[1] == 2 and set(result.values()) == {1, 2, 3}


@pytest.mark.asyncio
async def test_batch_for_48_nodes_bounded_distinct_errors_and_skips():
    rows = [dict(id=i, origin=f"https://node{i}.example", enabled=i != 0) for i in range(48)]
    active = peak = 0

    async def work(i):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        try:
            if i == 1:
                raise OSError("private")
            await asyncio.sleep(5 if i == 2 else 0)
            return i != 3
        finally:
            active -= 1

    targets = {i: SimpleNamespace(origin=r["origin"], update=AsyncMock(side_effect=work))
               for i, r in enumerate(rows[:-1])}
    for i, target in targets.items():
        async def update(idx=i):
            return await work(idx)
        target.update.side_effect = update
    targets[46].origin = "https://changed.example"
    results = await dispatch(rows, targets, parallel=6, timeout=.1)
    assert results[:4] == ["disabled", "failed", "timeout", "failed"]
    assert results[-2:] == ["isolated", "isolated"]
    assert results.count("updated") == 42 and 1 < peak <= 6
    targets[0].update.assert_not_awaited()
    targets[46].update.assert_not_awaited()

@pytest.mark.asyncio
async def test_fixed_update_verb_and_pinned_target(tmp_path):
    key, pins = tmp_path / "key", tmp_path / "known_hosts"
    with pytest.raises(ValueError):
        AgentTarget("https://node.example", "node.example", 22, key, pins, "https://new.example/;bad")
    target = AgentTarget("https://node.example", "node.example", 22, key, pins, "https://new.example/release")
    connection = MagicMock()
    session = connection.return_value.__aenter__.return_value
    session.run.return_value = SimpleNamespace(exit_status=0)
    with patch("asyncssh.connect", connection):
        assert await target.update()
    assert connection.call_args.kwargs["known_hosts"] == str(pins)
    session.run.assert_awaited_once_with("update-agent https://new.example/release", check=False, timeout=8)
