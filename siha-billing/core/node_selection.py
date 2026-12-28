"""Pure ranking independent of the metric provider and JSON delivery."""

def score(node, cohort):
    """Lower is better. Use traffic only when all eligible peers have measurements."""
    measured = all(peer["traffic"] is not None for peer in cohort)
    return (node["traffic"] if measured else 0, node["clients"])


def select_nodes(members, inventory, sticky, *, scorer=score):
    """Prefer stable assignments. Resolve overlapping pools without duplicating a node."""
    choices = {}
    for pool, ids in members.items():
        eligible = [n for n in ids if inventory[n]["enabled"] and
                    inventory[n]["status"] not in ("failed", "disabled", "isolated")]
        cohort = [inventory[n] for n in eligible]
        choices[pool] = sorted(eligible, key=lambda n: (
            sticky.get(pool) != n, scorer(inventory[n], cohort), n,
        ))
    owner = {}

    def place(pool, seen):
        for node in choices[pool]:
            if node not in owner:
                owner[node] = pool
                return True
        for node in choices[pool]:
            if node not in seen:
                seen.add(node)
                if place(owner[node], seen):
                    owner[node] = pool
                    return True
        return False

    for pool in sorted(choices, key=lambda p: (p not in sticky, len(choices[p]))):
        place(pool, set())
    return {pool: node for node, pool in owner.items()}
