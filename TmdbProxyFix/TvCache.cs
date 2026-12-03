using System;
using System.Linq;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace TmdbProxy;

// Срок кеша ответов TMDB по типу сериала: завершённые — долго, выходящие — коротко.
static class TvCache
{
    static readonly Regex tvRe = new Regex(@"^/3/tv/\d+$", RegexOptions.Compiled);
    static readonly Regex seasonRe = new Regex(@"^/3/tv/\d+/season/\d+$", RegexOptions.Compiled);

    // Сезон считается выходящим, если последняя серия вышла не позднее этого числа дней назад.
    const int SeasonFreshDays = 14;

    public static bool IsTvPath(string path) => tvRe.IsMatch(path) || seasonRe.IsMatch(path);

    // true — сериал/сезон выходит (или не удалось определить), false — завершён.
    public static bool IsOngoing(string path, ReadOnlySpan<byte> body)
    {
        try
        {
            using var doc = JsonDocument.Parse(body.ToArray());
            var root = doc.RootElement;

            if (tvRe.IsMatch(path))
            {
                if (root.TryGetProperty("next_episode_to_air", out var next) && next.ValueKind == JsonValueKind.Object)
                    return true;

                if (root.TryGetProperty("status", out var st) && st.ValueKind == JsonValueKind.String)
                {
                    string s = st.GetString();
                    return !(s == "Ended" || s == "Canceled");
                }

                return true;
            }

            if (!root.TryGetProperty("episodes", out var eps) || eps.ValueKind != JsonValueKind.Array || eps.GetArrayLength() == 0)
                return true;

            DateTime last = DateTime.MinValue;
            foreach (var e in eps.EnumerateArray())
            {
                if (!e.TryGetProperty("air_date", out var ad) || ad.ValueKind != JsonValueKind.String ||
                    !DateTime.TryParse(ad.GetString(), System.Globalization.CultureInfo.InvariantCulture,
                        System.Globalization.DateTimeStyles.None, out var d))
                    return true; // у серии нет даты: ещё не анонсирована полностью

                if (d > last)
                    last = d;
            }

            return last > DateTime.UtcNow.Date.AddDays(-SeasonFreshDays);
        }
        catch
        {
            return true;
        }
    }
}
