"""Hybrid decision maker: evidence + metrics + optional LLM synthesis."""

from __future__ import annotations

import json
from typing import Any

from budget_validator import BudgetValidator
from metrics import as_float, json_num, stress_rate


class DecisionEngine:
    def __init__(self, model_client, tracer=None):
        self.model = model_client
        self.tracer = tracer
        self.validator = BudgetValidator(tracer=tracer)

    def decide(
        self,
        evidence: dict[str, Any],
        creative: dict[str, Any],
        comparisons: list[dict[str, Any]],
    ) -> dict[str, Any]:
        request = evidence["request"]
        budget = as_float(request.get("budget_usd")) or 0.0
        objective = request.get("objective") or "cost_per_outcome"
        pairs = evidence["pairs"]

        ranked = []
        for pair in pairs:
            ok, reason = self.validator.is_fundable(pair)
            pair = dict(pair)
            pair["fundable"] = ok
            pair["block_reason"] = reason
            pair["score"] = self._score(pair, objective)
            ranked.append(pair)
        ranked.sort(key=lambda p: p["score"])

        # Let an optional language model reason about tradeoffs among eligible,
        # evidence-backed candidates. The response controls ordering only; the
        # validator still enforces all budget, eligibility, and spend limits.
        model_order = self._model_rank(request, ranked)
        if model_order:
            rank_index = {key: i for i, key in enumerate(model_order)}
            ranked.sort(key=lambda p: (0, rank_index[(p["ad_id"], p["scope_id"])])
                        if p.get("fundable") else (1, p["score"]))

        used_scope: dict[str, float] = {}
        used_ad: dict[tuple, float] = {}
        raw_allocs: list[dict[str, Any]] = []
        leftover_budget = budget
        seen_scope: set[str] = set()

        def try_alloc(pair: dict[str, Any]) -> None:
            nonlocal leftover_budget
            if leftover_budget <= 0 or not pair["fundable"]:
                return
            cap = self.validator.cap_for(pair, used_scope, used_ad)
            amount = min(cap, leftover_budget)
            amount = round(amount, 2)
            if amount <= 0:
                return
            raw_allocs.append(
                {
                    "ad_variant_id": pair["ad_id"],
                    "scope": {"scope_id": pair["scope_id"]},
                    "allocation_usd": amount,
                }
            )
            used_scope[pair["scope_id"]] = used_scope.get(pair["scope_id"], 0.0) + amount
            used_ad[(pair["scope_id"], pair["ad_id"])] = (
                used_ad.get((pair["scope_id"], pair["ad_id"]), 0.0) + amount
            )
            leftover_budget = round(leftover_budget - amount, 2)

        for pair in ranked:
            if pair["scope_id"] in seen_scope:
                continue
            try_alloc(pair)
            if pair["scope_id"] in used_scope:
                seen_scope.add(pair["scope_id"])

        for pair in ranked:
            try_alloc(pair)

        validated = self.validator.validate(budget, raw_allocs, pairs)
        allocations = validated["allocations"]
        unallocated = validated["unallocated_budget_usd"]

        metrics_json = [self._metric_row(p, request) for p in self._metric_pairs(pairs)]
        creatives = list(creative.get("recommendations") or [])
        # Drop helper-only fields from creatives.
        clean_creatives = []
        for rec in creatives:
            item = {
                k: rec[k]
                for k in rec
                if k in {
                    "ad_variant_id",
                    "element",
                    "proposed_change",
                    "reference",
                    "reason",
                    "source_id",
                    "analysis_status",
                    "visual_observations",
                    "frames",
                    "related_segments",
                }
            }
            clean_creatives.append(item)

        comps = []
        for comp in comparisons:
            item = dict(comp)
            if "estimated_cost_usd" in item:
                available = float(unallocated or 0)
                item["available_for_test_usd"] = json_num(available)
                item["fits_budget"] = available + 1e-9 >= float(item["estimated_cost_usd"])
                item.pop("_budget_usd", None)
                item.pop("per_arm_usd", None)
            comps.append(item)

        evidence_refs = list(evidence.get("evidence_refs") or [])
        for rec in creatives:
            if rec.get("source_id"):
                evidence_refs.append(
                    {
                        "source_id": rec["source_id"],
                        "detail": (
                            f"Visual analysis {rec.get('analysis_status')}: "
                            + json.dumps(rec.get("visual_observations") or rec.get("proposed_change"), ensure_ascii=False)
                        ) if rec.get("analysis_status") else (
                            rec.get("reason") or rec.get("proposed_change") or "Creative evidence used in the recommendation."
                        ),
                    }
                )
        evidence_refs = _dedupe(evidence_refs)

        rationale = self._rationale(
            request, ranked, allocations, unallocated, creative, comps, validated
        )
        llm = self._maybe_llm(
            request, ranked, allocations, unallocated, clean_creatives, comps, rationale
        )
        if llm:
            if llm.get("rationale"):
                rationale = str(llm["rationale"]).strip()

        if self.tracer:
            self.tracer.step(
                "decision_engine",
                "decide",
                {
                    "n_alloc": len(allocations),
                    "unallocated": unallocated,
                    "llm": bool(llm),
                },
            )

        return {
            "case_id": request["case_id"],
            "allocations": allocations,
            "unallocated_budget_usd": unallocated,
            "decision_metrics": metrics_json,
            "creative_recommendations": clean_creatives,
            "comparisons": comps,
            "evidence_refs": evidence_refs,
            "rationale": rationale,
            "ranked": ranked,
            "validation_issues": validated.get("issues") or [],
        }

    def _score(self, pair: dict[str, Any], objective: str) -> tuple:
        # Lower tuple sorts first.
        if not pair.get("fundable"):
            return (1, 0.0, pair["ad_id"], pair["scope_id"])
        if objective == "cost_per_outcome":
            value = pair.get("primary_value")
            if value is None:
                return (1, 0.0, pair["ad_id"], pair["scope_id"])
            return (0, float(value), pair["ad_id"], pair["scope_id"])
        if objective == "max_confirmed_outcomes":
            value = pair.get("qualifying_outcomes") or 0
            return (0, -float(value), pair["ad_id"], pair["scope_id"])
        if objective == "net_value":
            value = pair.get("primary_value")
            if value is None:
                return (1, 0.0, pair["ad_id"], pair["scope_id"])
            return (0, -float(value), pair["ad_id"], pair["scope_id"])
        value = pair.get("primary_value") or 0
        return (0, float(value), pair["ad_id"], pair["scope_id"])

    def _model_rank(self, request: dict[str, Any], ranked: list[dict[str, Any]]):
        candidates = [p for p in ranked if p.get("fundable")]
        if not self.model or not self.model.enabled or len(candidates) < 2:
            return None
        payload = {
            "request": {k: request.get(k) for k in ("question", "objective", "success_event", "secondary_metric", "secondary_operator", "secondary_limit_pct", "budget_usd", "as_of")},
            "candidates": [{
                "ad_id": p["ad_id"], "scope_id": p["scope_id"],
                "region": (p.get("scope") or {}).get("region"),
                "spend_usd": p.get("spend_usd"), "confirmed_outcomes": p.get("qualifying_outcomes"),
                "primary_metric": p.get("primary_name"), "primary_value": p.get("primary_value"),
                "secondary_metric": request.get("secondary_metric"), "secondary_value_pct": p.get("secondary_value"),
                "scope_cap_usd": p.get("scope_max_spend"), "ad_cap_usd": p.get("ad_max_spend"),
                "copy": ((p.get("ad") or {}).get("ad_copy") or "")[:160],
            } for p in candidates],
        }
        answer = self.model.complete_json(
            "You are advising a campaign budget decision. Compare only the supplied eligible "
            "candidates against the stated primary objective and secondary limit. Consider "
            "sample size and measurement uncertainty; do not treat clicks as qualifying outcomes. "
            "Return JSON with ranked_pairs as an ordered array of objects containing only ad_id "
            "and scope_id, plus a short reasoning string. Rank all candidates exactly once. "
            "Do not propose amounts or invent evidence.",
            json.dumps(payload, ensure_ascii=False)[:18000],
        )
        if not answer or not isinstance(answer.get("ranked_pairs"), list):
            return None
        allowed = {(p["ad_id"], p["scope_id"]) for p in candidates}
        proposed = []
        for item in answer["ranked_pairs"]:
            if not isinstance(item, dict):
                return None
            key = (item.get("ad_id"), item.get("scope_id"))
            if key not in allowed or key in proposed:
                return None
            proposed.append(key)
        if set(proposed) != allowed:
            return None
        if self.tracer:
            self.tracer.step("decision_engine", "model_rank", {
                "ranked_pairs": [{"ad_id": a, "scope_id": s} for a, s in proposed],
                "reasoning": str(answer.get("reasoning") or "")[:500],
            })
        return proposed

    def _metric_pairs(self, pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # One row per ad/scope using the latest delivery already selected in retrieval.
        latest: dict[tuple, dict[str, Any]] = {}
        for pair in pairs:
            key = (pair["ad_id"], pair["scope_id"])
            prev = latest.get(key)
            if prev is None:
                latest[key] = pair
                continue
            prev_date = str(prev["delivery"].get("delivery_date") or "")
            new_date = str(pair["delivery"].get("delivery_date") or "")
            if new_date >= prev_date:
                latest[key] = pair
        rows = list(latest.values())
        rows.sort(key=lambda p: (p["scope_id"], p["ad_id"]))
        return rows

    def _metric_row(self, pair: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
        operator = (request.get("secondary_operator") or "<=").strip()
        limit = as_float(request.get("secondary_limit_pct"))
        primary = {
            "name": pair.get("primary_name") or "cost_per_outcome",
            "value": pair.get("primary_value"),
            "unit": pair.get("primary_unit") or "USD",
            "status": pair.get("primary_status") or "unavailable",
        }
        if request.get("objective") == "max_confirmed_outcomes":
            primary = {
                "name": "max_confirmed_outcomes",
                "value": pair.get("qualifying_outcomes"),
                "unit": "count",
                "status": pair.get("outcome_status") or "unavailable",
            }
        elif request.get("objective") == "cost_per_outcome":
            primary = {
                "name": "cost_per_outcome",
                "value": pair.get("primary_value")
                if pair.get("primary_name") == "cost_per_outcome"
                else None,
                "unit": "USD",
                "status": pair.get("primary_status") or "unavailable",
            }
            if pair.get("outcome_status") == "confirmed" and pair.get("qualifying_outcomes"):
                spend = pair.get("spend_usd")
                primary["value"] = round(spend / pair["qualifying_outcomes"], 2) if spend is not None else None
                primary["status"] = "confirmed"
            elif pair.get("outcome_status") == "pending":
                primary["value"] = None
                primary["status"] = "pending"
        secondary = {
            "name": request.get("secondary_metric"),
            "value": pair.get("secondary_value"),
            "unit": "percent",
            "status": pair.get("secondary_status") or "unavailable",
            "operator": operator,
            "limit": json_num(limit),
            "meets_limit": pair.get("meets_limit"),
        }
        row = {
            "ad_variant_id": pair["ad_id"],
            "scope": {"scope_id": pair["scope_id"]},
            "spend_usd": pair.get("spend_usd"),
            "qualifying_outcomes": pair.get("qualifying_outcomes"),
            "primary": primary,
            "secondary": secondary,
        }
        return row

    def _rationale(
        self,
        request: dict[str, Any],
        ranked: list[dict[str, Any]],
        allocations: list[dict[str, Any]],
        unallocated,
        creative: dict[str, Any],
        comps: list[dict[str, Any]],
        validated: dict[str, Any],
    ) -> str:
        bits = []
        funded = {(a["ad_variant_id"], a["scope"]["scope_id"]): a for a in allocations}
        if not allocations:
            bits.append("Hold the spend.")
        else:
            names = []
            for (ad_id, scope_id), alloc in funded.items():
                pair = next(
                    (p for p in ranked if p["ad_id"] == ad_id and p["scope_id"] == scope_id),
                    None,
                )
                region = (pair.get("scope") or {}).get("region") if pair else scope_id
                names.append(f"{ad_id} in {region} at ${alloc['allocation_usd']}")
            bits.append("Fund " + "; ".join(names) + ".")

        for (ad_id, scope_id), alloc in funded.items():
            pair = next(
                (p for p in ranked if p["ad_id"] == ad_id and p["scope_id"] == scope_id), None
            )
            if not pair:
                continue
            if request.get("objective") == "cost_per_outcome" and pair.get("primary_value") is not None:
                bits.append(
                    f"{ad_id} costs ${pair['primary_value']} per {request.get('success_event')} "
                    f"with {pair.get('secondary_metric', request.get('secondary_metric'))} "
                    f"at {pair.get('secondary_value')}% versus a {request.get('secondary_limit_pct')}% limit."
                )
            elif request.get("objective") == "max_confirmed_outcomes":
                bits.append(
                    f"{ad_id} delivered {pair.get('qualifying_outcomes')} confirmed outcomes "
                    f"and passed the {request.get('secondary_metric')} check at {pair.get('secondary_value')}%."
                )
            elif request.get("objective") == "net_value" and pair.get("primary_value") is not None:
                bits.append(
                    f"{ad_id} produced ${pair['primary_value']} net per ad dollar on retained outcomes."
                )

        blocked = [p for p in ranked if not p.get("fundable") and p.get("ad_source") != "peer"]
        pending = [p for p in blocked if p.get("block_reason") == "secondary_pending"]
        failed = [p for p in blocked if p.get("block_reason") == "secondary_fail"]
        ineligible = [p for p in blocked if p.get("block_reason") == "ineligible_scope"]
        caps = [p for p in blocked if p.get("block_reason") in {"scope_cap", "ad_cap"}]
        if failed:
            f = failed[0]
            bits.append(
                f"{f['ad_id']} in {(f.get('scope') or {}).get('region')} is cheaper or larger on the "
                f"headline count but misses the {request.get('secondary_metric')} limit at "
                f"{f.get('secondary_value')}%."
            )
        if pending:
            p = pending[0]
            settles = None
            if p.get("secondary_report"):
                settles = p["secondary_report"].get("settles_on")
            bits.append(
                f"{p['ad_id']} remains unbooked because {request.get('secondary_metric')} is pending"
                + (f" until {settles}" if settles else "")
                + "."
            )
        if ineligible:
            p = ineligible[0]
            bits.append(
                f"{p['ad_id']} in {(p.get('scope') or {}).get('region')} is out of scope for this buy."
            )
        if caps:
            p = caps[0]
            bits.append(
                f"{p['ad_id']} in {(p.get('scope') or {}).get('region')} has no remaining spend room."
            )

        if unallocated not in (0, 0.0, None):
            bits.append(
                f"${unallocated} stays unallocated because no additional eligible placement "
                f"clears the primary objective and secondary limit at cutoff."
            )

        for pair in ranked:
            if pair.get("fundable") and pair.get("secondary_numerator") is not None:
                stressed = stress_rate(
                    pair.get("secondary_numerator"), pair.get("secondary_denominator"), 1
                )
                if stressed is not None and "stress" in (request.get("question") or "").lower():
                    bits.append(
                        f"If one more event hit the {pair['ad_id']} cohort, "
                        f"{request.get('secondary_metric')} would be {stressed}%."
                    )
                    break

        if creative.get("recommendations"):
            rec = creative["recommendations"][0]
            bits.append(rec.get("proposed_change") or "A creative test is attached.")
        for comp in comps:
            if comp.get("status") == "proposed" and comp.get("fits_budget") is False:
                bits.append(
                    "Defer the proposed test; its arms cost more than the balance after rollout."
                )
            if comp.get("status") == "analyzed" and comp.get("finding"):
                bits.append(comp["finding"])

        text = " ".join(bits)
        if len(text) > 900:
            text = text[:897].rsplit(" ", 1)[0] + "."
        return text

    def _maybe_llm(
        self,
        request: dict[str, Any],
        ranked: list[dict[str, Any]],
        allocations: list[dict[str, Any]],
        unallocated,
        creatives,
        comps,
        rationale: str,
    ) -> dict[str, Any] | None:
        if not self.model or not self.model.enabled:
            return None
        compact_pairs = []
        for p in ranked:
            compact_pairs.append(
                {
                    "ad_id": p["ad_id"],
                    "scope_id": p["scope_id"],
                    "region": (p.get("scope") or {}).get("region"),
                    "eligible": p.get("eligible_scope"),
                    "fundable": p.get("fundable"),
                    "block": p.get("block_reason"),
                    "spend": p.get("spend_usd"),
                    "outcomes": p.get("qualifying_outcomes"),
                    "primary": p.get("primary_value"),
                    "secondary": p.get("secondary_value"),
                    "meets_limit": p.get("meets_limit"),
                    "copy": ((p.get("ad") or {}).get("ad_copy") or "")[:180],
                    "cta": (p.get("ad") or {}).get("cta"),
                    "media": (p.get("ad") or {}).get("media_path"),
                    "source": p.get("ad_source"),
                }
            )
        payload = {
            "question": request.get("question"),
            "objective": request.get("objective"),
            "success_event": request.get("success_event"),
            "secondary_metric": request.get("secondary_metric"),
            "secondary_operator": request.get("secondary_operator"),
            "secondary_limit_pct": request.get("secondary_limit_pct"),
            "budget_usd": request.get("budget_usd"),
            "as_of": request.get("as_of"),
            "allocations": allocations,
            "unallocated_budget_usd": unallocated,
            "pairs": compact_pairs,
            "draft_rationale": rationale,
            "draft_creatives": creatives,
            "draft_comparisons": comps,
        }
        system = (
            "You are a marketing decision editor. Do not change allocations or numbers. "
            "Rewrite the rationale in 3-6 factual sentences using only supplied evidence. "
            "You may refine creative recommendation wording and proposed test arms. "
            "Never invent reports, timestamps, or metrics. Return JSON with keys "
            "rationale, creative_recommendations, comparisons."
        )
        return self.model.complete_json(system, json.dumps(payload, ensure_ascii=False)[:20000])


def _dedupe(refs: list[dict[str, str]]) -> list[dict[str, str]]:
    seen = set()
    out = []
    for ref in refs:
        key = (ref.get("source_id"), ref.get("detail"))
        if key in seen:
            continue
        seen.add(key)
        out.append(ref)
    return out
