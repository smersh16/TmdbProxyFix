#!/usr/bin/env python3
"""Анализ снимка, собранного collect.py. Новых запросов не делает.

Выход в <data>/<снимок>/:
  seasons.csv    — строка на сезон TMDB (этапы 1, 2, 4 программы);
  balancers.csv  — строка на (тайтл, балансер, сезон) (этап 3);
  summary.md     — сводка по группам (Q1–Q5).

  python3 analyze.py --snapshot 2026-12-01
"""
import argparse, csv, datetime, glob, json, os, re
from collections import defaultdict

STUB_RU = re.compile(r"^\s*(эпизод|серия)\s*\d+\s*$", re.I)
STUB_EN = re.compile(r"^\s*episode\s*\d+\s*$", re.I)
IVI_RE = re.compile(r'posterUprightDetailBlock__titleText"[^>]*>([^<]*)<')
SPLIT_DAYS = 90  # порог разреза сезона в Lampa (tmdb.js), F1


def load(root, source, key):
    p = os.path.join(root, "raw", source, re.sub(r"[^\w.-]+", "_", str(key))[:150] + ".json")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        rec = json.load(f)
    return rec.get("body") if rec.get("status") == 200 else None


def records(root, source):
    for p in sorted(glob.glob(os.path.join(root, "raw", source, "*.json"))):
        with open(p, encoding="utf-8") as f:
            yield json.load(f)


def date(s):
    try:
        return datetime.date.fromisoformat((s or "")[:10])
    except ValueError:
        return None


def is_anime(tv):
    if not tv or tv.get("original_language") not in ("ja", "zh", "ko"):
        return False
    if any(g.get("id") == 16 for g in tv.get("genres") or []):
        return True
    return any(k.get("name") == "anime" for k in ((tv.get("keywords") or {}).get("results") or []))


def lampa_split(eps):
    """Индекс первой серии второй части, если между соседними датами больше SPLIT_DAYS (повтор логики tmdb.js)."""
    prev = None
    for i, e in enumerate(eps):
        d = date(e.get("air_date"))
        if d and prev and (d - prev).days > SPLIT_DAYS:
            return i
        if d:
            prev = d
    return None


def ivi_season(root, tid, season):
    """Лучший результат ivi для сезона: (число серий, число настоящих названий)."""
    best = None
    for rec in records(root, "ivi"):
        if rec.get("status") != 200 or not isinstance(rec.get("body"), str):
            continue
        u = rec.get("url", "")
        if f"/season{season}" not in u and not (season == 1 and not re.search(r"/season\d+$", u)):
            continue
        # ключ файла содержит tmdb_id; url хранит путь — проверяем принадлежность по имени файла не можем,
        # поэтому сопоставляем через список ссылок тайтла (см. ivi_links)
        if u.rstrip("/").rsplit("/season", 1)[0] not in IVI_LINKS.get(tid, set()):
            continue
        nums, names = [], 0
        for t in IVI_RE.findall(rec["body"]):
            m = re.match(r"\s*(\d+)\.\s*(.*)", t)
            if m:
                nums.append(int(m.group(1)))
                if m.group(2).strip() and not STUB_RU.match(m.group(2)) and not re.match(r"^\s*Серия\s*\d+", m.group(2)):
                    names += 1
        if nums:
            cand = (max(nums), names)
            if best is None or cand[1] > best[1]:
                best = cand
    return best


IVI_LINKS = defaultdict(set)


def collect_ivi_links(root):
    for p in glob.glob(os.path.join(root, "raw", "ivi", "*_base.json")):
        with open(p, encoding="utf-8") as f:
            rec = json.load(f)
        tid = os.path.basename(p).split("_", 1)[0]
        if tid.isdigit():
            IVI_LINKS[int(tid)].add(rec.get("url", "").rstrip("/"))


def tvmaze_counts(root, tv, today):
    ext = tv.get("external_ids") or {}
    show = None
    if ext.get("imdb_id"):
        show = load(root, "tvmaze_lookup", f"imdb_{ext['imdb_id']}")
    if not show and ext.get("tvdb_id"):
        show = load(root, "tvmaze_lookup", f"tvdb_{ext['tvdb_id']}")
    if not show:
        return None
    eps = load(root, "tvmaze_episodes", str(show["id"])) or []
    out = defaultdict(lambda: [0, 0])  # сезон -> [всего регулярных, вышло]
    for e in eps:
        if e.get("type") not in (None, "regular") or e.get("number") is None:
            continue
        out[e["season"]][0] += 1
        d = date(e.get("airdate"))
        if d and d <= today:
            out[e["season"]][1] += 1
    return out


