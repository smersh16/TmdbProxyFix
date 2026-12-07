#!/usr/bin/env python3
"""Сравнение страниц каталога AniLiberty с TMDB по английским и альтернативным названиям.

Направление обратное anilib_names.py: берём несколько страниц каталога AniLiberty (по умолчанию 4),
для каждого релиза ищем сериал в TMDB по его английскому и альтернативным названиям и проверяем
совпадение названий. Эталон — MAL id релиза против MAL id из таблицы Kometa (tvdb_id кандидата TMDB).

Этапы: fetch (страницы каталога), match (поиск в TMDB), report (отчёт, без запросов), all (по очереди).

Лимиты (пауза между запросами к хосту): TMDB 0.10 с (~10/с), AniLiberty 0.50 с (2/с).
Три подряд ответа 403/429 от AniLiberty — остановка; повторный запуск продолжит с кеша.

Пример:
  python3 -u anilib_catalog.py fetch --data data --snapshot catalog      # 4 запроса к AniLiberty
  python3 -u anilib_catalog.py match --data data --snapshot catalog
  python3 anilib_catalog.py report --data data --snapshot catalog
"""
import argparse, csv, json, os, sys, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c
import anilib_names as n

TMDB, ANILIB = c.TMDB, c.ANILIB
log, body = c.log, c.body


def page_items(b):
    """Элементы страницы: список или {"data": [...]}; пагинацию печатаем как есть для проверки формата."""
    if isinstance(b, list):
        return b
    if isinstance(b, dict):
        for k in ("data", "items", "results"):
            if isinstance(b.get(k), list):
                return b[k]
    return []


def load_releases(F, a):
    out = []
    for p in range(1, a.pages + 1):
        out += page_items(body(F.cached("aniliberty_catalog", f"p{p}_l{a.limit}")))
    return out


def stage_fetch(F, a):
    g = n.Guard()
    for p in range(1, a.pages + 1):
        r = g.check(F.get("aniliberty_catalog", f"p{p}_l{a.limit}",
                          f"{ANILIB}/anime/catalog/releases?page={p}&limit={a.limit}"))
        b = body(r)
        items = page_items(b)
        meta = {k: v for k, v in b.items() if k != "data"} if isinstance(b, dict) else None
        log(f"страница {p}: HTTP {r.get('status')}, элементов {len(items)}, прочее: {json.dumps(meta, ensure_ascii=False)[:200] if meta else '-'}")
        if not items:
            log("пустая страница или другой формат: остановка"); return
    rels = load_releases(F, a)
    log(f"всего релизов: {len(rels)}; поля первого: {sorted(rels[0].keys()) if rels else '-'}")


def queries_for(rel, a):
    en, alt, _ = n.anil_names(rel)
    qs, seen = [], set()
    for kind, v in [("en", en)] + [("alt", x) for x in alt[:a.alt_queries]]:
        k = c.norm(v)
        if v and k and k not in seen:
            seen.add(k); qs.append((kind, v))
    return qs


def stage_match(F, a):
    key = a.tmdb_key
    rels = load_releases(F, a)
    if not rels:
        sys.exit("нет страниц каталога: сначала fetch")
    c.stage_kometa(F, a)
    cand = set()
    for i, rel in enumerate(rels, 1):
        for kind, q in queries_for(rel, a):
            r = body(F.get("tmdb_search", f"{kind}_{q}", f"{TMDB}/search/tv?api_key={key}&query={urllib.parse.quote(q)}&include_adult=false"))
            for x in ((r or {}).get("results") or [])[:a.top]:
                cand.add(x["id"])
        if i % 50 == 0 or i == len(rels):
            log(f"[{i}/{len(rels)}] поиск TMDB, кандидатов {len(cand)}")
    for j, tid in enumerate(sorted(cand), 1):
        F.get("tmdb_tv", f"{tid}_en", f"{TMDB}/tv/{tid}?api_key={key}&language=en-US&append_to_response=external_ids")
        F.get("tmdb_alt", str(tid), f"{TMDB}/tv/{tid}/alternative_titles?api_key={key}")
        if j % 100 == 0 or j == len(cand):
            log(f"[{j}/{len(cand)}] карточки TMDB")


