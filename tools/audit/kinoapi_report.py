#!/usr/bin/env python3
"""Сверка спорных сезонов с kinoapi.lampac.dev. Читает снимок, запросов не делает.

  python3 kinoapi_report.py [data/<снимок>]          # сравнение: число серий kinoapi, TMDB, балансеры, TVDB; kinoapi.csv
  python3 kinoapi_report.py data/<снимок> --probe    # структура ответов (ключи), чтобы проверить разбор

Поля ответов по документации не описаны: число серий берётся как длина списка серий в ответе, названия — по ключам
title/name (в том числе вложенный ru). Если не совпадает — смотрите --probe.
"""
import sys, os, csv, json, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c

args = [a for a in sys.argv[1:] if not a.startswith("--")]
root = args[0] if args else os.path.join('data', sorted(os.listdir('data'))[-1])
F = c.Fetcher(root)
rd = lambda p: list(csv.DictReader(open(os.path.join(root, p), encoding="utf-8"))) if os.path.exists(os.path.join(root, p)) else []


def shape(o, depth=0):
    if isinstance(o, dict):
        return {k: (shape(v, depth + 1) if depth < 2 else type(v).__name__) for k, v in list(o.items())[:25]}
    if isinstance(o, list):
        return [shape(o[0], depth + 1), f"... {len(o)} шт."] if o else []
    return type(o).__name__ if not isinstance(o, str) else f"str:{o[:40]!r}"


def items(body):
    """Список серий из ответа: сам список или первый список словарей внутри словаря."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        d = body.get("data")
        if isinstance(d, dict) and isinstance(d.get("mappings"), list):
            return d["mappings"]
        for k in ("episodes", "items", "data", "results"):
            if isinstance(body.get(k), list):
                return body[k]
        for v in body.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v
    return []


def name(e):
    for k in ("name_ru", "title", "name", "name_en"):
        v = e.get(k) if isinstance(e, dict) else None
        if isinstance(v, dict):
            v = v.get("ru") or v.get("en") or v.get("original")
        if isinstance(v, str) and v:
            return v
    return ""


if "--probe" in sys.argv:
    shown = 0
    for d in rd("disputed.csv"):
        mal = sorted(p[len(d['tmdb_id']) + 1:-5] for p in os.listdir(os.path.join(root, "raw", "kinoapi")) if p.startswith(d['tmdb_id'] + "_mal"))[:1]
        for kind in (f"{d['tmdb_id']}_card", f"{d['tmdb_id']}_seasons", f"{d['tmdb_id']}_s{d['season']}", f"{d['tmdb_id']}_map", f"{d['tmdb_id']}_mapep{d['season']}", *mal):
            rec = F.cached("kinoapi", kind)
            if rec is not None:
                print(kind, "status", rec.get("status"))
                print(json.dumps(shape(rec.get("body")), ensure_ascii=False, indent=1)[:1800])
        shown += 1
        if shown >= 2:
            break
    sys.exit()

seasons = {(r["tmdb_id"], r["season"]): r for r in rd("seasons.csv")}
bal = collections.defaultdict(dict)
for r in rd("balancers.csv"):
    if r.get("count") not in (None, "") and r.get("s") not in (None, ""):
        bal[(r["tmdb_id"], r["s"])][r["balancer"]] = int(r["count"])
tvdb = {(r["tmdb_id"], r["season"]): r["tvdb"] for r in rd("tvdb.csv") if r.get("tvdb")}

out = []
for d in rd("disputed.csv"):
    t, s = d["tmdb_id"], d["season"]
    rec = F.cached("kinoapi", f"{t}_s{s}")
    if rec is None:
        continue
    eps = items(rec.get("body"))
    b = bal.get((t, s), {})
    mode = collections.Counter(b.values()).most_common(1)[0][0] if len(b) >= 3 else ""
    mal = []
    for p in sorted(os.listdir(os.path.join(root, "raw", "kinoapi"))):
        if p.startswith(f"{t}_mal"):
            mrec = F.cached("kinoapi", p[:-5])
            mal.append(f'{p[len(t) + 4:-5]}:{len(items(mrec.get("body"))) if mrec else "?"}')
    mrec = F.cached("kinoapi", f"{t}_mapep{s}")
    mapep = len(items(mrec.get("body"))) if mrec else ""
    out.append({"tmdb_id": t, "name": d["name"], "season": s, "status": rec.get("status"), "mal_s1_episodes": " ".join(mal), "mapping_episodes": mapep,
                "tmdb": seasons.get((t, s), {}).get("aired", ""), "kinoapi": len(eps) if eps else "",
                "tvdb": tvdb.get((t, s), ""), "balancers_mode": mode,
                "first_names": " | ".join(name(e) for e in eps[:3])})
if out:
    with open(os.path.join(root, "kinoapi.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0].keys())); w.writeheader(); [w.writerow(r) for r in out]
ok = [r for r in out if r["kinoapi"]]
print(f"сезонов с ответом kinoapi: {len(ok)} из {len(out)} (без серий в разборе: {len(out) - len(ok)})")
eq = lambda x, y: str(x) == str(y) and x != ""
print("kinoapi = TMDB:", sum(eq(r["kinoapi"], r["tmdb"]) for r in ok), "| kinoapi = мода балансеров:", sum(eq(r["kinoapi"], r["balancers_mode"]) for r in ok),
      "| kinoapi = TVDB:", sum(eq(r["kinoapi"], r["tvdb"]) for r in ok))
for r in out:
    print(f'{r["tmdb_id"]} {r["name"]} S{r["season"]}: TMDB {r["tmdb"]} | kinoapi {r["kinoapi"] or "—"} (status {r["status"]}) | TVDB {r["tvdb"] or "—"} | балансеры {r["balancers_mode"] or "—"} | MAL(S1 серий) {r["mal_s1_episodes"] or "—"} | mapping серий {r["mapping_episodes"] or "—"} | {r["first_names"][:90]}')
