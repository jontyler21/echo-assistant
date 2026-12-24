/* Voice-state overlay for the Echo Show dashboards (dashboard.html, claude-dashboard.html).
 * Shows what the always-on listener (echo-listener) is doing: wake, listening, thinking,
 * speaking, error. Idle shows only a small dot in the bottom-right corner: green while the
 * wake word is being listened for, grey when the listener or the bridge is not reachable.
 * State comes from the Claude bridge (GET /api/voice_state, long poll) through nginx on 8443.
 * Animations use transform and opacity only (the Echo's GPU is weak).
 * Tap to talk: a page that loads this file with data-tap="1" gets a "Talk" button in
 * the bottom-right corner, shown while the listener reads taps (voice_state "tap": true). A tap
 * POSTs /api/voice_tap to the bridge (nginx 8443 allowlist: host + Echo only) and the listener
 * starts the wake-word flow without the wake word. A tap on the overlay while it shows a reply or
 * an error also sends one (it is served when the reply ends). Listener kill switch: ECHO_TAP=off.
 * Edge mode, the default on every page: no full-screen
 * takeover. A glow along the screen edge shows the state (listening: slow teal breathing, thinking: slower
 * violet pulse, speaking: soft amber pulse, error: one red flash, idle: nothing) and a slim caption pill
 * (18 px, two lines at most) shows the heard words, the follow-up hint or the reply; it stays 4 s after the
 * reply ends. Everything is pointer-events:none (touches reach the page), fixed (no layout shift), and
 * animates opacity only. Softer at night (21:00-07:00). data-overlay="full" on the script tag restores the
 * full-screen overlay; data-caption="bottom" puts the caption above the bottom edge instead of the top.
 */
