"""Marketing Campaign Decision Agent entry point."""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from comparison_engine import ComparisonEngine
from creative_analyzer import CreativeAnalyzer
from data_loader import DATASET, REPO_ROOT, DataLoader
from decision_engine import DecisionEngine
from evaluator import Evaluator
from evidence_retriever import EvidenceRetriever
from model_client import ModelClient
from output_generator import OutputGenerator
from trace_logger import TraceLogger


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Marketing campaign decision agent")
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Run sample_marketing_requests.csv instead of the scored file.",
    )
    parser.add_argument("--requests", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--skip-eval", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    return parser.parse_args(argv)


def run(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    dataset = Path(args.dataset)
    if args.sample:
        requests_path = args.requests or (dataset / "sample_marketing_requests.csv")
        output_path = args.output or (REPO_ROOT / "sample_agent_output.csv")
    else:
        requests_path = args.requests or (dataset / "marketing_requests.csv")
        output_path = args.output or (REPO_ROOT / "output.csv")

    evaluation_dir = CODE_DIR / "evaluation"
    traces_dir = evaluation_dir / "traces"
    tracer = TraceLogger(traces_dir)
    tracer.step("main", "start", {"requests": str(requests_path), "output": str(output_path)})

    data = DataLoader(dataset)
    data.load_all()
    model = ModelClient(tracer=tracer)
    if not model.enabled:
        print(model.missing_credentials_message())
        tracer.fallback("no_api_credentials", model.missing_credentials_message())

    retriever = EvidenceRetriever(data, tracer=tracer)
    creative = CreativeAnalyzer(data, model, tracer=tracer)
    comparer = ComparisonEngine(data, model, tracer=tracer)
    decider = DecisionEngine(model, tracer=tracer)
    writer = OutputGenerator()
    evaluator = Evaluator(data, tracer=tracer)

    requests = data.load_requests(requests_path)
    if args.limit:
        requests = requests[: args.limit]
    results = []
    failures = 0
    for req in requests:
        tracer.start_case(req["case_id"], req)
        try:
            evidence = retriever.retrieve(req)
            creative_out = creative.analyze(evidence)
            comparisons = comparer.compare(evidence, creative_out)
            result = decider.decide(evidence, creative_out, comparisons)
            results.append(result)
            tracer.finish_case(result)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            tracer.error("case_failed", f"{req.get('case_id')}: {exc}")
            traceback.print_exc()
            tracer.finish_case(None)
            results.append(
                {
                    "case_id": req["case_id"],
                    "allocations": [],
                    "unallocated_budget_usd": req.get("budget_usd") or 0,
                    "decision_metrics": [],
                    "creative_recommendations": [],
                    "comparisons": [],
                    "evidence_refs": [{"source_id": req["case_id"], "detail": f"Agent error: {exc}"}],
                    "rationale": "The agent could not finish this case; the budget stays unallocated.",
                }
            )

    writer.write(results, output_path)
    print(f"Wrote {len(results)} plans to {output_path} ({failures} case errors)")

    if not args.skip_eval:
        sample_output = dataset / "sample_output.csv" if args.sample else None
        report = evaluator.evaluate_run(
            output_path,
            requests,
            sample_output,
            evaluation_dir,
            usage=model.usage_report(len(results)),
            traces_dir=traces_dir,
        )
        print(
            f"Evaluator: {report['passes']}/{report['n']} pass, "
            f"mean={report['mean_score']} -> {report['evaluation_md']}"
        )

    data.close()
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run())
