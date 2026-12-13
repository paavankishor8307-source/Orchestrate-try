"""Retrieve case-scoped briefs, ads, deliveries, outcomes, and tests."""

from __future__ import annotations

from typing import Any

from metrics import as_float, as_int, cost_per_outcome, meets_limit, net_per_spend_dollar, rate_percent


class EvidenceRetriever:
    def __init__(self, data, tracer=None):
        self.data = data
        self.tracer = tracer

    def retrieve(self, request: dict[str, Any]) -> dict[str, Any]:
        case_id = request["case_id"]
        as_of = request["as_of"]
        campaign_id = request["campaign_id"]
        success_event = request["success_event"]
        secondary_metric = request["secondary_metric"]
        operator = (request.get("secondary_operator") or "<=").strip()
        limit = as_float(request.get("secondary_limit_pct"))
        unit_value = as_float(request.get("outcome_value_usd"))
        incentive = as_float(request.get("incentive_cost_usd"))
        objective = request.get("objective") or "cost_per_outcome"

        brief = self.data.briefs.get(campaign_id)
        scopes = list(self.data.scopes_by_case.get(case_id, []))
        pairs: list[dict[str, Any]] = []
        delivery_ids: set[str] = set()
        evidence_refs: list[dict[str, str]] = []

        evidence_refs.append(
            {
                "source_id": case_id,
                "detail": (
                    f"{objective} for {success_event}. Budget ${request.get('budget_usd')} "
                    f"and {secondary_metric} {operator} {request.get('secondary_limit_pct')} "
                    f"as of {as_of}."
                ),
            }
        )
        if brief:
            evidence_refs.append(
                {
                    "source_id": brief["filename"],
                    "detail": f"Campaign brief for {campaign_id}.",
                }
            )

        for scope in scopes:
            scope_id = scope["scope_id"]
            eligible = scope.get("eligible") == 1
            max_spend = as_float(scope.get("max_spend_usd"))
            evidence_refs.append(
                {
                    "source_id": scope_id,
                    "detail": (
                        f"{scope.get('region') or scope.get('country')} "
                        f"{'eligible' if eligible else 'ineligible'} placement. "
                        f"Spend cap {None if max_spend is None else f'${max_spend}'}."
                    ),
                }
            )
            for delivery in self.data.deliveries_for_scope(scope_id, as_of):
                delivery_ids.add(delivery["delivery_id"])
                ad = self.data.ads.get(delivery["ad_id"]) or {}
                outcome_row = self.data.outcome_for(delivery["delivery_id"], success_event, as_of)
                secondary_row = self.data.secondary_for(
                    delivery["delivery_id"], secondary_metric, as_of
                )
                funnels = self.data.funnel_for(delivery["delivery_id"], as_of)
                limit_row = self.data.ad_limit_for(scope_id, delivery["ad_id"], as_of)
                segments = self.data.segments_for(delivery["delivery_id"], as_of)

                outcomes = None if outcome_row is None else as_int(outcome_row.get("count"))
                outcome_status = "unavailable"
                if outcome_row is None:
                    outcome_status = "unavailable"
                elif outcomes is None:
                    outcome_status = "pending"
                else:
                    outcome_status = "confirmed"

                spend = as_float(delivery.get("spend_usd"))
                primary_value, primary_status = cost_per_outcome(spend, outcomes)
                if objective == "max_confirmed_outcomes":
                    primary_value = outcomes
                    primary_status = outcome_status
                    primary_unit = "count"
                    primary_name = "max_confirmed_outcomes"
                elif objective == "net_value":
                    primary_value = net_per_spend_dollar(outcomes, unit_value, spend, incentive)
                    primary_status = (
                        "confirmed" if primary_value is not None else outcome_status
                    )
                    primary_unit = "USD_per_USD"
                    primary_name = "net_value_per_spend_dollar"
                else:
                    primary_unit = "USD"
                    primary_name = "cost_per_outcome"
                    if outcome_status == "pending":
                        primary_status = "pending"

                sec_value = None
                sec_status = "unavailable"
                sec_num = None
                sec_den = None
                if secondary_row:
                    sec_num = as_int(secondary_row.get("numerator"))
                    sec_den = as_int(secondary_row.get("denominator"))
                    sec_value, sec_status = rate_percent(sec_num, sec_den)
                    if secondary_row.get("numerator") is None:
                        sec_status = "pending"
                        sec_value = None

                meets = meets_limit(sec_value, operator, limit) if sec_status == "confirmed" else None

                pair = {
                    "ad_id": delivery["ad_id"],
                    "ad_variant_id": delivery["ad_id"],
                    "scope_id": scope_id,
                    "scope": scope,
                    "delivery": delivery,
                    "ad": ad,
                    "ad_source": ad.get("ad_source") or "campaign",
                    "brand": ad.get("brand"),
                    "eligible_scope": eligible,
                    "scope_max_spend": max_spend,
                    "ad_limit": limit_row,
                    "ad_max_spend": None if not limit_row else as_float(limit_row.get("max_spend_usd")),
                    "spend_usd": spend,
                    "impressions": as_int(delivery.get("impressions")),
                    "clicks": as_int(delivery.get("clicks")),
                    "qualifying_outcomes": outcomes,
                    "outcome_status": outcome_status,
                    "outcome_report": outcome_row,
                    "funnels": funnels,
                    "secondary_report": secondary_row,
                    "secondary_value": sec_value,
                    "secondary_status": sec_status,
                    "secondary_numerator": sec_num,
                    "secondary_denominator": sec_den,
                    "meets_limit": meets,
                    "primary_name": primary_name,
                    "primary_value": primary_value,
                    "primary_status": primary_status,
                    "primary_unit": primary_unit,
                    "segments": segments,
                    "unit_value": unit_value,
                    "incentive_cost": incentive,
                }
                pairs.append(pair)

                if outcome_row:
                    detail = (
                        f"{scope.get('region')} qualifying outcome report for {delivery['ad_id']}"
                    )
                    if outcomes is None:
                        detail = (
                            f"{detail}. Count pending"
                            + (
                                f", expected {outcome_row.get('settles_on')}"
                                if outcome_row.get("settles_on")
                                else ""
                            )
                            + "."
                        )
                    evidence_refs.append({"source_id": outcome_row["report_id"], "detail": detail})
                if secondary_row:
                    if sec_status == "pending":
                        detail = (
                            f"{secondary_metric} is pending"
                            + (
                                f". Expected {secondary_row.get('settles_on')}"
                                if secondary_row.get("settles_on")
                                else ""
                            )
                            + "."
                        )
                    elif sec_num is not None and sec_den is not None:
                        detail = (
                            f"{secondary_metric.replace('_', ' ').capitalize()} was "
                            f"{sec_num} of {sec_den} over {secondary_row.get('window_days')} days."
                        )
                    else:
                        detail = f"{secondary_metric} report for {delivery['ad_id']}."
                    evidence_refs.append({"source_id": secondary_row["report_id"], "detail": detail})
                if limit_row:
                    evidence_refs.append(
                        {
                            "source_id": limit_row["limit_id"],
                            "detail": limit_row.get("reason")
                            or f"Ad spend cap ${limit_row.get('max_spend_usd')} for {delivery['ad_id']}.",
                        }
                    )
                d = delivery
                evidence_refs.append(
                    {
                        "source_id": d["delivery_id"],
                        "detail": (
                            f"{d['ad_id']} ran in {scope.get('region')} on {d.get('delivery_date')}. "
                            f"${d.get('spend_usd')} spent, {d.get('impressions')} impressions, "
                            f"{d.get('clicks')} clicks."
                        ),
                    }
                )

        comparisons = self.data.comparisons_for_deliveries(delivery_ids, as_of)
        for cid in comparisons:
            evidence_refs.append(
                {"source_id": cid, "detail": "Completed comparison whose arms fall in this case."}
            )

        if self.tracer:
            self.tracer.step(
                "evidence_retriever",
                "retrieve",
                {
                    "n_scopes": len(scopes),
                    "n_pairs": len(pairs),
                    "n_comparisons": len(comparisons),
                },
            )

        return {
            "request": request,
            "brief": brief,
            "scopes": scopes,
            "pairs": pairs,
            "comparison_ids": comparisons,
            "delivery_ids": sorted(delivery_ids),
            "evidence_refs": _dedupe_refs(evidence_refs),
        }


def _dedupe_refs(refs: list[dict[str, str]]) -> list[dict[str, str]]:
    seen = set()
    out = []
    for ref in refs:
        key = (ref.get("source_id"), ref.get("detail"))
        if key in seen:
            continue
        seen.add(key)
        out.append(ref)
    return out
