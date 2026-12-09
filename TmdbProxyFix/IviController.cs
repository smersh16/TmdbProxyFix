using Microsoft.AspNetCore.Mvc;
using Shared;
using Shared.Models.Base;
using Shared.Services;
using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web;

namespace TmdbProxy;

// Русские названия серий с ivi для сезонов, где TMDB отдаёт заглушки «Эпизод N».
// Только для аниме: по TMDB tv/{id} язык оригинала ja/zh/ko и жанр «Анимация» (16) или ключевое слово anime;
// для остальных сериалов Shikimori не опрашивается.
// ivi берётся только если у тайтла на Shikimori есть ссылка kind=ivi (externalLinks);
// сам ivi не ищется. Если ivi не дал нужного числа серий, для аниме берутся названия AniLiberty
// (релиз должен входить во франшизу тайтла по MAL ID (tmdbfix/mal) или совпасть по id Shikimori, а также по году и числу серий). Ответ: {"count": число серий на ivi, "names": {"номер": "название"}},
// заглушки ivi («Серия N») в names не попадают. Пустой ответ: {"count":0,"names":{}}.
public class TmdbIviController : BaseController
{
    // Правила API Shikimori: не больше 5 запросов в секунду; лимитер общий с TmdbMalController.
    static readonly SemaphoreSlim shikimoriRateLock = new SemaphoreSlim(1, 1);
    static readonly TimeSpan shikimoriMinInterval = TimeSpan.FromMilliseconds(350);
    static DateTime shikimoriLastRequest = DateTime.MinValue;

    static readonly Dictionary<string, (string Json, DateTime ExpiresAt)> cache = new();
    // Завершённые сериалы кешируются на неделю, выходящие — на 6 часов.
    static readonly TimeSpan finishedLifetime = TimeSpan.FromDays(7);
    static readonly TimeSpan ongoingLifetime = TimeSpan.FromHours(6);
    static readonly TimeSpan errorCacheLifetime = TimeSpan.FromMinutes(30);

    // Одновременные запросы одного сезона ждут один общий поиск, а не повторяют его.
    static readonly Dictionary<string, Task<string>> inflight = new();

    // TMDB или поиск Shikimori не ответили (обычно 429): пустой результат кешируется ненадолго.
    bool searchFailed;

    // Заполняются в FindIviBase: аниме ли тайтл, выходит ли он, id Shikimori из поиска и использованные запросы.
    bool isAnime, ongoing = true;
    readonly HashSet<string> shikiIds = new();
    readonly List<string> titleQueries = new();

    const string EmptyJson = "{\"count\":0,\"names\":{}}";

    static readonly Regex iviTitleRe = new Regex(
        "posterUprightDetailBlock__titleText\"[^>]*>([^<]*)<",
        RegexOptions.Compiled);
    static readonly Regex iviNumberedRe = new Regex(@"^\s*(\d+)\s*\.\s*(.*?)\s*$", RegexOptions.Compiled);
    static readonly Regex stubRe = new Regex(@"^\s*(Эпизод|Серия|Episode)\s*\d+\s*$", RegexOptions.Compiled | RegexOptions.IgnoreCase);

    [HttpGet]
    [Route("tmdbfix/ivi")]
    async public Task<ActionResult> Ivi(long tmdb_id, int season, int count, int year)
    {
        if (tmdb_id <= 0 || season <= 0)
            return JsonText(EmptyJson);

        // count — число серий сезона в TMDB, year — год выхода сезона; нужны для выбора релиза AniLiberty.
        string key = $"{tmdb_id}:{season}:{count}:{year}";
        lock (cache)
        {
            if (cache.TryGetValue(key, out var c) && c.ExpiresAt > DateTime.UtcNow)
                return JsonText(c.Json);
        }

        Task<string> task;
        bool owner = false;
        lock (inflight)
        {
            if (!inflight.TryGetValue(key, out task))
            {
                task = Load(key, tmdb_id, season, count, year);
                inflight[key] = task;
                owner = true;
            }
        }

        try
        {
            return JsonText(await task);
        }
        finally
        {
            if (owner)
            {
                lock (inflight)
                    inflight.Remove(key);
            }
        }
    }

