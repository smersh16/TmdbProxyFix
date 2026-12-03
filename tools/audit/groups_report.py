#!/usr/bin/env python3
"""Чинят ли группы серий TMDB (episode_groups) спорные сезоны. Читает снимок, запросов не делает.

Для каждого спорного сезона (disputed.csv) эталон числа серий: мода балансеров (≥3 ответа), иначе число серий TVDB (tvdb.csv).
Группа подходит, если все её серии из этого сезона TMDB и их число равно эталону; сезон «чинится чисто», если группы
такого набора целиком покрывают сезон TMDB (сумма размеров = число серий сезона), то есть это настоящее разбиение.

  python3 groups_report.py [data/<снимок>]
"""
import sys, os, csv, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c

root = sys.argv[1] if len(sys.argv) > 1 else os.path.join('data', sorted(os.listdir('data'))[-1])
F = c.Fetcher(root)
rd = lambda p: list(csv.DictReader(open(os.path.join(root, p), encoding="utf-8"))) if os.path.exists(os.path.join(root, p)) else []
seasons = {(r["tmdb_id"], r["season"]): r for r in rd("seasons.csv")}
bal = collections.defaultdict(dict)
for r in rd("balancers.csv"):
    if r.get("count") not in (None, "") and r.get("s") not in (None, ""):
        bal[(r["tmdb_id"], r["s"])][r["balancer"]] = int(r["count"])
tvdb = {(r["tmdb_id"], r["season"]): int(r["tvdb"]) for r in rd("tvdb.csv") if r.get("tvdb")}

def reference(key):
    b = bal.get(key, {})
    if len(b) >= 3:
        v, n = collections.Counter(b.values()).most_common(1)[0]
        return v, f"балансеры {n}/{len(b)}"
    if key in tvdb:
        return tvdb[key], "TVDB"
    return None, ""

TYPES = {1: "air date", 2: "absolute", 3: "DVD", 4: "digital", 5: "story arc", 6: "production", 7: "TV"}  # по документации TMDB, не проверено здесь
out, cls = [], collections.Counter()
for d in rd("disputed.csv"):
    t, s = d["tmdb_id"], d["season"]
    key = (t, s)
    sr = seasons.get(key, {})
    ref, src = reference(key)
    tm = int(sr.get("aired") or 0)
    lst = c.body(F.cached("tmdb_groups", t)) or {}
    sets = lst.get("results") if isinstance(lst, dict) else []
    found = []
    for gs in sets or []:
        det = c.body(F.cached("tmdb_group", gs["id"]))
        if not isinstance(det, dict):
            continue
        parts = []   # группы, целиком состоящие из серий этого сезона TMDB
        for g in det.get("groups") or []:
            eps = g.get("episodes") or []
            if eps and all(str(e.get("season_number")) == s for e in eps):
                parts.append((g.get("order"), g.get("name"), len(eps)))
        covers = sum(p[2] for p in parts)
        hit = [p for p in parts if ref is not None and p[2] == ref and len(parts) > 1]
        if hit:
            found.append({"set": gs.get("name"), "type": gs.get("type"), "group": hit[0][1], "size": hit[0][2],
                          "partition": [p[2] for p in parts], "clean": covers == int(sr.get("ec_api") or sr.get("list_len") or covers)})
    if ref is None: k = "нет эталона"
    elif ref == tm: k = "TMDB = эталон"
    elif not sets: k = "групп нет"
    elif found: k = "чинит группа (чистое разбиение)" if any(f["clean"] for f in found) else "есть группа с нужным числом, разбиение неполное"
    else: k = "группы есть, не подходят"
    cls[k] += 1
    out.append({"tmdb_id": t, "name": d["name"], "season": s, "tmdb": tm, "ref": ref if ref is not None else "", "ref_src": src,
                "class": k, "sets": "; ".join(f"{g['name']}(type {g['type']}, {g['episode_count']})" for g in sets or []),
                "fix": "; ".join(f"{f['set']}→{f['group']}={f['size']} разбиение {f['partition']}" for f in found)})
if out:
    with open(os.path.join(root, "groups.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0].keys())); w.writeheader(); [w.writerow(r) for r in out]
print("спорных сезонов:", len(out))
for k, v in cls.most_common(): print(f"  {k}: {v}")
print("--- сезоны, где группа даёт нужное число")
for r in out:
    if r["fix"]: print(f'{r["tmdb_id"]} {r["name"]} S{r["season"]}: TMDB {r["tmdb"]} эталон {r["ref"]} ({r["ref_src"]}) | {r["fix"]}')
