import sqlite3
import csv
from pathlib import Path
from collections import Counter, defaultdict

root = Path(r"C:\Users\paava\OneDrive\Desktop\my-marketing-agent\dataset")
outp = Path(r"C:\Users\paava\OneDrive\Desktop\my-marketing-agent\_inspect_out2.txt")
lines = []


def p(*a):
    lines.append(" ".join(str(x) for x in a))


# requests
with open(root / "marketing_requests.csv", encoding="utf-8", newline="") as f:
    scored = list(csv.DictReader(f))
with open(root / "sample_marketing_requests.csv", encoding="utf-8", newline="") as f:
    samples = list(csv.DictReader(f))

p("scored case_ids", scored[0]["case_id"], "...", scored[-1]["case_id"], "n", len(scored))
p("sample case_ids", [r["case_id"] for r in samples])
scored_ids = {r["case_id"] for r in scored}
sample_ids = {r["case_id"] for r in samples}
p("overlap sample&scored", len(scored_ids & sample_ids))
p("objectives scored", Counter(r["objective"] for r in scored))
p("objectives sample", Counter(r["objective"] for r in samples))
p("secondary ops scored", Counter(r["secondary_operator"] for r in scored))
p("success events n unique", len(set(r["success_event"] for r in scored)))
p("campaigns scored", Counter(r["campaign_id"] for r in scored).most_common())
p("as_of range", min(r["as_of"] for r in scored), max(r["as_of"] for r in scored))

# sqlite details
con_cs = sqlite3.connect(root / "case_scopes.sqlite")
con_cs.row_factory = sqlite3.Row
scopes = list(con_cs.execute("SELECT * FROM case_scopes"))
p("scopes n", len(scopes))
p("unique scope_id", len({r["scope_id"] for r in scopes}))
p("unique case_id in scopes", len({r["case_id"] for r in scopes}))
p("eligible counts", Counter(r["eligible"] for r in scopes))
# same scope_id different cases?
sid_cases = defaultdict(set)
for r in scopes:
    sid_cases[r["scope_id"]].add(r["case_id"])
multi = {k: v for k, v in sid_cases.items() if len(v) > 1}
p("scope_id reused across cases", len(multi), "example", list(multi.items())[:3] if multi else None)

# scopes for case_01
p()
p("=== case_01 scopes ===")
for r in con_cs.execute("SELECT * FROM case_scopes WHERE case_id='case_01'"):
    p(dict(r))

con_ads = sqlite3.connect(root / "ads.sqlite")
con_ads.row_factory = sqlite3.Row
ads = list(con_ads.execute("SELECT * FROM ads"))
p()
p("ads n", len(ads), "ad_source", Counter(r["ad_source"] for r in ads))
p("brands", sorted({r["brand"] for r in ads}))
p("campaign ads per campaign", Counter(r["campaign_id"] for r in ads if r["ad_source"] == "campaign"))
p("peer ads", [(r["ad_id"], r["brand"], r["campaign_id"], r["ad_source"]) for r in ads if r["ad_source"] != "campaign"][:20])
p("ad_source unique", set(r["ad_source"] for r in ads))

con_out = sqlite3.connect(root / "outcome_reports.sqlite")
con_out.row_factory = sqlite3.Row
p()
p("outcome stages", Counter(r[0] for r in con_out.execute("SELECT stage, COUNT(*) FROM outcome_reports GROUP BY stage")))
p("outcome events", list(con_out.execute("SELECT event, stage, COUNT(*) c FROM outcome_reports GROUP BY event, stage ORDER BY c DESC")))

# pending secondaries
con_sec = sqlite3.connect(root / "secondary_reports.sqlite")
con_sec.row_factory = sqlite3.Row
p()
p("secondary metrics", list(con_sec.execute("SELECT metric, COUNT(*) c FROM secondary_reports GROUP BY metric ORDER BY c DESC")))
p("null numerator", con_sec.execute("SELECT COUNT(*) FROM secondary_reports WHERE numerator IS NULL").fetchone()[0])
p("null denom", con_sec.execute("SELECT COUNT(*) FROM secondary_reports WHERE denominator IS NULL").fetchone()[0])
p("has settles_on", con_sec.execute("SELECT COUNT(*) FROM secondary_reports WHERE settles_on IS NOT NULL").fetchone()[0])
p("sample pending", [dict(r) for r in con_sec.execute("SELECT * FROM secondary_reports WHERE numerator IS NULL LIMIT 5")])