(function () {
  'use strict';
  if (window.__voiceOverlay) return;
  window.__voiceOverlay = true;
  var ME = document.currentScript;
  var TAP_ON = window.VOICE_OVERLAY_TAP != null ? !!window.VOICE_OVERLAY_TAP
    : !!(ME && ME.getAttribute('data-tap') === '1');
  var TAP_GAP = 1500;           // ms; one tap per this long (the bridge also drops double taps)
  var FULL = (window.VOICE_OVERLAY_MODE || (ME && ME.getAttribute('data-overlay')) || 'edge') === 'full';
  var CAP_BOTTOM = (window.VOICE_OVERLAY_CAPTION || (ME && ME.getAttribute('data-caption'))) === 'bottom';
  var CAP_HOLD = { speaking: 4000, error: 1500 };   // ms the caption stays after the listener goes idle

  var BRIDGE = window.VOICE_OVERLAY_BRIDGE ||
    ('https://' + (location.hostname || '192.0.2.20') + ':8443/bridge');
  var HIDE_AFTER_IDLE = 1000;   // ms the last state stays up after the listener goes idle
  var MIN_SHOW = { wake: 250, error: 2200, thinking: 600 };   // wake was 700: "Listening" now shows almost at once
  var LABELS = { wake: 'Yes?', listening: 'Listening', thinking: 'Thinking',
                 speaking: 'Speaking', error: 'Sorry' };
  var BAR_WEIGHT = [0.45, 0.7, 0.9, 1, 0.9, 0.7, 0.45];

  var css = [
    '#vo-root{position:fixed;left:0;top:0;width:100%;height:100%;z-index:2147483000;',
    ' pointer-events:none;opacity:0;transition:opacity .55s ease;text-align:center;',
    ' font-family:Roboto,system-ui,-apple-system,Arial,sans-serif;--vo:#D97757;--vo-hi:#F2A27F}',
    '#vo-root.vo-on{opacity:1;pointer-events:auto;transition-duration:.3s}',
    '#vo-root.vo-error{--vo:#E5534B;--vo-hi:#FF8A80}',
    '#vo-root .vo-scrim{position:absolute;left:0;top:0;width:100%;height:100%;background:rgba(18,12,10,.74)}',
    '#vo-root .vo-glow{position:absolute;left:0;top:0;width:100%;height:100%;',
    ' box-shadow:inset 0 0 90px 26px var(--vo);opacity:.55;will-change:opacity}',
    '#vo-root .vo-stage{position:absolute;left:0;right:0;top:34px;display:flex;flex-direction:column;align-items:center}',
    '#vo-root .vo-orb{position:relative;width:190px;height:190px}',
    '#vo-root .vo-orb>div{position:absolute;left:0;top:0;width:100%;height:100%;border-radius:50%}',
    '#vo-root .vo-core{transform:scale(.62);background:radial-gradient(circle at 50% 42%,var(--vo-hi) 0%,var(--vo) 55%,rgba(217,119,87,.25) 100%);',
    ' box-shadow:0 0 40px 6px var(--vo);transition:transform .3s ease-out,opacity .3s}',
    '#vo-root .vo-ring{border:7px solid var(--vo);opacity:.9;will-change:transform;transition:opacity .4s ease,transform .4s ease}',
    '#vo-root .vo-ripple{border:6px solid var(--vo-hi);opacity:0}',
    '#vo-root .vo-arc{border:8px solid transparent;border-top-color:var(--vo-hi);border-right-color:var(--vo-hi);opacity:0;transform:scale(1.14);transition:opacity .4s ease}',
    '#vo-root .vo-bars{display:flex;align-items:center;justify-content:center;gap:9px;opacity:0;transition:opacity .4s ease}',
    '#vo-root .vo-label.vo-in{animation:vo-labelin .4s ease-out 1}',
    '@keyframes vo-labelin{0%{opacity:0;transform:translateY(6px)}100%{opacity:1;transform:translateY(0)}}',
    '#vo-root .vo-bars i{display:block;width:10px;height:84px;border-radius:5px;background:#fff;',
    ' transform:scaleY(.15);transition:transform .14s linear;will-change:transform}',
    '#vo-root .vo-label{margin-top:22px;font-size:40px;font-weight:600;color:#fff;letter-spacing:.01em;line-height:1.1}',
    '#vo-root .vo-text{margin-top:10px;max-width:820px;font-size:26px;font-weight:400;color:rgba(255,255,255,.95);',
    ' line-height:1.3;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}',
    '#vo-root .vo-hint{margin-top:6px;font-size:22px;color:var(--vo-hi);line-height:1.3}',
    '#vo-root .vo-text:empty,#vo-root .vo-hint:empty{display:none}',
    '#vo-root .vo-dots i{display:inline-block;opacity:.2;animation:vo-dot 1.2s infinite}',
    '#vo-root .vo-dots i:nth-child(2){animation-delay:.2s}#vo-root .vo-dots i:nth-child(3){animation-delay:.4s}',
    /* wake: bright flash and an expanding ring */
    '#vo-root.vo-wake .vo-ripple{animation:vo-ripple .7s ease-out 2}',
    '#vo-root.vo-wake .vo-core{transform:scale(.8)}',
    '#vo-root.vo-wake .vo-glow{animation:vo-flash .7s ease-out 1 forwards}',
    /* listening: breathing ring and level bars */
    '#vo-root.vo-listening .vo-ring{animation:vo-breathe 1.6s ease-in-out infinite}',
    '#vo-root.vo-listening .vo-core{transform:scale(.86);opacity:.45}',
    '#vo-root.vo-listening .vo-bars{opacity:1}',
    /* thinking: rotating arc */
    '#vo-root.vo-thinking .vo-arc{opacity:1;animation:vo-spin 1.1s linear infinite}',
    '#vo-root.vo-thinking .vo-ring{opacity:.35}',
    '#vo-root.vo-thinking .vo-core{transform:scale(.5);opacity:.8}',
    /* speaking: pulsing ring and glow */
    '#vo-root.vo-speaking .vo-ring{animation:vo-pulse .9s ease-in-out infinite}',
    '#vo-root.vo-speaking .vo-core{animation:vo-core .9s ease-in-out infinite}',
    '#vo-root.vo-speaking .vo-glow{animation:vo-glow .9s ease-in-out infinite}',
    '#vo-root.vo-error .vo-ring{opacity:1}',
    '@keyframes vo-ripple{0%{transform:scale(.55);opacity:1}100%{transform:scale(2.3);opacity:0}}',
    '@keyframes vo-flash{0%{opacity:1}100%{opacity:.6}}',
    '@keyframes vo-breathe{0%,100%{transform:scale(1)}50%{transform:scale(1.07)}}',
    '@keyframes vo-spin{0%{transform:scale(1.14) rotate(0deg)}100%{transform:scale(1.14) rotate(360deg)}}',
    '@keyframes vo-pulse{0%,100%{transform:scale(1);opacity:.9}50%{transform:scale(1.14);opacity:.55}}',
    '@keyframes vo-core{0%,100%{transform:scale(.62)}50%{transform:scale(.72)}}',
    '@keyframes vo-glow{0%,100%{opacity:.45}50%{opacity:.85}}',
    '@keyframes vo-dot{0%,100%{opacity:.2}50%{opacity:1}}',
    '#vo-dot{position:fixed;right:5px;bottom:5px;width:12px;height:12px;border-radius:50%;z-index:2147482999;',
    ' pointer-events:none;background:#9a9a9a;border:2px solid rgba(0,0,0,.55);opacity:.8;transition:background .5s,opacity .3s}',
    /* Idle dots blink in steps instead of fading: a smooth infinite animation makes the WebView
       draw 60 frames a second, which cost the Echo ~55 % of a core (measured 2026-11-23);
       a steps(1) blink costs ~5 %. */
    /* Static dots (echo-slim 2026-11-23): any infinite CSS animation, steps() included, keeps the
       compositor ticking every vsync. A/B on the Echo: blinking idle dot = WallPanel+renderer+
       SurfaceFlinger+HWC ~26 % of a core, paused = ~6 %. The colour alone says "alive". */
    '#vo-dot.vo-alive{background:#3FE06A;opacity:.95}',
    '#vo-dot.vo-attn{background:#D97757;border-color:rgba(255,255,255,.7);box-shadow:0 0 10px 4px rgba(217,119,87,.6);',
    ' transform:scale(1.4)}',
    '@keyframes vo-attn{0%{transform:scale(1)}50%{transform:scale(1.6)}}',
    '#vo-dot.vo-hidden{opacity:0;animation:none}',
    '@keyframes vo-dotb{0%{opacity:.95}50%{opacity:.6}}',
    /* optional pictures (VOICE_OVERLAY_ART, alpha) behind the ring; one image per state, the
       wrapper scales with the live level while listening. Hidden (display:none) unless its
       state is up, so idle costs nothing. */
    '#vo-root .vo-orb>.vo-art{left:-65px;top:-65px;width:320px;height:320px;border-radius:0;',
    ' transition:transform .14s linear}',
    /* every image stays in the layout and fades by opacity, so one state crossfades into the
       next instead of popping; its transform animation runs the whole time the overlay has any
       state class (including the fade-out), so a leaving image keeps moving while it fades */
    '#vo-root .vo-art img{position:absolute;left:0;top:0;width:100%;height:100%;opacity:0;',
    ' transition:opacity .45s ease;will-change:transform,opacity}',
    '#vo-root[class*="vo-"] .vo-a-listening{animation:vo-art-spin 30s linear infinite}',
    '#vo-root[class*="vo-"] .vo-a-thinking{animation:vo-art-spinr 5s linear infinite}',
    '#vo-root[class*="vo-"] .vo-a-speaking{animation:vo-art-pulse .9s ease-in-out infinite}',
    '#vo-root.vo-wake .vo-a-wake{animation:vo-art-burst .9s ease-out 1 forwards}',
    '#vo-root.vo-listening .vo-a-listening{opacity:.9}',
    '#vo-root.vo-thinking .vo-a-thinking{opacity:.95}',
    '#vo-root.vo-speaking .vo-a-speaking{opacity:.9}',
    '@keyframes vo-art-burst{0%{transform:scale(.35) rotate(0deg);opacity:0}25%{opacity:1}100%{transform:scale(1.2) rotate(25deg);opacity:0}}',
    '@keyframes vo-art-spin{0%{transform:rotate(0deg)}100%{transform:rotate(360deg)}}',
    '@keyframes vo-art-spinr{0%{transform:rotate(0deg)}100%{transform:rotate(-360deg)}}',
    '@keyframes vo-art-pulse{0%,100%{transform:scale(.9)}50%{transform:scale(1.06)}}',
    /* Talk button (tap to talk): static, no animation (an idle animation costs the Echo CPU) */
    '#vo-mic{position:fixed;right:24px;bottom:12px;z-index:2147482998;display:none;align-items:center;gap:8px;',
    ' min-height:56px;padding:0 22px 0 16px;border-radius:28px;border:1px solid rgba(255,255,255,.35);',
    ' background:rgba(20,20,24,.62);color:#fff;font:500 20px Roboto,system-ui,-apple-system,Arial,sans-serif;',
    ' -webkit-tap-highlight-color:transparent;cursor:pointer;transition:background .2s,transform .2s}',
    '#vo-mic.vo-mic-show{display:inline-flex}',
    '#vo-mic svg{width:26px;height:26px;display:block}',
    '#vo-mic:active,#vo-mic.vo-mic-sent{background:#D97757;border-color:#F2A27F;transform:scale(1.05)}',
    '#vo-mic.vo-mic-fail{background:#6b2b28;border-color:#E5534B}'
  ].join('\n');
  /* Edge mode: one fixed full-screen layer with a static inset glow; only its opacity animates (compositor
     only, no repaint per frame), and every animation stops when the state class goes (idle costs nothing). */
  var ecss = [
    '#vo-edge{position:fixed;left:0;top:0;width:100%;height:100%;z-index:2147483000;pointer-events:none;',
    ' opacity:0;visibility:hidden;transition:opacity .45s ease;--e:72,228,238}',
    '#vo-edge.vo-on{opacity:1;transition-duration:.3s}',
    '#vo-edge.vo-thinking{--e:155,124,246}',
    '#vo-edge.vo-speaking{--e:232,161,91}',
    '#vo-edge.vo-error{--e:229,83,75}',
    '#vo-edge .vo-e-dim{position:absolute;left:0;top:0;width:100%;height:100%}',
    '#vo-edge.vo-night .vo-e-dim{opacity:.7}',
    /* a 6 px line in the state colour with a faint dark line inside it, so the edge reads on bright pages too.
       was 3 px, a 34 px glow at .55 and opacity .45-.95; nothing was seen on wake (the teal blended
       into the blue dashboard sky and was ~0.4 mm wide on the 5.5 inch screen), so it is now wider and brighter. */
    '#vo-edge .vo-e-glow{position:absolute;left:0;top:0;right:0;bottom:0;border:6px solid rgba(var(--e),1);',
    ' box-shadow:inset 0 0 0 2px rgba(0,0,0,.3),inset 0 0 60px 18px rgba(var(--e),.8);opacity:.85;will-change:opacity}',
    '#vo-edge.vo-wake .vo-e-glow{animation:vo-e-in .5s ease-out 1 forwards}',
    '#vo-edge.vo-listening .vo-e-glow{animation:vo-e-breathe 3.2s ease-in-out infinite}',
    '#vo-edge.vo-thinking .vo-e-glow{animation:vo-e-think 2.6s ease-in-out infinite}',
    '#vo-edge.vo-speaking .vo-e-glow{animation:vo-e-speak 1.5s ease-in-out infinite}',
    '#vo-edge.vo-error .vo-e-glow{animation:vo-e-flash 1s ease-out 1 forwards}',
    '@keyframes vo-e-in{0%{opacity:.3}100%{opacity:1}}',
    '@keyframes vo-e-breathe{0%,100%{opacity:1}50%{opacity:.7}}',
    '@keyframes vo-e-think{0%,100%{opacity:.55}50%{opacity:.95}}',
    '@keyframes vo-e-speak{0%,100%{opacity:.65}50%{opacity:1}}',
    '@keyframes vo-e-flash{0%{opacity:0}15%{opacity:.95}100%{opacity:0}}',
    '#vo-cap{position:fixed;left:0;right:0;top:5px;z-index:2147483001;pointer-events:none;text-align:center;',
    ' opacity:0;visibility:hidden;transition:opacity .35s ease,visibility 0s linear .35s}',
    '#vo-cap.vo-cap-bottom{top:auto;bottom:84px}',
    '#vo-cap.vo-cap-on{opacity:1;visibility:visible;transition:opacity .25s ease,visibility 0s linear 0s}',
    '#vo-cap .vo-cap-p{display:inline-block;max-width:560px;margin:0 16px;padding:6px 16px 7px;border-radius:16px;',
    ' background:rgba(14,14,18,.84);border:1px solid rgba(255,255,255,.14);text-align:left}',
    '#vo-cap .vo-cap-t{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;',
    ' font:400 18px/1.32 Roboto,system-ui,-apple-system,Arial,sans-serif;color:rgba(255,255,255,.88)}',
    '#vo-cap.vo-night .vo-cap-t{color:rgba(255,255,255,.7)}',
    '#vo-cap.vo-night .vo-cap-p{background:rgba(8,8,10,.8)}'
  ].join('\n');
  var ART = window.VOICE_OVERLAY_ART || '';
  var ART_FILES = { wake: 'vo-wake.webp', listening: 'vo-listen.webp',
                    thinking: 'vo-think.webp', speaking: 'vo-speak.webp' };
  var ART_V = '?v=1';

  var root, label, text, hint, bars = [], dot, art = null, artScale = '', offTimer = null;
  var shown = 'idle', shownAt = 0, target = null, timer = null, hideTimer = null, jitter = null;
  var level = 0, seq = -1, dismissed = null, lastData = null;
  var mic = null, tapAt = 0, tapTimer = null;
  var cap = null, capT = null, capTimer = null;

  function night() {
    var h = new Date().getHours();
    return h >= 21 || h < 7;
  }

  function buildEdge() {
    var st = document.createElement('style');
    st.textContent = css + '\n' + ecss;   // the shared rules (dot, Talk button) plus the edge rules
    document.head.appendChild(st);
    root = document.createElement('div');
    root.id = 'vo-edge';
    root.setAttribute('aria-hidden', 'true');
    root.innerHTML = '<div class="vo-e-dim"><div class="vo-e-glow"></div></div>';
    document.body.appendChild(root);
    cap = document.createElement('div');
    cap.id = 'vo-cap';
    cap.setAttribute('role', 'status');
    cap.innerHTML = '<span class="vo-cap-p"><span class="vo-cap-t"></span></span>';
    if (CAP_BOTTOM) cap.className = 'vo-cap-bottom';
    document.body.appendChild(cap);
    capT = cap.querySelector('.vo-cap-t');
    label = document.createElement('span');   // unattached: keeps render()'s label bookkeeping harmless
    text = document.createElement('span');
    hint = document.createElement('span');
    dot = document.createElement('div');
    dot.id = 'vo-dot';
    document.body.appendChild(dot);
    if (TAP_ON) buildMic();
  }

  // What the caption says in each state: the heard words while thinking, the follow-up hint while listening,
  // the reply (the listener sends it as the hint) while speaking, the reason on an error.
  function captionFor(state, d) {
    if (!d) return '';
    if (state === 'thinking') return d.text ? '“' + d.text + '”' : (d.hint || '');
    if (state === 'error') return d.hint || LABELS.error;
    return d.hint || '';
  }

  function setCaption(s, holdMs) {
    if (!cap) return;
    if (capTimer) { clearTimeout(capTimer); capTimer = null; }
    var base = (CAP_BOTTOM ? 'vo-cap-bottom' : '') + (night() ? ' vo-night' : '');
    if (s) {
      if (capT.textContent !== s) capT.textContent = s;
      cap.className = (base + ' vo-cap-on').trim();
    } else if (holdMs) {
      capTimer = setTimeout(function () { capTimer = null; setCaption(''); }, holdMs);
    } else {
      cap.className = base.trim();
    }
  }

  function build() {
    if (!FULL) return buildEdge();
    var st = document.createElement('style');
    st.textContent = css;
    document.head.appendChild(st);
    root = document.createElement('div');
    root.id = 'vo-root';
    root.style.visibility = 'hidden';   // idle: nothing of the overlay is painted at all
    root.innerHTML = '<div class="vo-scrim"></div><div class="vo-glow"></div>' +
      '<div class="vo-stage"><div class="vo-orb"><div class="vo-ripple"></div><div class="vo-ring"></div>' +
      '<div class="vo-arc"></div><div class="vo-core"></div><div class="vo-bars">' +
      '<i></i><i></i><i></i><i></i><i></i><i></i><i></i></div></div>' +
      '<div class="vo-label"></div><div class="vo-text"></div><div class="vo-hint"></div></div>';
    document.body.appendChild(root);
    label = root.querySelector('.vo-label');
    text = root.querySelector('.vo-text');
    hint = root.querySelector('.vo-hint');
    bars = root.querySelectorAll('.vo-bars i');
    buildArt();
    dot = document.createElement('div');
    dot.id = 'vo-dot';
    document.body.appendChild(dot);
    // While shown, the overlay takes touches; a tap hides it until the next state change.
    // Over a reply or an error, the tap also asks to talk (tap to talk).
    root.addEventListener('click', function (e) {
      e.stopPropagation();
      if (TAP_ON && (shown === 'speaking' || shown === 'error') && lastData && lastData.tap) sendTap();
      dismissed = shown;
      hide();
    }, true);
    if (TAP_ON) buildMic();
  }

  function buildMic() {
    mic = document.createElement('button');
    mic.id = 'vo-mic';
    mic.type = 'button';
    mic.setAttribute('aria-label', 'Tap to talk');
    mic.innerHTML = '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" ' +
      'stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="3" width="6" height="11" rx="3"/>' +
      '<path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21M8.5 21h7"/></svg><span>Talk</span>';
    mic.addEventListener('click', function (e) {
      e.stopPropagation();
      e.preventDefault();
      sendTap();
    });
    document.body.appendChild(mic);
  }

  function micShow() {
    if (!mic) return;
    var on = !!(lastData && lastData.tap && lastData.alive);
    var c = mic.className.indexOf('vo-mic-show') >= 0;
    if (on !== c) mic.className = on ? (mic.className + ' vo-mic-show').trim() : mic.className.replace(/ ?vo-mic-show/, '');
  }

  function micFlash(cls) {
    if (!mic) return;
    mic.className = mic.className.replace(/ ?vo-mic-(sent|fail)/g, '') + ' ' + cls;
    if (tapTimer) clearTimeout(tapTimer);
    tapTimer = setTimeout(function () {
      tapTimer = null;
      mic.className = mic.className.replace(/ ?vo-mic-(sent|fail)/g, '');
    }, cls === 'vo-mic-fail' ? 2000 : 1200);
  }

  // One POST per tap; the body carries nothing the server reads. JSON so the browser preflights it.
  function sendTap() {
    var now = Date.now();
    if (now - tapAt < TAP_GAP) return;
    tapAt = now;
    micFlash('vo-mic-sent');
    var xhr = new XMLHttpRequest();
    xhr.open('POST', BRIDGE + '/api/voice_tap', true);
    xhr.setRequestHeader('Content-Type', 'application/json');
    xhr.timeout = 5000;
    xhr.onload = function () { if (xhr.status !== 200) micFlash('vo-mic-fail'); };
    xhr.onerror = xhr.ontimeout = function () { micFlash('vo-mic-fail'); };
    xhr.send('{"tap":1}');
  }

  // Art layer: an enhancement only. A file that fails to load is removed and the CSS orb
  // carries on alone; if every file fails, the layer goes away.
  function buildArt() {
    if (!ART) return;          // no pictures are supplied; set VOICE_OVERLAY_ART to a folder of your own to use them
    try {
      var orb = root.querySelector('.vo-orb');
      art = document.createElement('div');
      art.className = 'vo-art';
      for (var st in ART_FILES) {
        var im = document.createElement('img');
        im.className = 'vo-a-' + st;
        im.alt = '';
        im.decoding = 'async';
        im.onerror = function () {
          if (this.parentNode) this.parentNode.removeChild(this);
          if (art && !art.firstChild && art.parentNode) { art.parentNode.removeChild(art); art = null; }
        };
        im.src = ART + ART_FILES[st] + ART_V;
        art.appendChild(im);
      }
      orb.insertBefore(art, orb.firstChild);
    } catch (e) { art = null; }
  }

  function setArtLevel(v) {
    if (!art) return;
    var t = v > 0 ? 'scale(' + (1 + Math.min(1, v) * 0.12).toFixed(3) + ')' : '';
    if (t !== artScale) { artScale = t; art.style.transform = t; }
  }

  function setBars(v) {
    setArtLevel(v);
    for (var i = 0; i < bars.length; i++) {
      var j = (Math.random() - 0.5) * 0.12;
      var s = Math.max(0.12, Math.min(1, 0.15 + v * BAR_WEIGHT[i] * 0.85 + j));
      bars[i].style.transform = 'scaleY(' + s.toFixed(3) + ')';
    }
  }

  function render(state, d) {
    if (state !== shown) {
      shown = state;
      shownAt = Date.now();
    }
    if (offTimer) { clearTimeout(offTimer); offTimer = null; }
    root.style.visibility = 'visible';
    if (!FULL) {          // edge mode: the border glow and the caption only
      root.className = 'vo-on vo-' + state + (night() ? ' vo-night' : '');
      setCaption(captionFor(state, d));
      dot.className = dot.className.replace(/ ?vo-hidden/, '') + ' vo-hidden';
      if (hideTimer) { clearTimeout(hideTimer); hideTimer = null; }
      return;
    }
    root.className = 'vo-on vo-' + state;
    if (state !== 'listening') setArtLevel(0);
    var lab = LABELS[state] || '';
    if (state === 'thinking') lab += '<span class="vo-dots"><i>.</i><i>.</i><i>.</i></span>';
    if (label.getAttribute('data-st') !== state) {
      label.setAttribute('data-st', state);
      label.innerHTML = lab;
      label.className = 'vo-label';
      void label.offsetWidth;
      label.className = 'vo-label vo-in';
    }
    text.textContent = '';
    hint.textContent = d && d.hint ? d.hint : '';
    if (state === 'listening') {
      if (!jitter) jitter = setInterval(function () { setBars(level); }, 150);
    } else if (jitter) {
      clearInterval(jitter);
      jitter = null;
    }
    dot.className = dot.className.replace(/ ?vo-hidden/, '') + ' vo-hidden';
    if (hideTimer) { clearTimeout(hideTimer); hideTimer = null; }
  }

  function hide() {
    var was = shown;
    root.className = root.className.replace(/\bvo-on\b/, '').trim();
    shown = 'idle';
    if (!FULL) setCaption('', CAP_HOLD[was] || 0);   // a reply's caption stays a few seconds
    // After the .25s fade, drop the state class too: art images go display:none and every
    // CSS animation stops, so the hidden overlay costs the Echo nothing.
    if (offTimer) clearTimeout(offTimer);
    offTimer = setTimeout(function () {
      offTimer = null;
      if (shown === 'idle') {
        root.className = ''; root.style.visibility = 'hidden'; setArtLevel(0);
        // empty the label too: the "Thinking..." dots keep animating under visibility:hidden
        label.removeAttribute('data-st'); label.innerHTML = '';
      }
    }, 700);
    if (jitter) { clearInterval(jitter); jitter = null; }
    dot.className = dot.className.replace(/ ?vo-hidden/, '');
  }

  // Apply the newest state, honouring each shown state's minimum time on screen.
  function step() {
    timer = null;
    if (!target) return;
    var d = target, st = d.state;
    var wait = (MIN_SHOW[shown] || 0) - (Date.now() - shownAt);
    if (st !== shown && shown !== 'idle' && wait > 0) {
      timer = setTimeout(step, wait);
      return;
    }
    if (st === 'idle') {
      if (shown !== 'idle' && !hideTimer) hideTimer = setTimeout(function () { hideTimer = null; hide(); }, HIDE_AFTER_IDLE);
      return;
    }
    if (st === dismissed) return;    // tapped away; stays hidden until the state changes
    dismissed = null;
    if (st === shown) {   // same state: update text and level only
      if (FULL) hint.textContent = d.hint || '';
      else setCaption(captionFor(st, d));
      if (hideTimer) { clearTimeout(hideTimer); hideTimer = null; }
      if (root.className.indexOf('vo-on') < 0) render(st, d);
      return;
    }
    render(st, d);
  }

  function apply(d) {
    var alive = !!d.alive;
    var attn = !!(d.attention && d.attention.length);   // a Claude session is waiting on a human
    dot.className = (alive ? 'vo-alive' : '') + (attn ? ' vo-attn' : '') + (shown !== 'idle' ? ' vo-hidden' : '');
    lastData = d;
    micShow();
    if (d.state === 'listening') {
      level = +d.level || 0;
      if (shown === 'listening') setBars(level);
    }
    if (d.seq !== seq || !target) {
      seq = d.seq;
      target = d;
      if (!timer) step();
    }
  }

  function poll() {
    var xhr = new XMLHttpRequest();
    xhr.open('GET', BRIDGE + '/api/voice_state?since=' + seq + '&wait=20', true);
    xhr.timeout = 30000;
    xhr.onload = function () {
      var ok = false;
      if (xhr.status === 200) {
        try { apply(JSON.parse(xhr.responseText)); ok = true; } catch (e) {}
      }
      setTimeout(poll, ok ? 30 : 3000);
    };
    xhr.onerror = xhr.ontimeout = function () {
      if (dot) dot.className = shown !== 'idle' ? 'vo-hidden' : '';
      if (lastData) { lastData.alive = false; micShow(); }   // bridge unreachable: no Talk button
      setTimeout(poll, 3000);
    };
    xhr.send();
  }

  function start() {
    build();
    poll();
  }
  window.__voiceOverlayState = function () {
    return { shown: shown, cls: root && root.className, dot: dot && dot.className, seq: seq,
             last: lastData, label: label && label.textContent, text: text && text.textContent,
             hint: hint && hint.textContent, mic: mic && mic.className, mode: FULL ? 'full' : 'edge',
             caption: capT ? capT.textContent : '', capCls: cap ? cap.className : '' };
  };
  if (document.body) start();
  else document.addEventListener('DOMContentLoaded', start);
})();
