"""Secret-santa draw with forbidden pairs.

Strategy: try random permutations first (fast and close to uniform), then fall
back to randomized backtracking for heavily constrained groups.
"""
import random


class DrawError(Exception):
    pass


class _Limit(Exception):
    pass


def draw_assignments(ids, forbidden, single_cycle=False, rng=None, tries=5000, step_limit=500_000):
    """Return {giver_id: receiver_id}.

    ids          -- participant ids
    forbidden    -- set of (giver_id, receiver_id) that must not happen
    single_cycle -- if True, everyone forms one big circle (no closed sub-groups)
    """
    rng = rng or random.SystemRandom()
    ids = list(ids)
    n = len(ids)
    if n < 2:
        raise DrawError("not_enough")
    allowed = {a: [b for b in ids if b != a and (a, b) not in forbidden] for a in ids}
    if any(not v for v in allowed.values()):
        raise DrawError("impossible")
    allowed_set = {a: set(v) for a, v in allowed.items()}

    # 1) rejection sampling
    for _ in range(tries):
        order = ids[:]
        rng.shuffle(order)
        if single_cycle:
            res = {order[i]: order[(i + 1) % n] for i in range(n)}
        else:
            res = dict(zip(ids, order))
        if all(res[a] in allowed_set[a] for a in ids):
            return res

    # 2) randomized backtracking
    try:
        res = _bt_cycle(ids, allowed, rng, step_limit) if single_cycle else _bt_perm(ids, allowed, rng, step_limit)
    except _Limit:
        res = None
    if res is None:
        raise DrawError("impossible")
    return res


def _bt_perm(ids, allowed, rng, limit):
    givers = sorted(ids, key=lambda a: (len(allowed[a]), rng.random()))
    used, res, steps = set(), {}, [0]

    def rec(i):
        if i == len(givers):
            return True
        steps[0] += 1
        if steps[0] > limit:
            raise _Limit
        a = givers[i]
        opts = allowed[a][:]
        rng.shuffle(opts)
        for b in opts:
            if b not in used:
                used.add(b)
                res[a] = b
                if rec(i + 1):
                    return True
                used.discard(b)
                del res[a]
        return False

    return res if rec(0) else None


def _bt_cycle(ids, allowed, rng, limit):
    allowed_set = {a: set(v) for a, v in allowed.items()}
    start = rng.choice(ids)
    path, inpath, steps = [start], {start}, [0]

    def rec():
        if len(path) == len(ids):
            return start in allowed_set[path[-1]]
        steps[0] += 1
        if steps[0] > limit:
            raise _Limit
        opts = [b for b in allowed[path[-1]] if b not in inpath]
        rng.shuffle(opts)
        for b in opts:
            path.append(b)
            inpath.add(b)
            if rec():
                return True
            path.pop()
            inpath.discard(b)
        return False

    if not rec():
        return None
    n = len(path)
    return {path[i]: path[(i + 1) % n] for i in range(n)}