    async Task<string> Load(string key, long tmdb_id, int season, int count, int year)
    {
        string json = EmptyJson;
        TimeSpan lifetime = finishedLifetime;

        try
        {
            string iviBase = await FindIviBase(tmdb_id);
            if (iviBase == null && searchFailed)
                lifetime = errorCacheLifetime;
            else
            {
                IviResult result = null;
                bool loadFailed = false;

                if (iviBase != null)
                {
                    result = await LoadIviSeason(iviBase, season);
                    loadFailed = result == null;
                }

                // ivi не дал серий нужной длины — пробуем AniLiberty (только аниме и только при известном числе серий).
                if ((result == null || result.count == 0 || (count > 0 && result.count != count)) && isAnime && count > 0)
                {
                    var anil = await FindAniLiberty(tmdb_id, count, year);
                    if (anil != null)
                        result = anil;
                    else if (anilFailed)
                        loadFailed = true;
                }

                if (loadFailed && (result == null || result.count == 0))
                    lifetime = errorCacheLifetime;
                else if (result != null && result.count > 0)
                    json = JsonSerializer.Serialize(result);

                if (lifetime == finishedLifetime && ongoing)
                    lifetime = ongoingLifetime;
            }
        }
        catch (Exception ex) when (!(ex is OperationCanceledException))
        {
            lifetime = errorCacheLifetime;
        }

        lock (cache)
        {
            Evict(cache, 1000);

            cache[key] = (json, DateTime.UtcNow.Add(lifetime));
        }

        return json;
    }

    ActionResult JsonText(string json) => ContentTo(json, "application/json; charset=utf-8");

    #region Seasons (группы серий TMDB)
    // Раскладка сезонов по группам серий TMDB для аниме, у которого курсы склеены в один сезон
    // («Монолог фармацевта»: S1 из 60 серий = 24 + 24 + 12). Условия (все сразу):
    //  - аниме (как для ivi), у сериала в TMDB ровно один обычный сезон (без S0);
    //  - есть набор групп с именем «Seasons» и type 6; каждый такой набор делит сезон на ≥2 части
    //    (группы целиком из серий этого сезона), сумма частей равна числу серий сезона, серии не повторяются;
    //  - если наборов несколько, раскладки одинаковы.
    // Ответ: {"parts": [[1..24], [25..48], [49..60]]} — номера серий TMDB по частям (часть = сезон 1, 2, 3) или {}.
    static readonly Dictionary<long, (string Json, DateTime ExpiresAt)> seasonsCache = new();
    bool seasonsFailed;

    [HttpGet]
    [Route("tmdbfix/seasons")]
    async public Task<ActionResult> Seasons(long tmdb_id)
    {
        if (tmdb_id <= 0)
            return JsonText("{}");

        lock (seasonsCache)
        {
            if (seasonsCache.TryGetValue(tmdb_id, out var c) && c.ExpiresAt > DateTime.UtcNow)
                return JsonText(c.Json);
        }

        string json = "{}";
        TimeSpan lifetime = finishedLifetime;

        try
        {
            var tv = await GetTmdbTv(tmdb_id, "ru");
            if (tv == null)
                lifetime = errorCacheLifetime;
            else
            {
                lifetime = IsOngoing(tv) ? ongoingLifetime : finishedLifetime;
                var parts = IsAnime(tv) ? await FindSeasonParts(tmdb_id, tv) : null;
                if (parts != null)
                    json = JsonSerializer.Serialize(new { parts });
                else if (seasonsFailed)
                    lifetime = errorCacheLifetime;
            }
        }
        catch (Exception ex) when (!(ex is OperationCanceledException))
        {
            lifetime = errorCacheLifetime;
        }

        lock (seasonsCache)
        {
            Evict(seasonsCache, 1000);

            seasonsCache[tmdb_id] = (json, DateTime.UtcNow.Add(lifetime));
        }

        return JsonText(json);
    }

