"""Deterministic budget, eligibility, and cap checks."""

from __future__ import annotations

from typing import Any

from metrics import as_float, json_num


class BudgetValidator:
    def __init__(self, tracer=None):
        self.tracer = tracer

    def cap_for(self, pair: dict[str, Any], used_scope: dict[str, float], used_ad: dict[tuple, float]) -> float:
        scope_id = pair["scope_id"]
        ad_id = pair["ad_id"]
        scope_max = pair.get("scope_max_spend")
        if scope_max is None:
            scope_max = 0.0
        leftover_scope = max(0.0, float(scope_max) - used_scope.get(scope_id, 0.0))
        ad_max = pair.get("ad_max_spend")
        if ad_max is None:
            leftover_ad = leftover_scope
        else:
            leftover_ad = max(0.0, float(ad_max) - used_ad.get((scope_id, ad_id), 0.0))
        return min(leftover_scope, leftover_ad)

    def is_fundable(self, pair: dict[str, Any]) -> tuple[bool, str]:
        if pair.get("ad_source") == "peer":
            return False, "peer_ad"
        if not pair.get("eligible_scope"):
            return False, "ineligible_scope"
        scope_max = pair.get("scope_max_spend")
        if scope_max is None or float(scope_max) <= 0:
            return False, "scope_cap"
        if pair.get("ad_max_spend") is not None and float(pair["ad_max_spend"]) <= 0:
            return False, "ad_cap"
        if pair.get("meets_limit") is not True:
            if pair.get("secondary_status") == "pending":
                return False, "secondary_pending"
            if pair.get("secondary_status") != "confirmed":
                return False, "secondary_unavailable"
            return False, "secondary_fail"
        if pair.get("outcome_status") != "confirmed":
            return False, "outcome_not_confirmed"
        if not pair.get("qualifying_outcomes"):
            return False, "no_outcomes"
        if pair.get("primary_status") not in {"confirmed", "projected"}:
            return False, "primary_not_confirmed"
        return True, "ok"

    def validate(
        self,
        budget: float,
        allocations: list[dict[str, Any]],
        pairs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        pair_index = {(p["ad_id"], p["scope_id"]): p for p in pairs}
        used_scope: dict[str, float] = {}
        used_ad: dict[tuple, float] = {}
        issues: list[str] = []
        cleaned: list[dict[str, Any]] = []
        spent = 0.0
        for alloc in allocations:
            ad_id = alloc.get("ad_variant_id")
            scope_id = (alloc.get("scope") or {}).get("scope_id")
            amount = as_float(alloc.get("allocation_usd")) or 0.0
            if amount < 0:
                issues.append(f"negative_allocation:{ad_id}:{scope_id}")
                continue
            pair = pair_index.get((ad_id, scope_id))
            if pair is None:
                issues.append(f"unknown_pair:{ad_id}:{scope_id}")
                continue
            ok, reason = self.is_fundable(pair)
            if not ok:
                issues.append(f"not_fundable:{ad_id}:{scope_id}:{reason}")
                continue
            cap = self.cap_for(pair, used_scope, used_ad)
            amount = min(amount, cap, max(0.0, budget - spent))
            amount = round(amount, 2)
            if amount <= 0:
                issues.append(f"zero_after_caps:{ad_id}:{scope_id}")
                continue
            used_scope[scope_id] = used_scope.get(scope_id, 0.0) + amount
            used_ad[(scope_id, ad_id)] = used_ad.get((scope_id, ad_id), 0.0) + amount
            spent += amount
            cleaned.append(
                {
                    "ad_variant_id": ad_id,
                    "scope": {"scope_id": scope_id},
                    "allocation_usd": json_num(amount),
                }
            )
        if spent - budget > 0.009:
            issues.append("over_budget")
        unallocated = round(max(0.0, budget - spent), 2)
        if abs((spent + unallocated) - budget) > 0.009:
            unallocated = round(budget - spent, 2)
        if self.tracer:
            self.tracer.step(
                "budget_validator",
                "validate",
                {"spent": spent, "unallocated": unallocated, "issues": issues},
            )
        return {
            "allocations": cleaned,
            "unallocated_budget_usd": json_num(unallocated),
            "spent": spent,
            "issues": issues,
        }
