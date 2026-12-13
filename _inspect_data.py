import sqlite3
import csv
from pathlib import Path

root = Path(r"C:\Users\paava\OneDrive\Desktop\my-marketing-agent\dataset")
out = Path(r"C:\Users\paava\OneDrive\Desktop\my-marketing-agent\_inspect_out.txt")
lines = []


def p(*a):
    lines.append(" ".join(str(x) for x in a))


p("=== CSVS ===")
for name in [
    "marketing_requests.csv",
    "sample_marketing_requests.csv",
    "sample_output.csv",
]:
    fp = root / name
    with open(fp, encoding="utf-8", newline="") as f:
        r = csv.DictReader(f)
        rows = list(r)
        p(name, "n=", len(rows), "cols=", r.fieldnames)
        if rows:
            row = rows[0]
            for k, v in row.items():
                vs = str(v)
                if len(vs) > 140:
                    vs = vs[:140] + "..."
                p("  ", k, "=", vs)

p()
p("=== SQLITE ===")
for db in sorted(root.glob("*.sqlite")):
    p()
    p("####", db.name)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    tables = [
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
    ]
    p("tables:", tables)
    for t in tables:
        info = list(con.execute(f"PRAGMA table_info({t})"))
        cols = [(r[1], r[2], r[5]) for r in info]
        n = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        p(f"  {t} n={n} cols={cols}")
        sample = con.execute(f"SELECT * FROM {t} LIMIT 3").fetchall()
        for s in sample:
            d = dict(s)
            for k, v in list(d.items()):
                if isinstance(v, str) and len(v) > 160:
                    d[k] = v[:160] + "..."
            p("   ", d)
    con.close()

p()
p("=== MEDIA ===")
media = root / "media"
folders = sorted([d.name for d in media.iterdir() if d.is_dir()])
p("folders", len(folders), folders)
n_files = 0
exts = {}
for f in media.rglob("*"):
    if f.is_file():
        n_files += 1
        exts[f.suffix.lower()] = exts.get(f.suffix.lower(), 0) + 1
p("files", n_files, exts)

out.write_text("\n".join(lines), encoding="utf-8")
print("wrote", out, "lines", len(lines))