    async Task<List<List<int>>> FindSeasonParts(long tmdbId, TmdbTvInfo tv)
    {
        var regular = tv.Seasons?.Where(x => x.SeasonNumber > 0).ToList();
        if (regular == null || regular.Count != 1 || regular[0].EpisodeCount <= 0)
            return null;

        int season = regular[0].SeasonNumber, count = regular[0].EpisodeCount;

        var list = await TmdbGet<TmdbGroupList>($"tv/{tmdbId}/episode_groups");
        if (list == null)
        {
            seasonsFailed = true;
            return null;
        }

        List<List<int>> result = null;
        foreach (var set in (list.Results ?? new()).Where(x => x.Name == "Seasons" && x.Type == 6))
        {
            var detail = await TmdbGet<TmdbGroupDetail>($"tv/episode_group/{set.Id}");
            if (detail == null)
            {
                seasonsFailed = true;
                return null;
            }

            var parts = (detail.Groups ?? new())
                .Where(g => g.Episodes != null && g.Episodes.Count > 0 && g.Episodes.All(e => e.SeasonNumber == season))
                .OrderBy(g => g.Order)
                .Select(g => g.Episodes.Select(e => e.EpisodeNumber).OrderBy(n => n).ToList())
                .ToList();

            bool ok = parts.Count >= 2 && parts.Sum(p => p.Count) == count && parts.SelectMany(p => p).Distinct().Count() == count;
            if (!ok)
                return null;

            if (result == null)
                result = parts;
            else if (result.Count != parts.Count || !result.Zip(parts, (a, b) => a.SequenceEqual(b)).All(x => x))
                return null;
        }

        return result;
    }

    static async Task<T> TmdbGet<T>(string path) where T : class
    {
        string apiKey = CoreInit.conf?.cub?.api_key;
        if (string.IsNullOrWhiteSpace(apiKey))
            return null;

        var proxyManager = ModInit.conf.proxyapi?.useproxy == true
            ? new ProxyManager("tmdb_api", ModInit.conf.proxyapi)
            : null;

        var (obj, _) = await Http.BaseGetAsync<T>(
            $"https://api.themoviedb.org/3/{path}?api_key={apiKey}",
            timeoutSeconds: 10,
            proxy: proxyManager?.Get(),
            textJson: true);

        return obj;
    }
    #endregion

    #region Shikimori
    // Все данные Shikimori (аниме ли тайтл, ссылка на ivi, id Shikimori из поиска, MAL ID, франшиза)
    // берутся одним поиском в TmdbMalController.Resolve; здесь Shikimori не опрашивается.
    // Возвращает адрес страницы ivi без /seasonN или null, если это не аниме, тайтл не найден или ссылки на ivi нет.
    async Task<string> FindIviBase(long tmdbId)
    {
        var info = await TmdbMalController.Resolve(tmdbId);
        if (info == null || (info.Failed && !info.Found))
        {
            searchFailed = true;
            return null;
        }

        if (!info.IsAnime)
            return null;

        isAnime = true;
        ongoing = info.Ongoing;
        foreach (string id in info.ShikiIds)
            shikiIds.Add(id);
        titleQueries.AddRange(info.Queries);

        return info.IviBase;
    }

    // Вместо полной очистки кеша при переполнении: сначала удаляются просроченные записи,
    // затем самые старые, пока не останется 3/4 лимита. Вызывать под lock кеша.
    internal static void Evict<TKey, TValue>(Dictionary<TKey, (TValue, DateTime)> dict, int max)
    {
        if (dict.Count < max)
            return;

        var now = DateTime.UtcNow;
        foreach (var k in dict.Where(x => x.Value.Item2 <= now).Select(x => x.Key).ToList())
            dict.Remove(k);

        int keep = max * 3 / 4;
        if (dict.Count > keep)
            foreach (var k in dict.OrderBy(x => x.Value.Item2).Take(dict.Count - keep).Select(x => x.Key).ToList())
                dict.Remove(k);
    }

