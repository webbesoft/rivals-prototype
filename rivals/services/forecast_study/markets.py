"""Infer two Poisson goal means from a bookmaker's paired total and 1X2 markets."""

import math
from datetime import datetime

MARKET = "market"
NEWS = "with-news"


def fair(prices):
    weights = [1 / p for p in prices]
    return [w / sum(weights) for w in weights]


def inverse(target, fn, low, high):
    for _ in range(42):
        mid = (low + high) / 2
        if fn(mid) < target:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def win_balance(home, away):
    p, q = math.exp(-home), math.exp(-away)
    cum_p = cum_q = result = 0.0
    for k in range(32):
        result += p * cum_q - q * cum_p
        cum_p += p
        cum_q += q
        p *= home / (k + 1)
        q *= away / (k + 1)
    return result


def goal_means(prices):
    if len(prices) != 5 or not all(math.isfinite(x) and x > 1 for x in prices):
        raise ValueError("Incomplete paired market")
    home, _, away = fair(prices[:3])
    over, _ = fair(prices[3:])
    total = inverse(over, lambda x: 1 - math.exp(-x) * (1 + x + x * x / 2), 0.02, 15.0)
    h = inverse(home - away, lambda x: win_balance(x, total - x), 0.001, total - 0.001)
    return [h, total - h]


def latest_inputs(frame, f):
    market = None
    overrides = {}
    for o in sorted(
        frame["observations"], key=lambda v: datetime.fromisoformat(v["observed_at"])
    ):
        if o.get("fixture") != f["id"]:
            continue
        if o["kind"] == "market" and o.get("kickoff_time") == f.get("kickoff_time"):
            market = o
        if o["kind"] == "override":
            overrides[str(o["player"])] = o["availability"]
    return goal_means(market["prices"]) if market is not None else None, overrides
