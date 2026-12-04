#!/usr/bin/env python3
"""Сбор данных для проверки достоверности TMDB (сезоны, число серий, названия).

Только чтение: ничего не меняет ни в источниках, ни в Lampac. Все ответы сохраняются
как есть в <data>/<снимок>/raw/<источник>/..., повторный запуск берёт их с диска
(--refresh перезапрашивает). Программа: claude/tmdb-validation-program.md в проекте.

Этапы (--stages, через запятую): sample, tmdb, tvmaze, kometa, shikimori, ivi,
aniliberty, jikan, animeapi, balancers, tvdb, groups, kinoapi. По умолчанию все, кроме animeapi, balancers, tvdb, groups и kinoapi
(tvdb — страницы сайта thetvdb.com только для спорных сезонов из disputed.csv; сначала analyze.py).

Примеры:
  python3 -u collect.py --per-group 50
  python3 -u collect.py --stages balancers --lampac http://127.0.0.1:9118 \
      --account "account_email=me@example.com&uid=abc" --balancer-titles control,5
"""
import argparse, datetime, hashlib, json, os, re, sys, time
import urllib.error, urllib.parse, urllib.request

TMDB = "https://api.themoviedb.org/3"
TVMAZE = "https://api.tvmaze.com"
SHIKI = "https://shikimori.io/api"
JIKAN = "https://api.jikan.moe/v4"
ANILIB = "https://api.anilibria.app/api/v1"
KOMETA = "https://raw.githubusercontent.com/Kometa-Team/Anime-IDs/master/anime_ids.json"
ANIMEAPI = "https://animeapi.my.id"
DEFAULT_KEY = "4ef0d7355d9ffb5151e987764708ce96"  # cub.api_key по умолчанию в Lampac (CoreInit)

# Минимальный интервал между запросами к хосту, секунды (правила и лимиты источников).
PAUSE = {
    "api.themoviedb.org": 0.05,
    "api.tvmaze.com": 0.55,        # 20 запросов / 10 с
    "shikimori.io": 0.75,          # 5/с и 90/мин; User-Agent = имя OAuth-приложения
    "api.jikan.moe": 1.05,         # 3/с и 60/мин
    "api.anilibria.app": 0.5,
    "www.ivi.ru": 1.0, "www.ivi.tv": 1.0, "ivi.ru": 1.0, "ivi.tv": 1.0,
    "kinoapi.lampac.dev": 0.2,    # лимит сервиса 8 запросов/с на IP
    "www.thetvdb.com": 4.0,       # сайт, не API: редкие запросы только по спорным сезонам
    "animeapi.my.id": 21.0,        # публичный сервер: 30 запросов / 10 мин
}
LOCAL_PAUSE = 0.35                 # Lampac: WAF около 10 запросов/с на IP

CONTROL = [91768, 45790, 37807, 285899, 260823, 1399, 1396, 60572]
CONTROL_SEARCH = [("The Chelsea Detective", None), ("Kusuriya no Hitorigoto", "ja")]

GROUPS = {
    # A — западные сериалы, B — западные мультсериалы, C — аниме, D — дорамы (ko/zh)
    "A": "with_origin_country=US|GB&without_genres=16,10764,10767,10763&vote_count.gte=300",
    "B": "with_origin_country=US|GB|CA|FR&with_genres=16&vote_count.gte=100",
    "C": "with_original_language=ja&with_genres=16&vote_count.gte=80",
    "D": "with_original_language=ko|zh&without_genres=16,10764,10767,10763&vote_count.gte=50",
}

# Маршруты lite/<имя> модулей Modules/OnlineRUS и Modules/OnlineAnime (smersh16/lampac main d3d96a6)
ONLINE_RUS = "aladin cdnvideohub collaps fancdn flixcdn gencit hdvb kinobase kinogo kinoteatrkg kinotochka leproduction lordfilm mirage ninepeso phantom pizdatoehd redheadsound rudub rutubemovie spectre veoveo vibix videodb videoseed vkmovie zetflix zetflixdb".split()
ONLINE_ANIME = "ailiberty anidub aniliberty anilibria animebesst animedia animego animelib animeon animevost dreamerscast kodik mikai moonanime".split()

SECRET_RE = re.compile(r"(api_key|account_email|uid|token|cub_id)=[^&]*")


FAMILY = {}  # хост -> socket.AF_INET / AF_INET6 / 0 (любой); переключается после сбоя соединения


