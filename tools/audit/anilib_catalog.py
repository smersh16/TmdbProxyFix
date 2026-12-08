#!/usr/bin/env python3
"""Сравнение страниц каталога AniLiberty с TMDB по английским и альтернативным названиям.

Направление обратное anilib_names.py: берём несколько страниц каталога AniLiberty (по умолчанию 4),
для каждого релиза ищем сериал в TMDB по его английскому и альтернативным названиям и проверяем
совпадение названий. Эталон — MAL id релиза против MAL id из таблицы Kometa (tvdb_id кандидата TMDB).

Этапы: fetch (страницы каталога), match (поиск в TMDB), report (отчёт, без запросов), all (по очереди).
Kino API: kino (MAL id -> карточка и маппинг сезонов, нужен KINOAPI_KEY), kinoreport (отчёт; до ~190 запросов к TMDB для проверки).
Обратное направление (индекс каталога AniLiberty, fetch --pages 38): reverse (TMDB id -> MAL через Kino, нужен KINOAPI_KEY),
reversereport (отчёт, без запросов; выборка TMDB берётся из снимка names).

Лимиты (пауза между запросами к хосту): TMDB 0.10 с (~10/с), AniLiberty 0.50 с (2/с).
Три подряд ответа 403/429 от AniLiberty — остановка; повторный запуск продолжит с кеша.

Пример:
  python3 -u anilib_catalog.py fetch --data data --snapshot catalog      # 4 запроса к AniLiberty
  python3 -u anilib_catalog.py match --data data --snapshot catalog
  python3 anilib_catalog.py report --data data --snapshot catalog
"""
import argparse, csv, json, os, re, sys, urllib.parse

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


# ---------------------------------------------------------------- Kino API (kinoapi.lampac.dev): MAL id -> TMDB id
KINO = "https://kinoapi.lampac.dev/api/v1"


def shape(o, depth=0):
    if isinstance(o, dict):
        return {k: (shape(v, depth + 1) if depth < 3 else type(v).__name__) for k, v in list(o.items())[:25]}
    if isinstance(o, list):
        return [shape(o[0], depth + 1), f"... {len(o)} шт."] if o else []
    return type(o).__name__ if not isinstance(o, str) else f"str:{o[:40]!r}"


def find_ids(o, depth=0):
    """Объект id с полями tmdb/myAnimeList и т.п. в карточке (документация даёт его в примере ответа; обёртка может быть)."""
    if depth > 4:
        return None
    if isinstance(o, dict):
        v = o.get("id")
        if isinstance(v, dict) and ("tmdb" in v or "myAnimeList" in v):
            return v
        for x in o.values():
            r = find_ids(x, depth + 1)
            if r:
                return r
    elif isinstance(o, list):
        for x in o[:3]:
            r = find_ids(x, depth + 1)
            if r:
                return r
    return None


def find_type(o):
    for d in (o, (o or {}).get("data") if isinstance(o, dict) else None):
        if isinstance(d, dict):
            t = d.get("type") or d.get("kind")
            if isinstance(t, str):
                return t.lower()
    return ""


def map_rules(b):
    if isinstance(b, dict):
        d = b.get("data")
        if isinstance(d, dict) and "season_number" in d:
            return [d]  # by/myanimelist отдаёт одно правило: tmdb_id, season_number, episode_offset
        if isinstance(d, dict) and isinstance(d.get("mappings"), list):
            return d["mappings"]
        for k in ("mappings", "items", "data", "results"):
            if isinstance(b.get(k), list):
                return b[k]
    return b if isinstance(b, list) else []