def shiki_for(root, tv, en):
    """Записи Shikimori, точно совпавшие с названием, и их франшиза (tv/ona)."""
    def norm(s):
        return " ".join(re.findall(r"\w+", (s or "").lower().replace("ё", "е")))
    found = {}
    for q in (tv.get("name"), tv.get("original_name"), (en or {}).get("name")):
        if not q:
            continue
        b = load(root, "shikimori", f"search_{q}")
        for x in (((b or {}).get("data") or {}).get("animes") or []) if isinstance(b, dict) else []:
            vals = [x.get("russian"), x.get("licenseNameRu"), x.get("name"), x.get("english"), x.get("japanese")] + (x.get("synonyms") or [])
            if norm(q) in {norm(v) for v in vals if v}:
                found[int(x["id"])] = x
    fr = {}
    for x in found.values():
        if x.get("franchise"):
            b = load(root, "shikimori", f"franchise_{x['franchise']}")
            for y in (((b or {}).get("data") or {}).get("animes") or []) if isinstance(b, dict) else []:
                if y.get("kind") in ("tv", "ona"):
                    fr[int(y["id"])] = y
    return found, fr


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="data")
    p.add_argument("--snapshot", default=datetime.date.today().isoformat())
    a = p.parse_args()
    root = os.path.join(a.data, a.snapshot)
    with open(os.path.join(root, "sample.json"), encoding="utf-8") as f:
        sample = json.load(f)
    today = date(a.snapshot) or datetime.date.today()
    collect_ivi_links(root)

    titles, seen = [], set()
    for g, ids in list(sample["groups"].items()) + [("K", sample["control"])]:
        for i in ids:
            if i not in seen:
                seen.add(i); titles.append((g, i))

    rows = []
    for g, tid in titles:
        tv = load(root, "tmdb_tv", f"{tid}_ru")
        if not tv:
            continue
        en = load(root, "tmdb_tv", f"{tid}_en")
        cub = load(root, "cub_tv", str(tid))
        cub_ec = {s["season_number"]: s.get("episode_count") for s in (cub or {}).get("seasons") or []}
        tvm = tvmaze_counts(root, tv, today)
        anime = is_anime(tv)
        shiki_found, shiki_fr = shiki_for(root, tv, en) if anime else ({}, {})
        real = [x["season_number"] for x in tv.get("seasons") or [] if x["season_number"] > 0]
        last_season = max(real) if real else 0
        returning = tv.get("status") in ("Returning Series", "In Production", "Planned", "Pilot")
        for s in tv.get("seasons") or []:
            n = s["season_number"]
            ru = load(root, "tmdb_season", f"{tid}_{n}_ru") or {}
            enp = load(root, "tmdb_season", f"{tid}_{n}_en-US") or {}
            eps = ru.get("episodes") or []
            en_names = {e.get("episode_number"): e.get("name") for e in enp.get("episodes") or []}
            aired = [e for e in eps if date(e.get("air_date")) and date(e["air_date"]) <= today]
            last_aired = max((date(e["air_date"]) for e in aired), default=None)
            recent = bool(last_aired and (today - last_aired).days <= 120)
            # «выходит»: есть невышедшие серии, либо сериал продолжается, это последний сезон и серии выходили недавно
            ongoing = int(len(eps) > len(aired) or (returning and n > 0 and n == last_season and recent))
            fin = [i for i, e in enumerate(eps) if e.get("episode_type") == "finale"]
            split = lampa_split(eps)
            stubs_ru = sum(1 for e in eps if not (e.get("name") or "").strip() or STUB_RU.match(e.get("name") or ""))
            stubs_en = sum(1 for e in eps if not (en_names.get(e.get("episode_number")) or "").strip()
                           or STUB_EN.match(en_names.get(e.get("episode_number")) or "")) if en_names else ""
            nums = [e.get("episode_number") for e in eps]
            iv = ivi_season(root, tid, n) if anime and n > 0 else None
            rows.append({
                "group": g, "tmdb_id": tid, "name": tv.get("name"), "anime": int(anime), "season": n,
                "show_status": tv.get("status") or "", "ongoing": ongoing,
                "ec_api": s.get("episode_count"), "ec_cub": cub_ec.get(n, ""),
                "list_len": len(eps), "aired": len(aired), "future": len(eps) - len(aired),
                "num_first": min(nums) if nums else "", "num_last": max(nums) if nums else "",
                "num_gaps": (max(nums) - min(nums) + 1 - len(set(nums))) if nums else "",
                "stubs_ru": stubs_ru, "stubs_en": stubs_en,
                "no_still": sum(1 for e in eps if not e.get("still_path")),
                "finale_inside": int(any(i < len(eps) - 1 for i in fin)),
                "lampa_split_at": split if split is not None else "",
                "tvmaze_total": tvm[n][0] if tvm and n in tvm else "",
                "tvmaze_aired": tvm[n][1] if tvm and n in tvm else "",
                "tvmaze_found": "" if anime else int(tvm is not None),
                "shiki_found": len(shiki_found) if anime else "",
                "shiki_franchise_tv": len(shiki_fr) if anime else "",
                "shiki_franchise_eps": sum((x.get("episodes") or x.get("episodesAired") or 0) for x in shiki_fr.values()) if anime else "",
                "ivi_count": iv[0] if iv else "", "ivi_names": iv[1] if iv else "",
            })

    cols = list(rows[0].keys()) if rows else []
    with open(os.path.join(root, "seasons.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, cols); w.writeheader(); w.writerows(rows)

    # ---------------- балансеры
    tmdb_len = {(r["tmdb_id"], r["season"]): (r["list_len"], r["aired"]) for r in rows}
    ongoing_of = {(r["tmdb_id"], r["season"]): r["ongoing"] for r in rows}
    brow = []
    for rec in records(root, "lampac_balancer"):
        meta = rec.get("meta") or {}
        b = rec.get("body")
        base = {"tmdb_id": meta.get("tmdb_id"), "balancer": meta.get("balancer"), "req_season": meta.get("season") or ""}
        if rec.get("status") != 200:
            brow.append(dict(base, status=f"http {rec.get('status')}")); continue
        if not isinstance(b, dict):
            brow.append(dict(base, status="html" if isinstance(b, str) and "<" in b else "not json")); continue
        t = b.get("type") or ("empty" if not b else "unknown")
        if t == "season":
            brow.append(dict(base, status="season", seasons=len(b.get("data") or []),
                             season_ids=" ".join(str(x.get("id")) for x in b.get("data") or [])))
        elif t == "episode":
            by_s = defaultdict(list)
            for e in b.get("data") or []:
                by_s[e.get("s") or meta.get("season") or 0].append(e.get("e") or 0)
            voices = b.get("voice") or []
            active = next((v.get("name") for v in voices if v.get("active")), "")
            for s, es in sorted(by_s.items()):
                tl = tmdb_len.get((meta.get("tmdb_id"), s), ("", ""))
                zeros = sum(1 for x in es if not x)        # серии без распознанного номера
                es_set = sorted({x for x in es if x})
                k = len(es_set)
                contiguous = k > 0 and es_set == list(range(1, k + 1))
                og = ongoing_of.get((meta.get("tmdb_id"), s))
                if tl[1] == "" or og is None:
                    rule, compat = "", ""
                elif og:       # выходит: номера 1..k подряд и k не больше вышедших (+1 на часовой пояс)
                    rule, compat = "prefix", int(contiguous and k <= tl[1] + 1)
                else:          # завершён: ровно 1..N, N = вышло в TMDB
                    rule, compat = "equal", int(contiguous and k == tl[1])
                brow.append(dict(base, status="episode", s=s, count=len(es_set), e_zero=zeros,
                                 ongoing="" if og is None else og, rule=rule, compat=compat,
                                 e_min=es_set[0] if es_set else "", e_max=es_set[-1] if es_set else "",
                                 e_gaps=(es_set[-1] - es_set[0] + 1 - len(es_set)) if es_set else "",
                                 voices=len(voices), active_voice=active,
                                 tmdb_list=tl[0], tmdb_aired=tl[1],
                                 match_aired=int(tl[1] != "" and len(es_set) == tl[1]),
                                 match_numbers=int(tl[1] != "" and es_set == list(range(1, tl[1] + 1)))))
        else:
            brow.append(dict(base, status=t))
    bcols = ["tmdb_id", "balancer", "req_season", "status", "seasons", "season_ids", "s", "count", "e_min", "e_max",
             "e_gaps", "e_zero", "voices", "active_voice", "tmdb_list", "tmdb_aired", "match_aired", "match_numbers",
             "ongoing", "rule", "compat"]
    with open(os.path.join(root, "balancers.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, bcols, extrasaction="ignore"); w.writeheader(); w.writerows(brow)

    # ---------------- сводка
    def pct(x, n):
        return f"{x}/{n} ({100 * x // n}%)" if n else "—"

    out = [f"# Сводка снимка {a.snapshot}", "",
           "Сезоны с номером > 0. Доли — от сезонов группы, где поле применимо.", "",
           "| Группа | Тайтлов | Сезонов | ec≠длины списка (Q2) | cub≠api (Q2) | разрез Lampa (Q3) | finale внутри (Q3) | есть будущие | заглушки ru (Q5) | заглушки en | TVmaze: вышло совпало (Q1) | ivi закрыл заглушки (Q5) |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for g in ["A", "B", "C", "D", "K"]:
        rs = [r for r in rows if r["group"] == g and r["season"] > 0]
        if not rs:
            continue
        cubbed = [r for r in rs if r["ec_cub"] != ""]
        tvm = [r for r in rs if r["tvmaze_aired"] != ""]
        stub = [r for r in rs if r["stubs_ru"] > 0]
        ivi_ok = [r for r in stub if r["ivi_count"] != "" and r["ivi_count"] == r["list_len"] and r["ivi_names"]]
        out.append("| " + " | ".join([
            g, str(len({r["tmdb_id"] for r in rs})), str(len(rs)),
            pct(sum(r["ec_api"] != r["list_len"] for r in rs), len(rs)),
            pct(sum(r["ec_cub"] != r["ec_api"] for r in cubbed), len(cubbed)),
            pct(sum(r["lampa_split_at"] != "" for r in rs), len(rs)),
            pct(sum(r["finale_inside"] for r in rs), len(rs)),
            pct(sum(r["future"] > 0 for r in rs), len(rs)),
            pct(len(stub), len(rs)),
            pct(sum(r["stubs_en"] != "" and r["stubs_en"] > 0 for r in rs), sum(r["stubs_en"] != "" for r in rs)),
            pct(sum(r["tvmaze_aired"] == r["aired"] for r in tvm), len(tvm)),
            pct(len(ivi_ok), len(stub)) if g in ("C", "K") else "—",
        ]) + " |")

    ep = [r for r in brow if r.get("status") == "episode"]
    out += ["", "## Балансеры (Q4)", "",
            "| Балансер | Сезонов с сериями | число = вышло в TMDB | номера 1..N как в TMDB | ответов-ошибок |",
            "|---|---|---|---|---|"]
    for name in sorted({r["balancer"] for r in brow if r.get("balancer")}):
        e = [r for r in ep if r["balancer"] == name]
        bad = [r for r in brow if r["balancer"] == name and r.get("status") not in ("episode", "season")]
        out.append(f"| {name} | {len(e)} | {pct(sum(r['match_aired'] for r in e), len(e))} | "
                   f"{pct(sum(r['match_numbers'] for r in e), len(e))} | {len(bad)} |")

    # правило подстановки: завершён — ровно 1..N; выходит — 1..k подряд, k ≤ вышло+1
    MAIN = {"aladin", "gencit", "hdvb", "mirage", "veoveo", "vibix", "flixcdn", "cdnvideohub"}  # phantom/spectre = копия mirage (гипотеза)
    grp = {(r["tmdb_id"], r["season"]): (r["group"], r["name"]) for r in rows}
    cnt = defaultdict(dict); okm = defaultdict(dict)
    for r in ep:
        if r["compat"] != "" and r["balancer"] in MAIN:
            cnt[(r["tmdb_id"], r["s"])][r["balancer"]] = r["count"]
            okm[(r["tmdb_id"], r["s"])][r["balancer"]] = r["compat"]
    out += ["", "## Правило подстановки TMDB (завершён: ровно 1..N; выходит: 1..k подряд, k ≤ вышло+1)", "",
            "Основные балансеры: " + ", ".join(sorted(MAIN)) + ". Класс сезона — по большинству балансеров с ответом (нужно ≥3).", "",
            "### По балансерам (строгое равенство числу вышедших серий → правило)", "",
            "| Балансер | строго | завершённые: правило | выходящие: правило |", "|---|---|---|---|"]
    for name in sorted({r["balancer"] for r in ep}):
        e = [r for r in ep if r["balancer"] == name and r["compat"] != ""]
        fin_ = [r for r in e if r["rule"] == "equal"]; og_ = [r for r in e if r["rule"] == "prefix"]
        out.append(f"| {name} | {pct(sum(r['match_aired'] for r in e), len(e))} | "
                   f"{pct(sum(r['compat'] for r in fin_), len(fin_))} | {pct(sum(r['compat'] for r in og_), len(og_))} |")
    classes = defaultdict(lambda: defaultdict(int)); contested = []
    for key, d in okm.items():
        g, nm = grp.get(key, ("?", ""))
        og = ongoing_of.get(key)
        n, ok = len(d), sum(d.values())
        c = "мало балансеров (<3)" if n < 3 else "все совместимы" if ok == n else "большинство совместимо" if ok * 2 > n else "спорный"
        classes[(g, "выходит" if og else "завершён")][c] += 1
        if c == "спорный":
            contested.append((g, key[0], nm, key[1], "выходит" if og else "завершён", dict(sorted(cnt[key].items())), tmdb_len.get(key, ("", ""))[1]))
    out += ["", "### Классы сезонов", "", "| Группа | Сезон | всего | все совместимы | большинство | спорный | мало балансеров |", "|---|---|---|---|---|---|---|"]
    for (g, st), d in sorted(classes.items()):
        tot = sum(d.values())
        out.append(f"| {g} | {st} | {tot} | {d['все совместимы']} | {d['большинство совместимо']} | {d['спорный']} | {d['мало балансеров (<3)']} |")
    out += ["", "### Спорные сезоны (большинство балансеров несовместимо с TMDB)", ""]
    for g, t, nm, sn, st, counts, aired in sorted(contested)[:120]:
        out.append(f"- {g} {t} {nm} S{sn} ({st}): TMDB вышло {aired}; балансеры {counts}")

    out += ["", "## Расхождения для ручного разбора", ""]
    for r in rows:
        if r["season"] <= 0:
            continue
        why = []
        if r["ec_api"] != r["list_len"]: why.append(f"ec {r['ec_api']} ≠ список {r['list_len']}")
        if r["ec_cub"] != "" and r["ec_cub"] != r["ec_api"]: why.append(f"cub {r['ec_cub']} ≠ api {r['ec_api']}")
        if r["tvmaze_aired"] != "" and r["tvmaze_aired"] != r["aired"]: why.append(f"TVmaze вышло {r['tvmaze_aired']} ≠ TMDB {r['aired']}")
        if r["lampa_split_at"] != "": why.append(f"разрез Lampa на серии {r['lampa_split_at'] + 1}")
        if r["num_gaps"]: why.append(f"пропуски номеров {r['num_gaps']}")
        if why:
            out.append(f"- {r['group']} {r['tmdb_id']} {r['name']} S{r['season']}: " + "; ".join(why))

    # disputed.csv — вход для этапа tvdb: спорные сезоны и расхождения TMDB / TVmaze
    dis = {}
    for g, t, nm, sn, st, counts, aired in contested:
        dis[(t, sn)] = (g, nm, "спорный по балансерам")
    for r in rows:
        if r["season"] > 0 and r["tvmaze_aired"] != "" and r["tvmaze_aired"] != r["aired"]:
            dis.setdefault((r["tmdb_id"], r["season"]), (r["group"], r["name"], "TVmaze ≠ TMDB"))
    with open(os.path.join(root, "disputed.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["tmdb_id", "season", "group", "name", "reason"])
        for (t, sn), (g, nm, why) in sorted(dis.items()):
            w.writerow([t, sn, g, nm, why])

    with open(os.path.join(root, "summary.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    print(f"seasons.csv: {len(rows)}, balancers.csv: {len(brow)}, summary.md → {root}")


if __name__ == "__main__":
    main()