    internal static async Task ShikimoriThrottle()
    {
        await shikimoriRateLock.WaitAsync();
        try
        {
            var wait = shikimoriLastRequest + shikimoriMinInterval - DateTime.UtcNow;
            if (wait > TimeSpan.Zero)
                await Task.Delay(wait);

            shikimoriLastRequest = DateTime.UtcNow;
        }
        finally
        {
            shikimoriRateLock.Release();
        }
    }
    #endregion

    #region TMDB
    static readonly string[] animeLanguages = { "ja", "zh", "ko" };
    static readonly Dictionary<string, (TmdbTvInfo Tv, DateTime ExpiresAt)> tmdbCache = new();

    internal static bool IsOngoing(TmdbTvInfo tv)
        => tv.NextEpisodeToAir != null || !(tv.Status == "Ended" || tv.Status == "Canceled");

    internal static bool IsAnime(TmdbTvInfo tv)
    {
        if (tv == null || !animeLanguages.Contains(tv.OriginalLanguage))
            return false;

        return (tv.Genres != null && tv.Genres.Any(g => g?.Id == 16)) ||
               (tv.Keywords?.Results != null && tv.Keywords.Results.Any(k => string.Equals(k?.Name, "anime", StringComparison.OrdinalIgnoreCase)));
    }

    // Кеш на тайтл (неделя для завершённых, 6 ч для выходящих): сезоны одного сериала используют один ответ.
    internal static async Task<TmdbTvInfo> GetTmdbTv(long tmdbId, string language)
    {
        string key = $"{tmdbId}:{language}";
        lock (tmdbCache)
        {
            if (tmdbCache.TryGetValue(key, out var c) && c.ExpiresAt > DateTime.UtcNow)
                return c.Tv;
        }

        string apiKey = CoreInit.conf?.cub?.api_key;
        if (string.IsNullOrWhiteSpace(apiKey))
            return null;

        var proxyManager = ModInit.conf.proxyapi?.useproxy == true
            ? new ProxyManager("tmdb_api", ModInit.conf.proxyapi)
            : null;

        var (tv, _) = await Http.BaseGetAsync<TmdbTvInfo>(
            $"https://api.themoviedb.org/3/tv/{tmdbId}?api_key={apiKey}&language={language}&append_to_response=keywords",
            timeoutSeconds: 10,
            proxy: proxyManager?.Get(),
            textJson: true);

        if (tv != null)
        {
            lock (tmdbCache)
            {
                Evict(tmdbCache, 1000);

                tmdbCache[key] = (tv, DateTime.UtcNow.Add(IsOngoing(tv) ? ongoingLifetime : finishedLifetime));
            }
        }

        return tv;
    }
    #endregion

    #region AniLiberty
    const string AniLibertyApi = "https://api.anilibria.app/api/v1";
    static readonly Regex anilPrefixRe = new Regex(@"^\s*(серия|эпизод)\s*\d+\s*[:.\-–—]?\s*", RegexOptions.Compiled | RegexOptions.IgnoreCase);
    static readonly Dictionary<string, (JsonDocument Doc, DateTime ExpiresAt)> anilCache = new();
    bool anilFailed;

    // Релиз AniLiberty подходит сезону, если одновременно: id Shikimori релиза найден в поиске Shikimori по названиям тайтла,
    // год релиза отличается от года сезона не больше чем на 1, ordinal серий — ровно 1..count и названия есть у 80% серий.
    // Если подходящих релизов не один — названия не отдаются (сопоставление неоднозначно).
    // Релиз AniLiberty принадлежит тайтлу, если его MAL ID входит во франшизу тайтла на Shikimori (tmdbfix/mal).
    // Если MAL ID у релиза нет, состав франшизы неизвестен или обрезан (50 записей) — прежняя проверка по id Shikimori из поиска.
    bool AcceptRelease(JsonElement release, HashSet<long> malIds, bool malComplete)
    {
        long? malId = null;
        if (release.TryGetProperty("mal", out var ml) && ml.ValueKind == JsonValueKind.Object &&
            ml.TryGetProperty("id", out var mid) && mid.ValueKind == JsonValueKind.Number && mid.TryGetInt64(out long mv))
            malId = mv;

        string shiki = release.TryGetProperty("shikimori", out var sh) && sh.ValueKind == JsonValueKind.Object && sh.TryGetProperty("id", out var sid)
            ? (sid.ValueKind == JsonValueKind.Number ? sid.GetRawText() : sid.ValueKind == JsonValueKind.String ? sid.GetString() : null)
            : null;

        bool byMal = malIds != null && malId.HasValue && malIds.Contains(malId.Value);
        bool rejectedByMal = malIds != null && malComplete && malId.HasValue && !malIds.Contains(malId.Value);
        bool byShiki = shiki != null && shikiIds.Contains(shiki);
        return byMal || (!rejectedByMal && byShiki);
    }