def to_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def name_season(en):
    """Грубая оценка сезона по английскому названию (приближение, не GetSeason модуля)."""
    t = en or ""
    m = (re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\s+Season\b", t, re.I) or re.search(r"\bSeason\s+(\d{1,2})\b", t, re.I))
    if m:
        return int(m.group(1))
    if re.search(r"\bSecond Season\b", t, re.I):
        return 2
    return 1


def stage_kino(F, a):
    key = a.kinoapi_key
    if not key:
        sys.exit("нет ключа Kino API: export KINOAPI_KEY=... в этой же сессии терминала")
    h = {"Authorization": f"Bearer {key}"}
    rels = load_releases(F, a)
    if not rels:
        sys.exit("нет страниц каталога: сначала fetch")
    shown, done = False, 0
    for i, rel in enumerate(rels, 1):
        mal = (rel.get("mal") or {}).get("id")
        if not mal:
            continue
        rc = F.get("kinoapi", f"card_{mal}", f"{KINO}/titles/by/myanimelist/{mal}?lang=ru", headers=h)
        if rc.get("status") in (401, 403):
            log(f"Kino API: отказ доступа ({rc.get('status')}), проверьте ключ"); return
        rm = F.get("kinoapi", f"map_{mal}", f"{KINO}/anime/mappings/by/myanimelist/{mal}", headers=h)
        done += 1
        if not shown and rc.get("status") == 200:
            shown = True
            log("структура карточки:", json.dumps(shape(rc.get("body")), ensure_ascii=False)[:1500])
            log("структура маппинга (HTTP %s):" % rm.get("status"), json.dumps(shape(rm.get("body")), ensure_ascii=False)[:1500])
        if done % 50 == 0:
            log(f"[{done}] Kino API")
    log(f"Kino API: релизов с MAL обработано {done}")


def stage_kinoreport(F, a):
    key = a.tmdb_key
    kidx = c.kometa_by_tvdb(F)
    name_ok = {}
    pr = os.path.join(a.root, "catalog_report.csv")
    if os.path.exists(pr):
        for r in csv.DictReader(open(pr, encoding="utf-8")):
            name_ok[r["release_id"]] = r["true_found_any_query"] == "1"
    rels = load_releases(F, a)
    rows, samples = [], []
    for rel in rels:
        mal = (rel.get("mal") or {}).get("id")
        if not mal:
            continue
        typ = ((rel.get("type") or {}).get("value")) or ""
        rc, rm = F.cached("kinoapi", f"card_{mal}"), F.cached("kinoapi", f"map_{mal}")
        st = (rc or {}).get("status")
        ids = find_ids(rc.get("body")) if rc and st == 200 else None
        tmdb = to_int((ids or {}).get("tmdb"))
        ktype = find_type(rc.get("body")) if rc and st == 200 else ""
        rules = map_rules(rm.get("body")) if rm and rm.get("status") == 200 else []
        rule = rules[0] if rules else {}
        tmdb_seasons = {}
        if st != 200:
            verdict = f"нет ответа (HTTP {st})"
        elif not tmdb:
            verdict = "в карточке нет tmdb id"
        elif ktype == "movie" or typ == "MOVIE":
            verdict = "фильм (не проверяем)"
        else:
            tv = c.body(F.get("tmdb_tv", f"{tmdb}_en",
                              f"{TMDB}/tv/{tmdb}?api_key={key}&language=en-US&append_to_response=external_ids"))
            if not tv:
                verdict = "tmdb id не найден как сериал"
            else:
                tmdb_seasons = {x.get("season_number"): x.get("episode_count") for x in (tv.get("seasons") or [])}
                tvdb = (tv.get("external_ids") or {}).get("tvdb_id")
                mals = set()
                for e in kidx.get(tvdb, []) if tvdb else []:
                    mals.update(c.mal_ids(e["mal_id"]))
                verdict = ("подтверждено Kometa" if mal in mals else
                           "расхождение с Kometa" if mals else "нельзя проверить (нет в Kometa)")
        nm = (rel.get("name") or {})
        # проверка по структуре TMDB: есть ли сезон и помещаются ли серии (смещение + число серий релиза) в его длину
        fit, ksn, koff, tot = "", rule.get("season_number"), rule.get("episode_offset") or 0, rel.get("episodes_total")
        if isinstance(ksn, int) and tmdb_seasons:
            ec = tmdb_seasons.get(ksn)
            if ksn not in tmdb_seasons:
                fit = "сезона нет в TMDB"
            elif not isinstance(tot, int) or not ec:
                fit = "нет данных о числе серий"
            else:
                fit = "помещается" if koff + tot <= ec else f"не помещается ({koff}+{tot}>{ec})"
        rows.append({"release_id": rel.get("id"), "type": typ, "year": rel.get("year"), "en": nm.get("english"),
                     "mal": mal, "kino_tmdb": tmdb or "", "kino_type": ktype, "verdict": verdict,
                     "rules": len(rules), "map_tmdb": rule.get("tmdb_id", ""), "kino_season": rule.get("season_number", ""),
                     "kino_offset": rule.get("episode_offset", ""), "name_season": name_season(nm.get("english")), "fit": fit, "episodes_total": tot, "name_search_found": int(name_ok.get(str(rel.get("id")), False))})
        if rules and len(samples) < 4 and any(w in (nm.get("english") or "") for w in ("2nd Season", "Season 2", "Part 2", "3rd Season")):
            samples.append((nm.get("english"), tmdb, json.dumps(rule, ensure_ascii=False)[:400]))
    out = os.path.join(a.root, "kino_report.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)
    N = len(rows)
    cnt = {}
    for r in rows:
        cnt[r["verdict"]] = cnt.get(r["verdict"], 0) + 1
    log(f"\nРелизов с MAL id: {N}")
    for k, v in sorted(cnt.items(), key=lambda x: -x[1]):
        log(f"  {k}: {v}")
    tv = [r for r in rows if r["type"] != "MOVIE" and r["kino_type"] != "movie"]
    both = sum(1 for r in tv if r["verdict"] == "подтверждено Kometa" and r["name_search_found"])
    only_kino = sum(1 for r in tv if r["verdict"] == "подтверждено Kometa" and not r["name_search_found"])
    only_name = sum(1 for r in tv if r["verdict"] != "подтверждено Kometa" and r["name_search_found"])
    none = len(tv) - both - only_kino - only_name
    log(f"Не фильмы: {len(tv)}; верный сериал найден: и Kino, и поиском по названию {both}, только Kino {only_kino}, "
        f"только поиском по названию {only_name}, ни тем ни другим {none}")
    log("С правилами маппинга сезонов:", sum(1 for r in rows if r["rules"]), "из", N)
    withmap = [r for r in rows if r["rules"] and r["verdict"] != "фильм (не проверяем)"]
    tm = [r for r in withmap if r["kino_tmdb"] and r["map_tmdb"] and str(r["kino_tmdb"]) != str(r["map_tmdb"])]
    log(f"Карточка и маппинг дают разный TMDB id: {len(tm)} из {len(withmap)}")
    ss = [r for r in withmap if isinstance(r["kino_season"], int)]  # season_number бывает null
    nulls = [r for r in withmap if not isinstance(r["kino_season"], int)]
    if nulls:
        log(f"У Kino season_number пустой (null): {len(nulls)}; первые: {[r['en'] for r in nulls[:5]]}")
    agree = [r for r in ss if int(r["kino_season"]) == int(r["name_season"])]
    log(f"Сезон Kino совпал с сезоном из названия (грубая оценка по английскому названию): {len(agree)} из {len(ss)}; "
        f"сезон 1 у Kino: {sum(1 for r in ss if int(r['kino_season']) == 1)}, со смещением серий: {sum(1 for r in ss if isinstance(r['kino_offset'], int) and r['kino_offset'] != 0)}")
    dis = [r for r in ss if int(r["kino_season"]) != int(r["name_season"])]
    if dis:
        log("Сезон Kino != сезон из названия (первые 15): название | из названия | Kino season | offset")
        for r in dis[:15]:
            log(f"  {r['en']!r} | {r['name_season']} | {r['kino_season']} | {r['kino_offset']}")
    fits = {}
    for r in rows:
        if r["fit"]:
            k = "не помещается" if r["fit"].startswith("не помещается") else r["fit"]
            fits[k] = fits.get(k, 0) + 1
    log("Правило Kino против структуры TMDB (сезон существует, смещение + серии релиза <= серий сезона TMDB):", fits)
    bad_fit = [r for r in rows if r["fit"] and r["fit"] != "помещается" and r["fit"] != "нет данных о числе серий"]
    if bad_fit:
        log("Не сходится (первые 15): название | сезон Kino | смещение | серий в релизе | итог")
        for r in bad_fit[:15]:
            log(f"  {r['en']!r} | {r['kino_season']} | {r['kino_offset']} | {r['episodes_total']} | {r['fit']}")
    for title, vv in (("нет ответа Kino", lambda r: r["verdict"].startswith("нет ответа")),
                      ("tmdb id не найден как сериал", lambda r: r["verdict"] == "tmdb id не найден как сериал"),
                      ("нет в Kometa (не проверить)", lambda r: r["verdict"].startswith("нельзя проверить")),
                      ("карточка и маппинг дают разный TMDB id", lambda r: r["kino_tmdb"] and r["map_tmdb"] and str(r["kino_tmdb"]) != str(r["map_tmdb"]))):
        xs = [r for r in rows if vv(r)]
        if xs:
            log(f"\n{title} ({len(xs)}), первые 8: тип | год | название | kino tmdb | маппинг tmdb")
            for r in xs[:8]:
                log(f"  {r['type']} | {r['year']} | {r['en']!r} | {r['kino_tmdb']} | {r['map_tmdb']}")
    nulls_t = {}
    for r in rows:
        if r["rules"] and not isinstance(r["kino_season"], int):
            nulls_t[r["type"]] = nulls_t.get(r["type"], 0) + 1
    log("Правило без season_number по типам релиза:", nulls_t)
    for en, t, js in samples:
        log(f"\nпример маппинга: {en!r} (TMDB {t}): {js}")
    bad = [r for r in rows if r["verdict"] == "расхождение с Kometa"][:10]
    if bad:
        log("\nРасхождения (первые 10):")
        for r in bad:
            log(f"  {r['release_id']} {r['en']!r} MAL {r['mal']} -> Kino TMDB {r['kino_tmdb']}")
    log("Отчёт:", out)


# ---------------------------------------------------------------- обратное направление: TMDB -> MAL (Kino) -> релиз AniLiberty (индекс каталога)
def load_index(F, a):
    rels = []
    for pg in range(1, a.index_pages + 1):
        rels += page_items(body(F.cached("aniliberty_catalog", f"p{pg}_l{a.limit}")))
    idx = {}
    for r in rels:
        mal = (r.get("mal") or {}).get("id")
        if mal:
            idx.setdefault(mal, []).append(r)
    return rels, idx


def names_ids(a):
    pth = os.path.join(a.data, a.names_snapshot, "names_sample.json")
    if not os.path.exists(pth):
        sys.exit(f"нет {pth}: нужна выборка TMDB из anilib_names.py run")
    return json.load(open(pth))


def stage_reverse(F, a):
    key = a.kinoapi_key
    if not key:
        sys.exit("нет ключа Kino API: export KINOAPI_KEY=... в этой же сессии терминала")
    h = {"Authorization": f"Bearer {key}"}
    ids = names_ids(a)
    shown = False
    for i, tid in enumerate(ids, 1):
        r = F.get("kinoapi", f"tmap_{tid}", f"{KINO}/anime/mappings/by/tmdb/{tid}?type=tv", headers=h)
        if r.get("status") in (401, 403):
            log(f"Kino API: отказ доступа ({r.get('status')}), проверьте ключ"); return
        if not shown and r.get("status") == 200:
            shown = True
            log("структура ответа by/tmdb:", json.dumps(shape(r.get("body")), ensure_ascii=False)[:1500])
        if i % 50 == 0 or i == len(ids):
            log(f"[{i}/{len(ids)}] Kino API (by/tmdb)")


def stage_reversereport(F, a):
    rels, idx = load_index(F, a)
    log(f"Индекс каталога AniLiberty: релизов {len(rels)}, с MAL id {sum(len(v) for v in idx.values())}, "
        f"уникальных MAL id {len(idx)}, MAL id с несколькими релизами {sum(1 for v in idx.values() if len(v) > 1)}")
    if len(rels) < 1800:
        log("ВНИМАНИЕ: каталог загружен не полностью (в нём 1892 релиза): запустите fetch с --pages 38")
    ids = names_ids(a)
    N = F2 = c.Fetcher(os.path.join(a.data, a.names_snapshot))
    found_names = {}
    pr = os.path.join(a.data, a.names_snapshot, "names_report.csv")
    if os.path.exists(pr):
        for r in csv.DictReader(open(pr, encoding="utf-8")):
            found_names[int(r["tmdb_id"])] = r["any_match"] == "1"
    cat, rows, rules_total, rules_in = {}, [], 0, 0
    for tid in ids:
        rec = F.cached("kinoapi", f"tmap_{tid}")
        st = (rec or {}).get("status")
        tv = c.body(F2.cached("tmdb_tv", f"{tid}_en")) or {}
        name, year = tv.get("name"), (tv.get("first_air_date") or "")[:4]
        rules = map_rules(rec.get("body")) if rec and st == 200 else []
        mals = []
        for r in rules:
            for m in (c.mal_ids(r["mal_id"]) if r.get("mal_id") else []):
                if m not in mals:
                    mals.append(m)
        hit = [m for m in mals if m in idx]
        rules_total += len(mals); rules_in += len(hit)
        if st != 200:
            k = f"нет ответа Kino (HTTP {st})"
        elif not mals:
            k = "в правилах нет MAL id"
        elif not hit:
            k = "ни один MAL id нет в каталоге AniLiberty"
        elif len(hit) < len(mals):
            k = "часть MAL id (сезонов) есть в каталоге"
        else:
            k = "все MAL id есть в каталоге"
        cat[k] = cat.get(k, 0) + 1
        rows.append({"tmdb_id": tid, "name": name, "year": year, "verdict": k, "mal_ids": len(mals), "mal_in_catalog": len(hit),
                     "name_search_found": int(found_names.get(tid, False))})
    out = os.path.join(a.root, "reverse_report.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)
    total = len(rows)
    log(f"\nТайтлов TMDB: {total}")
    for k, v in sorted(cat.items(), key=lambda x: -x[1]):
        log(f"  {k}: {v}")
    anyhit = [r for r in rows if r["mal_in_catalog"]]
    log(f"Есть в AniLiberty по MAL id (хотя бы один сезон): {len(anyhit)} ({100 * len(anyhit) // max(total, 1)}%); "
        f"MAL id в правилах всего {rules_total}, из них в каталоге {rules_in}")
    if found_names:
        both = sum(1 for r in anyhit if r["name_search_found"])
        log(f"Сравнение с поиском по названиям (прежний тест, {sum(found_names.values())} найдено): оба {both}, "
            f"только индекс MAL {len(anyhit) - both}, только названия {sum(1 for r in rows if r['name_search_found'] and not r['mal_in_catalog'])}")
    nf = [r for r in rows if r["name_search_found"] and not r["mal_in_catalog"]][:10]
    if nf:
        log("\nНайдены поиском по названию, но не по MAL (первые 10): TMDB | год | verdict")
        for r in nf:
            log(f"  {r['tmdb_id']} {r['name']!r} | {r['year']} | {r['verdict']}")
    ni = [r for r in rows if r["verdict"].startswith("ни один")][:15]
    if ni:
        log("\nНет в каталоге AniLiberty (первые 15): TMDB | год | название")
        for r in ni:
            log(f"  {r['tmdb_id']} | {r['year']} | {r['name']!r}")
    log("Отчёт:", out)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("stage", choices=["fetch", "match", "report", "all", "kino", "kinoreport", "reverse", "reversereport"])
    p.add_argument("--data", default="data")
    p.add_argument("--snapshot", default="catalog")
    p.add_argument("--tmdb-key", default=os.environ.get("TMDB_KEY", c.DEFAULT_KEY))
    p.add_argument("--pages", type=int, default=4, help="сколько страниц каталога AniLiberty брать")
    p.add_argument("--limit", type=int, default=50, help="релизов на страницу (проверьте, что API принимает)")
    p.add_argument("--alt-queries", type=int, default=2, help="сколько альтернативных названий релиза отправлять в TMDB")
    p.add_argument("--top", type=int, default=5, help="сколько результатов TMDB брать на запрос")
    p.add_argument("--kinoapi-key", default=os.environ.get("KINOAPI_KEY"), help="ключ Kino API (лучше через KINOAPI_KEY)")
    p.add_argument("--index-pages", type=int, default=38, help="страниц каталога AniLiberty для индекса (limit 50, всего 38)")
    p.add_argument("--names-snapshot", default="names", help="снимок с выборкой TMDB от anilib_names.py (names_sample.json)")
    p.add_argument("--refresh", action="store_true")
    a = p.parse_args()
    c.install_family_switch()
    a.root = os.path.join(a.data, a.snapshot)
    os.makedirs(a.root, exist_ok=True)
    F = c.Fetcher(a.root, a.refresh, [])
    try:
        for st in (["fetch", "match", "report"] if a.stage == "all" else [a.stage]):
            {"fetch": stage_fetch, "match": stage_match, "report": stage_report, "kino": stage_kino, "kinoreport": stage_kinoreport, "reverse": stage_reverse, "reversereport": stage_reversereport}[st](F, a)
    except n.Blocked as e:
        log(str(e)); sys.exit(2)
    log("запросов по источникам:", json.dumps(F.stats, ensure_ascii=False))


if __name__ == "__main__":
    main()
