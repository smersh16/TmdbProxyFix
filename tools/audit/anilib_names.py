#!/usr/bin/env python3
"""Тест совпадения английских названий TMDB и AniLiberty (с учётом альтернативных названий AniLiberty).

Этапы:
  probe   — один релиз AniLiberty: показать, какие поля есть в name (где лежат альтернативные названия)
  run     — выборка аниме из TMDB, поиск в AniLiberty, сопоставление, отчёт
  report  — только отчёт по уже собранным данным (запросов нет)

Лимиты (минимальный пауза между запросами к хосту):
  TMDB            0.10 с (около 10 запросов/с; у TMDB порог порядка 50/с)
  AniLiberty      0.50 с (2 запроса/с; опубликованный лимит не найден, значение осторожное)
  Kometa (GitHub) один файл
При трёх подряд ответах 403/429 от AniLiberty скрипт останавливается: всё полученное лежит в кеше,
повторный запуск продолжит с того же места (запросы из кеша не повторяются).

Примеры:
  python3 -u anilib_names.py probe --data data --snapshot names
  python3 -u anilib_names.py run --data data --snapshot names --count 300
  python3 anilib_names.py report --data data --snapshot names
"""
import argparse, csv, datetime, json, os, re, sys, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c

c.PAUSE["api.themoviedb.org"] = 0.10
c.PAUSE["api.anilibria.app"] = 0.50

TMDB, ANILIB = c.TMDB, c.ANILIB
log, body, norm = c.log, c.body, c.norm
LATIN = re.compile(r"[A-Za-z]")


class Blocked(Exception):
    pass


class Guard:
    """Останавливает работу после трёх подряд ответов 403/429 (защита от бана)."""
    def __init__(self):
        self.bad = 0

    def check(self, rec):
        st = (rec or {}).get("status")
        self.bad = self.bad + 1 if st in (403, 429) else 0
        if self.bad >= 3:
            raise Blocked("AniLiberty отвечает 403/429 три раза подряд: останавливаемся, повторите позже")
        return rec


# ---------------------------------------------------------------- разбор названий
def split_alt(v):
    """alternative может быть строкой или списком; строку делим по переводам строки, ';', '|' и ' / '."""
    if v is None:
        return []
    if isinstance(v, list):
        out = []
        for x in v:
            out += split_alt(x)
        return out
    if isinstance(v, dict):
        out = []
        for x in v.values():
            out += split_alt(x)
        return out
    # По OpenAPI name.alternative — одна строка через запятую («Война в Андерворлде, War of Underworld»).
    # Названия с запятой внутри ломаются при делении, поэтому в список кладём и целую строку.
    s = str(v).strip()
    parts = [p.strip() for p in re.split(r"[\n;|,]|\s/\s", s) if p.strip()]
    return ([s] if s and len(parts) > 1 else []) + parts


def anil_names(rel):
    """Название релиза AniLiberty: (english, [alternative...], [другие поля name])."""
    nm = (rel or {}).get("name") or {}
    en = nm.get("english")
    alt = split_alt(nm.get("alternative"))
    other = [k for k in nm if k not in ("main", "english", "alternative")]
    return en, alt, other


def tmdb_titles(en_tv, alt_titles):
    """Английские варианты названия сериала в TMDB: name (en-US) и латинские альтернативные названия."""
    out = []
    if en_tv:
        for k in ("name", "original_name"):
            v = en_tv.get(k)
            if v and LATIN.search(v) and v not in out:
                out.append(v)
    for x in ((alt_titles or {}).get("results") or []):
        v = x.get("title")
        if v and LATIN.search(v) and v not in out:
            out.append(v)
    return out


def match(a, t):
    """exact — равенство после нормализации; prefix — название AniLiberty начинается с названия TMDB
    (так работает поиск модуля: SearchNameTo.StartsWith(name, stitle))."""
    na, nt = norm(a), norm(t)
    if not na or not nt:
        return None
    if na == nt:
        return "exact"
    if na.startswith(nt + " ") or na.startswith(nt):
        return "prefix"
    return None


def best(anil_list, tmdb_list):
    """Лучшее совпадение: exact важнее prefix."""
    res = None
    for a in anil_list:
        for t in tmdb_list:
            m = match(a, t)
            if m == "exact":
                return "exact", a, t
            if m == "prefix" and res is None:
                res = ("prefix", a, t)
    return res


# ---------------------------------------------------------------- этапы
def stage_probe(F, a):
    g = Guard()
    q = a.probe_query
    r = g.check(F.get("aniliberty_search", q, f"{ANILIB}/app/search/releases?query={urllib.parse.quote(q)}"))
    b = body(r)
    if not isinstance(b, list) or not b:
        log("поиск:", r.get("status"), str(r.get("body"))[:300]); return
    log("поиск, поля первого элемента:", sorted(b[0].keys()))
    log("  name:", json.dumps(b[0].get("name"), ensure_ascii=False))
    rid = b[0]["id"]
    rel = body(g.check(F.get("aniliberty_release", str(rid), f"{ANILIB}/anime/releases/{rid}")))
    if not isinstance(rel, dict):
        log("релиз не получен"); return
    log("релиз, верхние поля:", sorted(rel.keys()))
    log("  name:", json.dumps(rel.get("name"), ensure_ascii=False))
    log("  year:", rel.get("year"), "| shikimori:", rel.get("shikimori"), "| mal:", rel.get("mal"))
    en, alt, other = anil_names(rel)
    log("  english:", en, "| alternative (разобрано):", alt, "| прочие поля name:", other)