def install_family_switch():
    """Python не пробует второй протокол при зависшем TLS (curl пробует). Помним семейство адресов по хосту."""
    import socket
    orig = socket.getaddrinfo
    socket.getaddrinfo = lambda host, port, family=0, *a, **k: orig(host, port, FAMILY.get(host, family), *a, **k)


def next_family(host):
    import socket
    FAMILY[host] = {0: socket.AF_INET6, socket.AF_INET6: socket.AF_INET, socket.AF_INET: 0}[FAMILY.get(host, 0)]


def log(*a):
    print(*a, flush=True)


class Fetcher:
    def __init__(self, root, refresh=False, local_hosts=()):
        self.root, self.refresh, self.local_hosts = root, refresh, set(local_hosts)
        self.last = {}
        self.stats = {}
        self.budget = 250          # уникальных запросов к Lampac за календарный час (лимит аккаунта maxrequest_hour = 400)
        self.hour = None
        self.used = 0

    def path(self, source, key):
        safe = re.sub(r"[^\w.-]+", "_", str(key))[:150]
        if len(str(key)) > 150:
            safe += "_" + hashlib.sha1(str(key).encode()).hexdigest()[:10]
        return os.path.join(self.root, "raw", source, safe + ".json")

    def cached(self, source, key):
        p = self.path(source, key)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        return None

    def _wait(self, host):
        pause = LOCAL_PAUSE if host in self.local_hosts else PAUSE.get(host, 0.3)
        wait = self.last.get(host, 0) + pause - time.time()
        if wait > 0:
            time.sleep(wait)
        self.last[host] = time.time()

    def _sleep_to_next_hour(self, why):
        now = datetime.datetime.now()
        nxt = (now.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1, seconds=10))
        sec = (nxt - now).total_seconds()
        log(f"Lampac: {why}; ждём до {nxt:%H:%M:%S} ({int(sec // 60)} мин)")
        time.sleep(sec)
        self.hour, self.used = None, 0

    def _lampac_budget(self):
        now = datetime.datetime.now()
        key = (now.date(), now.hour)
        if key != self.hour:
            self.hour, self.used = key, 0
        if self.used >= self.budget:
            self._sleep_to_next_hour(f"исчерпан бюджет {self.budget} запросов/час")
            self.hour, self.used = (datetime.datetime.now().date(), datetime.datetime.now().hour), 0
        self.used += 1

    @staticmethod
    def _is_accsdb_lock(raw):
        return isinstance(raw, str) and '"accsdb"' in raw[:200] and "Превышено допустимое" in raw[:600]

    def get(self, source, key, url, data=None, headers=None, text=False, timeout=12, meta=None):
        """Возвращает {"status", "body"}; body — JSON или текст (text=True / не JSON)."""
        if not self.refresh:
            c = self.cached(source, key)
            if c is not None:
                return c

        url = urllib.parse.quote(url, safe=":/?&=%+@,;~#$!*'()")  # не-ASCII в URL ломает urllib
        host = urllib.parse.urlsplit(url).hostname or ""
        h = {"Accept": "text/html,application/json" if text else "application/json",
             "User-Agent": "tmdb-audit (read-only research)"}
        if "shikimori" in host:
            h["User-Agent"] = "SmShi"
        if text and "ivi" in host:
            h["User-Agent"] = "Mozilla/5.0"
        h.update(headers or {})
        payload = None
        if data is not None:
            payload = json.dumps(data).encode()
            h["Content-Type"] = "application/json"

        status, body, final = None, None, None
        is_local = host in self.local_hosts
        lock_retries = 0
        for attempt in range(4):
            if is_local:
                self._lampac_budget()
            self._wait(host)
            try:
                req = urllib.request.Request(url, data=payload, headers=h)
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    status = r.status
                    final = r.geturl()
                    raw = r.read().decode("utf-8", "replace")
                if is_local and self._is_accsdb_lock(raw) and lock_retries < 3:
                    lock_retries += 1
                    self._sleep_to_next_hour("Lampac отказал по лимиту аккаунта (accsdb)")
                    continue
                break
            except urllib.error.HTTPError as e:
                status = e.code
                raw = e.read().decode("utf-8", "replace") if e.fp else ""
                if e.code in (429, 502, 503, 504) and host not in self.local_hosts and attempt < 3:
                    time.sleep(5 * (attempt + 1))
                    continue
                break
            except Exception as e:
                status, raw = 0, f"ERROR: {e}"
                next_family(host)  # зависание на IPv4 (или IPv6) — пробуем другой протокол
                if attempt < 3:
                    time.sleep(2)
                    continue
                break

        if text:
            body = raw
        else:
            try:
                body = json.loads(raw) if raw and not raw.startswith("ERROR:") else raw
            except ValueError:
                body = raw

        self.stats[source] = self.stats.get(source, 0) + 1
        rec = {"url": SECRET_RE.sub(r"\1=***", url), "status": status,
               "fetched": datetime.datetime.now().isoformat(timespec="seconds"), "body": body}
        if final and final != url:
            rec["final_url"] = final
        if meta:
            rec["meta"] = meta
        if status in (0, 429, 500, 502, 503, 504):
            return rec  # временная ошибка: на диск не пишем, чтобы повторный запуск перезапросил
        p = self.path(source, key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False)
        return rec