con_del = sqlite3.connect(root / "delivery_report.sqlite")
con_del.row_factory = sqlite3.Row
p("deliveries n", con_del.execute("SELECT COUNT(*) FROM delivery_report").fetchone()[0])
p("unique ads in delivery", con_del.execute("SELECT COUNT(DISTINCT ad_id) FROM delivery_report").fetchone()[0])
p("unique scopes in delivery", con_del.execute("SELECT COUNT(DISTINCT scope_id) FROM delivery_report").fetchone()[0])

# How case_01 deliveries join
p()
p("=== case_01 join path ===")
scope_ids = [r["scope_id"] for r in con_cs.execute("SELECT scope_id FROM case_scopes WHERE case_id='case_01'")]
p("scope_ids", scope_ids)
q = "SELECT * FROM delivery_report WHERE scope_id IN ({})".format(",".join("?" * len(scope_ids)))
dels = list(con_del.execute(q, scope_ids))
p("deliveries", len(dels))
for d in dels:
    p(" DEL", dict(d))
    outs = list(con_out.execute("SELECT * FROM outcome_reports WHERE delivery_id=?", (d["delivery_id"],)))
    secs = list(con_sec.execute("SELECT * FROM secondary_reports WHERE delivery_id=?", (d["delivery_id"],)))
    for o in outs:
        p("  OUT", dict(o))
    for s in secs:
        p("  SEC", dict(s))

# ad limits for case_01 scopes
con_lim = sqlite3.connect(root / "ad_limits.sqlite")
con_lim.row_factory = sqlite3.Row
p()
p("=== ad_limits case_01 ===")
q = "SELECT * FROM ad_limits WHERE scope_id IN ({})".format(",".join("?" * len(scope_ids)))
for r in con_lim.execute(q, scope_ids):
    p(dict(r))

# ab tests
con_ab = sqlite3.connect(root / "ab_tests.sqlite")
con_ab.row_factory = sqlite3.Row
p()
p("ab unique comparisons", con_ab.execute("SELECT COUNT(DISTINCT comparison_id) FROM ab_tests").fetchone()[0])
p("ab held_fixed sample full", con_ab.execute("SELECT held_fixed FROM ab_tests LIMIT 1").fetchone()[0][:400])
p("changed_element sample", con_ab.execute("SELECT changed_element FROM ab_tests LIMIT 1").fetchone()[0][:400])

# video segments for delivery_03
con_v = sqlite3.connect(root / "video_segment_metrics.sqlite")
con_v.row_factory = sqlite3.Row
p()
p("video segs delivery_03")
for r in con_v.execute("SELECT * FROM video_segment_metrics WHERE delivery_id='delivery_03'"):
    p(dict(r))

# ads for campaign_03
p()
p("campaign_03 ads")
for r in con_ads.execute("SELECT ad_id, cta, media_path, ad_source, brand, substr(ad_copy,1,180) as copy FROM ads WHERE campaign_id='campaign_03'"):
    p(dict(r))

# outcomes pending
p()
p("outcome null count", con_out.execute("SELECT COUNT(*) FROM outcome_reports WHERE count IS NULL").fetchone()[0])
p("outcome with settles_on", [dict(r) for r in con_out.execute("SELECT * FROM outcome_reports WHERE settles_on IS NOT NULL LIMIT 5")])

# Does delivery scope_id always match a case_scopes row for that case?
# Check overlap of scored case_ids with case_scopes
scope_cases = {r["case_id"] for r in scopes}
p()
p("scored without scopes", len(scored_ids - scope_cases), list(scored_ids - scope_cases)[:10])
p("sample without scopes", sample_ids - scope_cases)
p("scopes without request", len(scope_cases - scored_ids - sample_ids))

# sample output allocation stats
with open(root / "sample_output.csv", encoding="utf-8", newline="") as f:
    souts = list(csv.DictReader(f))
p("sample outputs", len(souts))

outp.write_text("\n".join(lines), encoding="utf-8")
print("wrote", outp, "nlines", len(lines))
