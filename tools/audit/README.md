# tools/audit — проверка достоверности TMDB

Сбор и анализ данных по программе `claude/tmdb-validation-program.md` (проект Lampac): сезоны, число серий, нумерация и русские названия TMDB в сравнении с независимыми источниками и с балансерами Lampac.

Модуль Lampac эти файлы не использует, в сборку они не входят. Скрипты только читают данные. Нужен Python 3.9+ без сторонних пакетов.

## Запуск

```bash
cd tools/audit
# 1. Выборка, TMDB, cub, TVmaze, Kometa, Shikimori, ivi, AniLiberty, Jikan (по 50 тайтлов на группу)
python3 -u collect.py --per-group 50

# 2. Балансеры через свой Lampac (этап 3). Параметры аккаунта в файлы не записываются
python3 -u collect.py --stages balancers --lampac http://127.0.0.1:9118 \
    --account "account_email=ВАШ_EMAIL&uid=ВАШ_UID" --balancer-titles control,5

# 3. Отчёт
python3 analyze.py
```

Повторный запуск берёт ответы с диска. Флаг `--refresh` запрашивает их заново. Снимок называется по дате (`--snapshot`). Для этапа 6 (динамика) раз в неделю запускайте сбор с новой датой.

## Группы

| Код | Что | Отбор (TMDB discover) |
|---|---|---|
| A | западные сериалы | US/GB, без анимации, реалити, ток-шоу и новостей |
| B | западные мультсериалы | US/GB/CA/FR, жанр 16 |
| C | аниме | язык ja, жанр 16 |
| D | дорамы | язык ko/zh, без анимации и реалити |
| K | контрольные | 91768, 45790, 37807, 285899, 260823, 1399, 1396, 60572, The Chelsea Detective, Kusuriya no Hitorigoto |

Половина группы берётся по популярности, половина по числу голосов.

## Источники и лимиты

| Источник | Для чего | Пауза между запросами |
|---|---|---|
| api.themoviedb.org | `tv/{id}` ru/en, `season/{n}` ru/en, включая сезон 0 | 0,05 с |
| tmdb.cub.red | `tv/{id}`, чтобы сравнить `episode_count` с api (F4) | 0,3 с |
| TVmaze | серии по imdb/tvdb id | 0,55 с |
| Kometa Anime-IDs | tvdb_id → mal_id (id Shikimori) | один файл на снимок |
| Shikimori GraphQL | поиск, записи по id, франшиза, `externalLinks` | 0,75 с, User-Agent `SmShi` |
| ivi | страницы сезонов, только по ссылке из Shikimori | 1 с |
| AniLiberty | поиск релизов, `episodes[].name` | 0,5 с |
| Jikan (MAL) | серии записей tv/ona | 1,05 с |
| animeApi | только `--stages animeapi`, лимит 30 запросов за 10 минут | 21 с |
| Lampac | `externalids`, `lite/events`, ответы балансеров (`rjson=true`), до двух уровней (сезоны → серии) | 0,35 с |

Ключ TMDB по умолчанию — общий `cub.api_key` из Lampac. Свой ключ задаётся через `--tmdb-key` или переменную `TMDB_KEY`. Значения `api_key`, `account_email`, `uid`, `token` и `cub_id` маскируются в сохранённых URL.

## Данные

```
data/<снимок>/sample.json
data/<снимок>/raw/<источник>/<ключ>.json   {url, status, fetched, body[, meta]}
data/<снимок>/seasons.csv
data/<снимок>/balancers.csv
data/<снимок>/summary.md
```

Папка `data/` в git не попадает (`.gitignore`).

### seasons.csv (строка на сезон TMDB)

| Колонка | Значение |
|---|---|
| ec_api / ec_cub | `episode_count` из `tv/{id}` api и cub |
| list_len, aired, future | длина списка `season/{n}`, сколько вышло на дату снимка, сколько ещё не вышло |
| num_first, num_last, num_gaps | диапазон номеров серий и пропуски |
| stubs_ru / stubs_en | заглушки «Эпизод N» / «Episode N» или пустые названия |
| no_still | серии без кадра |
| finale_inside | `episode_type=finale` не на последней серии |
| lampa_split_at | индекс, где Lampa разрежет список (разрыв дат > 90 дней, F1); считается для всех сезонов |
| tvmaze_total / tvmaze_aired / tvmaze_found | регулярные серии TVmaze в этом сезоне (не для аниме) |
| shiki_found, shiki_franchise_tv, shiki_franchise_eps | точные совпадения названия в Shikimori, записи tv/ona франшизы и сумма их серий |
| ivi_count / ivi_names | число серий на ivi и настоящих названий |
| show_status, ongoing | `status` сериала из TMDB; `ongoing=1`, если в сезоне есть невышедшие серии или сериал продолжается, это последний сезон и серии выходили за последние 120 дней |

### balancers.csv (строка на тайтл × балансер × сезон)