def body(rec):
    return rec.get("body") if rec and rec.get("status") == 200 else None


def norm(s):
    return " ".join(re.findall(r"\w+", (s or "").lower().replace("ё", "е")))


# ---------------------------------------------------------------- sample
def stage_sample(F, a, key):
    sample = {"created": datetime.date.today().isoformat(), "groups": {}, "control": list(CONTROL)}
    half = max(1, a.per_group // 2)
    for g, q in GROUPS.items():
        ids = []
        for sort in ("popularity.desc", "vote_count.desc"):
            got, page = 0, 1
            while got < half and page <= 10:
                r = body(F.get("tmdb_discover", f"{g}_{sort}_{page}",
                               f"{TMDB}/discover/tv?api_key={key}&sort_by={sort}&{q}&page={page}"))
                page += 1
                if not r:
                    break
                for x in r.get("results", []):
                    if x["id"] not in ids and got < half:
                        ids.append(x["id"]); got += 1
        sample["groups"][g] = ids
        log(f"sample {g}: {len(ids)}")
    for name, lang in CONTROL_SEARCH:
        r = body(F.get("tmdb_search", name, f"{TMDB}/search/tv?api_key={key}&query={urllib.parse.quote(name)}"))
        hit = next((x for x in (r or {}).get("results", []) if not lang or x.get("original_language") == lang), None)
        if hit and hit["id"] not in sample["control"]:
            sample["control"].append(hit["id"])
    with open(os.path.join(a.root, "sample.json"), "w", encoding="utf-8") as f:
        json.dump(sample, f, ensure_ascii=False, indent=1)
    return sample


def load_sample(a):
    p = os.path.join(a.root, "sample.json")
    if not os.path.exists(p):
        sys.exit("нет sample.json: сначала --stages sample")
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def all_titles(sample):
    seen, out = set(), []
    for g, ids in sample["groups"].items():
        for i in ids:
            if i not in seen:
                seen.add(i); out.append((g, i))
    for i in sample["control"]:
        if i not in seen:
            seen.add(i); out.append(("K", i))
    return out


def tmdb_tv(F, tid):
    return body(F.cached("tmdb_tv", f"{tid}_ru"))


def is_anime(tv):
    if not tv or tv.get("original_language") not in ("ja", "zh", "ko"):
        return False
    if any(g.get("id") == 16 for g in tv.get("genres") or []):
        return True
    return any(k.get("name") == "anime" for k in ((tv.get("keywords") or {}).get("results") or []))


# ---------------------------------------------------------------- tmdb
def stage_tmdb(F, a, key, titles):
    for n, (g, tid) in enumerate(titles, 1):
        tv = body(F.get("tmdb_tv", f"{tid}_ru",
                        f"{TMDB}/tv/{tid}?api_key={key}&language=ru&append_to_response=external_ids,keywords"))
        if not tv:
            log(f"[{n}/{len(titles)}] tmdb {tid}: нет данных"); continue
        F.get("tmdb_tv", f"{tid}_en", f"{TMDB}/tv/{tid}?api_key={key}&language=en-US")
        if a.cub:
            F.get("cub_tv", str(tid), f"{a.cub.rstrip('/')}/3/tv/{tid}?api_key={key}")
        seasons = [s["season_number"] for s in tv.get("seasons") or []]
        for s in seasons:
            for lang in ("ru", "en-US"):
                F.get("tmdb_season", f"{tid}_{s}_{lang}", f"{TMDB}/tv/{tid}/season/{s}?api_key={key}&language={lang}")
        log(f"[{n}/{len(titles)}] tmdb {tid} {tv.get('name')}: сезонов {len(seasons)}")


# ---------------------------------------------------------------- tvmaze
def stage_tvmaze(F, a, titles):
    for g, tid in titles:
        tv = tmdb_tv(F, tid)
        ext = (tv or {}).get("external_ids") or {}
        show = None
        if ext.get("imdb_id"):
            show = body(F.get("tvmaze_lookup", f"imdb_{ext['imdb_id']}", f"{TVMAZE}/lookup/shows?imdb={ext['imdb_id']}"))
        if not show and ext.get("tvdb_id"):
            show = body(F.get("tvmaze_lookup", f"tvdb_{ext['tvdb_id']}", f"{TVMAZE}/lookup/shows?thetvdb={ext['tvdb_id']}"))
        if show:
            F.get("tvmaze_episodes", str(show["id"]), f"{TVMAZE}/shows/{show['id']}/episodes?specials=1")
        log(f"tvmaze {tid}: {'найден ' + str(show['id']) if show else 'нет'}")


# ---------------------------------------------------------------- kometa
def stage_kometa(F, a):
    rec = F.get("kometa", "anime_ids", KOMETA)
    d = body(rec)
    log(f"kometa: {'записей ' + str(len(d)) if isinstance(d, dict) else 'не загружен'}")


_KIDX = {}


def mal_ids(v):
    """mal_id в Kometa — число или строка с несколькими id через запятую ('18397,25781')."""
    return [int(x) for x in re.findall(r"\d+", str(v))]


def kometa_by_tvdb(F):
    if F.root in _KIDX:
        return _KIDX[F.root]
    d = body(F.cached("kometa", "anime_ids"))
    idx = {}
    if isinstance(d, dict):
        for anidb, v in d.items():
            if v.get("tvdb_id") and v.get("mal_id"):
                idx.setdefault(v["tvdb_id"], []).append(
                    {"anidb": anidb, "mal_id": v["mal_id"], "tvdb_season": v.get("tvdb_season"),
                     "tvdb_epoffset": v.get("tvdb_epoffset", 0)})
    if idx:
        _KIDX[F.root] = idx
    return idx


# ---------------------------------------------------------------- shikimori
GQL_FIELDS = ("id name russian licenseNameRu english japanese synonyms kind status episodes episodesAired "
              "franchise airedOn { year month day } externalLinks { kind url } related { relationKind anime { id } }")


def shiki_gql(F, key, query):
    rec = F.get("shikimori", key, f"{SHIKI}/graphql", data={"query": query})
    b = body(rec)
    return ((b or {}).get("data") or {}).get("animes") if isinstance(b, dict) else None


def stage_shikimori(F, a, titles):
    kidx = kometa_by_tvdb(F)
    for g, tid in titles:
        tv = tmdb_tv(F, tid)
        if not is_anime(tv):
            continue
        en = body(F.cached("tmdb_tv", f"{tid}_en")) or {}
        ids = set()
        # 1) по таблице Kometa (tvdb_id → mal_id = id Shikimori)
        tvdb = ((tv.get("external_ids") or {}).get("tvdb_id"))
        for row in kidx.get(tvdb, []):
            ids.update(mal_ids(row["mal_id"]))
        # 2) поиск по названиям, как в модуле Lampac.Shikimori
        for q in (tv.get("name"), tv.get("original_name"), en.get("name")):
            if not q:
                continue
            items = shiki_gql(F, f"search_{q}", f"query {{ animes(search: {json.dumps(q)}, limit: 20) {{ {GQL_FIELDS} }} }}") or []
            for x in items:
                vals = [x.get("russian"), x.get("licenseNameRu"), x.get("name"), x.get("english"), x.get("japanese")] + (x.get("synonyms") or [])
                if norm(q) in {norm(v) for v in vals if v}:
                    ids.add(int(x["id"]))
        # 3) франшизы найденных записей
        franchises = set()
        for i in sorted(ids):
            items = shiki_gql(F, f"id_{i}", f"query {{ animes(ids: \"{i}\", limit: 1) {{ {GQL_FIELDS} }} }}") or []
            for x in items:
                if x.get("franchise"):
                    franchises.add(x["franchise"])
        for fr in sorted(franchises):
            shiki_gql(F, f"franchise_{fr}", f"query {{ animes(franchise: {json.dumps(fr)}, limit: 50) {{ {GQL_FIELDS} }} }}")
        log(f"shikimori {tid} {tv.get('name')}: записей {len(ids)}, франшиз {len(franchises)}")


def shiki_entries(F, tid):
    """Все записи Shikimori, собранные для тайтла (поиск, id, франшизы)."""
    tv = tmdb_tv(F, tid)
    en = body(F.cached("tmdb_tv", f"{tid}_en")) or {}
    out = {}
    keys = [f"search_{q}" for q in ((tv or {}).get("name"), (tv or {}).get("original_name"), en.get("name")) if q]
    tvdb = ((tv or {}).get("external_ids") or {}).get("tvdb_id")
    keys += [f"id_{i}" for r in kometa_by_tvdb(F).get(tvdb, []) for i in mal_ids(r["mal_id"])]
    for k in keys:
        b = body(F.cached("shikimori", k))
        for x in (((b or {}).get("data") or {}).get("animes") or []) if isinstance(b, dict) else []:
            out[int(x["id"])] = x
    for x in list(out.values()):
        if x.get("franchise"):
            b = body(F.cached("shikimori", f"franchise_{x['franchise']}"))
            for y in (((b or {}).get("data") or {}).get("animes") or []) if isinstance(b, dict) else []:
                out[int(y["id"])] = y
    return out


# ---------------------------------------------------------------- ivi
def stage_ivi(F, a, titles):
    for g, tid in titles:
        tv = tmdb_tv(F, tid)
        if not is_anime(tv):
            continue
        links = set()
        for x in shiki_entries(F, tid).values():
            for l in x.get("externalLinks") or []:
                if (l.get("kind") or "").lower() == "ivi" and l.get("url"):
                    u = urllib.parse.urlsplit(l["url"].strip())
                    links.add(re.sub(r"/season\d+/?$", "", f"{u.scheme}://{u.netloc}{u.path}".rstrip("/")))
        for base in sorted(links):
            F.get("ivi", f"{tid}_{base}_base", base, text=True)
            for s in (x["season_number"] for x in tv.get("seasons") or [] if x["season_number"] > 0):
                F.get("ivi", f"{tid}_{base}_s{s}", f"{base}/season{s}", text=True)
        log(f"ivi {tid}: ссылок {len(links)}")


# ---------------------------------------------------------------- aniliberty
def stage_aniliberty(F, a, titles):
    for g, tid in titles:
        tv = tmdb_tv(F, tid)
        if not is_anime(tv):
            continue
        en = body(F.cached("tmdb_tv", f"{tid}_en")) or {}
        cand = {}
        for q in (tv.get("name"), en.get("name"), tv.get("original_name")):
            if not q:
                continue
            r = body(F.get("aniliberty_search", q, f"{ANILIB}/app/search/releases?query={urllib.parse.quote(q)}"))
            for x in (r if isinstance(r, list) else [])[:10]:
                cand[x["id"]] = x
        for rid in list(cand)[:15]:
            F.get("aniliberty_release", str(rid), f"{ANILIB}/anime/releases/{rid}")
        log(f"aniliberty {tid}: релизов {len(cand)}")


# ---------------------------------------------------------------- groups (episode_groups TMDB)
def stage_groups(F, a, key, titles):
    """Группы серий TMDB: tv/{id}/episode_groups и содержимое каждой группы (tv/episode_group/{id})."""
    n_groups = 0
    for n, (g, tid) in enumerate(titles, 1):
        lst = body(F.get("tmdb_groups", str(tid), f"{TMDB}/tv/{tid}/episode_groups?api_key={key}"))
        res = (lst or {}).get("results") if isinstance(lst, dict) else None
        for gr in res or []:
            F.get("tmdb_group", gr["id"], f"{TMDB}/tv/episode_group/{gr['id']}?api_key={key}&language=ru")
            n_groups += 1
        if n % 25 == 0 or n == len(titles):
            log(f"[{n}/{len(titles)}] groups: всего групп {n_groups}")


# ---------------------------------------------------------------- kinoapi (kinoapi.lampac.dev, только спорные сезоны)
KINOAPI = "https://kinoapi.lampac.dev/api/v1"


def stage_kinoapi(F, a):
    """Для сезонов из disputed.csv: карточка, список сезонов и серии сезонов по TMDB id.
    Ключ берётся только из переменной окружения KINOAPI_KEY или --kinoapi-key и в кеш/репозиторий не попадает."""
    import csv
    key = a.kinoapi_key
    if not key:
        log("kinoapi: нет ключа (переменная KINOAPI_KEY)")
        return
    path = os.path.join(F.root, "disputed.csv")
    if not os.path.exists(path):
        log("kinoapi: нет disputed.csv — сначала python3 analyze.py")
        return
    want = {}
    for r in csv.DictReader(open(path, encoding="utf-8")):
        want.setdefault(int(r["tmdb_id"]), set()).add(int(r["season"]))
    log(f"kinoapi: тайтлов {len(want)}, сезонов {sum(len(v) for v in want.values())}")
    h = {"Authorization": f"Bearer {key}"}
    n = 0
    for tid, seasons in sorted(want.items()):
        n += 1
        rec = F.get("kinoapi", f"{tid}_card", f"{KINOAPI}/titles/by/tmdb/{tid}?type=tv&lang=ru", headers=h)
        if rec["status"] in (401, 403):
            log(f"kinoapi: отказ доступа ({rec['status']}), проверьте ключ")
            return
        F.get("kinoapi", f"{tid}_seasons", f"{KINOAPI}/tv/by/tmdb/{tid}/seasons?lang=ru", headers=h)
        # Правила сопоставления сезонов TMDB с MAL/TVDB/AniDB/TheXEM (сдвиг нумерации) и серии с маппингом.
        F.get("kinoapi", f"{tid}_map", f"{KINOAPI}/anime/mappings/by/tmdb/{tid}?type=tv", headers=h)
        for sn in sorted(seasons):
            F.get("kinoapi", f"{tid}_s{sn}", f"{KINOAPI}/tv/by/tmdb/{tid}/seasons/{sn}/episodes?lang=ru", headers=h)
            F.get("kinoapi", f"{tid}_mapep{sn}", f"{KINOAPI}/anime/mappings/by/tmdb/{tid}/episodes?season={sn}", headers=h)
        # Для аниме: серии по каждому MAL id тайтла (по документации номер сезона и сдвиг серий переводятся в структуру TMDB).
        tvdb = (((tmdb_tv(F, tid) or {}).get("external_ids")) or {}).get("tvdb_id")
        idx = kometa_by_tvdb(F)
        mals = []
        for e in (idx.get(tvdb) or idx.get(str(tvdb)) or []):
            for m in mal_ids(e["mal_id"]):
                if m not in mals:
                    mals.append(m)
        for m in mals[:8]:
            F.get("kinoapi", f"{tid}_mal{m}", f"{KINOAPI}/tv/by/myanimelist/{m}/seasons/1/episodes?lang=ru", headers=h)
        if n % 10 == 0 or n == len(want):
            log(f"[{n}/{len(want)}] kinoapi")


# ---------------------------------------------------------------- tvdb (сайт, только спорные сезоны)
TVDB_SITE = "https://www.thetvdb.com"
_TR = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_TD = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.S | re.I)
_TAG = re.compile(r"<[^>]+>")


