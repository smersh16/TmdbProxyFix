(function () {
    'use strict';

    var unic_id = Lampa.Storage.get('lampac_unic_id', '');
    if (!unic_id) {
      unic_id = Lampa.Utils.uid(8).toLowerCase();
      Lampa.Storage.set('lampac_unic_id', unic_id);
    }
	
    function account(url){
      if (url.indexOf('account_email=') == -1) {
        var email = Lampa.Storage.get('account_email');
        if (email) url = Lampa.Utils.addUrlComponent(url, 'account_email=' + encodeURIComponent(email));
      }

      if (url.indexOf('uid=') == -1) {
        var uid = Lampa.Storage.get('lampac_unic_id', '');
        if (uid) url = Lampa.Utils.addUrlComponent(url, 'uid=' + encodeURIComponent(uid));
      }
	  
      if (url.indexOf('token=') == -1) {
        var token = '{token}';
        if (token != '') url = Lampa.Utils.addUrlComponent(url, 'token={token}');
      }
	  
      return url;
    }

    Lampa.TMDB.image = function (url) {
      var base = Lampa.Utils.protocol() + 'image.tmdb.org/' + url;
      return Lampa.Storage.field('proxy_tmdb') ? '{localhost}/tmdb/img/' + account(url) : base;
    };

    Lampa.TMDB.api = function (url) {
      var base = Lampa.Utils.protocol() + 'api.themoviedb.org/3/' + url;
      return Lampa.Storage.field('proxy_tmdb') ? '{localhost}/tmdb/api/3/' + account(url) : base;
    };

    // --- TmdbProxyFix: полный список серий сезона 1 и английские названия вместо заглушек ---
    (function () {
      var src = Lampa.Api && Lampa.Api.sources && Lampa.Api.sources.tmdb;
      if (!src || typeof src.get !== 'function' || src.__tmdbfix) return;

      var origGet = src.get;
      var stubRe = /^\s*(Эпизод|Серия|Episode)\s*\d+\s*$/i;

      function isStub(name) {
        return !name || stubRe.test(name);
      }

      // Lampa (tmdb.js) делит сезон 1 по разрывам дат > 90 дней и оставляет только первую часть,
      // исходный список кладёт в episodes_original. Возвращаем исходный список.
      function unsplit(json, season) {
        if (season == 1 && json && json.episodes_original && json.episodes_original.length) {
          json.episodes = json.episodes_original;
        }
        return json;
      }

      // Склейка частей. Возвращает новый список или null, если условия не выполнены:
      // у всех серий en-название «Title (N)», части идут подряд с (1), в каждой истории ≥ 2 частей,
      // у частей 2+ нет кадра (still_path).
      function mergeParts(eps, map, partRe) {
        var list = eps.slice().sort(function (a, b) { return a.episode_number - b.episode_number; });
        var groups = [];

        for (var i = 0; i < list.length; i++) {
          var e = list[i], x = map[e.episode_number];
          var p = x && x.name && x.name.match(partRe);
          if (!p) return null;

          var g = groups[groups.length - 1], n = parseInt(p[2]);
          if (g && g.base == p[1] && n == g.eps.length + 1) {
            if (e.still_path || x.still_path) return null;
            g.eps.push(e);
          }
          else if (n == 1) groups.push({ base: p[1], eps: [e] });
          else return null;
        }

        if (!groups.length) return null;
        for (var j = 0; j < groups.length; j++) if (groups[j].eps.length < 2) return null;

        return groups.map(function (g, idx) {
          var first = g.eps[0], r = {};
          for (var k in first) r[k] = first[k];

          var x = map[first.episode_number];
          r.episode_number = idx + 1;
          r.name = !isStub(first.name) ? first.name.replace(/[\s.]+$/, '').replace(partRe, '$1') : g.base;
          if (!r.overview && x && x.overview) r.overview = x.overview;
          r.runtime = g.eps.reduce(function (t, e) { return t + (e.runtime || 0); }, 0) || first.runtime;
          return r;
        });
      }

      // Карточка, из которой открыт список серий (Online: activity.movie, полная карточка: activity.card).
      function currentCard(tmdbId) {
        try {
          var a = Lampa.Activity.active();
          var c = a && (a.movie || a.card);
          if (c && (String(c.id) == String(tmdbId) || String(c.tmdb_id) == String(tmdbId))) return c;
        } catch (err) { }
        return null;
      }

      // Только аниме (японская, китайская, корейская анимация): для остальных сериалов запрос к серверу не делается.
      function isAnime(card) {
        if (!card || ['ja', 'zh', 'ko'].indexOf(card.original_language) == -1) return false;
        var ids = (card.genres || []).map(function (g) { return g.id; }).concat(card.genre_ids || []);
        if (ids.indexOf(16) != -1) return true;
        var kw = card.keywords && card.keywords.results;
        return !!(kw && kw.some(function (k) { return k.name == 'anime'; }));
      }

      // Русские названия с ivi (сервер берёт ссылку на ivi у тайтла на Shikimori; без ссылки ivi не используется).
      // Запрос только для аниме, открытого из карточки; иначе сразу дальше, без обращения к серверу.
      // Подставляются только вместо заглушек и только если число серий на ivi совпадает с TMDB.
      function iviNames(tmdbId, season, eps, done) {
        var card = currentCard(tmdbId);
        if (!isAnime(card)) return done();

        var finished = false;
        function finish() {
          if (finished) return;
          finished = true;
          done();
        }

        var timer = setTimeout(finish, 10000);
        var net = new Lampa.Reguest();
        net.timeout(10000);
        // Названия и год из карточки: серверу не нужно запрашивать их у TMDB.
        var url = '{localhost}/tmdbfix/ivi?tmdb_id=' + tmdbId + '&season=' + season +
          '&title=' + encodeURIComponent(card.name || card.title || '') +
          '&original_title=' + encodeURIComponent(card.original_name || card.original_title || '') +
          '&year=' + ((card.first_air_date || card.release_date || '') + '').slice(0, 4);

        net.silent(account(url), function (r) {
          clearTimeout(timer);
          try {
            if (r && r.names && r.count == eps.length) {
              eps.forEach(function (e) {
                var n = r.names[e.episode_number];
                if (n && isStub(e.name)) e.name = n;
              });
            }
          } catch (err) { }
          finish();
        }, function () {
          clearTimeout(timer);
          finish();
        });
      }

      src.get = function (method, params, oncomplete, onerror) {
        var m = typeof method == 'string' && method.match(/^tv\/(\d+)\/season\/(\d+)$/);
        if (!m || (params && params.langs)) return origGet.apply(this, arguments);

        var self = this, season = parseInt(m[2]);
        // oncomplete вызывается ровно один раз (запрос ivi идёт с таймером).
        var completed = false, complete = oncomplete;
        oncomplete = function (j) {
          if (completed) return;
          completed = true;
          complete(j);
        };

        origGet.call(self, method, params || {}, function (json) {
          try {
            unsplit(json, season);

            var eps = json && json.episodes;
            var langEn = (Lampa.Storage.field('tmdb_lang') || '').indexOf('en') === 0;

            // Порядок источников названий: TMDB на языке интерфейса -> ivi -> TMDB en-US.
            // Сезон 0 (спецвыпуски) на ivi не ищется.
            if (season > 0 && eps && eps.length && !langEn && eps.some(function (e) { return isStub(e.name); }))
              iviNames(m[1], season, eps, withEnglish);
            else
              withEnglish();
          } catch (err) {
            oncomplete(json);
          }

          function withEnglish() {
            try {
              // en нужен для заглушек и для проверки склейки частей. Склейка возможна, только если
              // у частей 2+ нет кадра, то есть кадра нет минимум у половины серий; иначе en не запрашивается.
              var stubs = eps ? eps.filter(function (e) { return isStub(e.name); }).length : 0;
              var noStill = eps ? eps.filter(function (e) { return !e.still_path; }).length : 0;

              if (!eps || !eps.length || langEn || (!stubs && noStill * 2 < eps.length)) return oncomplete(json);

              origGet.call(self, method, { langs: 'en-US' }, function (en) {
                try {
                  unsplit(en, season);
                  var map = {};
                  (en.episodes || []).forEach(function (e) { map[e.episode_number] = e; });

                  var partRe = /^(.*\S)\s*\((\d+)\)\s*$/;

                  // Сезон, где каждая серия TMDB разбита на части «Title (1)», «Title (2)», а у частей 2+ нет кадра
                  // (пример: The Chelsea Detective, сезоны 3–4: 8 частей по 45 мин вместо 4 серий по 90).
                  // Склеиваем части в одну серию с нумерацией 1..N, как у балансеров.
                  var merged = mergeParts(eps, map, partRe);
                  if (merged) {
                    json.episodes = merged;
                    return oncomplete(json);
                  }

                  // Многосерийные истории: русское название есть только у одной части — «Смерть в эфире (2)».
                  var ruBase = {};
                  eps.forEach(function (e) {
                    var x = map[e.episode_number];
                    var p = x && x.name && x.name.match(partRe);
                    if (p && !isStub(e.name) && !ruBase[p[1]]) ruBase[p[1]] = e.name.replace(/[\s.]+$/, '').replace(partRe, '$1');
                  });

                  eps.forEach(function (e) {
                    var x = map[e.episode_number];
                    if (!x) return;
                    if (isStub(e.name) && x.name && !isStub(x.name)) {
                      var p = x.name.match(partRe);
                      e.name = p && ruBase[p[1]] ? ruBase[p[1]] + ' (' + p[2] + ')' : x.name;
                    }
                    if (!e.overview && x.overview) e.overview = x.overview;
                  });
                } catch (err) { }
                oncomplete(json);
              }, function () {
                oncomplete(json);
              });
            } catch (err) {
              oncomplete(json);
            }
          }
        }, onerror);
      };

      src.__tmdbfix = true;
    })();

    Lampa.Settings.listener.follow('open', function (e) {
      if (e.name == 'tmdb') {
        e.body.find('[data-parent="proxy"]').remove();
      }
    });

})();
