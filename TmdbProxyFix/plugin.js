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

      src.get = function (method, params, oncomplete, onerror) {
        var m = typeof method == 'string' && method.match(/^tv\/(\d+)\/season\/(\d+)$/);
        if (!m || (params && params.langs)) return origGet.apply(this, arguments);

        var self = this, season = parseInt(m[2]);

        origGet.call(self, method, params || {}, function (json) {
          try {
            unsplit(json, season);

            var eps = json && json.episodes;
            var need = eps && eps.filter(function (e) { return isStub(e.name); });

            if (!need || !need.length || (Lampa.Storage.field('tmdb_lang') || '').indexOf('en') === 0) return oncomplete(json);

            origGet.call(self, method, { langs: 'en-US' }, function (en) {
              try {
                unsplit(en, season);
                var map = {};
                (en.episodes || []).forEach(function (e) { map[e.episode_number] = e; });

                // Многосерийные истории: en «Title (1)», «Title (2)»; русское название есть только у одной части.
                // Берём его как основу: «Смерть в эфире (2)».
                var partRe = /^(.*\S)\s*\((\d+)\)\s*$/;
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