def parse_tvdb_season(html):
    """Серии со страницы сезона TVDB: [{"code": "S04E01", "title", "date", "runtime"}].
    Строка таблицы = серия, если в первой ячейке код SxxEyy. Тест на разметке сайта: см. README."""
    eps = []
    if not isinstance(html, str):
        return eps
    for row in _TR.findall(html):
        cells = [re.sub(r"\s+", " ", _TAG.sub(" ", c.replace("<br>", "|"))).strip() for c in _TD.findall(row)]
        if len(cells) < 3 or not re.fullmatch(r"S\d+E\d+", cells[0]):
            continue
        rt = next((c for c in reversed(cells[2:]) if re.fullmatch(r"\d+", c)), "")
        eps.append({"code": cells[0], "title": cells[1], "date": cells[2].split("|")[0].strip(),
                    "runtime": int(rt) if rt else None})
    return eps


def stage_tvdb(F, a, titles):
    """Читает <снимок>/disputed.csv (его пишет analyze.py), открывает страницы сезонов TVDB.
    tvdb_id берётся из TMDB external_ids; адрес сериала — по редиректу /dereferrer/series/<id>."""
    import csv
    path = os.path.join(F.root, "disputed.csv")
    if not os.path.exists(path):
        log("tvdb: нет disputed.csv — сначала python3 analyze.py")
        return
    want = {}
    for r in csv.DictReader(open(path, encoding="utf-8")):
        want.setdefault(int(r["tmdb_id"]), set()).add(int(r["season"]))
    log(f"tvdb: тайтлов {len(want)}, сезонов {sum(len(v) for v in want.values())}")
    for tid, seasons in sorted(want.items()):
        tvdb = (((tmdb_tv(F, tid) or {}).get("external_ids")) or {}).get("tvdb_id")
        if not tvdb:
            log(f"tvdb {tid}: нет tvdb_id в TMDB")
            continue
        rec = F.get("tvdb", f"{tid}_series", f"{TVDB_SITE}/dereferrer/series/{tvdb}", text=True)
        base = re.sub(r"[?#].*$", "", rec.get("final_url") or "").rstrip("/")
        m = re.search(r"/series/([^/]+)$", base)
        if not m:
            log(f"tvdb {tid}: редирект не дал адрес сериала (status {rec['status']}, final {rec.get('final_url')})")
            continue
        for s in sorted(seasons):
            r2 = F.get("tvdb", f"{tid}_s{s}", f"{base}/seasons/official/{s}", text=True)
            n = len(parse_tvdb_season(r2["body"]))
            log(f"tvdb {tid} S{s}: status {r2['status']}, серий {n}")


