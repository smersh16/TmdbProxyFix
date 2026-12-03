#!/usr/bin/env python3
"""Покрытие названий AniLiberty для сезонов аниме с заглушками TMDB ru (Q5). Читает снимок, запросов не делает.

Сезон считается покрытым кандидатом, если у найденного релиза AniLiberty число серий равно числу вышедших серий TMDB
и названия есть не менее чем у 80% серий (префикс «Серия N:» срезается). Если кандидатов несколько, сопоставление
неоднозначно (релиз = сезон по названию и году, надёжного ключа нет).

  python3 anilib_coverage.py [data/<снимок>]
"""
import sys, json, csv, re, collections, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c
import analyze as an
root = sys.argv[1] if len(sys.argv) > 1 else os.path.join('data', sorted(os.listdir('data'))[-1])
F = c.Fetcher(root)
PFX = re.compile(r"^\s*(серия|эпизод)\s*\d+\s*[:.\-–—]?\s*", re.I)
rows = [r for r in csv.DictReader(open(root + "/seasons.csv", encoding="utf-8"))
        if r["group"] in ("C", "K") and r["anime"] == "1" and int(r["season"]) > 0 and int(r["stubs_ru"]) > 0]
by_title = collections.defaultdict(list)
for r in rows: by_title[int(r["tmdb_id"])].append(r)
cls = collections.Counter(); ex = []
for tid, rs in by_title.items():
    tv = c.body(F.cached("tmdb_tv", f"{tid}_ru")) or {}; en = c.body(F.cached("tmdb_tv", f"{tid}_en")) or {}
    ids = set()
    for q in (tv.get("name"), en.get("name"), tv.get("original_name")):
        if not q: continue
        for x in (c.body(F.cached("aniliberty_search", q)) or []) if isinstance(c.body(F.cached("aniliberty_search", q)), list) else []:
            ids.add(x["id"])
    found, fr = an.shiki_for(root, tv, en)      # id Shikimori: точные совпадения названия + записи tv/ona франшизы
    sid = set(found) | set(fr)
    rels = []
    for i in ids:
        b = c.body(F.cached("aniliberty_release", str(i)))
        if isinstance(b, dict):
            names = [PFX.sub("", (e.get("name") or "")).strip() for e in b.get("episodes") or []]
            rels.append({"id": i, "alias": b.get("alias"), "year": b.get("year"), "n": len(names),
                         "named": sum(1 for x in names if x) / len(names) if names else 0,
                         "shiki": (b.get("shikimori") or {}).get("id"), "mal": (b.get("mal") or {}).get("id")})
    for r in rs:
        n = int(r["aired"])
        by_count = [x for x in rels if x["n"] == n and x["named"] >= 0.8]
        cand = [x for x in by_count if x["shiki"] in sid]                 # то же число серий И id Shikimori из франшизы тайтла
        false = [x for x in by_count if x["shiki"] not in sid]            # число серий совпало, id чужой — ложное совпадение
        by_id_only = [x for x in rels if x["shiki"] in sid and x["n"] != n and x["named"] >= 0.8]
        if cand:
            k = "точный кандидат (id+число)" if len(cand) == 1 else "несколько точных"
        elif false:
            k = "только ложное (число совпало, id чужой)"
        elif by_id_only:
            k = "id есть, число серий другое"
        else:
            k = "релиз не найден"
        cls[(r["group"], k)] += 1
        if len(ex) < 12 and (cand or false): ex.append((k[:14], r["tmdb_id"], r["name"], "S" + r["season"], n, [(x["alias"], x["year"], x["shiki"]) for x in (cand or false)][:3]))
tot = sum(cls.values())
print("сезонов аниме с заглушками ru:", tot)
for (g, k), v in sorted(cls.items()): print(g, k, v, f"({100*v//tot}%)")
print("--- примеры"); [print(*e) for e in ex]
