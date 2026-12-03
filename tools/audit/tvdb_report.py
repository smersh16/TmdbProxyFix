#!/usr/bin/env python3
"""Сверка спорных сезонов с TVDB: число серий и длительность со страницы сезона против TMDB и балансеров.
Читает снимок, запросов не делает. Результат: tvdb.csv и таблица в stdout.

  python3 tvdb_report.py [data/<снимок>]
"""
import sys, os, csv, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c

root = sys.argv[1] if len(sys.argv) > 1 else os.path.join('data', sorted(os.listdir('data'))[-1])
F = c.Fetcher(root)
seasons = {(r["tmdb_id"], r["season"]): r for r in csv.DictReader(open(root + "/seasons.csv", encoding="utf-8"))}
bal = collections.defaultdict(dict)
for r in csv.DictReader(open(root + "/balancers.csv", encoding="utf-8")):
    if r.get("count") not in (None, "") and r.get("s") not in (None, ""):
        bal[(r["tmdb_id"], r["s"])][r["balancer"]] = r["count"]

rows = []
for d in csv.DictReader(open(root + "/disputed.csv", encoding="utf-8")):
    t, s = d["tmdb_id"], d["season"]
    rec = F.cached("tvdb", f"{t}_s{s}")
    if rec is None:
        continue
    eps = c.parse_tvdb_season(rec.get("body"))
    sr = seasons.get((t, s), {})
    counts = bal.get((t, s), {})
    n = len(eps)
    rows.append({"tmdb_id": t, "name": d["name"], "season": s, "reason": d["reason"], "status": rec.get("status"),
                 "tmdb_aired": sr.get("aired", ""), "tvdb": n if n else "",
                 "tvdb_runtime": sorted({e["runtime"] for e in eps if e["runtime"]}),
                 "balancers": dict(sorted(counts.items())),
                 "tvdb_eq_balancers": sum(1 for v in counts.values() if str(v) == str(n)) if n else "",
                 "tvdb_eq_tmdb": (str(n) == str(sr.get("aired", ""))) if n else ""})
with open(root + "/tvdb.csv", "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["tmdb_id"])
    w.writeheader(); [w.writerow(r) for r in rows]
no = [r for r in rows if not r["tvdb"]]
print(f"сезонов со страницей TVDB: {len(rows) - len(no)} из {len(rows)} (без разобранных серий: {len(no)})")
for r in rows:
    print(f'{r["tmdb_id"]} {r["name"]} S{r["season"]}: TMDB {r["tmdb_aired"]} | TVDB {r["tvdb"] or "—"} {r["tvdb_runtime"]} | '
          f'балансеры {r["balancers"]} | status {r["status"]}')