# ---------------------------------------------------------------- jikan
def stage_jikan(F, a, titles):
    for g, tid in titles:
        tv = tmdb_tv(F, tid)
        if not is_anime(tv):
            continue
        mal = [i for i, x in shiki_entries(F, tid).items() if x.get("kind") in ("tv", "ona")]
        for m in mal[:12]:
            page = 1
            while page <= 30:
                r = body(F.get("jikan_episodes", f"{m}_p{page}", f"{JIKAN}/anime/{m}/episodes?page={page}"))
                if not r or not (r.get("pagination") or {}).get("has_next_page"):
                    break
                page += 1
        log(f"jikan {tid}: записей {len(mal)}")


# ---------------------------------------------------------------- animeapi
def stage_animeapi(F, a, titles):
    for g, tid in titles:
        tv = tmdb_tv(F, tid)
        if is_anime(tv):
            F.get("animeapi", str(tid), f"{ANIMEAPI}/themoviedb/tv/{tid}")
            log(f"animeapi {tid}")


# ---------------------------------------------------------------- balancers
def add_query(url, params):
    sep = "&" if "?" in url else "?"
    extra = "&".join(f"{k}={v}" for k, v in params.items() if f"{k}=" not in url)
    return url + (sep + extra if extra else "")


def stage_balancers(F, a, sample):
    if not a.lampac:
        sys.exit("для balancers нужен --lampac")
    base = a.lampac.rstrip("/")
    if not (a.account or "").isascii() or "ВАШ" in (a.account or ""):
        sys.exit('--account: подставьте свои значения вместо заглушек: "account_email=you@example.com&uid=abc123"')
    acc = dict(urllib.parse.parse_qsl(a.account or ""))
    titles = pick_balancer_titles(sample, a.balancer_titles)
    spec = (a.balancers or "rus,anime").lower()
    only = set()
    for x in spec.split(","):
        only |= set(ONLINE_RUS) if x == "rus" else set(ONLINE_ANIME) if x == "anime" else {x} if x else set()
    if spec == "all":
        only = set()
    for n, (g, tid) in enumerate(titles, 1):
        tv = tmdb_tv(F, tid)
        if not tv:
            continue
        ext = tv.get("external_ids") or {}
        ids = body(F.get("lampac_externalids", str(tid), add_query(
            f"{base}/externalids?id={tid}&serial=1&imdb_id={ext.get('imdb_id') or ''}", acc))) or {}
        card = {
            "id": tid, "tmdb_id": tid,
            "imdb_id": ids.get("imdb_id") or ext.get("imdb_id") or "",
            "kinopoisk_id": ids.get("kinopoisk_id") or "",
            "title": urllib.parse.quote(tv.get("name") or ""),
            "original_title": urllib.parse.quote(tv.get("original_name") or ""),
            "serial": 1, "original_language": tv.get("original_language") or "",
            "year": (tv.get("first_air_date") or "0000")[:4], "source": "tmdb",
            "clarification": 0, "similar": "false",
        }
        if is_anime(tv):
            card["anime"] = 1
        events = body(F.get("lampac_events", str(tid), add_query(f"{base}/lite/events?{urllib.parse.urlencode({k: urllib.parse.unquote(str(v)) for k, v in card.items()})}", acc)))
        if not isinstance(events, list):
            log(f"[{n}/{len(titles)}] balancers {tid}: lite/events не ответил"); continue
        for ev in events:
            name = (ev.get("balanser") or ev.get("name") or "").lower().rsplit("/", 1)[-1]
            if only and name not in only:
                continue
            url = ev.get("url") or ""
            if url.startswith("{localhost}"):
                url = base + url[len("{localhost}"):]
            first = add_query(add_query(url, card), dict(acc, rjson="true"))
            walk_balancer(F, tid, name, first, acc, depth=0)
        log(f"[{n}/{len(titles)}] balancers {tid} {tv.get('name')}: балансеров {len(events)}")


