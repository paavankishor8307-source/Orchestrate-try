import csv
import json
from pathlib import Path
from collections import Counter

root = Path(r"C:\Users\paava\OneDrive\Desktop\my-marketing-agent\dataset")
with open(root / "sample_output.csv", encoding="utf-8", newline="") as f:
    outs = list(csv.DictReader(f))
with open(root / "sample_marketing_requests.csv", encoding="utf-8", newline="") as f:
    reqs = {r["case_id"]: r for r in csv.DictReader(f)}

lines = []
for o in outs:
    cid = o["case_id"]
    req = reqs[cid]
    allocs = json.loads(o["allocations_json"])
    creatives = json.loads(o["creative_recommendations_json"])
    comps = json.loads(o["comparisons_json"])
    metrics = json.loads(o["decision_metrics_json"])
    lines.append("=" * 80)
    lines.append(
        f"{cid} camp={req['campaign_id']} obj={req['objective']} bud={req['budget_usd']} "
        f"unalloc={o['unallocated_budget_usd']} as_of={req['as_of']}"
    )
    lines.append(f"  q={req['question'][:180]}")
    lines.append(f"  allocs={allocs}")
    spent = sum(a["allocation_usd"] for a in allocs)
    lines.append(f"  spent={spent} unalloc={o['unallocated_budget_usd']} sum={spent+float(o['unallocated_budget_usd'])}")
    lines.append(f"  n_metrics={len(metrics)} n_creative={len(creatives)} n_comp={len(comps)}")
    if creatives:
        lines.append(f"  creative={creatives}")
    if comps:
        for c in comps:
            keys = {k: c.get(k) for k in c if k not in ("finding",)}
            lines.append(f"  comp={keys} finding={(c.get('finding') or '')[:120]}")
    lines.append(f"  rationale={o['rationale'][:240]}")

Path(r"C:\Users\paava\OneDrive\Desktop\my-marketing-agent\_inspect_samples.txt").write_text(
    "\n".join(lines), encoding="utf-8"
)
print("ok", len(outs))
