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
    const string ShikimoriGraphQlUrl = "https://shikimori.io/api/graphql";

    // Правила API Shikimori: имя OAuth-приложения в User-Agent, не притворяться браузером,
    // не больше 5 запросов в секунду.
    static readonly IReadOnlyList<HeadersModel> shikimoriHeaders = HeadersModel.Init(
        ("User-Agent", "SmShi"),
        ("Accept", "application/json")
    );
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
    static readonly Regex seasonSuffixRe = new Regex(@"/season\d+/?$", RegexOptions.Compiled | RegexOptions.IgnoreCase);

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
            if (cache.Count >= 1000)
                cache.Clear();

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
            if (seasonsCache.Count >= 1000)
                seasonsCache.Clear();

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
    // Тайтл на Shikimori ищется по названиям TMDB (ru, оригинальное, en) с точным совпадением
    // и годом ±1, как в модуле Lampac.Shikimori. Возвращает адрес страницы ivi без /seasonN
    // или null, если это не аниме, тайтл не найден или ссылки на ivi нет.
    async Task<string> FindIviBase(long tmdbId)
    {
        var ru = await GetTmdbTv(tmdbId, "ru");
        if (ru == null)
        {
            searchFailed = true;
            return null;
        }

        if (!IsAnime(ru))
            return null;

        isAnime = true;
        ongoing = IsOngoing(ru);

        string title = ru.Name, originalTitle = ru.OriginalName;
        int year = !string.IsNullOrEmpty(ru.FirstAirDate) && ru.FirstAirDate.Length >= 4 && int.TryParse(ru.FirstAirDate[..4], out int y) ? y : 0;

        var queries = new List<string>();
        void add(string q)
        {
            if (!string.IsNullOrWhiteSpace(q) && !queries.Any(x => Normalize(x) == Normalize(q)))
                queries.Add(q.Trim());
        }

        add(title);
        add(originalTitle);
        titleQueries.AddRange(queries);

        bool englishAdded = false;
        for (int i = 0; i < queries.Count; i++)
        {
            var found = await SearchShikimori(queries[i]);
            if (found != null)
                foreach (var f in found.Where(f => !string.IsNullOrEmpty(f.Id)))
                    shikiIds.Add(f.Id);

            var exact = found?.Where(a => queries.Any(q => IsTitleOf(q, a))).ToList();
            var anime = exact == null ? null : SelectExact(exact, year);

            if (anime == null)
            {
                // Английское название — только если русское и оригинальное не нашли тайтл.
                if (i == queries.Count - 1 && !englishAdded)
                {
                    englishAdded = true;
                    add((await GetTmdbTv(tmdbId, "en-US"))?.Name);
                    foreach (var q in queries.Where(q => !titleQueries.Contains(q)))
                        titleQueries.Add(q);
                }

                continue;
            }

            string url = anime.ExternalLinks?
                .FirstOrDefault(l => string.Equals(l?.Kind, "ivi", StringComparison.OrdinalIgnoreCase) && !string.IsNullOrWhiteSpace(l.Url))?
                .Url;

            if (url == null || !Uri.TryCreate(url.Trim(), UriKind.Absolute, out var uri) ||
                !(uri.Host.Equals("ivi.ru", StringComparison.OrdinalIgnoreCase) || uri.Host.EndsWith(".ivi.ru", StringComparison.OrdinalIgnoreCase) ||
                  uri.Host.Equals("ivi.tv", StringComparison.OrdinalIgnoreCase) || uri.Host.EndsWith(".ivi.tv", StringComparison.OrdinalIgnoreCase)))
                return null;

            return seasonSuffixRe.Replace($"{uri.Scheme}://{uri.Host}{uri.AbsolutePath}".TrimEnd('/'), "");
        }

        return null;
    }

    async Task<List<GqlAnime>> SearchShikimori(string query)
    {
        string gql = "query { animes(search: " + JsonSerializer.Serialize(query) +
            ", limit: 20) { id name russian licenseNameRu english japanese synonyms kind airedOn { year } externalLinks { kind url } } }";

        string postData = JsonSerializer.Serialize(new { query = gql });

        for (int attempt = 0; attempt < 2; attempt++)
        {
            if (attempt > 0)
                await Task.Delay(1500);

            await ShikimoriThrottle();
            var response = await Http.Post<GqlResponse>(
                ShikimoriGraphQlUrl,
                new StringContent(postData, Encoding.UTF8, "application/json"),
                timeoutSeconds: 10,
                headers: shikimoriHeaders,
                useDefaultHeaders: false,
                textJson: true,
                disposeData: true);

            if (response?.Data?.Animes != null)
                return response.Data.Animes;
        }

        searchFailed = true;
        return null;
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

    static GqlAnime SelectExact(List<GqlAnime> exact, int year)
    {
        var pool = year > 0 ? exact.Where(a => YearFits(a, year)).ToList() : exact;
        if (pool.Count == 1)
            return pool[0];

        if (pool.Count == 0)
            return null;

        if (year > 0)
        {
            var sameYear = pool.Where(a => a.AiredOn?.Year == year).ToList();
            if (sameYear.Count == 1)
                return sameYear[0];

            if (sameYear.Count > 1)
                pool = sameYear;
        }

        var series = pool.Where(a => a.Kind == "tv" || a.Kind == "ona").ToList();
        return series.Count == 1 ? series[0] : null;
    }

    static bool YearFits(GqlAnime a, int year)
        => a.AiredOn?.Year == null || Math.Abs(a.AiredOn.Year.Value - year) <= 1;

    static bool IsTitleOf(string q, GqlAnime a)
        => Same(q, a.Russian) || Same(q, a.LicenseNameRu) || Same(q, a.Name) || Same(q, a.English) ||
           Same(q, a.Japanese) || (a.Synonyms != null && a.Synonyms.Any(s => Same(q, s)));

    static bool Same(string a, string b)
        => !string.IsNullOrWhiteSpace(a) && !string.IsNullOrWhiteSpace(b) && Normalize(a) == Normalize(b);

    // Регистр не важен, «ё» = «е», пунктуация и лишние пробелы не учитываются.
    static string Normalize(string value)
    {
        var sb = new StringBuilder(value.Length);
        bool space = false;
        foreach (char raw in value.Trim().ToLowerInvariant())
        {
            char c = raw == 'ё' ? 'е' : raw;
            if (char.IsLetterOrDigit(c))
            {
                if (space && sb.Length > 0)
                    sb.Append(' ');
                sb.Append(c);
                space = false;
            }
            else
                space = true;
        }

        return sb.ToString();
    }
    #endregion

    #region TMDB
    static readonly string[] animeLanguages = { "ja", "zh", "ko" };
    static readonly Dictionary<string, (TmdbTvInfo Tv, DateTime ExpiresAt)> tmdbCache = new();

    static bool IsOngoing(TmdbTvInfo tv)
        => tv.NextEpisodeToAir != null || !(tv.Status == "Ended" || tv.Status == "Canceled");

    static bool IsAnime(TmdbTvInfo tv)
    {
        if (tv == null || !animeLanguages.Contains(tv.OriginalLanguage))
            return false;

        return (tv.Genres != null && tv.Genres.Any(g => g?.Id == 16)) ||
               (tv.Keywords?.Results != null && tv.Keywords.Results.Any(k => string.Equals(k?.Name, "anime", StringComparison.OrdinalIgnoreCase)));
    }

    // Кеш на тайтл (неделя для завершённых, 6 ч для выходящих): сезоны одного сериала используют один ответ.
    static async Task<TmdbTvInfo> GetTmdbTv(long tmdbId, string language)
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
                if (tmdbCache.Count >= 1000)
                    tmdbCache.Clear();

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

        foreach (string q in titleQueries.Take(3))
        {
            var search = await AniLibertyGet($"{AniLibertyApi}/app/search/releases?query={Uri.EscapeDataString(q)}");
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
                if (franchiseIds.Count > 0 || franchiseCalls >= 5)
                    break;

                franchiseCalls++;
                var fr = await AniLibertyGet($"{AniLibertyApi}/anime/franchises/release/{sid}");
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

                        if (AcceptRelease(rel, malIds, malComplete) && fx.TryGetProperty("release_id", out var rid) && rid.ValueKind == JsonValueKind.Number && rid.TryGetInt32(out int rn) && !franchiseIds.Contains(rn))
                            franchiseIds.Add(rn);
                    }
                }
            }

            if (franchiseIds.Count > 0)
                break;
        }

        // нет франшизы с нужным Shikimori ID — прежний перебор найденных релизов
        if (franchiseIds.Count > 0)
            ids = franchiseIds;

        // Кандидаты: год релиза (0 — неизвестен) и названия. Год сезона TMDB сначала сравнивается точно,
        // допуск ±1 нужен только если точного совпадения нет (иначе релиз S1 с тем же числом серий подходит и для S2).
        var candidates = new List<(int Year, IviResult Result)>();

        foreach (int id in ids)
        {
            var doc = await AniLibertyGet($"{AniLibertyApi}/anime/releases/{id}");
            if (doc == null || doc.RootElement.ValueKind != JsonValueKind.Object)
                continue;

            var root = doc.RootElement;
            if (!AcceptRelease(root, malIds, malComplete))
                continue;

            int ry = root.TryGetProperty("year", out var y) && y.ValueKind == JsonValueKind.Number && y.TryGetInt32(out int yv) ? yv : 0;
            if (year > 0 && ry > 0 && Math.Abs(ry - year) > 1)
                continue;

            if (!root.TryGetProperty("episodes", out var eps) || eps.ValueKind != JsonValueKind.Array || eps.GetArrayLength() != count)
                continue;

            var names = new Dictionary<string, string>();
            var ordinals = new HashSet<int>();
            foreach (var e in eps.EnumerateArray())
            {
                if (!e.TryGetProperty("ordinal", out var o) || o.ValueKind != JsonValueKind.Number || !o.TryGetInt32(out int ord) || ord < 1 || ord > count)
                    break;

                ordinals.Add(ord);
                string name = e.TryGetProperty("name", out var nm) && nm.ValueKind == JsonValueKind.String ? nm.GetString() : null;
                name = name == null ? null : anilPrefixRe.Replace(name, "").Trim();
                if (!string.IsNullOrEmpty(name) && !stubRe.IsMatch(name))
                    names[ord.ToString()] = name;
            }

            if (ordinals.Count != count || names.Count * 5 < count * 4)
                continue;

            candidates.Add((ry, new IviResult { count = count, names = names }));
        }

        var pool = year > 0 && candidates.Any(c => c.Year == year)
            ? candidates.Where(c => c.Year == year).ToList()
            : candidates;

        return pool.Count == 1 ? pool[0].Result : null;
    }

    async Task<JsonDocument> AniLibertyGet(string url)
    {
        lock (anilCache)
        {
            if (anilCache.TryGetValue(url, out var c) && c.ExpiresAt > DateTime.UtcNow)
                return c.Doc;
        }

        string text = await Http.Get(url, timeoutSeconds: 10);
        if (string.IsNullOrWhiteSpace(text))
        {
            anilFailed = true;
            return null;
        }

        JsonDocument doc;
        try { doc = JsonDocument.Parse(text); }
        catch (JsonException) { anilFailed = true; return null; }

        lock (anilCache)
        {
            if (anilCache.Count >= 500)
                anilCache.Clear();

            anilCache[url] = (doc, DateTime.UtcNow.Add(ongoingLifetime));
        }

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

    sealed class TmdbTvInfo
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

    sealed class TmdbSeasonInfo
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

    sealed class TmdbNamed
    {
        [JsonPropertyName("id")] public int Id { get; set; }
        [JsonPropertyName("name")] public string Name { get; set; }
    }

    sealed class TmdbKeywords
    {
        [JsonPropertyName("results")] public List<TmdbNamed> Results { get; set; }
    }

    sealed class GqlResponse
    {
        [JsonPropertyName("data")] public GqlData Data { get; set; }
    }

    sealed class GqlData
    {
        [JsonPropertyName("animes")] public List<GqlAnime> Animes { get; set; }
    }

    sealed class GqlAnime
    {
        [JsonPropertyName("id")] public string Id { get; set; }
        [JsonPropertyName("name")] public string Name { get; set; }
        [JsonPropertyName("russian")] public string Russian { get; set; }
        [JsonPropertyName("licenseNameRu")] public string LicenseNameRu { get; set; }
        [JsonPropertyName("english")] public string English { get; set; }
        [JsonPropertyName("japanese")] public string Japanese { get; set; }
        [JsonPropertyName("synonyms")] public List<string> Synonyms { get; set; }
        [JsonPropertyName("kind")] public string Kind { get; set; }
        [JsonPropertyName("airedOn")] public GqlDate AiredOn { get; set; }
        [JsonPropertyName("externalLinks")] public List<GqlLink> ExternalLinks { get; set; }
    }

    sealed class GqlDate
    {
        [JsonPropertyName("year")] public int? Year { get; set; }
    }

    sealed class GqlLink
    {
        [JsonPropertyName("kind")] public string Kind { get; set; }
        [JsonPropertyName("url")] public string Url { get; set; }
    }
    #endregion
}