def walk_balancer(F, tid, name, url, acc, depth, key=None):
    key = key or f"{tid}_{name}"
    season = None
    m = re.search(r"_s(\d+)$", key)
    if m:
        season = int(m.group(1))
    rec = F.get("lampac_balancer", key, url, timeout=40, meta={"tmdb_id": tid, "balancer": name, "season": season})
    b = body(rec)
    if not isinstance(b, dict) or depth >= 2:
        return
    if b.get("type") == "season":
        for i, s in enumerate(b.get("data") or []):
            if s.get("url"):
                walk_balancer(F, tid, name, add_query(s["url"], dict(acc, rjson="true")), acc, depth + 1,
                              key=f"{tid}_{name}_s{s.get('id', i)}")


def pick_balancer_titles(sample, spec):
    out, seen = [], set()
    parts = (spec or "control,5").split(",")
    per = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 5
    if "control" in parts[0]:
        for i in sample["control"]:
            if i not in seen:
                seen.add(i); out.append(("K", i))
    for g, ids in sample["groups"].items():
        for i in ids[:per]:
            if i not in seen:
                seen.add(i); out.append((g, i))
    return out


# ---------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", default="data", help="папка данных (по умолчанию ./data)")
    p.add_argument("--snapshot", default=datetime.date.today().isoformat(), help="имя снимка (по умолчанию сегодняшняя дата)")
    p.add_argument("--stages", default="sample,tmdb,tvmaze,kometa,shikimori,ivi,aniliberty,jikan")
    p.add_argument("--per-group", type=int, default=50)
    p.add_argument("--groups", default="A,B,C,D,K", help="какие группы обрабатывать (K — контрольные)")
    p.add_argument("--tmdb-key", default=os.environ.get("TMDB_KEY", DEFAULT_KEY))
    p.add_argument("--cub", default="https://tmdb.cub.red", help="зеркало cub для сравнения; пусто — не опрашивать")
    p.add_argument("--lampac", help="адрес Lampac, например http://127.0.0.1:9118")
    p.add_argument("--account", help='параметры аккаунта Lampac: "account_email=...&uid=..."')
    p.add_argument("--balancer-titles", default="control,5", help="control,N — контрольные + N первых из каждой группы")
    p.add_argument("--balancers", help="rus,anime (по умолчанию: модули OnlineRUS и OnlineAnime), all — все из lite/events, или имена через запятую")
    p.add_argument("--lampac-budget", type=int, default=250,
                   help="макс. уникальных запросов к Lampac за календарный час (лимит аккаунта maxrequest_hour=400; запросы самой Lampa тоже считаются)")
    p.add_argument("--kinoapi-key", default=os.environ.get("KINOAPI_KEY"), help="ключ kinoapi.lampac.dev (лучше через KINOAPI_KEY)")
    p.add_argument("--refresh", action="store_true", help="перезапросить, даже если ответ уже на диске")
    a = p.parse_args()
    install_family_switch()
    a.root = os.path.join(a.data, a.snapshot)
    os.makedirs(a.root, exist_ok=True)

    local = [urllib.parse.urlsplit(a.lampac).hostname] if a.lampac else []
    F = Fetcher(a.root, a.refresh, local)
    F.budget = a.lampac_budget
    stages = [s.strip() for s in a.stages.split(",") if s.strip()]

    sample = stage_sample(F, a, a.tmdb_key) if "sample" in stages else load_sample(a)
    groups = set(a.groups.split(","))
    titles = [(g, i) for g, i in all_titles(sample) if g in groups]
    log(f"тайтлов: {len(titles)}")

    if "tmdb" in stages: stage_tmdb(F, a, a.tmdb_key, titles)
    if "tvmaze" in stages: stage_tvmaze(F, a, titles)
    if "kometa" in stages: stage_kometa(F, a)
    if "shikimori" in stages: stage_shikimori(F, a, titles)
    if "ivi" in stages: stage_ivi(F, a, titles)
    if "aniliberty" in stages: stage_aniliberty(F, a, titles)
    if "groups" in stages: stage_groups(F, a, a.tmdb_key, titles)
    if "kinoapi" in stages: stage_kinoapi(F, a)
    if "tvdb" in stages: stage_tvdb(F, a, titles)
    if "jikan" in stages: stage_jikan(F, a, titles)
    if "animeapi" in stages: stage_animeapi(F, a, titles)
    if "balancers" in stages: stage_balancers(F, a, sample)

    log("запросов по источникам:", json.dumps(F.stats, ensure_ascii=False))


if __name__ == "__main__":
    main()
