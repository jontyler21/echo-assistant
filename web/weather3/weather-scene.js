/* Weather window: an animated scene behind the dashboard cards, as if looking out through a pane.
 * Layers (back to front): sky (+ sun glow, stars), drifting clouds, painted landscape, frosted copy
 * under the news card, fog banks, rain/snow, glass (condensation + beads), sliding drops, scrim.
 *
 * Budget (Echo Show 5): few layers, static ones merged into multi-background divs, no blend modes,
 * no backdrop-filter, no canvas. Motion is driven by a small JS animator that only produces a
 * frame when something needs to move: rain/snow at 30 fps (20 in lite), clouds/fog at 10 fps,
 * twinkle/drops at 8-15 fps. Nothing runs while the page is hidden, the voice overlay is up or a
 * story is open. If frames come late for several seconds the scene drops to lite mode.
 *
 * API: WeatherScene.update(states)  - called by the dashboard with the HA state map.
 * Preview: dashboard.html?scene=rainy&tod=night   (scene = any HA weather state, tod = dawn|day|dusk|night)
 *          &temp=30 (cold pane), &lite=1 (low-power mode), dashboard.html?cycle=20 (all scenes, 20 s each)
 */
(function () {
  'use strict';
  var V = '?v=3';   // v3: landscape land-*.webp, left scrim, heat tint
  var BASE = (function () {
    var s = document.currentScript && document.currentScript.src;
    return s ? s.replace(/[^\/]*$/, '') : 'weather/';
  })();
  function A(name) { return BASE + name + V; }
  function U(name) { return 'url(' + A(name) + ')'; }

  var q = {};
  location.search.replace(/^\?/, '').split('&').forEach(function (kv) {
    var p = kv.split('='); if (p[0]) q[decodeURIComponent(p[0])] = decodeURIComponent(p[1] || '');
  });

  // Still clouds and fog: on the Echo the drifting 1920 px cloud layers (and their
  // copies in the frosted card) were composited at 10 fps and, with Spotify playing and ~160 MB
  // free, the GPU showed garbage tiles. They are now placed once at a random phase and never move.
  // Rain/snow and the lightning flash still move. &motion=1 brings the drift back.
  var STILL = q.motion !== '1';

  // ---------- scene recipes ----------
  var KIND = {
    'sunny': 'clear', 'clear-night': 'clear', 'partlycloudy': 'partly', 'cloudy': 'cloudy',
    'exceptional': 'cloudy', 'fog': 'fog', 'rainy': 'rain', 'pouring': 'pour', 'lightning': 'storm',
    'lightning-rainy': 'storm', 'snowy': 'snow', 'snowy-rainy': 'sleet', 'hail': 'hail',
    'windy': 'windy', 'windy-variant': 'windy'
  };
  // sky gradients: [top, middle, horizon]
  var SKY = {
    'clear-day': ['#5f9fd6', '#93c1e2', '#d3e3e6'],
    'clear-dawn': ['#3f4f86', '#b88ba6', '#f6c9a2'],
    'clear-dusk': ['#26365f', '#9b5a7d', '#f3a066'],
    'clear-night': ['#040817', '#0b1634', '#1e2f58'],
    'cloudy-day': ['#8793a1', '#a4adb8', '#c3cad0'],
    'cloudy-dawn': ['#6c6b80', '#a69097', '#d1b2a2'],
    'cloudy-dusk': ['#4f4d63', '#8d6f7c', '#c9927a'],
    'cloudy-night': ['#0a0d15', '#121722', '#1f2633'],
    'rain-day': ['#626d7a', '#7f8a96', '#a0a9b2'],
    'rain-night': ['#07090f', '#0e121b', '#1a202b'],
    'storm-day': ['#2e333f', '#474d5a', '#6c727d'],
    'storm-night': ['#040509', '#090b11', '#13161e'],
    'fog-day': ['#b9c1c7', '#ccd2d6', '#dde1e3'],
    'fog-night': ['#171b23', '#222832', '#2f3640'],
    'snow-day': ['#a3aebb', '#bec7d0', '#dce1e6'],
    'snow-night': ['#10151f', '#1a2130', '#2b3446']
  };
  function skyKey(kind, tod) {
    var fam = { clear: 'clear', partly: 'clear', windy: 'clear', cloudy: 'cloudy', fog: 'fog',
                rain: 'rain', pour: 'rain', storm: 'storm', snow: 'snow', sleet: 'snow', hail: 'snow' }[kind];
    var t = tod;
    if (fam !== 'clear' && fam !== 'cloudy') t = tod === 'night' ? 'night' : 'day';
    return fam + '-' + t;
  }
  function landKey(kind, tod) {
    var n = tod === 'night';
    switch (kind) {
      case 'clear': case 'partly': case 'windy': return tod;
      case 'cloudy': return n ? 'overcast-night' : 'overcast';
      case 'fog': return n ? 'fog-night' : 'fog';
      case 'rain': case 'pour': return n ? 'overcast-night' : 'rain';
      case 'storm': return n ? 'storm-night' : 'storm';
      default: return n ? 'snow-night' : 'snow';
    }
  }
  var TINT = { dawn: 'rgba(255,170,150,0.16)', dusk: 'rgba(255,120,80,0.18)' };

  // precip entry: [texture, opacity, seconds per tile, tile px, secondary?]
  function recipe(cond, tod, temp) {
    var kind = KIND[cond] || 'cloudy';
    var night = tod === 'night';
    var r = { kind: kind, tod: tod, sky: SKY[skyKey(kind, tod)], land: landKey(kind, tod),
              clouds: [], precip: [], glass: null, frost: false, stars: 0, moon: false, sun: null,
              fog: false, flash: false, leaves: false, tint: null, drops: 0 };
    var warm = tod === 'dusk' ? 'dusk' : tod === 'dawn' ? 'dawn' : night ? 'night' : 'fair';
    if (kind === 'clear') {
      if (night) { r.stars = 1; r.moon = true; }
      else { r.sun = tod; r.clouds = [{ img: 'cl-' + warm + '2', top: 6, op: 0.55, dur: 420 }]; }
    } else if (kind === 'partly' || kind === 'windy') {
      var fast = kind === 'windy' ? 0.28 : 1;
      if (night) { r.stars = 0.6; r.moon = true; } else r.sun = tod;
      r.clouds = [{ img: 'cl-' + warm, top: 20, op: 1, dur: 180 * fast },
                  { img: 'cl-' + warm + '2', top: 2, op: 0.85, dur: 300 * fast, x2: true }];
      if (kind === 'windy') r.leaves = true;
    } else {
      var deck = { cloudy: 'over', fog: 'over', rain: 'rain', pour: 'storm', storm: 'storm',
                   snow: 'snow', sleet: 'over', hail: 'rain' }[kind];
      if (night) deck = (deck === 'storm') ? 'storm-night' : 'over-night';
      r.clouds = [{ img: 'cl-' + deck, top: -2, op: 1, dur: 520 }];
      if (kind === 'cloudy' && tod === 'day') r.clouds.push({ img: 'cl-fair', top: 30, op: 0.4, dur: 260, x2: true });
      if (tod === 'dawn' || tod === 'dusk') r.tint = TINT[tod];
    }
    if (kind === 'fog') r.fog = true;
    if (kind === 'rain') { r.precip = [['rain-mix', 0.85, 0.5, 256]]; r.glass = 'beads'; r.drops = 3; }
    if (kind === 'pour' || kind === 'storm') {
      r.precip = [['rain-mix', 1, 0.42, 256], ['rain-near', 0.75, 0.42, 384, true]];
      r.glass = 'beads-heavy'; r.drops = 3;
      if (kind === 'storm') { r.flash = true; r.precip = [['rain-mix', 1, 0.38, 256]]; }
      if (cond === 'lightning') { r.precip = [['rain-far', 0.5, 0.6, 256]]; r.glass = 'beads'; r.drops = 2; }
    }
    if (kind === 'snow') r.precip = [['snow-a', 0.95, 13, 256], ['snow-b', 0.9, 7, 256, true]];
    if (kind === 'sleet') { r.precip = [['snow-a', 0.85, 10, 256], ['rain-far', 0.6, 0.6, 256, true]]; r.glass = 'beads'; r.drops = 2; }
    if (kind === 'hail') { r.precip = [['hail', 0.9, 1.1, 256], ['rain-far', 0.55, 0.5, 256, true]]; r.glass = 'beads'; r.drops = 2; }
    if (temp != null && temp >= 95 && tod === 'day' && (kind === 'clear' || kind === 'partly' || kind === 'windy')) r.tint = 'rgba(255,170,90,0.14)';
    var mo = new Date().getMonth();
    r.frost = kind === 'fog' || kind === 'snow' || kind === 'sleet' || kind === 'hail' ||
              (!!r.glass && night) || (temp != null && temp <= 40);
    return r;
  }

  // ---------- animator ----------
  // Each entry: {el, fn(t) -> sets style, every: ms between updates, last}
  var anims = [], timer = 0, rafId = 0, paused = false, lite = !!q.lite, late = [], ticking = false;
  function addAnim(el, every, fn, secondary) { anims.push({ el: el, every: every, fn: fn, last: -1e9, x2: !!secondary }); }
  function due(now) {
    var next = 1e9;
    for (var i = 0; i < anims.length; i++) {
      var a = anims[i];
      if (lite && a.x2) continue;
      var ev = lite ? Math.max(a.every, 50) : a.every;
      var w = a.last + ev - now;
      if (w < next) next = w;
    }
    return next;
  }
  function frame(now) {
    rafId = 0;
    if (paused || !anims.length) return;
    var t = now / 1000;
    for (var i = 0; i < anims.length; i++) {
      var a = anims[i];
      if (lite && a.x2) continue;
      var ev = lite ? Math.max(a.every, 50) : a.every;
      if (now - a.last >= ev - 4) { a.last = now; a.fn(t, a.el); }
    }
    schedule(now);
  }
  var wantAt = 0;
  function schedule(now) {
    if (paused || !anims.length) return;
    var wait = Math.max(0, due(now));
    clearTimeout(timer);
    timer = setTimeout(function () {
      wantAt = performance.now();
      rafId = requestAnimationFrame(function (ts) { watchLate(ts); frame(ts); });
    }, wait);
  }
  // Graceful fallback: if rAF keeps arriving late (GPU/CPU busy), switch to lite.
  function watchLate(ts) {
    if (lite) return;
    late.push(performance.now() - wantAt);
    if (late.length > 90) late.shift();
    if (late.length >= 60) {
      var s = 0; for (var i = 0; i < late.length; i++) s += late[i];
      if (s / late.length > 30) setLite(true);
    }
  }
  function setLite(on) {
    lite = on; late = [];
    if (root) root.classList.toggle('lite', on);
  }
  function startAnims() { if (!paused) schedule(performance.now()); }
  function stopAnims() { clearTimeout(timer); if (rafId) cancelAnimationFrame(rafId); rafId = 0; }

  function frac(x) { return x - Math.floor(x); }
  function tr(el, x, y) { el.style.transform = 'translate3d(' + x.toFixed(2) + 'px,' + y.toFixed(2) + 'px,0)'; }

  // ---------- DOM ----------
  var root, scrim, cur = null, curKey = '', flashTimer = null, preview = null;
  var css = [
    '#ws{position:fixed;left:0;top:0;width:960px;height:480px;overflow:hidden;z-index:0;pointer-events:none;background:#0b1020}',
    '#ws .s{position:absolute;left:0;top:0;width:960px;height:480px;overflow:hidden;opacity:0;transition:opacity 3s ease}',
    '#ws .s.in{opacity:1}',
    '#ws .L{position:absolute;left:0;top:0;width:960px;height:480px;background-repeat:no-repeat}',
    '#ws .cl{position:absolute;left:0;width:1920px;background-repeat:repeat-x;background-size:960px 100%}',
    '#ws .fog{position:absolute;left:0;width:1920px;height:150px;background-repeat:repeat-x;background-size:960px 150px}',
    '#ws .pr{position:absolute;left:0;top:0;width:960px;background-repeat:repeat}',
    '#ws .flash{opacity:0;background:radial-gradient(ellipse 70% 60% at 60% 30%,rgba(220,228,255,.95),rgba(170,185,235,.35) 55%,rgba(0,0,0,0) 80%)}',
    '#ws .flash.on{animation:ws-flash 1.6s ease-out 1}',
    '#ws .flash2{opacity:0;background:rgba(210,220,255,1)}',
    '#ws .flash2.on{animation:ws-flash2 1.6s ease-out 1}',
    '#ws .drop{position:absolute;width:28px;height:120px;background-size:28px 120px;opacity:0}',
    '#ws .leaf{position:absolute;left:-30px;width:24px;height:24px;background-size:24px 24px;opacity:0}',
    '#ws .fc{position:absolute;overflow:hidden;border-radius:16px}',
    '#ws .fc>div{position:absolute;left:0;top:0}',
    '#ws .scrim{background:linear-gradient(to right,rgba(6,10,20,.54) 0,rgba(6,10,20,.44) 330px,rgba(6,10,20,0) 400px),linear-gradient(to bottom,rgba(6,10,20,.36) 0,rgba(6,10,20,0) 150px,rgba(6,10,20,0) 330px,rgba(6,10,20,.40) 480px)}',
    '#ws .scrim2{opacity:0;transition:opacity 3s ease;background:linear-gradient(to right,rgba(6,10,20,.22) 0,rgba(6,10,20,.18) 330px,rgba(6,10,20,0) 400px)}',
    '#ws.bright .scrim2{opacity:1}',
    '#ws.pale .scrim2{background:linear-gradient(to right,rgba(6,10,20,.40) 0,rgba(6,10,20,.34) 330px,rgba(6,10,20,0) 400px),linear-gradient(to bottom,rgba(6,10,20,0) 330px,rgba(6,10,20,.25) 480px)}',
    '#ws.lite .x2,#ws.lite .drop,#ws.lite .leaf{display:none}',
    '@keyframes ws-flash{0%{opacity:0}6%{opacity:.85}14%{opacity:.25}22%{opacity:.7}100%{opacity:0}}',
    '@keyframes ws-flash2{0%{opacity:0}6%{opacity:.10}14%{opacity:.03}22%{opacity:.08}100%{opacity:0}}',
    /* dashboard glass over the scene */
    'body.ws-on{background:#0b1020!important}',
    'body.ws-on .news-card{background:var(--ws-card,rgba(14,20,34,.42));border-color:rgba(255,255,255,.16);' +
      'box-shadow:inset 0 1px 0 rgba(255,255,255,.10);transition:background-color 3s ease}',
    'body.ws-on .news-header{border-bottom-color:rgba(255,255,255,.12)}',
    'body.ws-on .bottom-bar{border-top-color:rgba(255,255,255,.16)}',
    'body.ws-on #weather-bg{display:none}'
  ].join('\n');

  function el(cls, style, parent) {
    var d = document.createElement('div');
    d.className = cls; if (style) d.style.cssText = style;
    if (parent) parent.appendChild(d);
    return d;
  }
  function skyGrad(g) { return 'linear-gradient(to bottom,' + g[0] + ' 0,' + g[1] + ' 150px,' + g[2] + ' 270px)'; }

  function cardRect() {
    var c = document.querySelector('.news-card');
    var b = c && c.getBoundingClientRect();
    if (!b || b.width < 100) return [24, 62, 912, 346];
    return [Math.round(b.left), Math.round(b.top), Math.round(b.width), Math.round(b.height)];
  }
  function placeFc() {
    if (!root) return;
    var cr = cardRect();
    var l = root.querySelectorAll('.fc');
    for (var i = 0; i < l.length; i++) {
      var f = l[i];
      f.style.cssText = 'left:' + cr[0] + 'px;top:' + cr[1] + 'px;width:' + cr[2] + 'px;height:' + cr[3] + 'px';
      for (var c = f.firstChild; c; c = c.nextSibling) { c.style.marginLeft = -cr[0] + 'px'; c.style.marginTop = -cr[1] + 'px'; }
    }
  }

  function build(r) {
    var s = el('s'), g = r.sky, sunGlow = '', moonGlow = '';
    s._anims = [];
    function anim(e, every, fn, x2) { s._anims.push([e, every, fn, x2]); }
    // 1. sky + sun glow + stars: one static layer
    var skyBgs = [];
    if (r.sun) {
      var pos = r.sun === 'dawn' ? [150, 262] : r.sun === 'dusk' ? [800, 262] : [500, -36];
      var w = r.sun === 'day' ? '255,250,232' : '255,214,160';
      sunGlow = 'radial-gradient(circle at ' + pos[0] + 'px ' + pos[1] + 'px,rgba(' + w + ',.95) 0,rgba(' + w + ',.55) 30px,rgba(' + w + ',.18) 120px,rgba(' + w + ',0) 300px)';
      skyBgs.push(sunGlow);
    }
    if (r.moon) {
      moonGlow = 'radial-gradient(circle at 820px 105px,rgba(240,244,255,.62) 0,rgba(225,232,255,.30) 26px,rgba(210,220,255,.10) 70px,rgba(210,220,255,0) 170px)';
      skyBgs.push(U('moon.webp') + ' 740px 25px/160px 160px no-repeat');
    }
    if (r.stars) skyBgs.push(U('stars-a.webp') + ' 0 0/960px 320px no-repeat');
    skyBgs.push(skyGrad(g));
    el('L', 'background:' + skyBgs.join(','), s);
    if (r.stars) {   // one twinkling star layer
      var st = el('L x2', 'background-image:' + U('stars-b.webp') + ';background-size:960px 320px;height:320px', s);
      anim(st, 125, function (t, e) { e.style.opacity = (0.55 + 0.45 * Math.sin(t * 0.8)).toFixed(3); }, true);
    }
    // 2. clouds (10 fps drift)
    function clouds(parent, k, onlyMain) {
      r.clouds.forEach(function (c) {
        if (onlyMain && c.x2) return;
        if (c.ph == null) c.ph = Math.random();
        var e = el('cl' + (c.x2 ? ' x2' : ''), 'background-image:' + U(c.img + (k < 1 ? '-b' : '') + '.webp') +
          ';top:' + c.top + 'px;height:200px;opacity:' + c.op * k, parent);
        if (STILL) { e.style.transform = 'translate(' + (-960 * c.ph).toFixed(0) + 'px,0)'; return; }
        anim(e, 100, function (t, el2) { tr(el2, -960 * frac(t / c.dur + c.ph), 0); }, c.x2);
      });
    }
    clouds(s, 1, false);
    var fl = r.flash ? el('L flash', '', s) : null;
    // 3. landscape (+ dawn/dusk wash) as one static layer
    el('L', 'background:' + (r.tint ? 'linear-gradient(to bottom,' + r.tint + ',rgba(0,0,0,0) 75%),' : '') +
      U('land-' + r.land + '.webp') + ' 0 0/960px 480px no-repeat', s);
    // 4. frosted card: pre-blurred copy of the view, clipped to the news card
    var fc = el('fc', '', s);
    el('L', 'background:' + U('land-' + r.land + '-b.webp') + ' 0 0/960px 480px no-repeat,' +
      (moonGlow ? moonGlow + ',' : '') + (sunGlow ? sunGlow + ',' : '') + skyGrad(g), fc);
    if (r.kind === 'clear' || r.kind === 'partly' || r.kind === 'windy') {
      var fin = el('L x2', 'background:none', fc);
      clouds(fin, 0.5, true);
    }
    var fl3 = r.flash ? el('L flash', '', fc) : null;
    // 5. fog banks
    if (r.fog) {
      var fop = r.tod === 'night' ? 0.35 : 0.8;
      [[205, 1, 150, 1], [290, 0.85, 95, -1], [360, 0.7, 70, 1]].forEach(function (f, i) {
        var e = el('fog' + (i === 2 ? ' x2' : ''), 'background-image:' + U('fog.webp') + ';top:' + f[0] + 'px;opacity:' + fop * f[1], s);
        var ph = Math.random();
        if (STILL) { e.style.transform = 'translate(' + (-960 * ph).toFixed(0) + 'px,0)'; return; }
        anim(e, 100, function (t, el2) { tr(el2, f[3] > 0 ? -960 * frac(t / f[2] + ph) : -960 + 960 * frac(t / f[2] + ph), 0); }, i === 2);
      });
    }
    if (r.leaves) {
      for (var i = 0; i < 3; i++) (function (i) {
        var e = el('leaf', 'background-image:' + U('leaf' + i + '.webp') + ';top:' + (180 + i * 70) + 'px', s);
        var dur = 9 + i * 2, gap = 14 + i * 5, ph = i * 7;
        anim(e, 66, function (t) {
          var p = (t + ph) % (dur + gap) / dur;
          if (p > 1) { e.style.opacity = 0; return; }
          e.style.opacity = (p < 0.05 ? p / 0.05 : p > 0.95 ? (1 - p) / 0.05 : 1) * 0.9;
          e.style.transform = 'translate3d(' + (1010 * p).toFixed(1) + 'px,' + (40 * Math.sin(p * Math.PI) - 10 * p).toFixed(1) + 'px,0) rotate(' + (900 * p).toFixed(0) + 'deg)';
        }, true);
      })(i);
    }
    // 6. rain / snow: tall tiles moving down (30 fps), snow sways inside the same transform
    r.precip.forEach(function (p) {
      var T = p[3], snow = p[0].indexOf('snow') === 0;
      var e = el('pr' + (p[4] ? ' x2' : ''), 'background-image:' + U(p[0] + '.webp') + ';height:' + (480 + T) +
        'px;background-size:' + T + 'px ' + T + 'px;opacity:' + p[1], s);
      var ph = Math.random(), sw = 4 + Math.random() * 3;
      anim(e, snow ? 50 : (r.kind === 'rain' ? 40 : 50), function (t, el2) {
        tr(el2, snow ? 16 * Math.sin(t * 2 * Math.PI / sw) : 0, -T + T * frac(t / p[2] + ph));
      }, p[4]);
    });
    // 7. glass: condensation + beads in one static layer, plus a few sliding drops
    var glass = [];
    if (r.glass) glass.push(U(r.glass + '.webp') + ' 0 0/960px 480px no-repeat');
    if (r.frost) glass.push(U('frost.webp') + ' 0 0/960px 480px no-repeat');
    if (glass.length) el('L', 'background:' + glass.join(',') + ';opacity:' + (r.tod === 'night' ? 0.55 : 0.8), s);
    var DROPS = [[255, 120, 13], [610, 40, 17], [880, 160, 11]];
    for (var d = 0; d < r.drops; d++) (function (dd, k) {
      var e = el('drop', 'background-image:' + U('drop.webp') + ';left:' + dd[0] + 'px;top:' + dd[1] + 'px', s);
      var off = k * 4.3;
      // stick, slip, stick, slide, fade
      var K = [[0, 0, 0], [0.08, 0, 0.9], [0.55, 6, 0.9], [0.62, 70, 0.9], [0.74, 78, 0.9], [0.92, 230, 0.85], [1, 260, 0]];
      anim(e, 66, function (t) {
        var p = frac((t + off) / dd[2]), j = 1;
        while (j < K.length - 1 && p > K[j][0]) j++;
        var a = K[j - 1], b = K[j], u = (p - a[0]) / (b[0] - a[0] || 1);
        e.style.opacity = (a[2] + (b[2] - a[2]) * u).toFixed(2);
        tr(e, 0, a[1] + (b[1] - a[1]) * u * u);
      }, true);
    })(DROPS[d], d);
    var f2 = r.flash ? el('L flash2', '', s) : null;
    s._flash = fl ? [fl, f2, fl3] : null;
    return s;
  }

  function assetsFor(r) {
    var l = ['land-' + r.land + '.webp', 'land-' + r.land + '-b.webp'];
    r.clouds.forEach(function (c) { l.push(c.img + '.webp'); if (!c.x2) l.push(c.img + '-b.webp'); });
    r.precip.forEach(function (p) { l.push(p[0] + '.webp'); });
    if (r.stars) l.push('stars-a.webp', 'stars-b.webp');
    if (r.moon) l.push('moon.webp');
    if (r.fog) l.push('fog.webp');
    if (r.frost) l.push('frost.webp');
    if (r.glass) l.push(r.glass + '.webp');
    if (r.drops) l.push('drop.webp');
    if (r.leaves) l.push('leaf0.webp', 'leaf1.webp', 'leaf2.webp');
    return l;
  }
  var loaded = {};
  function preload(list, cb) {
    var n = list.length, done = 0, fired = false;
    function one() { if (++done >= n && !fired) { fired = true; cb(); } }
    if (!n) return cb();
    list.forEach(function (f) {
      if (loaded[f]) return one();
      var im = new Image();
      im.onload = function () { loaded[f] = true; one(); };
      im.onerror = one;
      im.src = A(f);
    });
    setTimeout(function () { if (!fired) { fired = true; cb(); } }, 8000);
  }

  function cardStyle(r) {
    var light = r.tod === 'day' && /^(clear|partly|windy|fog|snow|sleet|hail|cloudy)$/.test(r.kind);
    var pale = r.tod !== 'night' && /^(fog|snow|sleet|hail)$/.test(r.kind);
    var a = pale ? 0.70 : light ? 0.58 : r.tod === 'night' ? 0.34 : 0.48;
    root.classList.toggle('bright', light || pale || (r.tod === 'day' && r.kind !== 'storm'));
    root.classList.toggle('pale', pale);
    document.body.style.setProperty('--ws-card', 'rgba(14,20,34,' + a + ')');
  }

  function show(r) {
    var key = r.kind + '|' + r.tod + '|' + r.land + '|' + (r.frost ? 1 : 0);
    if (key === curKey) return;
    curKey = key;
    preload(assetsFor(r), function () {
      if (curKey !== key) return;
      var s = build(r);
      var old = cur;
      cur = s;
      root.insertBefore(s, scrim);
      placeFc();
      cardStyle(r);
      // animate the new scene; the old one keeps moving until it has faded out
      s._anims.forEach(function (a) { addAnim(a[0], a[1], a[2], a[3]); });
      frame(performance.now());
      requestAnimationFrame(function () { requestAnimationFrame(function () { s.className += ' in'; }); });
      if (old) setTimeout(function () {
        anims = anims.filter(function (a) { return !old.contains(a.el); });
        if (old.parentNode) old.parentNode.removeChild(old);
      }, 3300);
      startAnims();
      scheduleFlash();
    });
  }

  function scheduleFlash() {
    if (flashTimer) { clearTimeout(flashTimer); flashTimer = null; }
    if (!cur || !cur._flash) return;
    var wait = 14000 + Math.random() * 26000;   // at most ~4 a minute, usually 2
    flashTimer = setTimeout(function () {
      flashTimer = null;
      if (!cur || !cur._flash) return;
      if (!paused) cur._flash.forEach(function (f) {
        if (!f) return;
        f.classList.remove('on'); void f.offsetWidth; f.classList.add('on');
      });
      scheduleFlash();
    }, wait);
  }

  // ---------- time of day from sun.sun ----------
  function todFrom(sun, now) {
    now = now || Date.now();
    if (!sun || !sun.attributes) {
      var h = new Date(now).getHours();
      return h >= 6 && h < 8 ? 'dawn' : h >= 8 && h < 17 ? 'day' : h >= 17 && h < 19 ? 'dusk' : 'night';
    }
    var nr = Date.parse(sun.attributes.next_rising), ns = Date.parse(sun.attributes.next_setting);
    var DAY = 864e5, M = 6e4;
    var lastRise = nr - DAY, lastSet = ns - DAY;
    if (sun.state === 'above_horizon') {
      if (now - lastRise < 50 * M) return 'dawn';
      if (ns - now < 55 * M) return 'dusk';
      return 'day';
    }
    if (now - lastSet < 45 * M) return 'dusk';
    if (nr - now < 40 * M) return 'dawn';
    return 'night';
  }

  // ---------- pause when hidden / covered ----------
  function setPaused(p) {
    if (p === paused) return;
    paused = p;
    if (p) stopAnims(); else startAnims();
  }
  function checkCover() {
    var vo = document.getElementById('vo-root');
    var voShown = vo && vo.style.visibility !== 'hidden' && vo.style.display !== 'none';
    var story = !!document.querySelector('.story-detail');
    setPaused(document.hidden || voShown || story);
  }

  // ---------- public ----------
  var lastStates = null;
  function update(states) {
    lastStates = states || lastStates || {};
    if (preview) return;
    var w = lastStates['weather.home'];
    var cond = w && w.state; if (!cond || cond === 'unavailable' || cond === 'unknown') cond = 'partlycloudy';
    var tod = todFrom(lastStates['sun.sun']);
    if (cond === 'sunny' && tod === 'night') cond = 'clear-night';
    var temp = w && w.attributes && parseFloat(w.attributes.temperature);
    show(recipe(cond, tod, isNaN(temp) ? null : temp));
  }

  var ALL = [['sunny', 'dawn'], ['sunny', 'day'], ['partlycloudy', 'day'], ['windy', 'day'], ['sunny', 'dusk'],
             ['partlycloudy', 'dusk'], ['clear-night', 'night'], ['partlycloudy', 'night'], ['cloudy', 'day'],
             ['cloudy', 'dusk'], ['cloudy', 'night'], ['fog', 'day'], ['fog', 'night'], ['rainy', 'day'],
             ['rainy', 'night'], ['pouring', 'day'], ['pouring', 'night'], ['lightning-rainy', 'day'],
             ['lightning-rainy', 'night'], ['snowy', 'day'], ['snowy', 'night'], ['snowy-rainy', 'day'], ['hail', 'day']];

  function init() {
    var st = document.createElement('style');
    st.textContent = css + (q.nofade ? '\n#ws .s{transition:none}' : '') +
      (q.noui ? '\n.dashboard,#vo-dot{visibility:hidden}\n#ws .fc,#ws .scrim,#ws .scrim2{display:none}' : '');
    document.head.appendChild(st);
    root = document.createElement('div'); root.id = 'ws';
    scrim = el('L scrim', '', root);
    el('L scrim2', '', root);
    document.body.insertBefore(root, document.body.firstChild);
    document.body.classList.add('ws-on');
    if (lite) root.classList.add('lite');
    var card = document.querySelector('.news-card');
    if (card && window.ResizeObserver) new ResizeObserver(placeFc).observe(card);
    window.addEventListener('resize', placeFc);
    document.addEventListener('visibilitychange', checkCover);
    setInterval(checkCover, 1000);
    if (q.scene || q.tod) {
      preview = { scene: q.scene || 'sunny', tod: q.tod || 'day' };
      show(recipe(preview.scene, preview.tod, q.temp ? parseFloat(q.temp) : null));
    } else if (q.cycle) {
      preview = { cycle: true };
      var i = 0, every = Math.max(8, parseFloat(q.cycle) || 20) * 1000;
      var step = function () { var c = ALL[i++ % ALL.length]; show(recipe(c[0], c[1], null)); };
      step(); setInterval(step, every);
    } else {
      update({});   // shows the default until the first poll arrives
    }
  }

  window.WeatherScene = { update: update, recipe: recipe, todFrom: todFrom, scenes: ALL,
                          active: function () { return !!root; }, lite: setLite,
                          stats: function () { return { anims: anims.length, lite: lite, paused: paused }; } };
  if (document.body) init(); else document.addEventListener('DOMContentLoaded', init);
})();