    async Task<IviResult> FindAniLiberty(long tmdbId, int count, int year)
    {
        if (shikiIds.Count == 0 || titleQueries.Count == 0)
            return null;

        var malInfo = await TmdbMalController.Resolve(tmdbId);
        await TmdbMalController.EnsureFranchise(malInfo);
        HashSet<long> malIds = null;
        if (malInfo != null && (malInfo.MalId.HasValue || (malInfo.FranchiseItems != null && malInfo.FranchiseItems.Count > 0)))
        {
            malIds = new HashSet<long>();
            if (malInfo.MalId.HasValue)
                malIds.Add(malInfo.MalId.Value);
            if (malInfo.FranchiseItems != null)
                foreach (var fi in malInfo.FranchiseItems)
                    malIds.Add(fi.MalId);
        }
        bool malComplete = malInfo != null && !malInfo.FranchiseTruncated && !malInfo.FranchiseFailed && malInfo.FranchiseItems != null;

        var ids = new List<int>();
        var franchiseIds = new List<int>();
        int franchiseCalls = 0;
        bool franchiseMatched = false; // во франшизе есть релиз тайтла (до фильтра по году)

        foreach (string q in titleQueries.Take(3))
        {
            var search = await AniLibertyGet($"{AniLibertyApi}/app/search/releases?query={Uri.EscapeDataString(q)}", AnilListTtl);
            if (search == null || search.RootElement.ValueKind != JsonValueKind.Array)
                continue;

            var found = new List<int>();
            foreach (var r in search.RootElement.EnumerateArray().Take(10))
                if (r.TryGetProperty("id", out var id) && id.ValueKind == JsonValueKind.Number && id.TryGetInt32(out int n) && !found.Contains(n))
                    found.Add(n);

            ids.AddRange(found.Where(n => !ids.Contains(n)));

            // Франшиза: один запрос даёт все релизы тайтла с id Shikimori, вместо запроса каждого найденного релиза.
            // Не больше 5 запросов франшиз на тайтл; ответы кешируются (anilCache), для других сезонов запросы не повторяются.
            foreach (int sid in found)
            {
                if (franchiseMatched || franchiseCalls >= 5)
                    break;

                franchiseCalls++;
                var fr = await AniLibertyGet($"{AniLibertyApi}/anime/franchises/release/{sid}", AnilListTtl);
                if (fr == null || fr.RootElement.ValueKind != JsonValueKind.Array)
                    continue;

                foreach (var f in fr.RootElement.EnumerateArray())
                {
                    if (!f.TryGetProperty("franchise_releases", out var frs) || frs.ValueKind != JsonValueKind.Array)
                        continue;

                    foreach (var fx in frs.EnumerateArray())
                    {
                        if (!fx.TryGetProperty("release", out var rel) || rel.ValueKind != JsonValueKind.Object)
                            continue;

                        if (!AcceptRelease(rel, malIds, malComplete))
                            continue;

                        franchiseMatched = true;

                        // Год есть уже в ответе франшизы: релизы не того года не запрашиваем отдельно.
                        int fy = rel.TryGetProperty("year", out var fyv) && fyv.ValueKind == JsonValueKind.Number && fyv.TryGetInt32(out int fyn) ? fyn : 0;
                        if (year > 0 && fy > 0 && Math.Abs(fy - year) > 1)
                            continue;

                        if (fx.TryGetProperty("release_id", out var rid) && rid.ValueKind == JsonValueKind.Number && rid.TryGetInt32(out int rn) && !franchiseIds.Contains(rn))
                            franchiseIds.Add(rn);
                    }
                }
            }

            if (franchiseMatched)
                break;
        }

        // нет франшизы с нужным Shikimori ID — прежний перебор найденных релизов
        if (franchiseMatched)
            ids = franchiseIds;

        // Кандидаты: год релиза (0 — неизвестен) и названия. Год сезона TMDB сначала сравнивается точно,
        // допуск ±1 нужен только если точного совпадения нет (иначе релиз S1 с тем же числом серий подходит и для S2).
        var candidates = new List<(int Year, IviResult Result)>();

        foreach (int id in ids)
        {
            var doc = await AniLibertyGet($"{AniLibertyApi}/anime/releases/{id}", AnilReleaseTtl);
            if (doc == null || doc.RootElement.ValueKind != JsonValueKind.Object)
                continue;

            var root = doc.RootElement;
            if (!AcceptRelease(root, malIds, malComplete))
                continue;

            int ry = root.TryGetProperty("year", out var y) && y.ValueKind == JsonValueKind.Number && y.TryGetInt32(out int yv) ? yv : 0;
            if (year > 0 && ry > 0 && Math.Abs(ry - year) > 1)
                continue;

            if (!root.TryGetProperty("episodes", out var eps) || eps.ValueKind != JsonValueKind.Array)
                continue;

            // Выходящий сезон: в AniLiberty вышло k < count серий. Берём такой релиз только при точном совпадении года.
            int have = eps.GetArrayLength();
            bool partial = have >= 1 && have < count && ongoing && year > 0 && ry == year;
            if (have != count && !partial)
                continue;

            var names = new Dictionary<string, string>();
            var ordinals = new HashSet<int>();
            foreach (var e in eps.EnumerateArray())
            {
                if (!e.TryGetProperty("ordinal", out var o) || o.ValueKind != JsonValueKind.Number || !o.TryGetInt32(out int ord) || ord < 1 || ord > have)
                    break;

                ordinals.Add(ord);
                string name = e.TryGetProperty("name", out var nm) && nm.ValueKind == JsonValueKind.String ? nm.GetString() : null;
                name = name == null ? null : anilPrefixRe.Replace(name, "").Trim();
                if (!string.IsNullOrEmpty(name) && !stubRe.IsMatch(name))
                    names[ord.ToString()] = name;
            }

            if (ordinals.Count != have || names.Count * 5 < have * 4)
                continue;

            candidates.Add((ry, new IviResult { count = count, names = names }));
        }

        var pool = year > 0 && candidates.Any(c => c.Year == year)
            ? candidates.Where(c => c.Year == year).ToList()
            : candidates;

        return pool.Count == 1 ? pool[0].Result : null;
    }

