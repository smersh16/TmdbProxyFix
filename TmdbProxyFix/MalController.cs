using Microsoft.AspNetCore.Mvc;
using Shared;
using Shared.Models.Base;
using Shared.Services;
using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;

namespace TmdbProxy;

public class TmdbMalController : BaseController
{
    const string ShikimoriGraphQlUrl = "https://shikimori.io/api/graphql";

    static readonly IReadOnlyList<HeadersModel> shikimoriHeaders = HeadersModel.Init(
        ("User-Agent", "SmShi"),
        ("Accept", "application/json")
    );

    static readonly SemaphoreSlim shikimoriRateLock = new(1, 1);
    static readonly TimeSpan shikimoriMinInterval = TimeSpan.FromMilliseconds(600);
    static DateTime shikimoriLastRequest = DateTime.MinValue;

    static readonly Dictionary<long, (long? MalId, DateTime ExpiresAt)> cache = new();
    static readonly Dictionary<long, Task<LookupResult>> inflight = new();
    static readonly Dictionary<string, (TmdbTvInfo Tv, DateTime ExpiresAt)> tmdbCache = new();

    static readonly TimeSpan finishedLifetime = TimeSpan.FromDays(7);
    static readonly TimeSpan ongoingLifetime = TimeSpan.FromHours(6);
    static readonly TimeSpan errorCacheLifetime = TimeSpan.FromMinutes(30);

    [HttpGet]
    [Route("tmdbfix/mal")]
    async public Task<ActionResult> Mal(long tmdb_id)
    {
        if (tmdb_id <= 0)
            return JsonText(null);

        lock (cache)
        {
            if (cache.TryGetValue(tmdb_id, out var c) && c.ExpiresAt > DateTime.UtcNow)
                return JsonText(c.MalId);
        }

        Task<LookupResult> task;
        bool owner = false;

        lock (inflight)
        {
            if (!inflight.TryGetValue(tmdb_id, out task))
            {
                task = Load(tmdb_id);
                inflight[tmdb_id] = task;
                owner = true;
            }
        }

        try
        {
            var result = await task;
            return JsonText(result.MalId);
        }
        finally
        {
            if (owner)
            {
                lock (inflight)
                    inflight.Remove(tmdb_id);
            }
        }
    }

    async Task<LookupResult> Load(long tmdbId)
    {
        var result = new LookupResult { Lifetime = finishedLifetime };

        try
        {
            var tv = await GetTmdbTv(tmdbId, "ru");
            if (tv == null)
                result.Failed = true;
            else
            {
                result.Lifetime = IsOngoing(tv) ? ongoingLifetime : finishedLifetime;

                if (IsAnime(tv))
                {
                    int year = 0;
                    if (!string.IsNullOrEmpty(tv.FirstAirDate) && tv.FirstAirDate.Length >= 4)
                        int.TryParse(tv.FirstAirDate[..4], NumberStyles.None, CultureInfo.InvariantCulture, out year);

                    var queries = new List<string>();
                    AddQuery(queries, tv.Name);
                    AddQuery(queries, tv.OriginalName);

                    foreach (var query in queries)
                    {
                        var found = await SearchShikimori(query);
                        if (found.Failed)
                        {
                            result.Failed = true;
                            continue;
                        }

                        var exact = found.Animes?.Where(a => IsTitleOf(query, a)).ToList();
                        var anime = exact == null ? null : SelectExact(exact, year);
                        if (TryGetMalId(anime, out long malId))
                        {
                            result.MalId = malId;
                            break;
                        }
                    }

                    // Английское название — только fallback после русского и оригинального.
                    if (!result.MalId.HasValue)
                    {
                        var english = await GetTmdbTv(tmdbId, "en-US");
                        if (english == null)
                            result.Failed = true;
                        else if (!string.IsNullOrWhiteSpace(english.Name) &&
                            !queries.Any(x => Normalize(x) == Normalize(english.Name)))
                        {
                            var found = await SearchShikimori(english.Name);
                            if (found.Failed)
                                result.Failed = true;
                            else
                            {
                                var exact = found.Animes?.Where(a => IsTitleOf(english.Name, a)).ToList();
                                var anime = exact == null ? null : SelectExact(exact, year);
                                if (TryGetMalId(anime, out long malId))
                                    result.MalId = malId;
                            }
                        }
                    }
                }
            }
        }
        catch (OperationCanceledException)
        {
            // Не кешируем отменённый запрос; вызывающий код получит отмену.
            throw;
        }
        catch (Exception)
        {
            result.Failed = true;
        }

        // Ошибка одного из поисков важна только если итоговый MAL ID не найден.
        if (result.Failed && !result.MalId.HasValue)
            result.Lifetime = errorCacheLifetime;

        lock (cache)
        {
            if (cache.Count >= 1000)
                cache.Clear();

            cache[tmdbId] = (result.MalId, DateTime.UtcNow.Add(result.Lifetime));
        }

        return result;
    }