def sample_ids(F, a, key):
    ids, page = [], 1
    while len(ids) < a.count and page <= 60:
        r = body(F.get("tmdb_discover", f"names_ja_anime_{page}",
                       f"{TMDB}/discover/tv?api_key={key}&sort_by=popularity.desc"
                       f"&with_original_language=ja&with_genres=16&vote_count.gte={a.min_votes}&page={page}"))
        page += 1
        if not r:
            break
        for x in r.get("results", []):
            if x["id"] not in ids and len(ids) < a.count:
                ids.append(x["id"])
        if page > r.get("total_pages", 1):
            break
    return ids


def stage_run(F, a):
    key = a.tmdb_key
    ids = sample_ids(F, a, key)
    log(f"выборка TMDB: {len(ids)} аниме")
    if a.kometa:
        c.stage_kometa(F, a)
    for n, tid in enumerate(ids, 1):
        F.get("tmdb_tv", f"{tid}_en", f"{TMDB}/tv/{tid}?api_key={key}&language=en-US&append_to_response=external_ids")
        F.get("tmdb_alt", str(tid), f"{TMDB}/tv/{tid}/alternative_titles?api_key={key}")
        if n % 50 == 0 or n == len(ids):
            log(f"[{n}/{len(ids)}] TMDB готово")
    with open(os.path.join(a.root, "names_sample.json"), "w") as f:
        json.dump(ids, f)

    g = Guard()
    for n, tid in enumerate(ids, 1):
        en_tv = body(F.cached("tmdb_tv", f"{tid}_en")) or {}
        titles = tmdb_titles(en_tv, body(F.cached("tmdb_alt", str(tid))))
        queries = []
        for t in titles:
            if t not in queries:
                queries.append(t)
            if len(queries) >= a.queries:
                break
        cand = {}
        for q in queries:
            r = g.check(F.get("aniliberty_search", q, f"{ANILIB}/app/search/releases?query={urllib.parse.quote(q)}"))
            for x in (body(r) if isinstance(body(r), list) else [])[:a.per_query]:
                cand[x["id"]] = 1
        for rid in list(cand)[:a.max_releases]:
            g.check(F.get("aniliberty_release", str(rid), f"{ANILIB}/anime/releases/{rid}"))
        if n % 25 == 0 or n == len(ids):
            log(f"[{n}/{len(ids)}] AniLiberty: запросов {F.stats.get('aniliberty_search', 0)}+{F.stats.get('aniliberty_release', 0)}")


# ---------------------------------------------------------------- отчёт
def kometa_mal(F, en_tv):
    """Эталон: MAL id по tvdb_id TMDB через таблицу Kometa (может быть пустым)."""
    tvdb = ((en_tv or {}).get("external_ids") or {}).get("tvdb_id")
    idx = c.kometa_by_tvdb(F)
    out = set()
    for e in idx.get(tvdb, []) if tvdb else []:
        out.update(c.mal_ids(e["mal_id"]))
    return out


