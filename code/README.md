# Marketing Campaign Decision Agent

Reproduces `output.csv` for the HackerRank Orchestrate December 2026 challenge.

## Setup

```bash
python -m pip install -r requirements.txt
```

Optional LLM/VLM credentials (never commit these):

- `OPENAI_API_KEY` (optional `OPENAI_BASE_URL`, `MARKETING_LLM_MODEL`, `MARKETING_VLM_MODEL`)
- or `XAI_API_KEY` / `GROK_API_KEY`

Without a key, semantic image/video analysis is explicitly reported as unavailable; the agent still reads local copy, delivery records, and supplied video-segment metrics. With a vision-capable model configured, it inspects actual image assets and timestamped representative video frames. Model observations remain descriptive and are kept separate from outcome-based decisions.

## Reproduce scored output

From the repository root:

```bash
python code/main.py
```

This reads `dataset/marketing_requests.csv` and writes `output.csv` at the repository root, plus:

- `code/evaluation/evaluation.md`
- `code/evaluation/usage_report.md`
- `code/evaluation/traces/<case_id>.json`

Sample run:

```bash
python code/main.py --sample
```

## How comparisons are used

Completed A/B rows in `ab_tests.sqlite` are joined through delivery IDs visible at `as_of`. Arm spend, confirmed outcomes, and secondary numerators/denominators are pooled across matched deliveries; missing or pending deliveries are identified and prevent unsupported pooled claims. Follow-up tests vary one supported creative element, state the control and treatment, hold recorded dimensions fixed, and check stated media/fee costs against rollout balance. Deadline feasibility stays unknown unless delivery duration and a reporting window are supported by request or observed evidence. Test cost is never subtracted from `unallocated_budget_usd`.

## How the evaluator reviews decisions

`evaluator.py` checks schema and case coverage, budget identity, eligibility, ad and scope caps, secondary-limit compliance, funded-pair metrics against latest reports visible at `as_of`, delivery citations, creative source/status consistency, pooled experiment arm IDs and metrics, test costs, and supported deadline feasibility. The sample run also compares allocations with the supplied worked plans; those plans are not read by the decision engine.

## Nondeterminism

Deterministic retrieval, metrics, budget checks, and fallback recommendations are stable. With credentials, the LLM can rank eligible candidates and the VLM can describe actual image assets and extracted video frames. Both paths are optional and were not exercised when credentials are absent. Model observations do not determine allocation amounts; the deterministic validator enforces budget and spend limits. The final run's model usage is recorded in `evaluation/usage_report.md`.
