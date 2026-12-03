import sys, os, json, re
sys.path.insert(0, ".")
import collect as c
import analyze as an
root, tid = sys.argv[1], int(sys.argv[2])
F = c.Fetcher(root)
tv = c.body(F.cached("tmdb_tv", f"{tid}_ru")) or {}; en = c.body(F.cached("tmdb_tv", f"{tid}_en")) or {}
print("TMDB:", tv.get("name"), "|", tv.get("original_name"), "| статус:", tv.get("status"))
for s in tv.get("seasons") or []:
    print("  S%s: episode_count=%s" % (s["season_number"], s.get("episode_count")))
found, fr = an.shiki_for(root, tv, en)
print("Shikimori (точные совпадения и tv/ona франшизы):")
for i, x in sorted({**found, **fr}.items()):
    print("  ", i, x.get("kind"), (x.get("russian") or x.get("name")), "| серий", x.get("episodes"), "| год", (x.get("airedOn") or {}).get("year"))
ids = {}
for q in (tv.get("name"), en.get("name"), tv.get("original_name")):
    if not q: continue
    b = c.body(F.cached("aniliberty_search", q))
    print("поиск AniLiberty по", repr(q), "->", [x.get("id") for x in b] if isinstance(b, list) else b)
    for x in (b if isinstance(b, list) else []): ids[x["id"]] = 1
print("релизы AniLiberty:")
for i in ids:
    b = c.body(F.cached("aniliberty_release", str(i)))
    if not isinstance(b, dict): print("  ", i, "нет данных"); continue
    eps = b.get("episodes") or []
    nm = [(e.get("name") or "") for e in eps]
    print("  ", i, b.get("alias"), "|", (b.get("name") or {}).get("main"), "| год", b.get("year"), "| shikimori", (b.get("shikimori") or {}).get("id"),
          "| серий", len(eps), "| без названия", sum(1 for x in nm if not x.strip()), "| в франшизе Shikimori:", (b.get("shikimori") or {}).get("id") in {**found, **fr})
    print("      первые:", [(e.get("ordinal"), e.get("name")) for e in eps[:3]])