    // Поиск и франшизы у вышедших тайтлов меняются редко (сутки), у выходящих — 6 часов;
    // сами релизы вышедших тайтлов — неделя.
    TimeSpan AnilListTtl => ongoing ? ongoingLifetime : TimeSpan.FromDays(1);
    TimeSpan AnilReleaseTtl => ongoing ? ongoingLifetime : finishedLifetime;
    static readonly TimeSpan anilErrorTtl = TimeSpan.FromMinutes(5);

    // Ошибка ответа запоминается на 5 минут (null в кеше): при сбое или лимите AniLiberty запросы не повторяются подряд.
    async Task<JsonDocument> AniLibertyGet(string url, TimeSpan ttl)
    {
        lock (anilCache)
        {
            if (anilCache.TryGetValue(url, out var c) && c.ExpiresAt > DateTime.UtcNow)
            {
                if (c.Doc == null)
                    anilFailed = true;

                return c.Doc;
            }
        }

        string text = await Http.Get(url, timeoutSeconds: 10);

        JsonDocument doc = null;
        if (!string.IsNullOrWhiteSpace(text))
        {
            try { doc = JsonDocument.Parse(text); }
            catch (JsonException) { }
        }

        lock (anilCache)
        {
            Evict(anilCache, 500);
            anilCache[url] = (doc, DateTime.UtcNow.Add(doc == null ? anilErrorTtl : ttl));
        }

        if (doc == null)
            anilFailed = true;

        return doc;
    }
    #endregion

