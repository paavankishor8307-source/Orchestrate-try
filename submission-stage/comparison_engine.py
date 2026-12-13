"""Analyze completed experiments and propose evidence-linked follow-up tests."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from metrics import as_float, json_num


class ComparisonEngine:
    def __init__(self, data, model_client=None, tracer=None):
        self.data = data
        self.model = model_client
        self.tracer = tracer

    def compare(self, evidence: dict[str, Any], creative: dict[str, Any]) -> list[dict[str, Any]]:
        request = evidence["request"]
        results = []
        for comparison_id in evidence.get("comparison_ids") or []:
            item = self._analyzed(comparison_id, evidence, request["as_of"])
            if item:
                results.append(item)
        if creative.get("flags", {}).get("wants_test"):
            proposed = self._proposed(evidence, creative)
            if proposed:
                results.append(proposed)
        if self.tracer:
            self.tracer.step("comparison_engine", "compare", {
                "n": len(results), "analyzed": sum(x.get("status") == "analyzed" for x in results),
                "proposed": sum(x.get("status") == "proposed" for x in results),
            })
        return results

    def _analyzed(self, comparison_id: str, evidence: dict[str, Any], as_of: str) -> dict[str, Any] | None:
        rows = [r for r in self.data.ab_by_comparison.get(comparison_id, [])
                if self.data.visible(r.get("reported_on"), as_of)]
        by_arm: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_arm.setdefault(row["arm_id"], []).append(row)
        if len(by_arm) < 2:
            return None
        pair_by_delivery = {p["delivery"]["delivery_id"]: p for p in evidence.get("pairs", [])}
        arm_results = []
        for arm_id, arm_rows in sorted(by_arm.items()):
            delivery_ids = sorted({r["delivery_id"] for r in arm_rows})
            pairs = [pair_by_delivery[d] for d in delivery_ids if d in pair_by_delivery]
            arm_results.append(self._pool_arm(arm_id, arm_rows, delivery_ids, pairs, evidence["request"]))
        if not any(a["matched_delivery_ids"] for a in arm_results):
            return None
        varied = _unique([f"{r['arm_id']}: {r.get('changed_element') or 'change not specified in test record'}" for r in rows])
        held = _unique([str(r.get("held_fixed") or "") for r in rows if r.get("held_fixed")])
        finding = "; ".join(_arm_finding(a) for a in arm_results)
        return {
            "status": "analyzed", "comparison_id": comparison_id,
            "arms": [a["arm_id"] for a in arm_results],
            "arm_results": arm_results,
            "varied": varied, "held_fixed": held,
            "finding": finding,
        }

    def _pool_arm(self, arm_id, rows, delivery_ids, pairs, request):
        pair_by_id = {p["delivery"]["delivery_id"]: p for p in pairs}
        matched = sorted(pair_by_id)
        missing = sorted(set(delivery_ids) - set(matched))
        spends = [as_float(pair_by_id[d].get("spend_usd")) for d in matched]
        spend = sum(v for v in spends if v is not None) if spends and all(v is not None for v in spends) else None
        outcomes = [pair_by_id[d] for d in matched]
        outcome_statuses = [p.get("outcome_status") for p in outcomes]
        count_values = [as_float(p.get("qualifying_outcomes")) for p in outcomes]
        if missing or not outcomes:
            outcome_status, total_outcomes = "unavailable", None
        elif "pending" in outcome_statuses:
            outcome_status, total_outcomes = "pending", None
        elif any(v is None for v in count_values):
            outcome_status, total_outcomes = "unavailable", None
        else:
            outcome_status, total_outcomes = "confirmed", sum(count_values)

        objective = request.get("objective")
        if objective == "cost_per_outcome":
            primary_name, primary_unit = "cost_per_outcome", "USD"
            primary_value = round(spend / total_outcomes, 2) if spend is not None and total_outcomes else None
            primary_status = outcome_status if total_outcomes != 0 else ("unavailable" if outcome_status == "confirmed" else outcome_status)
        elif objective == "max_confirmed_outcomes":
            primary_name, primary_unit = "max_confirmed_outcomes", "count"
            primary_value, primary_status = total_outcomes, outcome_status
        elif objective == "net_value":
            primary_name, primary_unit = "net_value_per_spend_dollar", "USD_per_USD"
            vals = [as_float(p.get("primary_value")) for p in outcomes]
            if outcome_status == "confirmed" and spend not in (None, 0) and all(v is not None for v in vals):
                primary_value = round(sum(v * (as_float(p.get("spend_usd")) or 0) for v, p in zip(vals, outcomes)) / spend, 2)
                primary_status = "confirmed"
            else:
                primary_value, primary_status = None, outcome_status
        else:
            primary_name = "primary_metric"
            primary_unit = outcomes[0].get("primary_unit") if outcomes else None
            primary_value, primary_status = None, "unavailable"

        secondary_reports = [p for p in outcomes]
        sec_statuses = [p.get("secondary_status") for p in secondary_reports]
        numerators = [as_float(p.get("secondary_numerator")) for p in secondary_reports]
        denominators = [as_float(p.get("secondary_denominator")) for p in secondary_reports]
        if missing or not outcomes or any(s == "unavailable" for s in sec_statuses):
            secondary_status, sec_value, sec_num, sec_den = "unavailable", None, None, None
        elif any(s == "pending" for s in sec_statuses) or any(n is None for n in numerators):
            secondary_status, sec_value, sec_num, sec_den = "pending", None, None, None
        elif any(d in (None, 0) for d in denominators):
            secondary_status, sec_value, sec_num, sec_den = "unavailable", None, None, None
        else:
            sec_num, sec_den = sum(numerators), sum(denominators)
            sec_value = round(100 * sec_num / sec_den, 2)
            secondary_status = "confirmed"
        operator = (request.get("secondary_operator") or "<=").strip()
        limit = as_float(request.get("secondary_limit_pct"))
        meets = _meets(sec_value, operator, limit) if secondary_status == "confirmed" else None
        return {
            "arm_id": arm_id,
            "delivery_ids": delivery_ids,
            "matched_delivery_ids": matched,
            "missing_delivery_ids": missing,
            "ad_ids": sorted({p["ad_id"] for p in outcomes}),
            "spend_usd": json_num(spend),
            "qualifying_outcomes": json_num(total_outcomes),
            "outcome_status": outcome_status,
            "primary": {"name": primary_name, "value": json_num(primary_value), "unit": primary_unit, "status": primary_status},
            "secondary": {"name": request.get("secondary_metric"), "value": json_num(sec_value), "unit": "percent", "status": secondary_status, "numerator": json_num(sec_num), "denominator": json_num(sec_den), "operator": operator, "limit": json_num(limit), "meets_limit": meets},
            "reported_on": sorted({r.get("reported_on") for r in rows if r.get("reported_on")}),
        }

    def _proposed(self, evidence: dict[str, Any], creative: dict[str, Any]) -> dict[str, Any] | None:
        request = evidence["request"]
        question = request.get("question") or ""
        recs = [r for r in creative.get("recommendations", []) if not r.get("analysis_status") and r.get("ad_variant_id")]
        rec = recs[0] if recs else None
        candidate = next((p for p in evidence.get("pairs", []) if rec and p.get("ad_id") == rec.get("ad_variant_id") and p.get("eligible_scope")), None)
        if candidate is None:
            candidate = next((p for p in evidence.get("pairs", []) if p.get("eligible_scope") and p.get("meets_limit") is True and p.get("ad_source") != "peer"), None)
        if not candidate:
            return None
        ad = candidate.get("ad") or {}
        scope = candidate.get("scope") or {}
        varied_element = (rec or {}).get("element") or "one approved creative element"
        change = (rec or {}).get("proposed_change") or f"Create a version of {candidate['ad_id']} that changes only {varied_element}."
        arms = [f"Control: current {candidate['ad_id']} in {candidate['scope_id']}", f"Treatment: {change[:180]}"]
        held = [f"audience: {scope.get('audience') or candidate['scope_id']}", f"placement: {scope.get('channel') or scope.get('platform') or candidate['scope_id']}", "all other recorded ad attributes", "equal media spend and dates"]
        if ad.get("cta"):
            held.append(f"CTA: {ad['cta']}")
        varied = [varied_element]
        decision = (
            f"Adopt the treatment only if it improves {request.get('objective')} on "
            f"{request.get('success_event')} and {request.get('secondary_metric')} remains "
            f"{request.get('secondary_operator') or '<='} {request.get('secondary_limit_pct')}% after measurement settles."
        )
        result: dict[str, Any] = {
            "status": "proposed", "comparison_id": None, "arms": arms,
            "varied": varied, "held_fixed": held, "decision_rule": decision,
            "base_ad_id": candidate["ad_id"], "scope_id": candidate["scope_id"],
        }
        cost = _test_cost(question)
        if cost:
            result.update(cost)
        timing = self._test_timing(evidence, candidate)
        if timing is not None:
            result.update(timing)
        return result

    def _test_timing(self, evidence, candidate):
        request = evidence["request"]
        question = request.get("question") or ""
        if not re.search(r"(test|experiment).{0,80}(result|deadline|ready|complete|report)|(result|report).{0,80}(by|before|deadline)", question, re.I):
            return None
        due = request.get("decision_deadline")
        as_of = request.get("as_of")
        available = None
        try:
            available = (date.fromisoformat(due) - date.fromisoformat(as_of)).days
        except (TypeError, ValueError):
            pass
        delivery_match = re.search(r"(\d+)\s*(day|week)s?\s+of\s+delivery", question, re.I)
        report_match = re.search(r"(\d+)\s*(day|week)s?\s+of\s+(?:reporting|measurement|settlement)", question, re.I)
        delivery_days = _days(delivery_match) if delivery_match else None
        report_days = _days(report_match) if report_match else None
        if report_days is None:
            metric = request.get("secondary_metric")
            observed_windows = [as_float(p.get("secondary_report", {}).get("window_days")) for p in evidence.get("pairs", [])
                                if p.get("secondary_report") and p.get("secondary_report", {}).get("metric") == metric]
            observed_windows = [v for v in observed_windows if v is not None]
            if observed_windows:
                report_days = max(observed_windows)
        needed = delivery_days + report_days if delivery_days is not None and report_days is not None else None
        return {
            "deadline_date": due, "days_available": available,
            "delivery_days_estimate": delivery_days,
            "reporting_days_evidence": report_days,
            "required_days": needed,
            "fits_deadline": (available >= needed) if available is not None and needed is not None else None,
            "timing_status": "evidence_based" if needed is not None else "unknown",
            "timing_note": "No test-delivery duration was supplied; deadline feasibility is unknown." if needed is None else "Uses the supplied delivery duration and observed secondary-metric window.",
        }


def _arm_finding(arm: dict[str, Any]) -> str:
    primary = arm["primary"]
    secondary = arm["secondary"]
    return (f"{arm['arm_id']} deliveries {', '.join(arm['delivery_ids'])}: "
            f"spend ${arm['spend_usd']}, outcomes {arm['qualifying_outcomes']} ({arm['outcome_status']}), "
            f"{primary['name']}={primary['value']} {primary['unit']} ({primary['status']}), "
            f"{secondary['name']}={secondary['value']}% ({secondary['status']}; "
            f"{secondary['numerator']}/{secondary['denominator']}, meets_limit={secondary['meets_limit']}).")


def _unique(items):
    return list(dict.fromkeys(x.strip() for x in items if x and x.strip()))


def _meets(value, op, limit):
    if value is None or limit is None:
        return None
    return {"<=": value <= limit, "<": value < limit, ">=": value >= limit, ">": value > limit, "=": value == limit, "==": value == limit}.get(op)


def _test_cost(question: str) -> dict[str, Any] | None:
    match = re.search(r"\$(\d+(?:\.\d+)?)\s+of\s+media\s+(?:for\s+each|per)\s+arm|\$(\d+(?:\.\d+)?)-per-arm", question, re.I)
    if not match:
        return None
    per_arm = float(next(v for v in match.groups() if v is not None))
    fees = [float(v) for v in re.findall(r"\$(\d+(?:\.\d+)?)\s+(?:one[- ]time|setup|settlement|reporting)\s+(?:fee|cost)?", question, re.I)]
    fee_total = sum(fees)
    return {"per_arm_media_usd": json_num(per_arm), "estimated_fees_usd": json_num(fee_total), "estimated_cost_usd": json_num(2 * per_arm + fee_total)}


def _days(match):
    n = int(match.group(1))
    return n * 7 if match.group(2).lower().startswith("week") else n
