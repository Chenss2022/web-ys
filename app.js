/* 影视仓 · 网页版
 * 纯前端 + 本地代理，无框架、无构建。
 */
(function () {
  'use strict';

  // ---------------- 常量 ----------------
  var LS = {
    config: 'ysc.config',
    cfgUrl: 'ysc.cfgUrl',
    fav: 'ysc.fav',
    hist: 'ysc.hist',
    proxy: 'ysc.proxy',
    quark: 'ysc.quarkCookie',
    uc: 'ysc.ucCookie'
  };
  var UA_HEADERS = { 'User-Agent': 'okhttp/3.12.0' };
  var PUBLIC_PROXY = 'https://api.allorigins.win/raw?url=';

  // ---------------- 工具 ----------------
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  // iOS Safari 兼容的点击绑定：
  // 旧版 iOS 上，div 等非表单元素经常不触发 click；部分情况下按钮也会漏。
  // 同时监听 touchend 和 click，touchend 立即触发并用时间戳防止随后的 click 重复触发；
  // 手指滑动超过 12px 视为滚动，不当作点击。
  function onTap(node, fn) {
    var lastTouch = 0;
    var startPt = null;
    node.addEventListener('touchstart', function (e) {
      var t = e.changedTouches && e.changedTouches[0];
      if (t) startPt = { x: t.clientX, y: t.clientY };
    }, { passive: true });
    node.addEventListener('touchend', function (e) {
      var t = e.changedTouches && e.changedTouches[0];
      if (!t) return;
      if (startPt) {
        var dx = Math.abs(t.clientX - startPt.x), dy = Math.abs(t.clientY - startPt.y);
        if (dx > 16 || dy > 16) return; // 是滑动/滚动，不是点击
      }
      lastTouch = Date.now();
      if (e.cancelable) e.preventDefault(); // 阻止随后重复的 click
      fn(e);
    }, { passive: false });
    node.addEventListener('click', function (e) {
      if (Date.now() - lastTouch < 700) return; // 已由 touchend 处理
      fn(e);
    });
    node.addEventListener('touchcancel', function () { startPt = null; }, { passive: true });
  }
  function toast(msg, ms) {
    var t = $('toast');
    t.textContent = msg;
    t.classList.remove('hidden');
    clearTimeout(toast._t);
    toast._t = setTimeout(function () { t.classList.add('hidden'); }, ms || 2600);
  }
  function show(node) { node.classList.remove('hidden'); }
  function hide(node) { node.classList.add('hidden'); }

  // ---------------- 状态 ----------------
  var S = {
    config: null,
    sites: [],        // 支持的站点
    siteIdx: 0,
    mode: 'recommend', // recommend | category
    catCache: {},     // siteKey -> [categories]
    recommend: [],
    cats: [],
    catIdx: 0,
    videos: [],
    page: 1,
    pageCount: 1,
    loading: false,
    tab: 'home',
    detail: null,     // {item, content, flags}
    flagIdx: 0,
    currentEp: null,
    epIdx: -1,        // 当前线路里的集数下标（上一集/下一集用）
    hls: null,
    quarkSid: '',     // 夸克会话 id（仅内存，由 /quark/status 返回）
    ucSid: '',        // UC 会话 id（仅内存，由 /uc/status 返回）
    pan: { url: '', pwd_id: '', stoken: '', pdir: '0', list: [], stack: [], saved: {} }
  };

  // ---------------- 网络层 ----------------
  function proxyMode() {
    return localStorage.getItem(LS.proxy) || 'local';
  }

  function isFileMode() {
    return location.protocol === 'file:';
  }

  function isSameOrigin(url) {
    try {
      var u = new URL(url, location.href);
      return u.origin === location.origin;
    } catch (e) {
      return false;
    }
  }

  function proxied(url) {
    // 同源请求不要走代理。
    // 部署在 Cloudflare 时，Worker 去 fetch 自己的域名属于「自引用」，
    // Cloudflare 会直接返回 502 —— 表现为「载入示例配置失败」。
    if (isSameOrigin(url)) return url;

    var mode = proxyMode();
    if (isFileMode() && mode === 'local') mode = 'public';
    if (mode === 'local') {
      return location.origin + '/proxy?url=' + encodeURIComponent(url);
    }
    if (mode === 'public') {
      return PUBLIC_PROXY + encodeURIComponent(url);
    }
    return url;
  }

  function fetchText(url, timeout) {
    timeout = timeout || 20000;
    var ctrl = new AbortController();
    var timer = setTimeout(function () { ctrl.abort(); }, timeout);
    return fetch(proxied(url), { signal: ctrl.signal, cache: 'no-store' })
      .then(function (r) {
        clearTimeout(timer);
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.text();
      })
      .catch(function (e) {
        clearTimeout(timer);
        throw e;
      });
  }

  function fetchJSON(url, timeout) {
    return fetchText(url, timeout).then(function (t) {
      t = t.replace(/^\uFEFF/, '').trim();
      try { return JSON.parse(t); }
      catch (e) {
        var head = t.slice(0, 40).replace(/\s+/g, ' ');
        var hint = '';
        if (/^</.test(t)) hint = '（返回的是网页 HTML，不是配置）';
        else if (/JFIF|^\x89PNG|^\xFF\xD8/.test(t.slice(0, 10))) hint = '（返回的是图片）';
        else if (!t) hint = '（返回内容为空）';
        throw new Error('这个地址返回的不是 JSON 配置' + hint + '：' + head);
      }
    });
  }

  // 补全协议头：用户可能只填 www.xxx.cc/tv
  function normalizeUrl(u) {
    u = (u || '').trim();
    if (!u) return u;
    if (!/^https?:\/\//i.test(u) && !/^file:/i.test(u)) u = 'http://' + u;
    return u;
  }

  // ---------------- 配置 ----------------
  function loadCachedConfig() {
    var raw = localStorage.getItem(LS.config);
    if (!raw) return null;
    try { return JSON.parse(raw); } catch (e) { return null; }
  }

  function saveConfig(cfg, url) {
    S.config = cfg;
    S.sites = (cfg.sites || []).filter(function (s) { return siteKind(s) !== 'jar' && siteKind(s) !== 'none'; });
    try {
      localStorage.setItem(LS.config, JSON.stringify(cfg));
      if (url) localStorage.setItem(LS.cfgUrl, url);
    } catch (e) { /* 配置过大时忽略缓存 */ }
  }

  function siteKind(site) {
    var api = (site.api || '').trim();
    var t = site.type == null ? 1 : Number(site.type);
    if (/^fourkzn:/i.test(api)) return 'fourkzn';
    if (/^huajuan:/i.test(api)) return 'huajuan';
    if (/^maccms:\/\//i.test(api)) return 'maccms';
    if (/^star2:/i.test(api)) return 'star2';
    if (/^apprj:/i.test(api)) return 'apprj';
    if (/^csp_/i.test(api)) return 'jar';
    if (/^js_/i.test(api)) return 'js';
    if (/\.js$/i.test(api)) return 'js';
    if (t === 3) return api ? 'js' : 'none';
    if (t === 0) return 'xml';
    if (t === 1 || t === 4) return 'json';
    return 'none';
  }

  function siteLabel(kind) {
    return { json: 'JSON', xml: 'XML', js: 'JS', apprj: 'APP', star2: '网盘', fourkzn: '网盘', huajuan: '网盘', maccms: '网盘', jar: '不支持', none: '未知' }[kind] || '未知';
  }

  function panKind(site) {
    var k = siteKind(site);
    if (k === 'maccms') {
      var m = /^maccms:\/\/([a-z0-9_-]+)/i.exec((site.api || '').trim());
      return m ? ('maccms/' + m[1].toLowerCase()) : '';
    }
    return (k === 'star2' || k === 'fourkzn' || k === 'huajuan') ? k : '';
  }

  function activeSite() { return S.sites[S.siteIdx] || null; }

  // ---------------- 苹果CMS 接口 ----------------
  function joinParams(base, params) {
    var qs = Object.keys(params).map(function (k) {
      return encodeURIComponent(k) + '=' + encodeURIComponent(params[k]);
    }).join('&');
    return base + (base.indexOf('?') >= 0 ? '&' : '?') + qs;
  }

  function normBase(site) {
    var api = (site.api || '').trim();
    if (!/^https?:/i.test(api)) api = 'https://' + api;
    return api;
  }

  // ---------------- 热播影视（AppRJ）接口 ----------------
  // 原协议在周六剧场 APK 的 csp_AppRJ 里；Worker 负责签名 POST，
  // 浏览器只请求同源的 /apprj/api，避免混合内容与密钥暴露在静态 JS 里。
  function apprjApi(path, params) {
    var q = { path: path };
    Object.keys(params || {}).forEach(function (k) {
      if (params[k] !== undefined && params[k] !== null && params[k] !== '') q[k] = params[k];
    });
    return fetch(joinParams(location.origin + '/apprj/api', q), { cache: 'no-store' }).then(function (r) {
      return r.text().then(function (t) {
        var root = null;
        try { root = JSON.parse(t); } catch (e) { }
        if (!r.ok) {
          var msg = (root && (root.error || root.msg)) || ('HTTP ' + r.status);
          if (/520|521|522|403|upstream/i.test(msg)) {
            msg += '（热播影视源站拒绝了当前出口；Cloudflare 需配置国内中转，或改用本地 serve.py）';
          }
          throw new Error(msg);
        }
        if (!root || root.code !== 1) {
          throw new Error('热播影视接口错误：' + ((root && root.msg) || '无返回'));
        }
        return root;
      });
    });
  }

  function apprjEncodePlay(obj) {
    return 'apprj:' + encodeURIComponent(JSON.stringify(obj));
  }

  function apprjDecodePlay(raw) {
    return JSON.parse(decodeURIComponent(raw.slice(6)));
  }

  function mapAppRJList(root, site, page) {
    var arr = (root && root.data && root.data.list) || [];
    var items = arr.map(function (o) {
      var id = o.vod_id != null ? o.vod_id : o.id;
      if (id == null || !o.vod_name) return null;
      return {
        id: String(id),
        name: o.vod_name,
        pic: o.vod_pic || o.vod_pic_thumb || '',
        remarks: o.vod_remarks || '',
        year: o.vod_year || '',
        area: o.vod_area || '',
        siteKey: site.key,
        siteName: site.name
      };
    }).filter(Boolean);
    return { items: items, page: page || 1, pageCount: items.length ? (page || 1) + 1 : (page || 1) };
  }

  function apiCategories(site) {
    var pk = panKind(site);
    if (pk) {
      return fetchJSON(location.origin + '/' + pk + '/home', 30000).then(function (root) {
        var arr = (root && root['class']) || [];
        return arr.map(function (o) {
          return { id: String(o.type_id != null ? o.type_id : o.id), name: o.type_name || o.name || '' };
        }).filter(function (c) { return c.name; });
      });
    }
    if (siteKind(site) === 'apprj') {
      return apprjApi('/v3/type/top_type', {}).then(function (root) {
        var arr = (root && root.data && root.data.list) || [];
        return arr.map(function (o) {
          return { id: String(o.type_id != null ? o.type_id : o.id), name: o.type_name || o.name || '' };
        }).filter(function (c) { return c.name; });
      });
    }
    return fetchJSON(joinParams(normBase(site), { ac: 'list' })).then(function (root) {
      var arr = (root && root['class']) || [];
      return arr.map(function (o) {
        return { id: String(o.type_id != null ? o.type_id : o.id), name: o.type_name || o.name || '' };
      }).filter(function (c) { return c.name; });
    });
  }

  function mapList(root, site) {
    var arr = (root && root.list) || [];
    var items = arr.map(function (o) {
      var id = o.vod_id != null ? o.vod_id : o.id;
      if (id == null || !o.vod_name) return null;
      return {
        id: String(id),
        name: o.vod_name,
        pic: o.vod_pic || '',
        remarks: o.vod_remarks || o.note || '',
        year: o.vod_year || '',
        area: o.vod_area || '',
        siteKey: site.key,
        siteName: site.name
      };
    }).filter(Boolean);
    var page = Number(root && root.page) || 1;
    var pc = Number(root && root.pagecount) || page;
    return { items: items, page: page, pageCount: Math.max(page, pc) };
  }

  // 不同镜像对 ac 支持不一致：videolist 空则退到 detail
  function apiList(site, catId, page) {
    var pk = panKind(site);
    if (pk) {
      return fetchJSON(location.origin + '/' + pk + '/list?t=' + encodeURIComponent(catId || '0') + '&pg=' + encodeURIComponent(page || 1), 60000)
        .then(function (root) { return mapList(root, site); });
    }
    if (siteKind(site) === 'apprj') {
      return apprjApi('/v3/home/type_search', {
        type_id: catId,
        limit: 12,
        page: page || 1
      }).then(function (root) { return mapAppRJList(root, site, page || 1); });
    }
    function once(ac) {
      var p = { ac: ac, pg: page };
      if (catId) p.t = catId;
      return fetchJSON(joinParams(normBase(site), p)).then(function (root) { return mapList(root, site); });
    }
    return once('videolist').then(function (r) {
      if (r.items.length) return r;
      return once('detail');
    });
  }

  function apiSearch(site, kw, page) {
    var pk = panKind(site);
    if (pk) {
      return fetchJSON(location.origin + '/' + pk + '/search?wd=' + encodeURIComponent(kw) + '&pg=' + encodeURIComponent(page || 1), 60000)
        .then(function (root) { return mapList(root, site); });
    }
    if (siteKind(site) === 'apprj') {
      return apprjApi('/v3/home/search', {
        keyword: kw,
        limit: 12,
        page: page || 1
      }).then(function (root) { return mapAppRJList(root, site, page || 1); });
    }
    return fetchJSON(joinParams(normBase(site), { ac: 'videolist', wd: kw, pg: page || 1 }))
      .then(function (root) { return mapList(root, site); });
  }

  function parseEpisodes(raw) {
    if (!raw) return [];
    return raw.split('#').map(function (seg) {
      seg = seg.trim();
      if (!seg) return null;
      var i = seg.indexOf('$');
      if (i >= 0) {
        var name = seg.slice(0, i) || seg.slice(i + 1);
        return { name: name, url: seg.slice(i + 1) };
      }
      return { name: seg, url: seg };
    }).filter(Boolean);
  }

  function mapDetailRoot(root, id, site) {
    var o = (root && root.list && root.list[0]) || null;
    if (!o) throw new Error('详情为空');
    var froms = (o.vod_play_from || '').split('$$$');
    var urls = (o.vod_play_url || '').split('$$$');
    var flags = [];
    froms.forEach(function (f, i) {
      if (i >= urls.length) return;
      var eps = parseEpisodes(urls[i]);
      if (eps.length) flags.push({ name: f || ('线路' + (i + 1)), episodes: eps });
    });
    return {
      item: {
        id: String(o.vod_id || id),
        name: o.vod_name || '',
        pic: o.vod_pic || '',
        remarks: o.vod_remarks || '',
        year: o.vod_year || '',
        area: o.vod_area || '',
        siteKey: site.key,
        siteName: site.name
      },
      content: (o.vod_content || '').replace(/<[^>]+>/g, '').trim(),
      flags: flags
    };
  }

  function apiDetail(site, id) {
    var pk = panKind(site);
    if (pk) {
      return fetchJSON(location.origin + '/' + pk + '/detail?ids=' + encodeURIComponent(id), 120000)
        .then(function (root) { return mapDetailRoot(root, id, site); });
    }
    if (siteKind(site) === 'apprj') {
      return apprjApi('/v3/home/vod_details', { vod_id: id }).then(function (root) {
        var o = (root && root.data) || null;
        if (!o) throw new Error('热播影视详情为空');
        var rawFlags = [];
        (o.vod_play_list || []).forEach(function (p, idx) {
          var eps = [];
          (p.urls || []).forEach(function (u, ui) {
            if (!u || !u.url) return;
            eps.push({
              name: u.name || ('播放' + (ui + 1)),
              url: apprjEncodePlay({
                u: u.url,
                ua: p.ua || '',
                parse: p.parse_urls || [],
                nid: u.nid || '',
                form: u.form || ''
              })
            });
          });
          if (eps.length) {
            var forms = (p.urls || []).map(function (u) { return (u && u.form) || ''; });
            // 实测：ff（非凡）线路最稳；bf（暴风/西瓜）部分片源分片会 404；
            // 需要 NBY 解析的线路放后面（解析后多为 HTTP，HTTPS 页面还要走代理）。
            var priority = forms.indexOf('ff') >= 0 ? 0 : (forms.indexOf('bf') >= 0 ? 1 : ((p.parse_urls || []).length ? 2 : 3));
            rawFlags.push({
              name: p.name || p.title || ('线路' + (idx + 1)),
              episodes: eps,
              priority: priority
            });
          }
        });
        // 优先把直连 HTTPS 的线路放前面；NBY 解析线路放后面（它可能返回 HTTP，跨域/混合内容更麻烦）
        rawFlags.sort(function (a, b) { return a.priority - b.priority; });
        var flags = rawFlags.map(function (f) { return { name: f.name, episodes: f.episodes }; });
        return {
          item: {
            id: String(o.vod_id || id),
            name: o.vod_name || '',
            pic: o.vod_pic || o.vod_pic_thumb || '',
            remarks: o.vod_remarks || '',
            year: o.vod_year || '',
            area: o.vod_area || '',
            siteKey: site.key,
            siteName: site.name
          },
          content: (o.vod_content || o.vod_blurb || '').replace(/<[^>]+>/g, '').trim(),
          flags: flags
        };
      });
    }
    return fetchJSON(joinParams(normBase(site), { ac: 'detail', ids: id })).then(function (root) {
      var o = (root && root.list && root.list[0]) || null;
      if (!o) throw new Error('详情为空');
      var froms = (o.vod_play_from || '').split('$$$');
      var urls = (o.vod_play_url || '').split('$$$');
      var flags = [];
      froms.forEach(function (f, i) {
        if (i >= urls.length) return;
        var eps = parseEpisodes(urls[i]);
        if (eps.length) flags.push({ name: f || ('线路' + (i + 1)), episodes: eps });
      });
      return {
        item: {
          id: String(o.vod_id || id),
          name: o.vod_name || '',
          pic: o.vod_pic || '',
          remarks: o.vod_remarks || '',
          year: o.vod_year || '',
          area: o.vod_area || '',
          siteKey: site.key,
          siteName: site.name
        },
        content: (o.vod_content || '').replace(/<[^>]+>/g, '').trim(),
        flags: flags
      };
    });
  }

  // ---------------- 渲染：站点 ----------------
  function renderSiteBtn() {
    if (S.mode === 'recommend') {
      $('siteBtn').textContent = '全部站点 · 推荐';
      return;
    }
    var s = activeSite();
    $('siteBtn').textContent = s ? s.name : '没有可用站点';
  }

  function openSiteSheet() {
    var list = $('siteList');
    list.innerHTML = '';
    S.sites.forEach(function (s, i) {
      var row = el('div', 'site-item' + (i === S.siteIdx ? ' active' : ''));
      row.appendChild(el('span', 'name', s.name));
      var k = siteKind(s);
      var tag = el('span', 'tag' + ((k === 'js' || k === 'apprj' || k === 'star2' || k === 'fourkzn' || k === 'huajuan' || k === 'maccms') ? ' js' : ''), siteLabel(k));
      row.appendChild(tag);
      onTap(row, function () {
        hide($('siteSheet'));
        // 从推荐页点了具体站点 -> 自动切到「分类」模式浏览该站点
        S.mode = 'category';
        renderModeBar();
        if (i === S.siteIdx) {
          if (S.cats.length) show($('catBar'));
          loadHome(true, true);
          return;
        }
        S.siteIdx = i;
        S.cats = []; S.catIdx = 0; S.videos = []; S.page = 1;
        renderSiteBtn();
        show($('catBar'));
        loadHome(true, true);
      });
      list.appendChild(row);
    });
    show($('siteSheet'));
  }

  // ---------------- 渲染：网格 ----------------
  function posterCard(v, onClick, showSite) {
    var card = el('div', 'card-item');
    var wrap = el('div', 'poster-wrap');
    if (v.pic) {
      var img = new Image();
      img.loading = 'lazy';
      img.referrerPolicy = 'no-referrer';
      img.src = v.pic;
      img.onerror = function () { img.style.display = 'none'; wrap.appendChild(el('div', 'poster-ph', '▤')); };
      wrap.appendChild(img);
    } else {
      wrap.appendChild(el('div', 'poster-ph', '▤'));
    }
    if (v.remarks) wrap.appendChild(el('div', 'remark', v.remarks));
    card.appendChild(wrap);
    card.appendChild(el('div', 'item-name', v.name));
    if (showSite) card.appendChild(el('div', 'item-site', v.siteName || ''));
    onTap(card, onClick);
    return card;
  }

  function renderGrid(container, list, showSite) {
    container.innerHTML = '';
    list.forEach(function (v) {
      container.appendChild(posterCard(v, function () { openDetail(v); }, showSite));
    });
  }

  // ---------------- 首页 ----------------
  function loadHome(reset, autoPick) {
    var site = activeSite();
    if (!site) {
      $('grid').innerHTML = '';
      $('empty').innerHTML = '<div class="big">⚠</div><div>配置里没有 iOS/网页可用的站点</div>' +
        '<div style="font-size:12px">csp_ 类型（jar 爬虫）在浏览器里跑不了</div>';
      show($('empty'));
      return;
    }
    if (S.loading) return;
    S.loading = true;
    show($('loading'));
    hide($('empty'));
    if (reset) S.page = 1;

    var needCats = S.cats.length === 0;
    var catId = S.cats[S.catIdx] ? S.cats[S.catIdx].id : '';

    (needCats ? apiCategories(site).catch(function () { return []; }) : Promise.resolve(S.cats))
      .then(function (cats) {
        if (needCats) {
          S.cats = cats;
          S.catIdx = 0;
          catId = cats[0] ? cats[0].id : '';
          renderCatBar();
        }
        return apiList(site, catId, S.page);
      })
      .then(function (r) {
        // 有些分类本身内容很少甚至为空（不是接口错误）。
        // 只在「首次进入 / 换站点 / 刚载入配置」时自动挑内容最多的分类；
        // 用户手动点分类时不能抢，否则点「电影」会被拽到「动作片」。
        if (autoPick && reset && S.cats.length > 1 && r.items.length < 3) {
          var tries = [];
          for (var k = 1; k < Math.min(S.cats.length, 6); k++) {
            (function (idx) {
              tries.push(apiList(site, S.cats[idx].id, 1).then(function (rr) {
                return { idx: idx, r: rr };
              }).catch(function () { return null; }));
            })((S.catIdx + k) % S.cats.length);
          }
          return Promise.all(tries).then(function (all) {
            var best = null;
            all.filter(Boolean).forEach(function (x) {
              if (x.r.items.length > (best ? best.r.items.length : 0)) best = x;
            });
            if (best && best.r.items.length > r.items.length) {
              S.catIdx = best.idx;
              renderCatBar();
              return best.r;
            }
            return r;
          });
        }
        return r;
      })
      .then(function (r) {
        S.videos = r.items;
        S.pageCount = r.pageCount;
        renderGrid($('grid'), S.videos, false);
        if (!S.videos.length) {
          var catName = S.cats[S.catIdx] ? S.cats[S.catIdx].name : '';
          $('empty').innerHTML = '<div class="big">▤</div><div>「' + catName + '」暂无内容</div>' +
            '<div style="font-size:12px">这个分类在该站点可能是空的，换个分类或换站点</div>';
          show($('empty'));
        }
      })
      .catch(function (e) {
        $('grid').innerHTML = '';
        $('empty').innerHTML = '<div class="big">⚠</div><div>加载失败</div><div style="font-size:12px">' +
          (e && e.message ? e.message : e) + '</div>';
        show($('empty'));
      })
      .then(function () {
        S.loading = false;
        hide($('loading'));
      });
  }

  function renderCatBar() {
    var bar = $('catBar');
    bar.innerHTML = '';
    if (!S.cats.length) { hide(bar); return; }
    S.cats.forEach(function (c, i) {
      var b = el('button', 'cat' + (i === S.catIdx ? ' active' : ''), c.name);
      onTap(b, function () {
        if (i === S.catIdx) return;
        S.catIdx = i;
        renderCatBar();
        loadHome(true, false);   // 用户主动选分类：不自动跳转
      });
      bar.appendChild(b);
    });
    show(bar);
  }

  // ---------------- 推荐（聚合）----------------
  // 思路和影视仓一样：首屏不依赖某一个源站的分类，
  // 而是并发取多个站点的内容，拼成一条聚合流，保证永远有东西可看。

  function getCats(site) {
    if (S.catCache[site.key]) return Promise.resolve(S.catCache[site.key]);
    return apiCategories(site).then(function (cats) {
      S.catCache[site.key] = cats;
      return cats;
    });
  }

  // 在站点里找一个有内容的分类（最多探 maxProbe 个）
  function firstNonEmpty(site, maxProbe) {
    maxProbe = maxProbe || 3;
    return getCats(site).then(function (cats) {
      var i = 0;
      function step() {
        if (i >= cats.length || i >= maxProbe) return [];
        var cat = cats[i++];
        return apiList(site, cat.id, 1).then(function (r) {
          if (r.items && r.items.length) return r.items;
          return step();
        }).catch(function () { return step(); });
      }
      return step();
    }).catch(function () { return []; });
  }

  function loadRecommend() {
    if (S.loading) return;
    if (!S.sites.length) {
      $('grid').innerHTML = '';
      $('empty').innerHTML = '<div class="big">⚠</div><div>没有可用站点</div>' +
        '<div style="font-size:12px">去设置里载入配置</div>';
      show($('empty'));
      return;
    }
    S.loading = true;
    $('grid').innerHTML = '';
    hide($('empty'));
    show($('loading'));

    // 推荐流：按配置顺序探测所有站点，单站超时；只取有响应的站点，满 6 个立即渲染，不足则继续往后补位
    var REC_MAX_SITES = 6;
    var REC_TIMEOUT = 5000;
    var REC_CONCURRENCY = 4;
    var sites = S.sites;
    var winners = [];
    var nextIdx = 0;
    var active = 0;
    var finished = false;

    function withTimeout(p, ms) {
      return new Promise(function (resolve) {
        var settled = false;
        var timer = setTimeout(function () {
          if (!settled) { settled = true; resolve([]); }
        }, ms);
        p.then(function (v) {
          if (!settled) { settled = true; clearTimeout(timer); resolve(v || []); }
        }, function () {
          if (!settled) { settled = true; clearTimeout(timer); resolve([]); }
        });
      });
    }

    function finishRecommend() {
      if (finished) return;
      finished = true;
      try {
        // 保持配置顺序（补位进来的后续站点排在前面成功的站点之后）
        winners.sort(function (a, b) { return a.idx - b.idx; });
        var lists = winners.map(function (w) { return w.items; });
        // 交错合并：让不同站点的内容混着出现，而不是一屏全是同一个站
        var out = [];
        var maxLen = 0;
        lists.forEach(function (l) { maxLen = Math.max(maxLen, l.length); });
        for (var i = 0; i < maxLen; i++) {
          for (var j = 0; j < lists.length; j++) {
            if (lists[j][i]) out.push(lists[j][i]);
          }
        }
        // 按「片名+年份」去重
        var seen = {}, ded = [];
        out.forEach(function (v) {
          var k = v.name + '|' + (v.year || '');
          if (seen[k]) return;
          seen[k] = 1;
          ded.push(v);
        });

        S.recommend = ded;
        renderGrid($('grid'), ded, true);

        if (!ded.length) {
          $('empty').innerHTML = '<div class="big">▤</div><div>推荐流为空</div>' +
            '<div style="font-size:12px">这些站点可能都连不上，切到「分类」或换配置试试</div>';
          show($('empty'));
        }
      } catch (e) {
        $('empty').innerHTML = '<div class="big">⚠</div><div>加载失败</div>' +
          '<div style="font-size:12px">' + (e && e.message ? e.message : e) + '</div>';
        show($('empty'));
      }
      S.loading = false;
      hide($('loading'));
    }

    function launchNext() {
      if (finished) return;
      while (active < REC_CONCURRENCY && nextIdx < sites.length && (winners.length + active) < REC_MAX_SITES) {
        (function (idx) {
          active++;
          var site = sites[idx];
          withTimeout(firstNonEmpty(site, 3), REC_TIMEOUT).then(function (items) {
            active--;
            if (finished) return;
            if (items && items.length) winners.push({ idx: idx, items: items });
            if (winners.length >= REC_MAX_SITES) { finishRecommend(); return; }
            if (nextIdx >= sites.length && active === 0) { finishRecommend(); return; }
            launchNext();
          });
        })(nextIdx++);
      }
      // 没有可启动的站点且没有进行中的请求（例如全部已被跳过）
      if (active === 0 && nextIdx >= sites.length) finishRecommend();
    }

    launchNext();
  }

  function renderModeBar() {
    var btns = document.querySelectorAll('#modeBar .cat');
    for (var i = 0; i < btns.length; i++) {
      btns[i].classList.toggle('active', btns[i].getAttribute('data-mode') === S.mode);
    }
  }

  function switchMode(mode) {
    if (S.mode === mode) return;
    S.mode = mode;
    renderModeBar();
    renderSiteBtn();
    if (mode === 'recommend') {
      hide($('catBar'));
      loadRecommend();
    } else {
      if (S.cats.length) show($('catBar'));
      loadHome(true, true);
    }
  }

  // 按当前模式刷新首页（载入配置/示例配置后调用）
  function refreshHome() {
    if (S.mode === 'recommend') loadRecommend();
    else loadHome(true, true);
  }

  // 先切到「首页」再加载。
  // 原因：如果在设置页（#main 为 display:none）里就把卡片渲染出来，
  // loading="lazy" 的图片在不可见容器里不会发起请求，切回首页会一片空白。
  function goHomeThenLoad() {
    var homeTab = document.querySelector('.tab[data-tab=home]');
    if (homeTab) homeTab.click();
    setTimeout(refreshHome, 0);
  }

  // ---------------- 详情 ----------------
  function openDetail(v) {
    var site = (S.config.sites || []).filter(function (s) { return s.key === v.siteKey; })[0];
    if (!site) { toast('找不到站点配置'); return; }
    S.detail = null;
    S.flagIdx = 0;
    $('detailName').textContent = v.name;
    $('detailPic').src = v.pic || '';
    $('detailTags').innerHTML = '';
    $('detailContent').textContent = '加载中…';
    $('episodeGrid').innerHTML = '';
    $('flagBar').innerHTML = '';
    updateFavBtn(v);
    show($('detailPage'));

    apiDetail(site, v.id).then(function (d) {
      S.detail = d;
      $('detailName').textContent = d.item.name || v.name;
      $('detailPic').src = d.item.pic || v.pic || '';
      var tags = [];
      if (d.item.remarks) tags.push(d.item.remarks);
      if (d.item.year) tags.push(d.item.year);
      if (d.item.area) tags.push(d.item.area);
      tags.push(d.item.siteName);
      $('detailTags').innerHTML = '';
      tags.forEach(function (t) { $('detailTags').appendChild(el('span', null, t)); });
      $('detailContent').textContent = d.content || '暂无简介';
      updateFavBtn(d.item);
      renderFlags();
    }).catch(function (e) {
      $('detailContent').textContent = '详情加载失败：' + (e.message || e);
    });
  }

  function renderFlags() {
    var d = S.detail;
    if (!d || !d.flags.length) {
      $('flagBar').innerHTML = '';
      $('episodeGrid').innerHTML = '';
      $('episodeGrid').appendChild(el('div', 'item-site', '没有可播放的线路'));
      return;
    }
    var bar = $('flagBar');
    bar.innerHTML = '';
    d.flags.forEach(function (f, i) {
      var b = el('button', 'cat' + (i === S.flagIdx ? ' active' : ''), f.name);
      b.addEventListener('click', function () {
        S.flagIdx = i;
        renderFlags();
      });
      bar.appendChild(b);
    });
    var grid = $('episodeGrid');
    grid.innerHTML = '';
    (d.flags[S.flagIdx].episodes || []).forEach(function (ep) {
      var b = el('button', 'ep', ep.name);
      b.addEventListener('click', function () { playEpisode(ep); });
      grid.appendChild(b);
    });
  }

  function updateFavBtn(item) {
    var favs = getFavs();
    var on = favs.some(function (x) { return x.siteKey === item.siteKey && x.id === item.id; });
    var btn = $('favBtn');
    btn.textContent = on ? '♥ 已收藏' : '♡ 收藏';
    btn.classList.toggle('on', on);
    btn.onclick = function () {
      toggleFav(item);
      updateFavBtn(item);
    };
  }

  // ---------------- HLS 内核 ----------------
  // 关键：不能只看 canPlayType。Edge/Chrome 会误报支持 HLS，但实际播不了。
  // 正确判断是「有没有 MSE（MediaSource）」——有就用 hls.js，没有（iOS Safari）才用原生。
  var hlsLoading = null;

  function ensureHls() {
    if (window.Hls) return Promise.resolve(window.Hls);
    if (hlsLoading) return hlsLoading;
    hlsLoading = new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = 'https://cdn.jsdelivr.net/npm/hls.js@1.5.20/dist/hls.min.js';
      s.onload = function () { resolve(window.Hls); };
      s.onerror = function () { hlsLoading = null; reject(new Error('hls.js 加载失败')); };
      document.head.appendChild(s);
    });
    return hlsLoading;
  }

  function hasMSE() {
    try {
      return typeof MediaSource !== 'undefined' &&
        !!MediaSource.isTypeSupported &&
        MediaSource.isTypeSupported('video/mp4; codecs="avc1.42E01E"');
    } catch (e) { return false; }
  }

  function useHlsJs() {
    return !!(window.Hls && window.Hls.isSupported && window.Hls.isSupported());
  }

  // ---------------- 自绘播放器控件 ----------------
  var PUI = {
    timer: null,
    dragging: false,
    hideDelay: 3200,
    speeds: [0.5, 0.75, 1, 1.25, 1.5, 2],
    rate: 1,
    fit: 'contain',
    inited: false,
    loadSeq: 0,
    suppressClick: false,
    lpTimer: null,
    tempRate: 0,
    tempPrevRate: 1,
    brightness: 1,
    toastTimer: null,
    gestureTimer: null
  };

  function fmtTime(sec) {
    if (!isFinite(sec) || sec < 0) return '00:00';
    sec = Math.floor(sec);
    var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    function p(n) { return n < 10 ? '0' + n : '' + n; }
    return h > 0 ? h + ':' + p(m) + ':' + p(s) : p(m) + ':' + p(s);
  }

  function showSpinner() { var s = $('puiSpinner'); if (s) s.classList.remove('hidden'); }
  function hideSpinner() { var s = $('puiSpinner'); if (s) s.classList.add('hidden'); }
  function showControls() { var p = $('playerPage'); if (p) p.classList.remove('ui-hidden'); }
  function hideControls() { var p = $('playerPage'); if (p) p.classList.add('ui-hidden'); }
  function hidePlayerSettings() { var s = $('puiSettings'); if (s) s.classList.add('hidden'); }

  function clampNum(x, a, b) { return Math.max(a, Math.min(b, x)); }

  // 根据视频真实状态同步缓冲转圈：画面能播了就一定收起，避免一直转圈
  function syncBuffering() {
    var v = $('video'), page = $('playerPage');
    if (!v || !page) return;
    var buffering = !v.paused && !v.ended && !v.error && (v.readyState < 3 || v.seeking);
    if (buffering) { page.classList.add('is-buffering'); showSpinner(); }
    else { page.classList.remove('is-buffering'); hideSpinner(); }
  }

  function showSeekToast(title, sub) {
    var n = $('puiSeekToast'); if (!n) return;
    n.innerHTML = '<b>' + title + '</b>' + (sub ? '<span>' + sub + '</span>' : '');
    n.classList.remove('hidden');
    clearTimeout(PUI.toastTimer);
    PUI.toastTimer = setTimeout(function () { n.classList.add('hidden'); }, 900);
  }

  function showGesture(label, ratio, noBar) {
    var n = $('puiGesture'); if (!n) return;
    n.querySelector('.pui-gesture-label').textContent = label;
    n.querySelector('.pui-gesture-bar i').style.width = Math.round(clampNum(ratio, 0, 1) * 100) + '%';
    n.classList.toggle('no-bar', !!noBar);
    n.classList.remove('hidden');
    clearTimeout(PUI.gestureTimer);
  }

  function hideGestureSoon() {
    clearTimeout(PUI.gestureTimer);
    PUI.gestureTimer = setTimeout(function () { var n = $('puiGesture'); if (n) n.classList.add('hidden'); }, 450);
  }

  // 自动播放被浏览器拦截时：停止转圈，显示中央播放键
  function onPlayRejected(seq) {
    if (seq !== PUI.loadSeq) return;
    var v = $('video');
    if (!v || !v.paused) return;
    hideSpinner();
    var page = $('playerPage');
    if (!page) return;
    page.classList.remove('is-buffering', 'is-playing');
    page.classList.add('is-paused');
    showControls();
    clearTimeout(PUI.timer);
  }

  function scheduleHide() {
    clearTimeout(PUI.timer);
    PUI.timer = setTimeout(function () {
      var v = $('video');
      if (!v || v.paused || PUI.dragging) return;
      if (!$('puiSettings').classList.contains('hidden')) return;
      hideControls();
    }, PUI.hideDelay);
  }

  function updateProgress() {
    var v = $('video');
    if (!v || PUI.dragging || !$('puiPlayed')) return;
    var d = v.duration;
    var cur = v.currentTime || 0;
    var r = (isFinite(d) && d > 0) ? Math.min(1, cur / d) : 0;
    var pct = r * 100;
    $('puiPlayed').style.width = pct + '%';
    $('puiThumb').style.left = pct + '%';
    $('puiTime').textContent = fmtTime(cur) + ' / ' + fmtTime(d);
    $('puiProgress').setAttribute('aria-valuenow', Math.round(pct));
  }

  function updateBuffered() {
    var v = $('video');
    if (!v || !$('puiBuffered')) return;
    var d = v.duration;
    if (!isFinite(d) || d <= 0) { $('puiBuffered').style.width = '0%'; return; }
    var end = 0;
    try {
      for (var i = 0; i < v.buffered.length; i++) {
        if (v.buffered.start(i) <= v.currentTime + 0.5 && v.buffered.end(i) > end) end = v.buffered.end(i);
      }
      if (!end && v.buffered.length) end = v.buffered.end(v.buffered.length - 1);
    } catch (e) { }
    $('puiBuffered').style.width = Math.min(100, end / d * 100) + '%';
  }

  function updateRateUI() {
    var v = $('video');
    var r = (v && v.playbackRate) || PUI.rate || 1;
    PUI.rate = r;
    if ($('puiRate')) $('puiRate').textContent = (r === 1 ? '1.0' : String(r)) + 'x';
    var top = $('puiTopRate');
    if (top) { top.textContent = r !== 1 ? r + 'x' : ''; top.classList.toggle('on', r !== 1); }
    var btns = document.querySelectorAll('#puiSpeedList button');
    for (var i = 0; i < btns.length; i++) btns[i].classList.toggle('on', parseFloat(btns[i].getAttribute('data-rate')) === r);
  }

  function setPlayerRate(r) {
    var v = $('video');
    PUI.rate = r;
    v.playbackRate = r;
    v.defaultPlaybackRate = r;
    try { localStorage.setItem('ysc.rate', String(r)); } catch (e) { }
    updateRateUI();
  }

  function setPlayerFit(fit) {
    PUI.fit = fit;
    var page = $('playerPage');
    page.classList.remove('fit-cover', 'fit-fill');
    if (fit === 'cover') page.classList.add('fit-cover');
    else if (fit === 'fill') page.classList.add('fit-fill');
    var btns = document.querySelectorAll('#puiFitList button');
    for (var i = 0; i < btns.length; i++) btns[i].classList.toggle('on', btns[i].getAttribute('data-fit') === fit);
  }

  function buildQualityUI() {
    var sec = $('puiQualitySec'), list = $('puiQualityList');
    if (!sec || !list) return;
    list.innerHTML = '';
    var hls = S.hls;
    var levels = (hls && hls.levels) || [];
    if (!hls || levels.length <= 1) { sec.classList.add('hidden'); return; }
    sec.classList.remove('hidden');
    var cur = hls.currentLevel;
    var autoBtn = el('button', cur === -1 ? 'on' : null, '自动');
    autoBtn.addEventListener('click', function () { try { hls.currentLevel = -1; } catch (e) { } buildQualityUI(); });
    list.appendChild(autoBtn);
    levels.forEach(function (lv, idx) {
      var label = lv.height ? (lv.height + 'P') : (lv.name || ('清晰度' + (idx + 1)));
      var b = el('button', cur === idx ? 'on' : null, label);
      b.addEventListener('click', function () { try { hls.currentLevel = idx; } catch (e) { } buildQualityUI(); });
      list.appendChild(b);
    });
  }

  function playerUIOpen() {
    var page = $('playerPage');
    page.classList.remove('ui-hidden', 'is-playing', 'is-buffering', 'fit-cover', 'fit-fill');
    page.classList.add('is-paused');
    hidePlayerSettings();
    showControls();
    clearTimeout(PUI.timer);
    if ($('puiPlayed')) $('puiPlayed').style.width = '0%';
    if ($('puiBuffered')) $('puiBuffered').style.width = '0%';
    if ($('puiThumb')) $('puiThumb').style.left = '0%';
    if ($('puiTime')) $('puiTime').textContent = '00:00 / 00:00';
    if ($('puiProgress')) $('puiProgress').setAttribute('aria-valuenow', '0');
    if ($('puiHover')) $('puiHover').classList.add('hidden');
    showSpinner();
  }

  function playerUIClose() {
    clearTimeout(PUI.timer);
    hidePlayerSettings();
    hideSpinner();
    var page = $('playerPage');
    page.classList.add('ui-hidden');
    page.classList.remove('is-playing', 'is-buffering', 'is-fullscreen', 'fit-cover', 'fit-fill');
    var fs = document.fullscreenElement || document.webkitFullscreenElement;
    if (fs) { try { (document.exitFullscreen || document.webkitExitFullscreen).call(document); } catch (e) { } }
  }

  // ---------------- 上一集 / 下一集 ----------------
  function currentEpisodes() {
    var d = S.detail;
    if (!d || !d.flags || !d.flags[S.flagIdx]) return [];
    return d.flags[S.flagIdx].episodes || [];
  }

  function updateEpNav() {
    var eps = currentEpisodes();
    var idx = S.epIdx;
    var prev = $('puiPrev'), next = $('puiNext'), cnt = $('puiEpCount');
    if (prev && next) {
      var hasPrev = idx > 0 && idx < eps.length;
      var hasNext = idx >= 0 && idx < eps.length - 1;
      prev.disabled = !hasPrev;
      next.disabled = !hasNext;
      prev.title = hasPrev ? ('上一集：' + eps[idx - 1].name) : '已经是第一集';
      next.title = hasNext ? ('下一集：' + eps[idx + 1].name) : '已经是最后一集';
    }
    if (cnt) cnt.textContent = (idx >= 0 && eps.length > 1) ? ((idx + 1) + ' / ' + eps.length) : '';
  }

  function gotoEpisode(delta) {
    var eps = currentEpisodes();
    var idx = S.epIdx;
    if (idx < 0 || idx >= eps.length) return;
    var ni = idx + delta;
    if (ni < 0 || ni >= eps.length) return;
    playEpisode(eps[ni]);
    showControls();
  }

  function seekBy(delta) {
    var v = $('video');
    if (!isFinite(v.duration)) return;
    var t = Math.max(0, Math.min(v.duration, (v.currentTime || 0) + delta));
    try { v.currentTime = t; } catch (e) { }
    updateProgress();
  }

  function initPlayerUI() {
    if (PUI.inited) return;
    PUI.inited = true;
    var page = $('playerPage'), v = $('video');

    var savedRate = parseFloat(localStorage.getItem('ysc.rate') || '1');
    PUI.rate = PUI.speeds.indexOf(savedRate) >= 0 ? savedRate : 1;

    PUI.speeds.forEach(function (r) {
      var b = el('button', null, (r === 1 ? '1.0' : String(r)) + 'x');
      b.setAttribute('data-rate', r);
      b.addEventListener('click', function () { setPlayerRate(r); });
      $('puiSpeedList').appendChild(b);
    });

    var fitBtns = $('puiFitList').querySelectorAll('button');
    for (var i = 0; i < fitBtns.length; i++) {
      (function (b) {
        b.addEventListener('click', function () { setPlayerFit(b.getAttribute('data-fit')); });
      })(fitBtns[i]);
    }

    function togglePlay() {
      if (v.paused) {
        if (v.ended) { try { v.currentTime = 0; } catch (e) { } }
        var p = v.play();
        if (p && p.catch) p.catch(function () { });
      } else {
        v.pause();
      }
      showControls();
      scheduleHide();
    }

    $('puiPlay').addEventListener('click', togglePlay);
    $('puiBigPlay').addEventListener('click', togglePlay);
    $('puiPrev').addEventListener('click', function () { gotoEpisode(-1); });
    $('puiNext').addEventListener('click', function () { gotoEpisode(1); });

    // 优酷式操作：单击播放/暂停；双击左/右快退/快进 10 秒，双击中间播放/暂停
    var clickTimer = null;
    function quickSeek(delta) {
      if (!isFinite(v.duration) || v.duration <= 0) return;
      var target = clampNum((v.currentTime || 0) + delta, 0, v.duration);
      try { v.currentTime = target; } catch (e) { }
      updateProgress();
      showSeekToast((delta > 0 ? '快进 ' : '快退 ') + Math.abs(delta) + ' 秒', '→ ' + fmtTime(target));
      showControls();
      scheduleHide();
    }
    function inCenterZone(e) {
      var rect = v.getBoundingClientRect();
      if (!rect.width || !rect.height) return false;
      var x = (e.clientX - rect.left) / rect.width;
      var y = (e.clientY - rect.top) / rect.height;
      return x > 0.30 && x < 0.70 && y > 0.28 && y < 0.72;
    }
    function onSurfaceClick(e, fromPage) {
      if (PUI.dragging) return;
      if (!$('puiSettings').classList.contains('hidden')) { hidePlayerSettings(); return; }
      if (clickTimer) { clearTimeout(clickTimer); clickTimer = null; return; }
      clickTimer = setTimeout(function () {
        clickTimer = null;
        if (PUI.suppressClick) { PUI.suppressClick = false; return; }
        // 优酷式：只有中间区域（中央播放/暂停键附近）才切换播放/暂停；其余区域只显示/隐藏控制栏
        if (!fromPage && e && inCenterZone(e)) {
          togglePlay();
          showControls();
          return;
        }
        if (!page.classList.contains('ui-hidden')) {
          if (!v.paused) { hideControls(); clearTimeout(PUI.timer); }
          else { showControls(); }
        } else {
          showControls();
          if (!v.paused) scheduleHide();
        }
      }, 220);
    }
    v.addEventListener('click', function (e) { onSurfaceClick(e, false); });
    page.addEventListener('click', function (e) { if (e.target === page) onSurfaceClick(e, true); });
    page.addEventListener('contextmenu', function (e) { e.preventDefault(); });
    v.addEventListener('dblclick', function (e) {
      if (clickTimer) { clearTimeout(clickTimer); clickTimer = null; }
      e.preventDefault();
      var rect = v.getBoundingClientRect();
      var x = rect.width ? (e.clientX - rect.left) / rect.width : 0.5;
      if (x < 0.35) quickSeek(-10);
      else if (x > 0.65) quickSeek(10);
      else togglePlay();
    });

    // 触摸手势：左右滑进度、右侧上下滑音量、左侧上下滑亮度、长按 2 倍速
    var G = { active: false, mode: '', sx: 0, sy: 0, moved: false, startVol: 1, startBright: 1, target: 0 };
    v.addEventListener('touchstart', function (e) {
      if (e.touches.length !== 1) return;
      var t = e.touches[0];
      G.active = true; G.mode = ''; G.moved = false;
      G.sx = t.clientX; G.sy = t.clientY;
      G.startVol = v.muted ? 0 : v.volume;
      G.startBright = PUI.brightness;
      PUI.suppressClick = false;
      clearTimeout(PUI.lpTimer);
      PUI.lpTimer = setTimeout(function () {
        if (!G.active || G.moved || v.paused) return;
        PUI.tempPrevRate = v.playbackRate || PUI.rate || 1;
        PUI.tempRate = 2;
        try { v.playbackRate = 2; } catch (err) { }
        showGesture('2.0x 倍速播放中', 1, true);
      }, 520);
    }, { passive: true });
    v.addEventListener('touchmove', function (e) {
      if (!G.active || e.touches.length !== 1) return;
      var t = e.touches[0];
      var dx = t.clientX - G.sx, dy = t.clientY - G.sy;
      if (Math.abs(dx) > 12 || Math.abs(dy) > 12) { G.moved = true; clearTimeout(PUI.lpTimer); }
      if (!G.mode) {
        if (Math.abs(dx) > 18 && Math.abs(dx) > Math.abs(dy) * 1.2) { G.mode = 'seek'; hideControls(); clearTimeout(PUI.timer); }
        else if (Math.abs(dy) > 18 && Math.abs(dy) > Math.abs(dx) * 1.2) { G.mode = (G.sx > v.getBoundingClientRect().width / 2) ? 'vol' : 'bright'; hideControls(); clearTimeout(PUI.timer); }
        else return;
      }
      if (G.mode === 'seek') {
        var rect = v.getBoundingClientRect();
        var dur = isFinite(v.duration) ? v.duration : 0;
        var delta = rect.width ? dx / rect.width * 120 : 0;
        var target = clampNum((v.currentTime || 0) + delta, 0, dur);
        G.target = target;
        showGesture((delta >= 0 ? '快进 ' : '快退 ') + fmtTime(Math.abs(delta)) + ' → ' + fmtTime(target), dur ? target / dur : 0, false);
      } else if (G.mode === 'vol') {
        var vol = clampNum(G.startVol - dy / 220, 0, 1);
        v.volume = vol; v.muted = vol === 0;
        syncVolume();
        showGesture('音量 ' + Math.round(vol * 100) + '%', vol, false);
      } else if (G.mode === 'bright') {
        PUI.brightness = clampNum(G.startBright - dy / 220, 0.2, 1);
        var dim = $('puiDim'); if (dim) dim.style.opacity = String((1 - PUI.brightness) * 0.8);
        showGesture('亮度 ' + Math.round(PUI.brightness * 100) + '%', PUI.brightness, false);
      }
      if (e.cancelable) e.preventDefault();
    }, { passive: false });
    function endTouch() {
      clearTimeout(PUI.lpTimer);
      if (!G.active) return;
      G.active = false;
      if (PUI.tempRate) {
        try { v.playbackRate = PUI.tempPrevRate || PUI.rate || 1; } catch (err) { }
        PUI.tempRate = 0;
        PUI.suppressClick = true;
        hideGestureSoon();
        return;
      }
      if (G.mode === 'seek' && G.moved) {
        try { v.currentTime = G.target; } catch (err) { }
        updateProgress();
        showSeekToast('已跳转', fmtTime(G.target));
        PUI.suppressClick = true;
        showControls(); scheduleHide();
      } else if (G.mode) {
        PUI.suppressClick = true;
        hideGestureSoon();
        showControls(); scheduleHide();
      }
      G.mode = '';
    }
    v.addEventListener('touchend', endTouch, { passive: true });
    v.addEventListener('touchcancel', function () {
      clearTimeout(PUI.lpTimer);
      if (PUI.tempRate) { try { v.playbackRate = PUI.tempPrevRate || PUI.rate || 1; } catch (err) { } PUI.tempRate = 0; }
      G.active = false; G.mode = ''; hideGestureSoon();
    }, { passive: true });

    page.addEventListener('mousemove', function () { showControls(); scheduleHide(); });
    page.addEventListener('touchstart', function () { showControls(); scheduleHide(); }, { passive: true });

    // 进度条拖拽 / 点击跳转
    var prog = $('puiProgress');
    function ratioFromEvent(e) {
      var rect = prog.getBoundingClientRect();
      if (!rect.width) return 0;
      return Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    }
    function paintProgress(ratio, timeText) {
      var pct = ratio * 100;
      $('puiPlayed').style.width = pct + '%';
      $('puiThumb').style.left = pct + '%';
      if (timeText != null) $('puiTime').textContent = timeText + ' / ' + fmtTime(v.duration);
    }
    // 仅移动时间气泡（鼠标悬停时用，不改变进度条本身）
    function showHoverBubble(e) {
      var d = v.duration;
      if (!isFinite(d) || d <= 0) return;
      var r = ratioFromEvent(e);
      var t = r * d;
      var h = $('puiHover');
      h.classList.remove('hidden');
      h.style.left = (r * 100) + '%';
      h.querySelector('span').textContent = fmtTime(t);
    }
    // 按住拖动时的预览（才改变进度条显示）
    function dragPreviewAt(e) {
      var d = v.duration;
      if (!isFinite(d) || d <= 0) return;
      var r = ratioFromEvent(e);
      var t = r * d;
      paintProgress(r, fmtTime(t));
      var h = $('puiHover');
      h.classList.remove('hidden');
      h.style.left = (r * 100) + '%';
      h.querySelector('span').textContent = fmtTime(t);
      prog.setAttribute('aria-valuenow', Math.round(r * 100));
    }
    prog.addEventListener('pointerdown', function (e) {
      if (!isFinite(v.duration) || v.duration <= 0) return;
      PUI.dragging = true;
      prog.classList.add('dragging');
      showControls();
      clearTimeout(PUI.timer);
      try { prog.setPointerCapture(e.pointerId); } catch (err) { }
      dragPreviewAt(e);
      e.preventDefault();
    });
    prog.addEventListener('pointermove', function (e) {
      if (PUI.dragging) { dragPreviewAt(e); return; }
      // 悬停只显示时间气泡，不移动进度条（避免“鼠标一放上去进度就跳走”）
      if (e.pointerType === 'mouse') showHoverBubble(e);
    });
    function endDrag(e) {
      if (!PUI.dragging) return;
      PUI.dragging = false;
      prog.classList.remove('dragging');
      $('puiHover').classList.add('hidden');
      try { prog.releasePointerCapture(e.pointerId); } catch (err) { }
      if (e.type !== 'pointercancel') {
        var r = ratioFromEvent(e);
        var d = v.duration;
        if (isFinite(d) && d > 0) { try { v.currentTime = r * d; } catch (err) { } }
      }
      updateProgress();
      scheduleHide();
    }
    prog.addEventListener('pointerup', endDrag);
    prog.addEventListener('pointercancel', endDrag);
    prog.addEventListener('pointerleave', function () {
      if (!PUI.dragging) $('puiHover').classList.add('hidden');
    });

    // 音量
    function syncVolume() {
      var muted = v.muted || v.volume === 0;
      page.classList.toggle('is-muted', muted);
      var val = muted ? 0 : v.volume;
      $('puiVol').value = val;
      $('puiVol').style.setProperty('--vol', Math.round(val * 100) + '%');
    }
    $('puiMute').addEventListener('click', function () {
      if (v.muted || v.volume === 0) { v.muted = false; if (v.volume === 0) v.volume = 0.8; }
      else v.muted = true;
      syncVolume();
    });
    $('puiVol').addEventListener('input', function () {
      var val = parseFloat(this.value) || 0;
      v.volume = val;
      v.muted = val === 0;
      syncVolume();
    });
    v.addEventListener('volumechange', syncVolume);

    // 全屏
    function toggleFullscreen() {
      var fs = document.fullscreenElement || document.webkitFullscreenElement;
      if (fs) {
        (document.exitFullscreen || document.webkitExitFullscreen || function () { }).call(document);
        return;
      }
      if (page.requestFullscreen) { var pr = page.requestFullscreen(); if (pr && pr.catch) pr.catch(function () { }); }
      else if (page.webkitRequestFullscreen) { page.webkitRequestFullscreen(); }
      else if (v.webkitEnterFullscreen) { v.webkitEnterFullscreen(); }
    }
    $('puiFull').addEventListener('click', toggleFullscreen);
    function onFsChange() {
      var fs = document.fullscreenElement || document.webkitFullscreenElement;
      page.classList.toggle('is-fullscreen', !!fs && (fs === page || fs === v));
      if (page.classList.contains('is-fullscreen')) { showControls(); scheduleHide(); }
    }
    document.addEventListener('fullscreenchange', onFsChange);
    document.addEventListener('webkitfullscreenchange', onFsChange);

    // 设置面板
    $('puiSettingsBtn').addEventListener('click', function (e) {
      e.stopPropagation();
      var s = $('puiSettings');
      if (s.classList.contains('hidden')) { s.classList.remove('hidden'); showControls(); clearTimeout(PUI.timer); }
      else { hidePlayerSettings(); scheduleHide(); }
    });
    $('puiRate').addEventListener('click', function (e) {
      e.stopPropagation();
      $('puiSettings').classList.remove('hidden');
      showControls();
      clearTimeout(PUI.timer);
    });
    $('puiSettings').addEventListener('click', function (e) { e.stopPropagation(); });

    // 视频事件 → 控件状态
    v.addEventListener('play', function () {
      page.classList.remove('is-paused'); page.classList.add('is-playing');
      hidePlayerSettings(); showControls(); scheduleHide(); syncBuffering();
    });
    v.addEventListener('pause', function () {
      page.classList.add('is-paused'); page.classList.remove('is-playing');
      clearTimeout(PUI.timer); showControls(); syncBuffering();
    });
    v.addEventListener('playing', function () {
      page.classList.remove('is-paused'); page.classList.add('is-playing');
      syncBuffering(); scheduleHide();
    });
    v.addEventListener('waiting', syncBuffering);
    v.addEventListener('stalled', syncBuffering);
    v.addEventListener('canplay', function () {
      if (v.paused) { page.classList.add('is-paused'); showControls(); clearTimeout(PUI.timer); }
      syncBuffering();
    });
    v.addEventListener('canplaythrough', syncBuffering);
    v.addEventListener('seeking', syncBuffering);
    v.addEventListener('seeked', function () { updateProgress(); syncBuffering(); });
    v.addEventListener('timeupdate', function () {
      updateProgress();
      // 画面已经在走就立刻收起转圈（修复"画面正常了圆圈还在"）
      if (page.classList.contains('is-buffering') && !v.paused && !v.seeking && v.readyState >= 3) syncBuffering();
    });
    v.addEventListener('durationchange', updateProgress);
    v.addEventListener('loadedmetadata', function () { v.playbackRate = PUI.rate; updateProgress(); syncVolume(); });
    v.addEventListener('progress', updateBuffered);
    v.addEventListener('error', syncBuffering);
    v.addEventListener('emptied', syncBuffering);
    v.addEventListener('ended', function () {
      page.classList.add('is-paused'); page.classList.remove('is-playing');
      syncBuffering(); clearTimeout(PUI.timer); showControls();
      var eps = currentEpisodes();
      var endedIdx = S.epIdx;
      if (endedIdx >= 0 && endedIdx < eps.length - 1) {
        toast('即将播放下一集：' + eps[endedIdx + 1].name);
        setTimeout(function () {
          if (page.classList.contains('hidden')) return;
          if (S.epIdx !== endedIdx || !v.ended) return;
          gotoEpisode(1);
        }, 1200);
      }
    });
    v.addEventListener('ratechange', updateRateUI);

    // 键盘快捷键
    document.addEventListener('keydown', function (e) {
      if (page.classList.contains('hidden')) return;
      var tag = (e.target && e.target.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea') return;
      var k = e.key;
      if (k === ' ' || k === 'k' || k === 'K') { e.preventDefault(); togglePlay(); }
      else if (k === 'ArrowLeft') { e.preventDefault(); seekBy(-5); }
      else if (k === 'ArrowRight') { e.preventDefault(); seekBy(5); }
      else if (k === 'ArrowUp') { e.preventDefault(); v.volume = Math.min(1, v.volume + 0.05); v.muted = false; }
      else if (k === 'ArrowDown') { e.preventDefault(); v.volume = Math.max(0, v.volume - 0.05); }
      else if (k === 'm' || k === 'M') { $('puiMute').click(); }
      else if (k === 'f' || k === 'F') { toggleFullscreen(); }
      else if (k === 'PageUp' || k === '[') { e.preventDefault(); gotoEpisode(-1); }
      else if (k === 'PageDown' || k === ']') { e.preventDefault(); gotoEpisode(1); }
      else if (k === 'Escape') { hidePlayerSettings(); }
    });

    syncVolume();
    updateRateUI();
  }

  function playEpisode(ep) {
    var d = S.detail;
    if (!d) return;
    var site = (S.config.sites || []).filter(function (s) { return s.key === d.item.siteKey; })[0];
    S.currentEp = ep;
    var eps = currentEpisodes();
    var eIdx = eps.indexOf(ep);
    if (eIdx < 0) {
      for (var ei = 0; ei < eps.length; ei++) {
        if (eps[ei].name === ep.name && eps[ei].url === ep.url) { eIdx = ei; break; }
      }
    }
    S.epIdx = eIdx;
    updateEpNav();
    $('playerTitle').textContent = d.item.name + ' · ' + ep.name;
    $('playerTip').textContent = '正在解析播放地址…';
    show($('playerTip'));
    show($('playerPage'));
    playerUIOpen();

    resolvePlayUrl(ep, site).then(function (url) {
      // 桌面端需要 hls.js，先确保内核就绪再播
      return ensureHls().catch(function () { return null; }).then(function () {
        hide($('playerTip'));
        // HTTPS 页面不能直接加载 HTTP 视频；这种情况交给同源 /stream 代理
        if (location.protocol === 'https:' && /^http:\/\//i.test(url)) {
          startVideo(streamProxy(url), true);
        } else {
          startVideo(url);
        }
        saveHistory(d.item, ep, d.flags[S.flagIdx].name);
      });
    }).catch(function (e) {
      hideSpinner();
      var page = $('playerPage');
      if (page) { page.classList.remove('is-buffering', 'is-playing'); page.classList.add('is-paused'); }
      $('playerTip').textContent = '播放失败：' + (e.message || e) +
        '\n（该集可能需要第三方解析，或格式浏览器不支持）';
      show($('playerTip'));
    });
  }

  function resolvePlayUrl(ep, site) {
    var raw = (ep.url || '').trim();
    if (/^https?:/i.test(raw)) return Promise.resolve(raw);

    // Star2 网盘线路：不支持的网盘
    if (raw.indexOf('star2unsupported:') === 0) {
      var umsg = '该网盘暂未适配';
      try { umsg = decodeURIComponent(raw.slice('star2unsupported:'.length)); } catch (e) { }
      return Promise.reject(new Error(umsg));
    }

    // Star2 网盘线路：夸克分享文件，自动转存 -> v2/play -> 同源代理播放
    // 网盘线路：百度公开分享（verify → tplconfig → share/streaming → 同源代理）
    if (raw.indexOf('baiduauto:') === 0) {
      var bp;
      try { bp = JSON.parse(decodeURIComponent(raw.slice('baiduauto:'.length))); }
      catch (e) { return Promise.reject(new Error('百度播放信息损坏')); }
      return fetchJSON(joinParams(location.origin + '/baidu/play', bp), 60000).then(function (j) {
        if (!j || !j.ok || !j.proxy) throw new Error((j && j.error) || '百度网盘取流失败');
        return location.origin + j.proxy;
      });
    }

    // 网盘线路：UC 分享文件（需 UC Cookie：保存 → v2/play → 同源代理）
    if (raw.indexOf('ucauto:') === 0) {
      var up;
      try { up = JSON.parse(decodeURIComponent(raw.slice('ucauto:'.length))); }
      catch (e) { return Promise.reject(new Error('UC 播放信息损坏')); }
      function doUcAuto() {
        if (!S.ucSid) return Promise.reject(new Error('请先在「设置」里填写并检测 UC Cookie'));
        var uq = { sid: S.ucSid, fid: up.fid, token: up.token, pwd_id: up.pwd_id, stoken: up.stoken };
        return fetchJSON(joinParams(location.origin + '/uc/play', uq), 90000).then(function (j) {
          if (!j || !j.ok) throw new Error((j && j.error) || 'UC 取流失败');
          var best = j.transcode && j.transcode.best;
          if (!best || !best.url) throw new Error('没有可用的 UC 转码清晰度');
          return location.origin + '/uc/proxy?sid=' + encodeURIComponent(S.ucSid) + '&u=' + encodeURIComponent(best.url);
        });
      }
      if (S.ucSid) return doUcAuto();
      if (!ucCookie()) return Promise.reject(new Error('请先在「设置」里填写并检测 UC Cookie，再播放 UC 线路'));
      return ucCheck(false).then(function () {
        if (!S.ucSid) throw new Error('UC Cookie 检测失败，请到设置里重新保存');
        return doUcAuto();
      });
    }

    if (raw.indexOf('quarkauto:') === 0) {
      var qp;
      try { qp = JSON.parse(decodeURIComponent(raw.slice('quarkauto:'.length))); }
      catch (e) { return Promise.reject(new Error('夸克播放信息损坏')); }
      function doQuarkAuto() {
        if (!S.quarkSid) return Promise.reject(new Error('请先在「设置」里填写并检测夸克 Cookie'));
        var q = { sid: S.quarkSid, fid: qp.fid, token: qp.token, pwd_id: qp.pwd_id, stoken: qp.stoken, mode: 'transcode' };
        return fetchJSON(joinParams(location.origin + '/quark/play', q), 90000).then(function (j) {
          if (!j || !j.ok) throw new Error((j && j.error) || '夸克取流失败');
          var best = j.transcode && j.transcode.best;
          if (!best || !best.url) throw new Error('没有可用的夸克转码清晰度');
          return location.origin + '/quark/proxy?sid=' + encodeURIComponent(S.quarkSid) + '&u=' + encodeURIComponent(best.url);
        });
      }
      if (S.quarkSid) return doQuarkAuto();
      if (!quarkCookie()) return Promise.reject(new Error('请先在「设置」里填写并检测夸克 Cookie，再播放网盘线路'));
      return quarkCheck(false).then(function () {
        if (!S.quarkSid) throw new Error('夸克 Cookie 检测失败，请到设置里重新保存');
        return doQuarkAuto();
      });
    }

    // 热播影视（AppRJ）：播放信息被封装在 episode.url 里
    if (siteKind(site) === 'apprj' && raw.indexOf('apprj:') === 0) {
      var payload;
      try { payload = apprjDecodePlay(raw); }
      catch (e) { return Promise.reject(new Error('热播影视播放信息损坏')); }
      if (/^https?:\/\//i.test(payload.u || '')) return Promise.resolve(payload.u);
      var parseBases = payload.parse || [];
      if (!parseBases.length) return Promise.reject(new Error('该线路没有可用的解析接口'));
      var q = { u: payload.u || '', p: JSON.stringify(parseBases) };
      return fetchJSON(joinParams(location.origin + '/apprj/resolve', q), 30000).then(function (j) {
        if (!j || !/^https?:\/\//i.test(j.url || '')) throw new Error('解析接口没有返回播放地址');
        return j.url;
      });
    }

    // 形如 "qq$xxxx" / "youku://xxx" -> 交给 parses
    var m = raw.match(/^([a-zA-Z0-9_]+)[:\$](.+)$/);
    var flag = m ? m[1] : '';
    var vid = m ? m[2] : raw;
    var parses = (S.config.parses || []).filter(function (p) { return (p.type == null ? 1 : p.type) === 1; });
    if (!parses.length) return Promise.reject(new Error('没有配置解析接口'));

    var parser = parses.filter(function (p) {
      var ext = p.ext;
      if (!ext || !ext.flag) return false;
      return Array.isArray(ext.flag) ? ext.flag.indexOf(flag) >= 0 : String(ext.flag).indexOf(flag) >= 0;
    })[0] || parses[0];

    if (!parser.url) return Promise.reject(new Error('解析接口地址为空'));
    var target = /^https?:/i.test(vid) ? vid : ('https://v.qq.com/x/cover/' + vid + '.html');
    var full = parser.url + encodeURIComponent(target);

    return fetchText(full, 25000).then(function (t) {
      var j = null;
      try { j = JSON.parse(t); } catch (e) { }
      if (j && j.url) return j.url;
      var mm = t.match(/https?:\/\/[^"'\\\s]+/);
      if (mm) return mm[0];
      throw new Error('解析接口没返回地址');
    });
  }

  // 播放代理地址：把 m3u8 及分片都走同源 /stream（补 CORS、修正类型）
  function streamProxy(url) {
    return location.origin + '/stream?url=' + encodeURIComponent(url);
  }

  function showPlayerTip(msg) {
    var tip = $('playerTip');
    if (!tip) return;
    tip.textContent = msg;
    show(tip);
    hideSpinner();
    var page = $('playerPage');
    if (page) { page.classList.remove('is-buffering', 'is-playing'); page.classList.add('is-paused'); }
  }

  function startVideo(url, alreadyProxied) {
    var v = $('video');
    var seq = ++PUI.loadSeq;
    v.pause();
    if (S.hls) { try { S.hls.destroy(); } catch (e) { } S.hls = null; }
    v.onerror = null;
    hidePlayerSettings();
    showControls();
    showSpinner();
    $('playerPage').classList.add('is-buffering');
    $('playerPage').classList.remove('is-playing');
    if ($('puiQualitySec')) $('puiQualitySec').classList.add('hidden');
    v.playbackRate = PUI.rate || 1;

    var isHls = /\.m3u8(\?|$)/i.test(url) || url.indexOf('/stream?') >= 0 ||
      (url.indexOf('/quark/proxy') >= 0 && /m3u8/i.test(decodeURIComponent(url))) ||
      url.indexOf('/baidu/proxy') >= 0 ||
      (url.indexOf('/uc/proxy') >= 0 && /m3u8/i.test(decodeURIComponent(url)));

    // 有 MSE（桌面 Chrome/Edge）→ 用 hls.js
    // 策略：先直连（很多 CDN 自带 CORS 头，直连最快且不受代理地区限制），
    //      失败再退回同源 /stream 代理。
    if (isHls && useHlsJs()) {
      S.hls = new window.Hls({ maxBufferLength: 30 });
      S.hls.on(window.Hls.Events.MANIFEST_PARSED, function () { buildQualityUI(); });
      S.hls.on(window.Hls.Events.ERROR, function (evt, data) {
        if (!data || !data.fatal) return;
        var msg = data.details || data.type || '';
        var isNetErr = /manifestLoad|levelLoad|manifestParsing/i.test(msg);

        if (isNetErr && !alreadyProxied) {
          // 直连拿不到（CORS / 防盗链 / 地区限制），换同源代理再试一次
          startVideo(streamProxy(url), true);
          return;
        }
        if (isNetErr && alreadyProxied) {
          showPlayerTip('播放失败：片源拒绝访问。\n' +
            '常见原因：\n' +
            '① 你电脑开着代理/VPN，浏览器走了代理，而这个 CDN 拒绝代理出口 IP（VLC 不走代理所以能播）；\n' +
            '② 该 CDN 限制海外 IP（我们的代理在境外）；\n' +
            '③ 地址已失效。\n' +
            '建议：把这类 CDN 域名设为直连，或用手机打开本页播放。');
          return;
        }
        showPlayerTip('播放失败：' + msg + '\n（编码可能不被浏览器支持，可换线路试试）');
      });
      S.hls.loadSource(url);
      S.hls.attachMedia(v);
      var p1 = v.play();
      if (p1 && p1.catch) p1.catch(function () { onPlayRejected(seq); });
      return;
    }

    // 没有 MSE（iOS Safari）→ 用原生 HLS：先直连，失败自动切同源代理
    v.src = url;
    if (isHls && !alreadyProxied) {
      v.onerror = function () {
        v.onerror = null;
        startVideo(streamProxy(url), true);
      };
    } else if (alreadyProxied) {
      v.onerror = function () {
        showPlayerTip('播放失败：片源拒绝访问。\n' +
          '如果你电脑上开着代理/VPN，试试把片源域名设为直连，或换手机播放。\n' +
          '也可以换个线路再试。');
      };
    }

    var p = v.play();
    if (p && p.catch) p.catch(function () { onPlayRejected(seq); });
  }

  // ---------------- 搜索 ----------------
  function doSearch() {
    var kw = $('searchInput').value.trim();
    if (!kw) return;
    var sites = S.sites.filter(function (s) {
      return s.searchable == null || Number(s.searchable) !== 0;
    }).slice(0, 24);
    if (!sites.length) { toast('没有可搜索的站点'); return; }

    $('searchGrid').innerHTML = '';
    hide($('searchEmpty'));
    $('searchEmpty').innerHTML = '<div class="big">⌕</div><div>搜索中…</div>';
    show($('searchEmpty'));

    Promise.all(sites.map(function (s) {
      var p = apiSearch(s, kw).then(function (r) { return r.items; }).catch(function () { return []; });
      var t = new Promise(function (res) { setTimeout(function () { res([]); }, 12000); });
      return Promise.race([p, t]);
    })).then(function (all) {
      var flat = [].concat.apply([], all);
      var panKeys = {};
      sites.forEach(function (s) { if (panKind(s)) panKeys[s.key] = 1; });
      var seen = {}, out = [];
      flat.forEach(function (v) {
        var k = v.name + '|' + (v.year || '') + (panKeys[v.siteKey] ? '|' + v.siteKey : '');
        if (seen[k]) return;
        seen[k] = 1;
        out.push(v);
      });
      hide($('searchEmpty'));
      if (!out.length) {
        $('searchEmpty').innerHTML = '<div class="big">⌕</div><div>没有结果</div>' +
          '<div style="font-size:12px">换个关键词或站点试试</div>';
        show($('searchEmpty'));
        return;
      }
      renderGrid($('searchGrid'), out, true);
    });
  }

  // ---------------- 收藏 / 历史 ----------------
  function getFavs() {
    try { return JSON.parse(localStorage.getItem(LS.fav) || '[]'); } catch (e) { return []; }
  }
  function setFavs(a) { localStorage.setItem(LS.fav, JSON.stringify(a)); }

  function toggleFav(item) {
    var favs = getFavs();
    var i = favs.findIndex(function (x) { return x.siteKey === item.siteKey && x.id === item.id; });
    if (i >= 0) { favs.splice(i, 1); toast('已取消收藏'); }
    else { favs.unshift(item); toast('已收藏'); }
    setFavs(favs);
    renderFavs();
  }

  function renderFavs() {
    var favs = getFavs();
    var g = $('favGrid'), e = $('favEmpty');
    g.innerHTML = '';
    if (!favs.length) {
      e.innerHTML = '<div class="big">♡</div><div>还没有收藏</div><div style="font-size:12px">在详情页点收藏</div>';
      show(e);
      return;
    }
    hide(e);
    renderGrid(g, favs, false);
  }

  function getHist() {
    try { return JSON.parse(localStorage.getItem(LS.hist) || '[]'); } catch (e) { return []; }
  }
  function saveHistory(item, ep, flagName) {
    var h = getHist();
    h = h.filter(function (x) { return !(x.item.siteKey === item.siteKey && x.item.id === item.id && x.ep === ep.name); });
    h.unshift({ item: item, ep: ep.name, flag: flagName, ts: Date.now() });
    if (h.length > 100) h = h.slice(0, 100);
    localStorage.setItem(LS.hist, JSON.stringify(h));
  }

  // ---------------- 设置页 ----------------
  function renderSettings() {
    var cfg = S.config;
    $('configStatus').textContent = cfg
      ? ('已加载：' + ((cfg.sites || []).length) + ' 个站点')
      : '还没有配置';
    $('configInput').value = localStorage.getItem(LS.cfgUrl) || '';

    var all = (cfg && cfg.sites) || [];
    var ok = all.filter(function (s) { var k = siteKind(s); return k === 'json' || k === 'xml' || k === 'js' || k === 'apprj' || k === 'star2' || k === 'fourkzn' || k === 'huajuan' || k === 'maccms'; });
    var js = all.filter(function (s) { return siteKind(s) === 'js'; });
    var app = all.filter(function (s) { return siteKind(s) === 'apprj'; });
    var jar = all.filter(function (s) { return siteKind(s) === 'jar'; });
    $('siteStats').innerHTML =
      '可用站点：<b>' + ok.length + '</b> / ' + all.length + '<br>' +
      '其中 JS 爬虫：<b>' + js.length + '</b><br>' +
      '其中 APP 适配源：<b>' + app.length + '</b>（热播影视）<br>' +
      '不支持（jar 爬虫）：<b>' + jar.length + '</b><br>' +
      '通道模式：<b>' + proxyMode() + '</b>';

    var radios = document.querySelectorAll('input[name=proxyMode]');
    for (var i = 0; i < radios.length; i++) radios[i].checked = (radios[i].value === proxyMode());

    $('versionHint').textContent = '网页版 v1.0 · 播放内核 ' +
      ($('video').canPlayType('application/vnd.apple.mpegurl') ? '原生 HLS' : 'hls.js') +
      ' · ' + (isFileMode() ? '当前是本地文件打开，已强制走公共代理' : location.origin);
  }

  // ---------------- 夸克网盘（仅本地 / 阿里云版） ----------------
  function quarkCookie() {
    try { return (localStorage.getItem(LS.quark) || '').trim(); } catch (e) { return ''; }
  }

  function fmtSize(n) {
    n = Number(n) || 0;
    if (n >= 1073741824) return (n / 1073741824).toFixed(2) + ' GB';
    if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
    if (n >= 1024) return Math.round(n / 1024) + ' KB';
    return n + ' B';
  }

  function setQuarkStatus(text) { var n = $('quarkStatus'); if (n) n.textContent = text; }
  function setPanStatus(text) { var n = $('panStatus'); if (n) n.textContent = text; }

  function quarkCheck(showToast) {
    var c = quarkCookie();
    if (!c) { setQuarkStatus('未配置：请粘贴夸克网页版 Cookie'); return Promise.resolve(null); }
    setQuarkStatus('检测中…');
    return fetch(location.origin + '/quark/status', { headers: { 'X-Quark-Cookie': c }, cache: 'no-store' })
      .then(function (r) {
        return r.text().then(function (t) {
          var j = null; try { j = JSON.parse(t); } catch (e) { }
          return { ok: r.ok, status: r.status, j: j || {} };
        });
      })
      .then(function (res) {
        var j = res.j || {};
        if (!res.ok || !j.ok) {
          var err = j.error || ('HTTP ' + res.status);
          if (res.status === 404) err = '当前站点是 Cloudflare 原型，网盘功能仅本地/阿里云版可用';
          throw new Error(err);
        }
        S.quarkSid = j.sid;
        var vip = j.is_svip ? 'SVIP' : (j.is_vip ? 'VIP' : '非会员');
        var line = '已登录：' + (j.nickname || '夸克用户') + ' · 会员：' + vip + '（' + j.member_type + '）';
        if (!j.is_vip) line += ' · 转码仅 low 可用，原画可走 token 通道';
        setQuarkStatus(line);
        if (showToast) toast('夸克已连接：' + vip);
        return j;
      }).catch(function (e) {
        S.quarkSid = '';
        var msg = (e && e.message) || String(e);
        setQuarkStatus('检测失败：' + msg);
        if (showToast) toast('夸克检测失败：' + msg);
        return null;
      });
  }

  function ucCookie() {
    try { return (localStorage.getItem(LS.uc) || '').trim(); } catch (e) { return ''; }
  }

  function ucCheck(showToast) {
    var c = ucCookie();
    var us = $('ucStatus');
    if (!c) { if (us) us.textContent = '未配置'; return Promise.resolve(null); }
    if (us) us.textContent = '检测中…';
    return fetch(location.origin + '/uc/status', { headers: { 'X-UC-Cookie': c }, cache: 'no-store' })
      .then(function (r) {
        return r.text().then(function (t) {
          var j = null; try { j = JSON.parse(t); } catch (e) { }
          return { ok: r.ok, status: r.status, j: j || {} };
        });
      })
      .then(function (res) {
        var j = res.j || {};
        if (!res.ok || !j.ok) throw new Error(j.error || ('HTTP ' + res.status));
        S.ucSid = j.sid;
        var vip = j.is_svip ? 'SVIP' : (j.is_vip ? 'VIP' : '非会员');
        if (us) us.textContent = '已登录：' + (j.nickname || 'UC用户') + ' · 会员：' + vip + '（' + j.member_type + '）';
        if (showToast) toast('UC 已连接：' + vip);
        return j;
      }).catch(function (e) {
        S.ucSid = '';
        var msg = (e && e.message) || String(e);
        if (us) us.textContent = '检测失败：' + msg;
        if (showToast) toast('UC 检测失败：' + msg);
        return null;
      });
  }

  function renderPan() {
    if (!quarkCookie()) { setPanStatus('请先到「设置」填写夸克 Cookie'); return; }
    if (!S.quarkSid) {
      setPanStatus('连接夸克中…');
      quarkCheck(false).then(function (j) { if (j) setPanStatus('已连接，可粘贴分享链接解析'); });
      return;
    }
    if (!$('panStatus').textContent) setPanStatus('已连接，可粘贴分享链接解析');
  }

  function panLoad(url, pdir, stoken) {
    if (!S.quarkSid) { setPanStatus('请先到「设置」填写并检测 Cookie'); return; }
    setPanStatus('解析中…');
    var q = { sid: S.quarkSid, url: url || S.pan.url || $('panUrl').value.trim(), pdir: pdir || '0' };
    if (stoken) q.stoken = stoken;
    var qs = Object.keys(q).map(function (k) { return encodeURIComponent(k) + '=' + encodeURIComponent(q[k]); }).join('&');
    fetch(location.origin + '/quark/list?' + qs, { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j || !j.ok) throw new Error((j && j.error) || '解析失败');
        S.pan.url = url || S.pan.url || $('panUrl').value.trim();
        S.pan.pwd_id = j.pwd_id; S.pan.stoken = j.stoken; S.pan.pdir = j.pdir || '0';
        if (!stoken) S.pan.stack = [];
        S.pan.list = j.list || [];
        setPanStatus((j.title ? j.title + ' · ' : '') + '共 ' + S.pan.list.length + ' 项');
        renderPanFiles();
      }).catch(function (e) { setPanStatus('解析失败：' + ((e && e.message) || e)); });
  }

  function renderPanFiles() {
    var box = $('panFiles'); box.innerHTML = '';
    var back = $('panBackBtn');
    if (S.pan.stack && S.pan.stack.length) back.style.display = ''; else back.style.display = 'none';
    (S.pan.list || []).forEach(function (f) {
      var row = el('div', 'pan-item');
      row.appendChild(el('span', 'tag', f.dir ? '目录' : '文件'));
      var name = el('div', 'name', f.name);
      row.appendChild(name);
      row.appendChild(el('span', 'meta', f.dir ? '' : fmtSize(f.size)));
      if (f.dir) {
        onTap(name, function () {
          S.pan.stack.push({ pdir: S.pan.pdir, stoken: S.pan.stoken });
          panLoad(S.pan.url, f.fid, S.pan.stoken);
        });
      } else {
        var bT = el('button', 'pan-btn alt', '转码');
        var bO = el('button', 'pan-btn', '原画');
        onTap(bT, function () { panPlay(f, 'transcode'); });
        onTap(bO, function () { panPlay(f, 'original'); });
        row.appendChild(bT); row.appendChild(bO);
      }
      box.appendChild(row);
    });
  }

  function panPlay(file, mode) {
    if (!S.quarkSid) { toast('请先配置夸克 Cookie'); return; }
    if (mode === 'original' && /\.mkv$/i.test(file.name)) toast('提示：MKV 容器浏览器可能不支持，可改用「转码」');
    var cached = S.pan.saved && S.pan.saved[file.fid];
    setPanStatus('处理中（转存/取流）…');
    var q = { sid: S.quarkSid, fid: file.fid, token: file.token, pwd_id: S.pan.pwd_id, stoken: S.pan.stoken, mode: mode };
    if (cached) q.saved_fid = cached;
    var qs = Object.keys(q).map(function (k) { return encodeURIComponent(k) + '=' + encodeURIComponent(q[k]); }).join('&');
    fetch(location.origin + '/quark/play?' + qs, { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!j || !j.ok) throw new Error((j && j.error) || '取流失败');
        if (j.saved_fid) { S.pan.saved = S.pan.saved || {}; S.pan.saved[file.fid] = j.saved_fid; }
        var url = '', label = file.name;
        if (mode === 'original') {
          if (!j.original || !j.original.url) throw new Error(j.original_error || '原画直链获取失败');
          url = j.original.url; label += ' · 原画';
        } else {
          var best = j.transcode && j.transcode.best;
          if (!best || !best.url) throw new Error('没有可用的转码清晰度');
          url = best.url; label += ' · 转码 ' + best.resolution;
        }
        var proxyUrl = location.origin + '/quark/proxy?sid=' + encodeURIComponent(S.quarkSid) + '&u=' + encodeURIComponent(url);
        setPanStatus('开始播放：' + label);
        playPanUrl(proxyUrl, mode !== 'original', label);
      }).catch(function (e) {
        var msg = (e && e.message) || String(e);
        setPanStatus('播放失败：' + msg); toast('播放失败：' + msg);
      });
  }

  function playPanUrl(url, isHls, title) {
    S.detail = null;
    S.currentEp = null;
    S.epIdx = -1;
    updateEpNav();
    $('playerTitle').textContent = title || '夸克网盘';
    hide($('playerTip'));
    show($('playerPage'));
    playerUIOpen();
    hideSpinner();
    startVideo(url, true);
  }

  // ---------------- 事件绑定 ----------------
  function bind() {
    // 底部导航
    var tabs = document.querySelectorAll('.tab');
    for (var i = 0; i < tabs.length; i++) {
      (function (btn) {
        onTap(btn, function () {
          var t = btn.getAttribute('data-tab');
          S.tab = t;
          for (var j = 0; j < tabs.length; j++) tabs[j].classList.remove('active');
          btn.classList.add('active');
          hide($('main')); hide($('searchPage')); hide($('favPage')); hide($('panPage')); hide($('settingsPage'));
          hide($('catBar')); hide($('modeBar'));
          if (t === 'home') {
            show($('main'));
            show($('modeBar'));
            if (S.mode === 'category' && S.cats.length) show($('catBar'));
          }
          if (t === 'search') show($('searchPage'));
          if (t === 'fav') { show($('favPage')); renderFavs(); }
          if (t === 'pan') { show($('panPage')); renderPan(); }
          if (t === 'settings') { show($('settingsPage')); renderSettings(); }
        });
      })(tabs[i]);
    }

    onTap($('siteBtn'), openSiteSheet);
    onTap($('siteSheetClose'), function () { hide($('siteSheet')); });
    // 点遮罩关闭：只处理点在遮罩本身的情况，不拦截里面按钮的点击
    function onSheetBackdrop(e) {
      if (e.target === $('siteSheet')) {
        if (e.cancelable) e.preventDefault();
        hide($('siteSheet'));
      }
    }
    $('siteSheet').addEventListener('click', onSheetBackdrop);
    $('siteSheet').addEventListener('touchend', onSheetBackdrop, { passive: false });

    $('refreshBtn').addEventListener('click', function () {
      if (S.tab !== 'home') return;
      if (S.mode === 'recommend') loadRecommend();
      else loadHome(true, false);   // 分类模式刷新：保持当前分类
    });

    // 推荐 / 分类 切换
    var modeBtns = document.querySelectorAll('#modeBar .cat');
    for (var mb = 0; mb < modeBtns.length; mb++) {
      (function (b) {
        onTap(b, function () {
          switchMode(b.getAttribute('data-mode'));
        });
      })(modeBtns[mb]);
    }

    $('searchBtn').addEventListener('click', doSearch);
    $('searchInput').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') doSearch();
    });

    // 夸克网盘（本地 / 阿里云版）
    if ($('quarkCheckBtn')) {
      $('quarkCheckBtn').addEventListener('click', function () {
        var c = ($('quarkCookie').value || '').trim();
        if (!c) { toast('请先粘贴夸克 Cookie'); return; }
        try { localStorage.setItem(LS.quark, c); } catch (e) { }
        S.quarkSid = '';
        quarkCheck(true);
      });
      $('quarkClearBtn').addEventListener('click', function () {
        try { localStorage.removeItem(LS.quark); } catch (e) { }
        S.quarkSid = '';
        $('quarkCookie').value = '';
        setQuarkStatus('未配置');
        $('panFiles').innerHTML = '';
        setPanStatus('先在「设置」里填写夸克 Cookie');
        toast('已清除夸克 Cookie');
      });
      $('panListBtn').addEventListener('click', function () {
        var u = ($('panUrl').value || '').trim();
        if (!u) { toast('请粘贴夸克分享链接'); return; }
        panLoad(u, '0', '');
      });
      $('panBackBtn').addEventListener('click', function () {
        if (!S.pan.stack || !S.pan.stack.length) return;
        var prev = S.pan.stack.pop();
        panLoad(S.pan.url, prev.pdir, prev.stoken);
      });
    }

    if ($('ucCheckBtn')) {
      $('ucCheckBtn').addEventListener('click', function () {
        var c = ($('ucCookie').value || '').trim();
        if (!c) { toast('请先粘贴 UC Cookie'); return; }
        try { localStorage.setItem(LS.uc, c); } catch (e) { }
        S.ucSid = '';
        ucCheck(true);
      });
      $('ucClearBtn').addEventListener('click', function () {
        try { localStorage.removeItem(LS.uc); } catch (e) { }
        S.ucSid = '';
        $('ucCookie').value = '';
        $('ucStatus').textContent = '未配置';
        toast('已清除 UC Cookie');
      });
    }

    $('loadConfigBtn').addEventListener('click', function () {
      var url = normalizeUrl($('configInput').value);
      if (!url) { toast('请填配置地址'); return; }
      $('configInput').value = url;
      $('configStatus').textContent = '加载中…';
      fetchJSON(url, 30000).then(function (cfg) {
        if (!cfg || !cfg.sites) throw new Error('不是 TVBox 配置（缺少 sites 字段）');
        saveConfig(cfg, url);
        renderSiteBtn();
        renderSettings();
        S.cats = []; S.catIdx = 0; S.videos = []; S.catCache = {};
        toast('配置加载成功：' + S.sites.length + ' 个可用站点');
        goHomeThenLoad();
      }).catch(function (e) {
        $('configStatus').textContent = '加载失败：' + (e.message || e);
        toast('配置加载失败，看设置页的提示');
      });
    });

    $('demoConfigBtn').addEventListener('click', function () {
      var url = location.origin + '/demo-config.json';
      if (isFileMode()) url = 'demo-config.json';
      $('configInput').value = url;
      $('configStatus').textContent = '正在载入示例配置…';
      fetchJSON(url, 20000).then(function (cfg) {
        if (!cfg || !cfg.sites) throw new Error('示例配置格式错误');
        saveConfig(cfg, url);
        renderSiteBtn(); renderSettings();
        S.cats = []; S.catIdx = 0; S.videos = []; S.catCache = {};
        toast('示例配置已载入：' + S.sites.length + ' 个站点');
        goHomeThenLoad();
      }).catch(function (e) {
        $('configStatus').textContent = '示例配置载入失败：' + (e.message || e);
      });
    });

    $('clearConfigBtn').addEventListener('click', function () {
      localStorage.removeItem(LS.config);
      localStorage.removeItem(LS.cfgUrl);
      S.config = null; S.sites = []; S.videos = []; S.cats = [];
      S.catCache = {}; S.recommend = [];
      $('configInput').value = '';
      renderSettings(); renderSiteBtn();
      $('grid').innerHTML = '';
      toast('已清除配置');
    });

    $('clearCacheBtn').addEventListener('click', function () {
      localStorage.removeItem(LS.config);
      toast('已清空配置缓存');
    });

    $('clearHistoryBtn').addEventListener('click', function () {
      localStorage.removeItem(LS.hist);
      toast('已清空观看记录');
    });

    var radios = document.querySelectorAll('input[name=proxyMode]');
    for (var r = 0; r < radios.length; r++) {
      radios[r].addEventListener('change', function () {
        localStorage.setItem(LS.proxy, this.value);
        renderSettings();
        toast('通道已切换为 ' + this.value);
      });
    }

    $('detailClose').addEventListener('click', function () {
      hide($('detailPage'));
      S.detail = null;
    });

    $('playerClose').addEventListener('click', function () {
      var v = $('video');
      v.pause();
      v.removeAttribute('src');
      v.load();
      if (S.hls) { try { S.hls.destroy(); } catch (e) { } S.hls = null; }
      playerUIClose();
      hide($('playerPage'));
    });

    initPlayerUI();

    // 滑到底自动翻页
    window.addEventListener('scroll', function () {
      if (S.tab !== 'home' || S.loading) return;
      if (S.page >= S.pageCount) return;
      var nearBottom = window.innerHeight + window.scrollY >= document.body.offsetHeight - 400;
      if (!nearBottom) return;
      var site = activeSite();
      if (!site) return;
      S.loading = true;
      var catId = S.cats[S.catIdx] ? S.cats[S.catIdx].id : '';
      apiList(site, catId, S.page + 1).then(function (r) {
        S.page = r.page;
        S.pageCount = r.pageCount;
        S.videos = S.videos.concat(r.items);
        renderGrid($('grid'), S.videos, false);
      }).catch(function () { }).then(function () { S.loading = false; });
    });
  }

  // ---------------- 启动 ----------------
  function boot() {
    // 有 MSE 的浏览器（桌面 Chrome/Edge）需要 hls.js；iOS Safari 用原生 HLS，不必加载
    if (hasMSE()) {
      ensureHls().catch(function () { /* 加载失败就退回原生 */ });
    }

    bind();

    // 注册 Service Worker：让页面能安装成图标、断网也能打开外壳
    if ('serviceWorker' in navigator && location.protocol !== 'file:') {
      window.addEventListener('load', function () {
        navigator.serviceWorker.register('sw.js').catch(function () { });
      });
    }

    // 支持 manifest 里的快捷方式（如 ./?tab=search）
    var initialTab = null;
    try { initialTab = new URLSearchParams(location.search).get('tab'); } catch (e) { }

    var cached = loadCachedConfig();
    renderModeBar();
    if (cached) {
      saveConfig(cached, null);
      renderSiteBtn();
      refreshHome();
    } else {
      renderSiteBtn();
      $('empty').innerHTML = '<div class="big">⚙</div><div>还没有配置</div>' +
        '<div style="font-size:12px">点底部「设置」填入 api.json 地址，或载入示例配置</div>';
      show($('empty'));
      // 自动跳到设置（如果是从快捷方式指定了 tab 就不抢）
      if (!initialTab) document.querySelector('.tab[data-tab=settings]').click();
    }

    if (initialTab) {
      var tb = document.querySelector('.tab[data-tab=' + initialTab + ']');
      if (tb) tb.click();
    }

    renderSettings();
    if ($('quarkCookie')) $('quarkCookie').value = quarkCookie();
    if (quarkCookie()) quarkCheck(false);
    if ($('ucCookie')) $('ucCookie').value = ucCookie();
    if (ucCookie()) ucCheck(false);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
