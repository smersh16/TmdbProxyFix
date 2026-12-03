#!/usr/bin/env python3
"""Правило «Seasons»: где набор групп серий TMDB с именем «Seasons» делит один сезон TMDB на ≥2 части,
а сумма частей равна числу серий сезона. Проверка по всем тайтлам снимка, без запросов.

Сравнение с эталоном (мода балансеров при ≥3 ответах, иначе TVDB из tvdb.csv): класс
  «эталон = первая часть» — правило чинит; «эталон = TMDB» — правило сломало бы сезон (ложное срабатывание);
  «эталон иной» — разбор вручную; «нет эталона» — не проверено.

  python3 groups_rule.py [data/<снимок>] [имя набора, по умолчанию Seasons]
"""
import sys, os, csv, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c

root = sys.argv[1] if len(sys.argv) > 1 else os.path.join('data', sorted(os.listdir('data'))[-1])
SET = sys.argv[2] if len(sys.argv) > 2 else "Seasons"
F = c.Fetcher(root)
rd = lambda p: list(csv.DictReader(open(os.path.join(root, p), encoding="utf-8"))) if os.path.exists(os.path.join(root, p)) else []
srows = rd("seasons.csv")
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

by_title = collections.defaultdict(dict)
for r in srows:
    by_title[r["tmdb_id"]][r["season"]] = r
res, cls, nsets = [], collections.Counter(), 0
for t, seasons in by_title.items():
    lst = c.body(F.cached("tmdb_groups", t))
    sets = [g for g in ((lst or {}).get("results") or []) if g.get("name") == SET] if isinstance(lst, dict) else []
    nsets += bool(sets)
    for gs in sets:
        det = c.body(F.cached("tmdb_group", gs["id"]))
        if not isinstance(det, dict):
            continue
        per = collections.defaultdict(list)       # сезон TMDB -> [(order, name, размер)], только группы целиком из одного сезона
        for g in det.get("groups") or []:
            eps = g.get("episodes") or []
            ss = {str(e.get("season_number")) for e in eps}
            if eps and len(ss) == 1 and next(iter(ss)) != "0":
                per[next(iter(ss))].append((g.get("order"), g.get("name"), len(eps)))
        for s, parts in per.items():
            sr = seasons.get(s)
            if not sr or len(parts) < 2 or sum(p[2] for p in parts) != int(sr["list_len"] or 0):
                continue
            parts.sort(key=lambda p: (p[0] is None, p[0]))
            first = parts[0][2]
            key = (t, s)
            ref, src = reference(key)
            k = ("нет эталона" if ref is None else "эталон = первая часть" if ref == first and ref != int(sr["list_len"])
                 else "эталон = TMDB (ложное срабатывание)" if ref == int(sr["list_len"]) else "эталон иной")
            cls[k] += 1
            res.append({"tmdb_id": t, "name": sr["name"], "season": s, "tmdb": sr["list_len"], "parts": [p[2] for p in parts],
                        "ref": ref if ref is not None else "", "ref_src": src, "class": k, "set_type": gs.get("type")})
with open(os.path.join(root, "groups_rule.csv"), "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=["tmdb_id", "name", "season", "tmdb", "parts", "ref", "ref_src", "class", "set_type"])
    w.writeheader(); [w.writerow(r) for r in res]
print(f"тайтлов: {len(by_title)}, с набором «{SET}»: {nsets}; сезонов, где правило сработало: {len(res)}")
for k, v in cls.most_common(): print(f"  {k}: {v}")
for k in ("эталон = TMDB (ложное срабатывание)", "эталон иной", "нет эталона", "эталон = первая часть"):
    rows = [r for r in res if r["class"] == k]
    if rows: print(f"--- {k}")
    for r in rows: print(f'{r["tmdb_id"]} {r["name"]} S{r["season"]}: TMDB {r["tmdb"]} части {r["parts"]} эталон {r["ref"]} {r["ref_src"]} (type {r["set_type"]})')
