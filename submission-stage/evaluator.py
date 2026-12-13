"""Evaluate agent plans: schema, constraints, evidence, and sample agreement."""

from __future__ import annotations

import csv
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from metrics import as_float, net_per_spend_dollar
from output_generator import COLUMNS
from evidence_retriever import EvidenceRetriever


def _load_json(cell: str) -> Any:
    if cell is None or cell == "":
        return []
    return json.loads(cell)


class Evaluator:
    def __init__(self, data, tracer=None):
        self.data = data
        self.tracer = tracer
        self.retriever = EvidenceRetriever(data)

    def evaluate_run(
        self,
        output_path: Path,
        requests: list[dict[str, Any]],
        sample_output_path: Path | None,
        evaluation_dir: Path,
        usage: dict[str, Any] | None = None,
        traces_dir: Path | None = None,
    ) -> dict[str, Any]:
        evaluation_dir.mkdir(parents=True, exist_ok=True)
        with open(output_path, encoding="utf-8", newline="") as handle:
            produced = list(csv.DictReader(handle))
        sample_rows = {}
        if sample_output_path and Path(sample_output_path).exists():
            with open(sample_output_path, encoding="utf-8", newline="") as handle:
                sample_rows = {r["case_id"]: r for r in csv.DictReader(handle)}

        req_by_id = {r["case_id"]: r for r in requests}
        produced_ids = [r.get("case_id") for r in produced]
        missing_ids = sorted(set(req_by_id) - set(produced_ids))
        extra_ids = sorted(set(produced_ids) - set(req_by_id))
        coverage_ok = len(produced) == len(requests) and not missing_ids and not extra_ids
        verdicts = []
        score_sum = 0.0
        for row in produced:
            verdict = self._evaluate_row(row, req_by_id.get(row["case_id"]), sample_rows.get(row["case_id"]))
            verdicts.append(verdict)
            score_sum += verdict["score"]

        header_ok = list(produced[0].keys()) == COLUMNS if produced else False
        counts = Counter(v["pass"] for v in verdicts)
        report = [
            "# Agent evaluation",
            "",
            f"Requests scored: {len(produced)}",
            f"Header matches contract: {header_ok}",
            f"Case ID coverage: {coverage_ok} (missing={len(missing_ids)}, extra={len(extra_ids)})",
            f"Passes: {counts.get(True, 0)}",
            f"Failures: {counts.get(False, 0)}",
            f"Mean score: {round(score_sum / max(len(verdicts), 1), 3)}",
            "",
            "## Checks",
            "- Schema and JSON arrays",
            "- Budget identity (allocations + unallocated = request budget)",
            "- Eligibility, ad/scope caps, peer-ad exclusion",
            "- Secondary limit on funded ads using as_of-visible reports",
            "- Evidence IDs that exist in the local databases",
            "- Creative source links and explicit visual-analysis status",
            "- Completed comparison arm IDs, pooled deliveries, spend and metric counts",
            "- Proposed test structure, budget math, and evidence-based deadline feasibility",
            "- Sample allocation agreement when a worked plan exists",
            "",
        ]
        for v in verdicts:
            report.append(f"## {v['case_id']}")
            report.append(f"- Verdict: {'PASS' if v['pass'] else 'FAIL'} (score {v['score']})")
            report.append(f"- {v['summary']}")
            for issue in v["issues"]:
                report.append(f"- Issue: {issue}")
            for note in v["notes"]:
                report.append(f"- Note: {note}")
            report.append("")

        evaluation_md = evaluation_dir / "evaluation.md"
        evaluation_md.write_text("\n".join(report) + "\n", encoding="utf-8")
        self._write_usage(evaluation_dir / "usage_report.md", usage or {}, n=len(produced))
        if self.tracer:
            self.tracer.step("evaluator", "evaluate_run", {"n": len(produced), "passes": counts.get(True, 0)})
        return {
            "n": len(produced),
            "passes": counts.get(True, 0),
            "failures": counts.get(False, 0),
            "mean_score": round(score_sum / max(len(verdicts), 1), 3),
            "evaluation_md": str(evaluation_md),
            "verdicts": verdicts,
        }

    def _evaluate_row(
        self, row: dict[str, Any], request: dict[str, Any] | None, sample: dict[str, Any] | None
    ) -> dict[str, Any]:
        issues = []
        notes = []
        score = 1.0
        if request is None:
            return {
                "case_id": row.get("case_id"),
                "pass": False,
                "score": 0.0,
                "issues": ["missing_request"],
                "notes": [],
                "summary": "No matching request row.",
            }
        case_id = request["case_id"]
        as_of = request["as_of"]
        try:
            allocs = _load_json(row["allocations_json"])
            metrics = _load_json(row["decision_metrics_json"])
            creatives = _load_json(row["creative_recommendations_json"])
            comps = _load_json(row["comparisons_json"])
            refs = _load_json(row["evidence_refs_json"])
        except json.JSONDecodeError as exc:
            return {
                "case_id": case_id,
                "pass": False,
                "score": 0.0,
                "issues": [f"invalid_json:{exc}"],
                "notes": [],
                "summary": "JSON cells did not parse.",
            }
        for name, payload in [
            ("allocations", allocs),
            ("metrics", metrics),
            ("creatives", creatives),
            ("comparisons", comps),
            ("evidence", refs),
        ]:
            if not isinstance(payload, list):
                issues.append(f"{name}_not_array")
                score -= 0.2

        budget = as_float(request.get("budget_usd")) or 0.0
        spent = 0.0
        for alloc in allocs if isinstance(allocs, list) else []:
            amount = as_float(alloc.get("allocation_usd")) or 0.0
            spent += amount
            ad_id = alloc.get("ad_variant_id")
            scope_id = (alloc.get("scope") or {}).get("scope_id")
            scope = self.data.scopes.get(scope_id)
            ad = self.data.ads.get(ad_id)
            if scope is None:
                issues.append(f"unknown_scope:{scope_id}")
                score -= 0.15
                continue
            if scope.get("case_id") != case_id:
                issues.append(f"scope_wrong_case:{scope_id}")
                score -= 0.2
            if scope.get("eligible") != 1:
                issues.append(f"ineligible_scope_funded:{scope_id}")
                score -= 0.25
            cap = as_float(scope.get("max_spend_usd"))
            if cap is not None and amount - cap > 0.009:
                issues.append(f"scope_cap_exceeded:{scope_id}")
                score -= 0.2
            if ad and ad.get("ad_source") == "peer":
                issues.append(f"peer_ad_funded:{ad_id}")
                score -= 0.25
            limit = self.data.ad_limit_for(scope_id, ad_id, as_of)
            if limit is not None:
                ad_cap = as_float(limit.get("max_spend_usd"))
                if ad_cap is not None and amount - ad_cap > 0.009:
                    issues.append(f"ad_cap_exceeded:{ad_id}:{scope_id}")
                    score -= 0.2

        unalloc = as_float(row.get("unallocated_budget_usd"))
        if unalloc is None:
            issues.append("missing_unallocated")
            score -= 0.1
            unalloc = 0.0
        if abs(spent + unalloc - budget) > 0.05:
            issues.append(f"budget_mismatch spent={spent} unalloc={unalloc} budget={budget}")
            score -= 0.3

        # Secondary guardrail on funded ads using retrieved reports.
        for alloc in allocs if isinstance(allocs, list) else []:
            ad_id = alloc.get("ad_variant_id")
            scope_id = (alloc.get("scope") or {}).get("scope_id")
            deliveries = [
                d
                for d in self.data.deliveries_for_scope(scope_id, as_of)
                if d.get("ad_id") == ad_id
            ]
            if not deliveries:
                notes.append(f"no_visible_delivery_for_funded:{ad_id}:{scope_id}")
                continue
            delivery = sorted(deliveries, key=lambda d: str(d.get("delivery_date") or ""))[-1]
            sec = self.data.secondary_for(delivery["delivery_id"], request["secondary_metric"], as_of)
            if sec is None or sec.get("numerator") is None:
                issues.append(f"funded_without_confirmed_secondary:{ad_id}")
                score -= 0.2
                continue
            den = sec.get("denominator") or 0
            if den:
                rate = 100.0 * float(sec["numerator"]) / float(den)
                op = (request.get("secondary_operator") or "<=").strip()
                limit = as_float(request.get("secondary_limit_pct"))
                op_funcs = {
                    "<=": lambda a, b: a <= b, "<": lambda a, b: a < b,
                    ">=": lambda a, b: a >= b, ">": lambda a, b: a > b,
                    "=": lambda a, b: abs(a - b) < 1e-9,
                    "==": lambda a, b: abs(a - b) < 1e-9,
                }
                ok = op_funcs[op](rate, limit) if limit is not None and op in op_funcs else False
                if limit is not None and not ok:
                    issues.append(f"funded_breaks_secondary:{ad_id}:{rate}")
                    score -= 0.3

        # Check metric values for funded pairs against their latest cutoff-visible
        # reports, and ensure the delivery evidence used for the decision is cited.
        metric_index = {
            (m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")): m
            for m in metrics if isinstance(m, dict)
        } if isinstance(metrics, list) else {}
        cited_ids = {r.get("source_id") for r in refs if isinstance(r, dict)} if isinstance(refs, list) else set()
        for alloc in allocs if isinstance(allocs, list) else []:
            ad_id = alloc.get("ad_variant_id")
            scope_id = (alloc.get("scope") or {}).get("scope_id")
            metric = metric_index.get((ad_id, scope_id))
            if metric is None:
                issues.append(f"funded_pair_missing_metrics:{ad_id}:{scope_id}")
                score -= 0.15
                continue
            visible = [d for d in self.data.deliveries_for_scope(scope_id, as_of) if d.get("ad_id") == ad_id]
            visible.sort(key=lambda d: str(d.get("delivery_date") or ""))
            if not visible:
                continue
            delivery = visible[-1]
            if delivery.get("delivery_id") not in cited_ids:
                issues.append(f"funded_delivery_uncited:{delivery.get('delivery_id')}")
                score -= 0.05
            outcome = self.data.outcome_for(delivery["delivery_id"], request.get("success_event"), as_of)
            primary = metric.get("primary") or {}
            objective = request.get("objective")
            if outcome is None or outcome.get("count") is None:
                issues.append(f"funded_without_confirmed_primary:{ad_id}:{scope_id}")
                score -= 0.25
            elif objective == "cost_per_outcome":
                count = as_float(outcome.get("count"))
                spend_value = as_float(delivery.get("spend_usd"))
                expected = spend_value / count if count else None
                actual = as_float(primary.get("value"))
                if expected is not None and (actual is None or abs(actual - round(expected, 2)) > 0.02):
                    issues.append(f"primary_metric_mismatch:{ad_id}:{scope_id}")
                    score -= 0.15
            elif objective == "max_confirmed_outcomes":
                count = as_float(outcome.get("count"))
                actual = as_float(primary.get("value"))
                if actual is None or count is None or abs(actual - count) > 0.02:
                    issues.append(f"primary_metric_mismatch:{ad_id}:{scope_id}")
                    score -= 0.15
            elif objective == "net_value":
                expected = net_per_spend_dollar(
                    outcome.get("count"), request.get("outcome_value_usd"),
                    delivery.get("spend_usd"), request.get("incentive_cost_usd"),
                )
                actual = as_float(primary.get("value"))
                if expected is not None and (actual is None or abs(actual - expected) > 0.02):
                    issues.append(f"primary_metric_mismatch:{ad_id}:{scope_id}")
                    score -= 0.15
            secondary = self.data.secondary_for(delivery["delivery_id"], request.get("secondary_metric"), as_of)
            sec_metric = metric.get("secondary") or {}
            if secondary and secondary.get("numerator") is not None and secondary.get("denominator"):
                expected_rate = 100 * float(secondary["numerator"]) / float(secondary["denominator"])
                actual_rate = as_float(sec_metric.get("value"))
                if actual_rate is None or abs(actual_rate - round(expected_rate, 2)) > 0.02:
                    issues.append(f"secondary_metric_mismatch:{ad_id}:{scope_id}")
                    score -= 0.15

        known_ids = self._known_ids()
        if isinstance(refs, list):
            bad = [r.get("source_id") for r in refs if r.get("source_id") not in known_ids]
            # briefs filenames and case_id are allowed extras
            bad = [
                sid
                for sid in bad
                if sid
                and sid not in {request["case_id"]}
                and not str(sid).endswith(".md")
            ]
            if bad:
                notes.append(f"unrecognized_evidence_ids:{bad[:8]}")
                score -= 0.05 * min(len(bad), 4)

        creative_penalty, creative_issues, creative_notes = self._audit_creatives(
            creatives if isinstance(creatives, list) else [], request
        )
        score -= creative_penalty
        issues.extend(creative_issues)
        notes.extend(creative_notes)

        comparison_penalty, comparison_issues, comparison_notes = self._audit_comparisons(
            comps if isinstance(comps, list) else [], request, unalloc
        )
        score -= comparison_penalty
        issues.extend(comparison_issues)
        notes.extend(comparison_notes)

        sample_match = None
        if sample:
            try:
                sample_allocs = _load_json(sample["allocations_json"])
            except json.JSONDecodeError:
                sample_allocs = []
            got = sorted(
                [
                    (
                        a.get("ad_variant_id"),
                        (a.get("scope") or {}).get("scope_id"),
                        as_float(a.get("allocation_usd")),
                    )
                    for a in allocs
                ]
            )
            exp = sorted(
                [
                    (
                        a.get("ad_variant_id"),
                        (a.get("scope") or {}).get("scope_id"),
                        as_float(a.get("allocation_usd")),
                    )
                    for a in sample_allocs
                ]
            )
            sample_match = got == exp
            if not sample_match:
                issues.append(f"sample_allocation_mismatch expected={exp} got={got}")
                score -= 0.35
            else:
                notes.append("sample allocations match the worked plan")
            if abs((as_float(row.get("unallocated_budget_usd")) or 0) - (as_float(sample.get("unallocated_budget_usd")) or 0)) > 0.05:
                issues.append("sample_unallocated_mismatch")
                score -= 0.1

        if not row.get("rationale"):
            issues.append("empty_rationale")
            score -= 0.1

        score = max(0.0, min(1.0, round(score, 3)))
        hard_fail_tokens = (
            "budget_mismatch", "funded_breaks_secondary", "creative_visual_status_missing",
            "funded_without_confirmed_primary", "primary_metric_mismatch",
            "comparison_arm_pool_mismatch", "comparison_secondary_mismatch",
            "comparison_outcome_pool_mismatch", "comparison_primary_mismatch",
            "experiment_cost_mismatch", "unsupported_deadline_claim",
        )
        passed = score >= 0.7 and not any(any(token in i for token in hard_fail_tokens) for i in issues)
        summary = (
            f"spent={spent} unallocated={unalloc} n_alloc={len(allocs) if isinstance(allocs, list) else 0} "
            f"n_metrics={len(metrics) if isinstance(metrics, list) else 0} "
            f"n_creatives={len(creatives) if isinstance(creatives, list) else 0} "
            f"n_comparisons={len(comps) if isinstance(comps, list) else 0} "
            f"n_evidence={len(refs) if isinstance(refs, list) else 0}"
        )
        if sample_match is not None:
            summary += f" sample_match={sample_match}"
        return {
            "case_id": case_id,
            "pass": passed,
            "score": score,
            "issues": issues,
            "notes": notes,
            "summary": summary,
        }

    def _audit_creatives(self, creatives: list[dict[str, Any]], request: dict[str, Any]):
        issues: list[str] = []
        notes: list[str] = []
        penalty = 0.0
        evidence = self.retriever.retrieve(request)
        question = request.get("question") or ""
        visual_requested = bool(re.search(
            r"\b(creative|image|visual|photo|render|asset|video|scene|shot|frame|depict|show|opening)\b|"
            r"\b(new creative|make a|create a|draft a creative|a/?b test|experiment|follow-up)\b",
            question, re.I,
        ))
        peer_requested = bool(re.search(r"\b(peer|competitor|benchmark|borrow)\b", question, re.I))
        if visual_requested:
            assets = {}
            for pair in evidence.get("pairs", []):
                if pair.get("ad_source") == "peer" and not peer_requested:
                    continue
                media_value = (pair.get("ad") or {}).get("media_path")
                media_paths = [v.strip() for v in str(media_value or "").replace("\r", "\n").split("\n") if v.strip()]
                for media in media_paths:
                    if media.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".mp4")):
                        assets.setdefault((pair["ad_id"], media), pair)
            records = {(c.get("ad_variant_id"), c.get("reference")): c for c in creatives if c.get("analysis_status")}
            for (ad_id, media), pair in assets.items():
                rec = records.get((ad_id, media))
                if rec is None:
                    issues.append(f"creative_visual_status_missing:{ad_id}")
                    penalty += 0.1
                    continue
                if rec.get("source_id") != ad_id:
                    issues.append(f"creative_visual_source_mismatch:{ad_id}")
                    penalty += 0.05
                path = self.data.media_abspath(media)
                if not path or not path.is_file():
                    issues.append(f"creative_asset_missing:{ad_id}")
                    penalty += 0.05
                if rec.get("analysis_status") == "analyzed":
                    observations = rec.get("visual_observations")
                    if not isinstance(observations, list) or not observations:
                        issues.append(f"creative_visual_claim_without_observations:{ad_id}")
                        penalty += 0.1
                    if not path or not path.is_file():
                        penalty += 0.05
                elif rec.get("analysis_status") == "unavailable":
                    detail = str(rec.get("proposed_change") or "").lower()
                    if "unavailable" not in detail:
                        issues.append(f"creative_unavailable_not_explicit:{ad_id}")
                        penalty += 0.05
                    if rec.get("visual_observations"):
                        issues.append(f"creative_unavailable_has_visual_claim:{ad_id}")
                        penalty += 0.1
                else:
                    issues.append(f"creative_visual_status_invalid:{ad_id}")
                    penalty += 0.05
            if assets and not any("creative_visual_status_missing" in i for i in issues):
                notes.append("Requested visual assets have explicit analysis status and linked source records.")

        known = self._known_ids()
        for rec in creatives:
            source_id = rec.get("source_id")
            if source_id and source_id not in known:
                issues.append(f"creative_source_unrecognized:{source_id}")
                penalty += 0.05
            ad_id = rec.get("ad_variant_id")
            reference = rec.get("reference")
            if ad_id and "copy" in str(rec.get("element") or "").lower() and isinstance(reference, str):
                ad = self.data.ads.get(ad_id) or {}
                copy = ad.get("ad_copy") or ""
                if reference and reference not in copy:
                    issues.append(f"creative_copy_reference_not_in_source:{ad_id}")
                    penalty += 0.1
        if not creatives:
            notes.append("No creative recommendation or visual claim was emitted for this case.")
        return penalty, issues, notes

    def _audit_comparisons(self, comparisons: list[dict[str, Any]], request: dict[str, Any], unallocated):
        issues: list[str] = []
        notes: list[str] = []
        penalty = 0.0
        evidence = self.retriever.retrieve(request)
        pair_by_delivery = {p["delivery"]["delivery_id"]: p for p in evidence.get("pairs", [])}
        as_of = request["as_of"]
        for comp in comparisons:
            if not isinstance(comp, dict):
                issues.append("comparison_not_object")
                penalty += 0.1
                continue
            if comp.get("status") == "analyzed":
                cid = comp.get("comparison_id")
                rows = [r for r in self.data.ab_by_comparison.get(cid, []) if self.data.visible(r.get("reported_on"), as_of)]
                arms: dict[str, set[str]] = {}
                for row in rows:
                    arms.setdefault(row["arm_id"], set()).add(row["delivery_id"])
                if len(arms) < 2 or sorted(comp.get("arms") or []) != sorted(arms):
                    issues.append(f"comparison_arm_ids_mismatch:{cid}")
                    penalty += 0.15
                    continue
                actual_results = {a.get("arm_id"): a for a in comp.get("arm_results", []) if isinstance(a, dict)}
                if set(actual_results) != set(arms):
                    issues.append(f"comparison_arm_pool_mismatch:{cid}")
                    penalty += 0.2
                    continue
                for arm_id, delivery_ids in arms.items():
                    result = actual_results[arm_id]
                    expected_ids = sorted(delivery_ids)
                    matched = sorted(delivery_ids & set(pair_by_delivery))
                    missing = sorted(delivery_ids - set(pair_by_delivery))
                    if result.get("delivery_ids") != expected_ids or result.get("matched_delivery_ids") != matched or result.get("missing_delivery_ids") != missing:
                        issues.append(f"comparison_arm_pool_mismatch:{cid}:{arm_id}")
                        penalty += 0.2
                        continue
                    matched_pairs = [pair_by_delivery[d] for d in matched]
                    expected_spend = sum(as_float(p.get("spend_usd")) or 0 for p in matched_pairs)
                    actual_spend = as_float(result.get("spend_usd"))
                    if actual_spend is None or abs(actual_spend - expected_spend) > 0.02:
                        issues.append(f"comparison_spend_mismatch:{cid}:{arm_id}")
                        penalty += 0.1
                    statuses = [p.get("outcome_status") for p in matched_pairs]
                    counts = [as_float(p.get("qualifying_outcomes")) for p in matched_pairs]
                    if not matched_pairs or missing or "pending" in statuses or any(v is None for v in counts):
                        expected_count = None
                    else:
                        expected_count = sum(counts)
                    actual_count = as_float(result.get("qualifying_outcomes"))
                    if (expected_count is None and actual_count is not None) or (expected_count is not None and (actual_count is None or abs(actual_count - expected_count) > 0.02)):
                        issues.append(f"comparison_outcome_pool_mismatch:{cid}:{arm_id}")
                        penalty += 0.15
                    secondary_reports = matched_pairs
                    sec_num = [as_float(p.get("secondary_numerator")) for p in secondary_reports]
                    sec_den = [as_float(p.get("secondary_denominator")) for p in secondary_reports]
                    sec_status = [p.get("secondary_status") for p in secondary_reports]
                    if missing or not matched_pairs or any(s == "unavailable" for s in sec_status) or any(n is None for n in sec_num) or any(d in (None, 0) for d in sec_den):
                        expected_sec = None
                        expected_status = "pending" if "pending" in sec_status else "unavailable"
                        expected_n = expected_d = None
                    elif "pending" in sec_status:
                        expected_sec, expected_status = None, "pending"
                        expected_n = expected_d = None
                    else:
                        expected_n, expected_d = sum(sec_num), sum(sec_den)
                        expected_sec, expected_status = round(100 * expected_n / expected_d, 2), "confirmed"
                    sec = result.get("secondary") or {}
                    if sec.get("status") != expected_status or (expected_sec is None and sec.get("value") is not None) or (expected_sec is not None and (as_float(sec.get("value")) is None or abs(as_float(sec.get("value")) - expected_sec) > 0.02)):
                        issues.append(f"comparison_secondary_mismatch:{cid}:{arm_id}")
                        penalty += 0.2
                    if expected_n is not None and (as_float(sec.get("numerator")) != expected_n or as_float(sec.get("denominator")) != expected_d):
                        issues.append(f"comparison_secondary_counts_mismatch:{cid}:{arm_id}")
                        penalty += 0.1
                    if expected_count is not None and request.get("objective") == "cost_per_outcome":
                        expected_cost = round(expected_spend / expected_count, 2) if expected_count else None
                        primary = result.get("primary") or {}
                        if expected_cost is not None and (as_float(primary.get("value")) is None or abs(as_float(primary.get("value")) - expected_cost) > 0.02):
                            issues.append(f"comparison_primary_mismatch:{cid}:{arm_id}")
                            penalty += 0.2
                notes.append(f"Completed comparison {cid} checked against its visible arm deliveries and pooled counts.")
            elif comp.get("status") == "proposed":
                if len(comp.get("arms") or []) < 2 or not comp.get("varied") or not comp.get("held_fixed") or not comp.get("decision_rule"):
                    issues.append("proposed_test_design_incomplete")
                    penalty += 0.15
                if comp.get("estimated_cost_usd") is not None:
                    per_arm = as_float(comp.get("per_arm_media_usd"))
                    fees = as_float(comp.get("estimated_fees_usd")) or 0
                    expected = 2 * per_arm + fees if per_arm is not None else None
                    if expected is None or abs(expected - (as_float(comp.get("estimated_cost_usd")) or 0)) > 0.02:
                        issues.append("experiment_cost_mismatch")
                        penalty += 0.2
                    available = as_float(unallocated)
                    if available is not None and comp.get("fits_budget") != (available + 1e-9 >= (as_float(comp.get("estimated_cost_usd")) or 0)):
                        issues.append("experiment_budget_feasibility_mismatch")
                        penalty += 0.15
                deadline_requested = bool(re.search(r"(test|experiment).{0,80}(result|deadline|ready|complete|report)|(result|report).{0,80}(by|before|deadline)", request.get("question") or "", re.I))
                if comp.get("fits_deadline") is not None:
                    if not deadline_requested:
                        issues.append("unsupported_deadline_claim")
                        penalty += 0.15
                    elif comp.get("timing_status") != "evidence_based" or comp.get("required_days") is None:
                        issues.append("unsupported_deadline_claim")
                        penalty += 0.15
                    elif as_float(comp.get("days_available")) is None or bool(comp.get("fits_deadline")) != (as_float(comp.get("days_available")) >= as_float(comp.get("required_days"))):
                        issues.append("unsupported_deadline_claim")
                        penalty += 0.15
                if deadline_requested and "fits_deadline" not in comp:
                    issues.append("test_deadline_feasibility_missing")
                    penalty += 0.1
        return penalty, issues, notes

    def _known_ids(self) -> set[str]:
        ids = set(self.data.ads)
        ids.update(self.data.scopes)
        ids.update(self.data.deliveries)
        ids.update(self.data.ab_by_comparison)
        for rows in self.data.outcomes_by_delivery.values():
            for r in rows:
                ids.add(r["report_id"])
        for rows in self.data.secondaries_by_delivery.values():
            for r in rows:
                ids.add(r["report_id"])
        for r in self.data.limits:
            ids.add(r["limit_id"])
        for rows in self.data.segments_by_delivery.values():
            for r in rows:
                ids.add(r["segment_report_id"])
        ids.update(self.data.briefs)
        return ids

    def _write_usage(self, path: Path, usage: dict[str, Any], n: int) -> None:
        stats = usage.get("stats") or {}
        lines = [
            "# Token usage and cost",
            "",
            f"Requests in the run: {usage.get('n_requests', n)}",
            f"Provider: {usage.get('provider') or 'none (deterministic fallback)'}",
            f"LLM enabled: {usage.get('enabled', False)}",
            "",
            "## Totals",
            f"- Model calls: {stats.get('calls', 0)}",
            f"- Prompt tokens: {stats.get('prompt_tokens', 0)}",
            f"- Completion tokens: {stats.get('completion_tokens', 0)}",
            f"- Total tokens: {stats.get('total_tokens', 0)}",
            f"- Average tokens per request: {usage.get('avg_tokens_per_request', 0)}",
            f"- Estimated total cost (USD): {usage.get('estimated_total_cost_usd', 0)}",
            f"- Estimated cost per request (USD): {usage.get('estimated_cost_per_request_usd', 0)}",
            f"- Call errors: {stats.get('errors', 0)}",
            f"- Fallbacks: {stats.get('fallbacks', 0)}",
            "",
            "## Per model",
        ]
        per_model = usage.get("per_model") or {}
        if not per_model:
            lines.append("No model calls were made in this run.")
        else:
            for model, bucket in per_model.items():
                lines.append(
                    f"- {model}: calls={bucket.get('calls', 0)}, "
                    f"prompt={bucket.get('prompt_tokens', 0)}, "
                    f"completion={bucket.get('completion_tokens', 0)}, "
                    f"total={bucket.get('total_tokens', 0)}"
                )
        lines += [
            "",
            "## Notes",
            "- Costs are estimates from public list prices and may differ from billed amounts.",
            "- Credentials are read from environment variables and are not stored in this report.",
            "",
        ]
        path.write_text("\n".join(lines), encoding="utf-8")