    static void AddQuery(List<string> queries, string value)
    {
        if (!string.IsNullOrWhiteSpace(value) &&
            !queries.Any(x => Normalize(x) == Normalize(value)))
            queries.Add(value.Trim());
    }

    ActionResult JsonText(long? malId)
        => ContentTo(JsonSerializer.Serialize(new { mal_id = malId }), "application/json; charset=utf-8");

    async Task<(List<GqlAnime> Animes, bool Failed)> SearchShikimori(string query)
    {
        string gql = "query { animes(search: " + JsonSerializer.Serialize(query) +
            ", limit: 20) { id malId name russian licenseNameRu english japanese synonyms kind airedOn { year } } }";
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
                return (response.Data.Animes, false);
        }

        return (null, true);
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

    static bool TryGetMalId(GqlAnime anime, out long malId)
    {
        malId = 0;
        return anime != null &&
            long.TryParse(anime.MalId, NumberStyles.None, CultureInfo.InvariantCulture, out malId) &&
            malId > 0;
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

    static bool YearFits(GqlAnime anime, int year)
        => anime.AiredOn?.Year == null || Math.Abs(anime.AiredOn.Year.Value - year) <= 1;

    static bool IsTitleOf(string query, GqlAnime anime)
        => Same(query, anime.Russian) || Same(query, anime.LicenseNameRu) ||
           Same(query, anime.Name) || Same(query, anime.English) || Same(query, anime.Japanese) ||
           (anime.Synonyms != null && anime.Synonyms.Any(s => Same(query, s)));

    static bool Same(string a, string b)
        => !string.IsNullOrWhiteSpace(a) && !string.IsNullOrWhiteSpace(b) && Normalize(a) == Normalize(b);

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

    static bool IsOngoing(TmdbTvInfo tv)
        => tv.NextEpisodeToAir != null || !(tv.Status == "Ended" || tv.Status == "Canceled");

    static bool IsAnime(TmdbTvInfo tv)
    {
        if (tv == null || !(tv.OriginalLanguage == "ja" || tv.OriginalLanguage == "zh" || tv.OriginalLanguage == "ko"))
            return false;

        return (tv.Genres != null && tv.Genres.Any(g => g?.Id == 16)) ||
               (tv.Keywords?.Results != null && tv.Keywords.Results.Any(k =>
                   string.Equals(k?.Name, "anime", StringComparison.OrdinalIgnoreCase)));
    }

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

    sealed class LookupResult
    {
        public long? MalId { get; set; }
        public bool Failed { get; set; }
        public TimeSpan Lifetime { get; set; }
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
        [JsonPropertyName("malId")] public string MalId { get; set; }
        [JsonPropertyName("name")] public string Name { get; set; }
        [JsonPropertyName("russian")] public string Russian { get; set; }
        [JsonPropertyName("licenseNameRu")] public string LicenseNameRu { get; set; }
        [JsonPropertyName("english")] public string English { get; set; }
        [JsonPropertyName("japanese")] public string Japanese { get; set; }
        [JsonPropertyName("synonyms")] public List<string> Synonyms { get; set; }
        [JsonPropertyName("kind")] public string Kind { get; set; }
        [JsonPropertyName("airedOn")] public GqlDate AiredOn { get; set; }
    }

    sealed class GqlDate
    {
        [JsonPropertyName("year")] public int? Year { get; set; }
    }
}