def stage_report(F, a):
    p = os.path.join(a.root, "names_sample.json")
    if not os.path.exists(p):
        sys.exit("нет names_sample.json: сначала run")
    ids = json.load(open(p))
    rows, alt_field_seen = [], 0
    for tid in ids:
        en_tv = body(F.cached("tmdb_tv", f"{tid}_en")) or {}
        titles = tmdb_titles(en_tv, body(F.cached("tmdb_alt", str(tid))))
        truth = kometa_mal(F, en_tv)
        year = (en_tv.get("first_air_date") or "")[:4]
        queries = titles[:a.queries]
        cand = {}
        for q in queries:
            for x in (body(F.cached("aniliberty_search", q)) or []):
                if isinstance(x, dict):
                    cand[x["id"]] = x
        rels = []
        for rid in list(cand):
            rel = body(F.cached("aniliberty_release", str(rid))) if a.max_releases else None
            rels.append((rid, rel if isinstance(rel, dict) else cand[rid]))  # поиск отдаёт те же name/year/mal
        en_hit = alt_hit = None
        alt_only = False
        true_hit = None
        for rid, rel in rels:
            en, alt, other = anil_names(rel)
            if alt:
                alt_field_seen += 1
            m_en = best([en] if en else [], titles)
            m_alt = best(alt, titles)
            mal = (rel.get("mal") or {}).get("id")
            if mal and mal in truth:
                true_hit = true_hit or rid
            if m_en and (not en_hit or m_en[0] == "exact"):
                en_hit = (rid,) + m_en
            if m_alt and (not alt_hit or m_alt[0] == "exact"):
                alt_hit = (rid,) + m_alt
        any_hit = en_hit or alt_hit
        alt_only = bool(alt_hit and not en_hit)
        rows.append({
            "tmdb_id": tid, "name_en": en_tv.get("name"), "year": year, "tmdb_titles": len(titles),
            "candidates": len(cand), "releases_read": len(rels),
            "en_match": en_hit[1] if en_hit else "", "en_release": en_hit[0] if en_hit else "",
            "alt_match": alt_hit[1] if alt_hit else "", "alt_release": alt_hit[0] if alt_hit else "",
            "alt_only": int(alt_only), "any_match": int(bool(any_hit)),
            "truth_known": int(bool(truth)), "truth_release_found": true_hit or "",
            "truth_in_en_hit": int(bool(en_hit and true_hit and en_hit[0] in {r for r, rel in rels if (rel.get("mal") or {}).get("id") in truth})),
            "truth_in_any_hit": int(bool(any_hit and true_hit and any_hit[0] in {r for r, rel in rels if (rel.get("mal") or {}).get("id") in truth})),
            "wrong_en": int(bool(en_hit and truth and en_hit[0] not in {r for r, rel in rels if (rel.get("mal") or {}).get("id") in truth})),
            "wrong_any": int(bool(any_hit and truth and any_hit[0] not in {r for r, rel in rels if (rel.get("mal") or {}).get("id") in truth})),
        })
    out = os.path.join(a.root, "names_report.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)

    n = len(rows)
    def cnt(k, cond=lambda r: True):
        return sum(1 for r in rows if r[k] and cond(r))
    kn = [r for r in rows if r["truth_known"]]
    log(f"\nТайтлов TMDB: {n}; с эталоном (Kometa tvdb→mal): {len(kn)}; релизов с альтернативными названиями: {alt_field_seen}")
    log(f"Найден релиз по английскому названию: {cnt('en_match')} ({100*cnt('en_match')//max(n,1)}%)  "
        f"[exact {sum(1 for r in rows if r['en_match']=='exact')}, prefix {sum(1 for r in rows if r['en_match']=='prefix')}]")
    log(f"Найден по альтернативным: {cnt('alt_match')}; только по альтернативным (прибавка): {cnt('alt_only')}")
    log(f"Итого с альтернативными: {cnt('any_match')} ({100*cnt('any_match')//max(n,1)}%)")
    log(f"Не найдено вообще: {n - cnt('any_match')}")
    if kn:
        log(f"По эталону ({len(kn)}): верный релиз виден в выдаче у {sum(1 for r in kn if r['truth_release_found'])}; "
            f"совпадение en верное {sum(r['truth_in_en_hit'] for r in kn)}, ложное {sum(r['wrong_en'] for r in kn)}; "
            f"с альтернативными верное {sum(r['truth_in_any_hit'] for r in kn)}, ложное {sum(r['wrong_any'] for r in kn)}")
    log("Отчёт:", out)
    miss = [r for r in rows if not r["any_match"]][:40]
    if miss:
        log("\nНе найдены (первые 40):")
        for r in miss:
            log(f"  {r['tmdb_id']} {r['name_en']} ({r['year']}): кандидатов {r['candidates']}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("stage", choices=["probe", "run", "report"])
    p.add_argument("--data", default="data")
    p.add_argument("--snapshot", default="names")
    p.add_argument("--tmdb-key", default=os.environ.get("TMDB_KEY", c.DEFAULT_KEY))
    p.add_argument("--count", type=int, default=300, help="сколько аниме взять из TMDB (по популярности)")
    p.add_argument("--min-votes", type=int, default=30, help="vote_count.gte для выборки")
    p.add_argument("--queries", type=int, default=3, help="сколько названий TMDB отправлять в поиск AniLiberty на тайтл")
    p.add_argument("--per-query", type=int, default=5, help="сколько результатов поиска брать на запрос")
    p.add_argument("--max-releases", type=int, default=0, help="сколько полных релизов читать на тайтл (0 — не читать: name, year, mal уже есть в результатах поиска)")
    p.add_argument("--probe-query", default="Sousou no Frieren")
    p.add_argument("--no-kometa", dest="kometa", action="store_false", help="не скачивать таблицу Kometa (без эталона)")
    p.add_argument("--refresh", action="store_true")
    a = p.parse_args()
    c.install_family_switch()
    a.root = os.path.join(a.data, a.snapshot)
    os.makedirs(a.root, exist_ok=True)
    F = c.Fetcher(a.root, a.refresh, [])
    try:
        {"probe": stage_probe, "run": stage_run, "report": stage_report}[a.stage](F, a)
    except Blocked as e:
        log(str(e)); sys.exit(2)
    log("запросов по источникам:", json.dumps(F.stats, ensure_ascii=False))


if __name__ == "__main__":
    main()