def stage_report(F, a):
    rels = load_releases(F, a)
    kidx = c.kometa_by_tvdb(F)
    cache = {}

    def cinfo(tid):
        if tid not in cache:
            tv = body(F.cached("tmdb_tv", f"{tid}_en")) or {}
            tvdb = (tv.get("external_ids") or {}).get("tvdb_id")
            mals = set()
            for e in kidx.get(tvdb, []) if tvdb else []:
                mals.update(c.mal_ids(e["mal_id"]))
            cache[tid] = (tv, n.tmdb_titles(tv, body(F.cached("tmdb_alt", str(tid)))), mals, bool(mals))
        return cache[tid]

    rows = []
    for rel in rels:
        en, alt, _ = n.anil_names(rel)
        mal = (rel.get("mal") or {}).get("id")
        typ = ((rel.get("type") or {}).get("value")) or ""
        by_kind = {"en": set(), "alt": set()}
        for kind, q in queries_for(rel, a):
            r = body(F.cached("tmdb_search", f"{kind}_{q}"))
            for x in ((r or {}).get("results") or [])[:a.top]:
                by_kind[kind].add(x["id"])
        allc = by_kind["en"] | by_kind["alt"]
        true_ids = {t for t in allc if mal and mal in cinfo(t)[2]}
        true_en = true_ids & by_kind["en"]
        # совпадение названий: AniLiberty en / alt против латинских названий кандидата TMDB
        name_en, name_alt, name_true_en, name_true_any, false_hits, unmapped_hits = set(), set(), False, False, 0, 0
        for t in allc:
            tv, titles, mals, mapped = cinfo(t)
            m1 = n.best([en] if en else [], titles)
            m2 = n.best(alt, titles)
            if m1: name_en.add(t)
            if m2: name_alt.add(t)
            if (m1 or m2) and t in true_ids:
                name_true_any = True
                if m1: name_true_en = True
            elif (m1 or m2) and mal:
                if mapped: false_hits += 1
                else: unmapped_hits += 1
        rows.append({
            "release_id": rel.get("id"), "type": typ, "year": rel.get("year"), "en": en, "alt": "; ".join(alt)[:80],
            "mal": mal or "", "has_alt": int(bool(alt)),
            "true_found_en_query": int(bool(true_en)), "true_found_any_query": int(bool(true_ids)),
            "true_found_only_alt_query": int(bool(true_ids) and not true_en),
            "name_true_en": int(name_true_en), "name_true_any": int(name_true_any),
            "name_true_only_alt": int(name_true_any and not name_true_en),
            "false_name_hits": false_hits, "name_hits_unmapped": unmapped_hits,
        })
    out = os.path.join(a.root, "catalog_report.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)

    N = len(rows)
    withmal = [r for r in rows if r["mal"]]
    def S(rs, k): return sum(r[k] for r in rs)
    log(f"\nРелизов AniLiberty: {N}; с MAL id: {len(withmal)}; с альтернативными названиями: {S(rows, 'has_alt')}")
    types = {}
    for r in rows: types[r["type"]] = types.get(r["type"], 0) + 1
    log("Типы:", json.dumps(types, ensure_ascii=False))
    log(f"Верный сериал TMDB (по MAL через Kometa) найден в выдаче поиска: по en-запросу {S(withmal, 'true_found_en_query')}, "
        f"по любому запросу {S(withmal, 'true_found_any_query')}, прибавка от альтернативных запросов {S(withmal, 'true_found_only_alt_query')}")
    log(f"Названия совпали с верным сериалом: по en {S(withmal, 'name_true_en')}, с альтернативными {S(withmal, 'name_true_any')}, "
        f"прибавка от альтернативных {S(withmal, 'name_true_only_alt')}")
    log(f"Ложные совпадения названий (есть MAL и маппинг Kometa, а id не тот): релизов {sum(1 for r in withmal if r['false_name_hits'])}; "
        f"совпадения с кандидатами без маппинга Kometa (оценить нельзя): {sum(1 for r in withmal if r['name_hits_unmapped'])}")
    log("\nПо типам (верный найден по любому запросу / релизов с MAL):")
    for t in sorted(types):
        rs = [r for r in withmal if r["type"] == t]
        if rs: log(f"  {t or '-'}: {S(rs, 'true_found_any_query')}/{len(rs)}")
    miss = [r for r in withmal if not r["true_found_any_query"]][:25]
    if miss:
        log("\nВерный сериал не найден (первые 25):")
        for r in miss:
            log(f"  {r['release_id']} {r['type']} {r['year']} en={r['en']!r} alt={r['alt']!r}")
    log("Отчёт:", out)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("stage", choices=["fetch", "match", "report", "all"])
    p.add_argument("--data", default="data")
    p.add_argument("--snapshot", default="catalog")
    p.add_argument("--tmdb-key", default=os.environ.get("TMDB_KEY", c.DEFAULT_KEY))
    p.add_argument("--pages", type=int, default=4, help="сколько страниц каталога AniLiberty брать")
    p.add_argument("--limit", type=int, default=50, help="релизов на страницу (проверьте, что API принимает)")
    p.add_argument("--alt-queries", type=int, default=2, help="сколько альтернативных названий релиза отправлять в TMDB")
    p.add_argument("--top", type=int, default=5, help="сколько результатов TMDB брать на запрос")
    p.add_argument("--refresh", action="store_true")
    a = p.parse_args()
    c.install_family_switch()
    a.root = os.path.join(a.data, a.snapshot)
    os.makedirs(a.root, exist_ok=True)
    F = c.Fetcher(a.root, a.refresh, [])
    try:
        for st in (["fetch", "match", "report"] if a.stage == "all" else [a.stage]):
            {"fetch": stage_fetch, "match": stage_match, "report": stage_report}[st](F, a)
    except n.Blocked as e:
        log(str(e)); sys.exit(2)
    log("запросов по источникам:", json.dumps(F.stats, ensure_ascii=False))


if __name__ == "__main__":
    main()
