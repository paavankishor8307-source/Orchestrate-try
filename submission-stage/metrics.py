"""Deterministic marketing metric calculations from observed counts."""

from __future__ import annotations

from typing import Any


def as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def json_num(value: float | int | None) -> float | int | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, float):
        return round(value, 2) if abs(value - round(value, 2)) < 1e-9 else value
    return value


def round2(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value) + 1e-12, 2)


def rate_percent(numerator: Any, denominator: Any) -> tuple[float | None, str]:
    num = as_float(numerator)
    den = as_float(denominator)
    if num is None and den is not None:
        return None, "pending"
    if den is None or den == 0:
        return None, "unavailable"
    if num is None:
        return None, "pending"
    return round2(100.0 * num / den), "confirmed"


def cost_per_outcome(spend: Any, outcomes: Any) -> tuple[float | None, str]:
    out = as_float(outcomes)
    spend_v = as_float(spend)
    if out is None:
        return None, "pending"
    if spend_v is None:
        return None, "unavailable"
    if out == 0:
        return None, "unavailable"
    return round2(spend_v / out), "confirmed"


def ctr(clicks: Any, impressions: Any) -> tuple[float | None, str]:
    return rate_percent(clicks, impressions)


def cpc(spend: Any, clicks: Any) -> tuple[float | None, str]:
    return cost_per_outcome(spend, clicks)


def meets_limit(value: float | None, operator: str, limit: float | None) -> bool | None:
    if value is None or limit is None or not operator:
        return None
    op = operator.strip()
    if op == "<=":
        return value <= limit
    if op == ">=":
        return value >= limit
    if op == "<":
        return value < limit
    if op == ">":
        return value > limit
    if op in {"=", "=="}:
        return abs(value - limit) < 1e-9
    return None


def net_contribution(outcomes: Any, unit_value: Any, spend: Any, incentive_cost: Any = None) -> float | None:
    out = as_float(outcomes)
    value = as_float(unit_value)
    spend_v = as_float(spend)
    if out is None or value is None or spend_v is None:
        return None
    incentive = as_float(incentive_cost) or 0.0
    return round2(out * (value - incentive) - spend_v)


def net_per_spend_dollar(outcomes: Any, unit_value: Any, spend: Any, incentive_cost: Any = None) -> float | None:
    spend_v = as_float(spend)
    net = net_contribution(outcomes, unit_value, spend, incentive_cost)
    if net is None or spend_v in (None, 0):
        return None
    return round2(net / spend_v)


def cta_per_100(cta_clicks: Any, playbacks: Any) -> float | None:
    clicks = as_float(cta_clicks)
    plays = as_float(playbacks)
    if clicks is None or plays in (None, 0):
        return None
    return round2(100.0 * clicks / plays)


def stress_rate(numerator: Any, denominator: Any, extra: int = 1) -> float | None:
    den = as_float(denominator)
    num = as_float(numerator)
    if num is None or den in (None, 0):
        return None
    return round2(100.0 * (num + extra) / den)