    #region ivi
    // null — ошибка загрузки; count = 0 — на странице нет серий.
    static async Task<IviResult> LoadIviSeason(string iviBase, int season)
    {
        string html = await Http.Get($"{iviBase}/season{season}", timeoutSeconds: 10);

        // У односезонных тайтлов список серий есть и на странице без /season1.
        if (season == 1 && (html == null || !iviTitleRe.IsMatch(html)))
            html = await Http.Get(iviBase, timeoutSeconds: 10) ?? html;

        if (html == null)
            return null;

        var result = new IviResult();
        foreach (Match m in iviTitleRe.Matches(html))
        {
            string text = Regex.Replace(HttpUtility.HtmlDecode(m.Groups[1].Value), @"\s+", " ").Trim();
            var n = iviNumberedRe.Match(text);
            if (!n.Success || !int.TryParse(n.Groups[1].Value, out int number) || number <= 0)
                continue;

            if (number > result.count)
                result.count = number;

            string name = n.Groups[2].Value.Trim();
            if (name.Length > 0 && !stubRe.IsMatch(name))
                result.names[number.ToString()] = name;
        }

        return result;
    }
    #endregion

    #region models
    sealed class IviResult
    {
        public int count { get; set; }
        public Dictionary<string, string> names { get; set; } = new();
    }

    internal sealed class TmdbTvInfo
    {
        [JsonPropertyName("name")] public string Name { get; set; }
        [JsonPropertyName("original_name")] public string OriginalName { get; set; }
        [JsonPropertyName("first_air_date")] public string FirstAirDate { get; set; }
        [JsonPropertyName("status")] public string Status { get; set; }
        [JsonPropertyName("next_episode_to_air")] public object NextEpisodeToAir { get; set; }
        [JsonPropertyName("original_language")] public string OriginalLanguage { get; set; }
        [JsonPropertyName("genres")] public List<TmdbNamed> Genres { get; set; }
        [JsonPropertyName("keywords")] public TmdbKeywords Keywords { get; set; }
        [JsonPropertyName("seasons")] public List<TmdbSeasonInfo> Seasons { get; set; }
    }

    internal sealed class TmdbSeasonInfo
    {
        [JsonPropertyName("season_number")] public int SeasonNumber { get; set; }
        [JsonPropertyName("episode_count")] public int EpisodeCount { get; set; }
    }

    sealed class TmdbGroupList
    {
        [JsonPropertyName("results")] public List<TmdbGroupSet> Results { get; set; }
    }

    sealed class TmdbGroupSet
    {
        [JsonPropertyName("id")] public string Id { get; set; }
        [JsonPropertyName("name")] public string Name { get; set; }
        [JsonPropertyName("type")] public int Type { get; set; }
    }

    sealed class TmdbGroupDetail
    {
        [JsonPropertyName("groups")] public List<TmdbGroup> Groups { get; set; }
    }

    sealed class TmdbGroup
    {
        [JsonPropertyName("order")] public int Order { get; set; }
        [JsonPropertyName("episodes")] public List<TmdbGroupEpisode> Episodes { get; set; }
    }

    sealed class TmdbGroupEpisode
    {
        [JsonPropertyName("season_number")] public int SeasonNumber { get; set; }
        [JsonPropertyName("episode_number")] public int EpisodeNumber { get; set; }
    }

    internal sealed class TmdbNamed
    {
        [JsonPropertyName("id")] public int Id { get; set; }
        [JsonPropertyName("name")] public string Name { get; set; }
    }

    internal sealed class TmdbKeywords
    {
        [JsonPropertyName("results")] public List<TmdbNamed> Results { get; set; }
    }
    #endregion
}
