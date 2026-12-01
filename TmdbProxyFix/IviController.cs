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
// сам ivi не ищется. Ответ: {"count": число серий на ivi, "names": {"номер": "название"}},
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
    static readonly TimeSpan cacheLifetime = TimeSpan.FromHours(12);
    static readonly TimeSpan errorCacheLifetime = TimeSpan.FromMinutes(30);

    // Одновременные запросы одного сезона ждут один общий поиск, а не повторяют его.
    static readonly Dictionary<string, Task<string>> inflight = new();

    // TMDB или поиск Shikimori не ответили (обычно 429): пустой результат кешируется ненадолго.
    bool searchFailed;

    const string EmptyJson = "{\"count\":0,\"names\":{}}";

    static readonly Regex iviTitleRe = new Regex(
        "posterUprightDetailBlock__titleText\"[^>]*>([^<]*)<",
        RegexOptions.Compiled);
    static readonly Regex iviNumberedRe = new Regex(@"^\s*(\d+)\s*\.\s*(.*?)\s*$", RegexOptions.Compiled);
    static readonly Regex stubRe = new Regex(@"^\s*(Эпизод|Серия|Episode)\s*\d+\s*$", RegexOptions.Compiled | RegexOptions.IgnoreCase);
    static readonly Regex seasonSuffixRe = new Regex(@"/season\d+/?$", RegexOptions.Compiled | RegexOptions.IgnoreCase);

    [HttpGet]
    [Route("tmdbfix/ivi")]
    async public Task<ActionResult> Ivi(long tmdb_id, int season)
    {
        if (tmdb_id <= 0 || season <= 0)
            return JsonText(EmptyJson);

        string key = $"{tmdb_id}:{season}";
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
                task = Load(key, tmdb_id, season);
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

    async Task<string> Load(string key, long tmdb_id, int season)
    {
        string json = EmptyJson;
        TimeSpan lifetime = cacheLifetime;

        try
        {
            string iviBase = await FindIviBase(tmdb_id);
            if (iviBase == null && searchFailed)
                lifetime = errorCacheLifetime;
            else if (iviBase != null)
            {
                var result = await LoadIviSeason(iviBase, season);
                if (result == null)
                    lifetime = errorCacheLifetime;
                else if (result.count > 0)
                    json = JsonSerializer.Serialize(result);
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

        bool englishAdded = false;
        for (int i = 0; i < queries.Count; i++)
        {
            var found = await SearchShikimori(queries[i]);
            var exact = found?.Where(a => queries.Any(q => IsTitleOf(q, a))).ToList();
            var anime = exact == null ? null : SelectExact(exact, year);

            if (anime == null)
            {
                // Английское название — только если русское и оригинальное не нашли тайтл.
                if (i == queries.Count - 1 && !englishAdded)
                {
                    englishAdded = true;
                    add((await GetTmdbTv(tmdbId, "en-US"))?.Name);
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

    static async Task ShikimoriThrottle()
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

    static bool IsAnime(TmdbTvInfo tv)
    {
        if (tv == null || !animeLanguages.Contains(tv.OriginalLanguage))
            return false;

        return (tv.Genres != null && tv.Genres.Any(g => g?.Id == 16)) ||
               (tv.Keywords?.Results != null && tv.Keywords.Results.Any(k => string.Equals(k?.Name, "anime", StringComparison.OrdinalIgnoreCase)));
    }

    // Кеш 12 ч на тайтл: сезоны одного сериала используют один ответ.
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

                tmdbCache[key] = (tv, DateTime.UtcNow.Add(cacheLifetime));
            }
        }

        return tv;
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
        [JsonPropertyName("original_language")] public string OriginalLanguage { get; set; }
        [JsonPropertyName("genres")] public List<TmdbNamed> Genres { get; set; }
        [JsonPropertyName("keywords")] public TmdbKeywords Keywords { get; set; }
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