`status`: `season`, `episode`, `similar`, `html`, `not json`, `http NNN`. Номера серий без распознанного номера (`e`=0) в расчёт не входят и считаются в `e_zero`.

Правило подстановки данных TMDB (колонки `ongoing`, `rule`, `compat`): для завершённого сезона нужны номера ровно 1..N, где N равно числу вышедших серий TMDB (`rule=equal`); для выходящего — номера 1..k подряд и k не больше числа вышедших плюс 1 (`rule=prefix`). `compat=1`, если правило выполнено. В `summary.md` сезон классифицируется по большинству основных балансеров с ответом (нужно не меньше трёх): все совместимы, большинство совместимо, спорный. Для `episode`: число серий, min/max номер, пропуски, число голосов, активный голос, длина списка TMDB и вышедшие серии, `match_aired` (число совпало) и `match_numbers` (номера ровно 1..N).

## Что не проверено

- Запросы к Shikimori GraphQL с полями `franchise`, `related`, `episodesAired` и к AniLiberty не запускались из этой среды. Ответ с ошибкой сохраняется в `raw`, и его видно в отчёте.
- По умолчанию опрашиваются только балансеры модулей `Modules/OnlineRUS` и `Modules/OnlineAnime` (список маршрутов `lite/<имя>` в начале `collect.py`), и только те, что ваш Lampac вернул в `lite/events`. `--balancers all` снимает фильтр.
- Для аниме структура сравнивается с суммой серий франшизы Shikimori. Разбивку на сезоны по Kometa (`tvdb_season`, `tvdb_epoffset`) анализатор пока не использует.

## Сверка спорных сезонов с TVDB (сайт, не API)

Только для сезонов из `disputed.csv` (спорные по балансерам и расхождения TMDB/TVmaze), пауза 4 с, ответы кешируются.
tvdb_id берётся из TMDB `external_ids`, адрес сериала — по редиректу `thetvdb.com/dereferrer/series/<id>` (не проверено), затем `/seasons/official/<N>`.

```bash
python3 analyze.py data/<снимок>            # пишет disputed.csv
python3 -u collect.py --snapshot <снимок> --stages tvdb
python3 tvdb_report.py data/<снимок>        # tvdb.csv: число серий и длительность TVDB против TMDB и балансеров
```

Если «серий 0» при status 200 — разметка страницы отличается от ожидаемой: пришлите файл из `data/<снимок>/raw/tvdb/`, поправлю `parse_tvdb_season`.

## Группы серий TMDB (episode_groups)

Проверка, чинят ли альтернативные раскладки TMDB спорные сезоны (пример: «Монолог фармацевта», группа «Seasons» делит S1 из 60 серий на 24/24/12).

```bash
python3 -u collect.py --snapshot <снимок> --stages groups    # tv/{id}/episode_groups и содержимое групп (~205 + число групп запросов)
python3 groups_report.py data/<снимок>                       # groups.csv и сводка
```

Эталон числа серий: мода балансеров (≥3 ответа), иначе TVDB (`tvdb.csv`). Номера типов групп (1–7) даны по документации TMDB.

### Правило «Seasons» по всем тайтлам

```bash
python3 groups_rule.py data/<снимок>      # без запросов; пишет groups_rule.csv
```

Сезон TMDB попадает под правило, если набор групп «Seasons» делит его на ≥2 части (группы целиком из серий этого сезона), а сумма частей равна числу серий сезона. Класс сравнивает первую часть с эталоном (мода балансеров ≥3 или TVDB): «эталон = TMDB» — ложное срабатывание.

## kinoapi.lampac.dev (сверка спорных сезонов)

Ключ API выдаётся в кабинете сервиса; в репозиторий и в чат его не кладём, только переменная окружения. Лимит сервиса 8 запросов/с на IP (в сборщике пауза 0,2 с).
Запрашиваются карточка, список сезонов и серии спорных сезонов по TMDB id (`/titles/by/tmdb/{id}?type=tv`, `/tv/by/tmdb/{id}/seasons`, `/tv/by/tmdb/{id}/seasons/{n}/episodes`, `lang=ru`).

```bash
export KINOAPI_KEY=...                                     # в этой же сессии терминала
python3 -u collect.py --snapshot <снимок> --stages kinoapi # после analyze.py (нужен disputed.csv)
python3 kinoapi_report.py data/<снимок> --probe            # структура ответов (проверка разбора)
python3 kinoapi_report.py data/<снимок>                    # kinoapi.csv: серии kinoapi против TMDB, TVDB и балансеров
```

Дополнительно: `/anime/mappings/by/tmdb/{id}?type=tv` (правила сопоставления сезонов TMDB с MAL/TVDB/AniDB/TheXEM) и `/anime/mappings/by/tmdb/{id}/episodes?season=N`.
Названия полей сезонов и серий в документации не описаны, поэтому разбор сначала проверяется через `--probe`.
