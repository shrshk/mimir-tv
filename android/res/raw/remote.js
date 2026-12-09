// The TV remote in the mimir tv web app (MainActivity runs this on each page load; it installs once).
//
// 1. Moving focus. The arrows move focus here, not in the WebView: its own moves can't enter a scroll area from
//    outside one (from the tab row, Down never reached Home's rows) and jump between rows on Right (from a show's
//    My list button up to Alerts) (2026-12-07, Sony and Fire TV). Each arrow goes to the nearest item that way and
//    scrolls it smoothly into view; with nothing focused yet, the page's first item (its autofocus, else the first
//    under the tab row).
// 2. The player. A web video's controls can't be reached with a remote, so while a video is on screen: OK plays and
//    pauses, Left goes back 15 seconds and Right forward 30 (the app's skip lengths), Up and Down show where it is.
//    Up also shows and focuses CC (the app's cc-tv button, when the title has subtitles): OK picks the next choice,
//    Down goes back to the video. Back with the bar up closes the bar, not the player (window.__mimirBack). The
//    remote's media keys come from MainActivity (window.__mimirMedia).
// 3. Loading. While a video loads, seeks or waits for more, a spinner fades in over it (after a moment, so a quick
//    load shows nothing). The WebView's grey play button is gone in MainActivity (an empty default poster).
(function () {
  if (window.__mimirRemote) return;
  window.__mimirRemote = 1;

  var DIRS = { ArrowUp: 'up', ArrowDown: 'down', ArrowLeft: 'left', ArrowRight: 'right' };
  var FOCUSABLE = 'a[href], button, input, select, textarea, [tabindex]:not([tabindex="-1"])';

  function shown(e) {
    if (e.disabled || e.closest('[inert]')) return false;
    var r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden';
  }

  // The nearest item that way: the gap along the arrow plus half the distance across it (0 when they line up). What is on
  // screen comes first: from a title's Back button, Down goes to Play, not to the cast below the screen's edge
  // (2026-12-07); the next row off screen is reached when nothing on screen is that way. Items scrolled off to the
  // side of a row don't count for Up and Down: the row's visible ones do. Left and Right stay in the same row: from
  // a row's last button, Right goes nowhere (not up to Settings).
  function nearest(from, dir) {
    var best = null, score = Infinity, w = innerWidth, h = innerHeight;
    document.querySelectorAll(FOCUSABLE).forEach(function (c) {
      if (c === document.activeElement || !shown(c)) return;
      var r = c.getBoundingClientRect(), gap, across;
      if (dir === 'down' || dir === 'up') {
        if (r.right <= 0 || r.left >= w) return;
        gap = dir === 'down' ? r.top - from.bottom : from.top - r.bottom;
        across = Math.max(0, r.left - from.right, from.left - r.right);
      } else {
        gap = dir === 'right' ? r.left - from.right : from.left - r.right;
        across = Math.max(0, r.top - from.bottom, from.top - r.bottom);
        if (across > 0) return;
      }
      if (gap < -2) return;
      var off = r.top >= h || r.bottom <= 0 ? 100000 : 0;
      var s = off + Math.max(gap, 0) + across / 2;
      if (s < score) { score = s; best = c; }
    });
    return best;
  }

  function video() {
    var v = document.querySelector('video');
    if (!v || !shown(v)) return null;
    var next = document.querySelector('[data-testid="up-next"]');  // the end's Up next: its buttons take the keys
    return next && shown(next) ? null : v;
  }

  function clock(s) {
    s = Math.max(0, Math.floor(s || 0));
    var h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, sec = s % 60;
    return (h ? h + ':' + (m < 10 ? '0' : '') : '') + m + ':' + (sec < 10 ? '0' : '') + sec;
  }

  // The video's own controls are off on the TV (the remote can't reach them, and with this bar they drew a second
  // progress line): this bar is the player's only one.
  var style = document.createElement('style');
  style.textContent = 'video::-webkit-media-controls { display: none !important; }'
    + ' [data-testid="cc-tv"] { opacity: 0; transition: opacity .3s; }'
    + ' body.mimir-bar [data-testid="cc-tv"], [data-testid="cc-tv"]:focus-within { opacity: 1; }'
    // The CC line sits near the foot; while the time bar shows, it moves up over the bar, and back down after.
    + ' [data-testid="cc-line"] { transition: transform .3s; }'
    + ' body.mimir-bar [data-testid="cc-line"] { transform: translateY(-72px); }';
  document.head.appendChild(style);

  var bar, hide;
  function show(v) {
    if (!bar) {
      bar = document.createElement('div');
      bar.style.cssText = 'position:fixed;left:48px;right:48px;bottom:36px;z-index:2147483647;pointer-events:none;'
        + 'color:#fff;font:600 22px/1.2 sans-serif;text-shadow:0 1px 3px #000;transition:opacity .3s';
      bar.innerHTML = '<div></div><div style="height:6px;margin-top:10px;border-radius:3px;background:rgba(255,255,255,.3)">'
        + '<div style="height:6px;border-radius:3px;background:#fff;width:0"></div></div>';
      document.body.appendChild(bar);
    }
    bar.firstChild.textContent = (v.paused ? '❚❚  ' : '▶  ') + clock(v.currentTime) + ' / ' + clock(v.duration);
    bar.lastChild.firstChild.style.width = (v.duration ? 100 * v.currentTime / v.duration : 0) + '%';
    bar.style.opacity = '1';
    document.body.classList.add('mimir-bar');
    clearTimeout(hide);
    // Stays while paused or while CC has focus; goes 3 seconds after it plays again, or once the player closes.
    hide = setTimeout(function fade() {
      if (video() === v && (v.paused || cc() === document.activeElement)) hide = setTimeout(fade, 1000);
      else { bar.style.opacity = '0'; document.body.classList.remove('mimir-bar'); }
    }, 3000);
  }

  // The remote's Back (MainActivity asks here first): with the time bar up it closes the bar (and leaves CC), not
  // the player; a second Back leaves the player (user, 2026-12-08). true: Back was used here.
  window.__mimirBack = function () {
    if (!bar || !document.body.classList.contains('mimir-bar')) return false;
    clearTimeout(hide);
    bar.style.opacity = '0';
    document.body.classList.remove('mimir-bar');
    var b = cc();
    if (b && b === document.activeElement) b.blur();
    return true;
  };

  // The TV's CC button (app.contract's cc-tv), while the title has subtitles.
  function cc() {
    var b = document.querySelector('[data-testid="cc-tv"] button');
    return b && !b.disabled ? b : null;
  }

  function seek(v, by) {
    var to = v.currentTime + by;
    v.currentTime = Math.max(0, v.duration ? Math.min(to, v.duration - 1) : to);
  }

  // What a key does to the video on screen; false when it is not a player key.
  function play(v, key) {
    if (key === 'Enter' || key === ' ' || key === 'MediaPlayPause') { if (v.paused) v.play(); else v.pause(); }
    else if (key === 'MediaPlay') v.play();
    else if (key === 'MediaPause') v.pause();
    else if (key === 'ArrowLeft' || key === 'MediaRewind') seek(v, -15);
    else if (key === 'ArrowRight' || key === 'MediaFastForward') seek(v, 30);
    else if (key !== 'ArrowUp' && key !== 'ArrowDown') return false;
    setTimeout(function () { show(v); }, 50);
    return true;
  }

  window.__mimirMedia = function (key) {
    var v = video();
    return v ? play(v, key) : false;
  };

  var spin, spinTimer;
  function loading(on) {
    if (!spin) {
      var css = document.createElement('style');
      css.textContent = '@keyframes mimir-spin { to { transform: rotate(360deg); } }';
      document.head.appendChild(css);
      spin = document.createElement('div');
      spin.style.cssText = 'position:fixed;left:50%;top:50%;width:64px;height:64px;margin:-32px 0 0 -32px;'
        + 'border-radius:50%;border:5px solid rgba(255,255,255,.2);border-top-color:#fff;z-index:2147483647;'
        + 'pointer-events:none;opacity:0;transition:opacity .4s;animation:mimir-spin .9s linear infinite';
      document.body.appendChild(spin);
    }
    clearTimeout(spinTimer);
    if (on) spinTimer = setTimeout(function () { if (video()) spin.style.opacity = '1'; }, 250);
    else spin.style.opacity = '0';
  }
  ['loadstart', 'waiting', 'seeking'].forEach(function (t) {
    document.addEventListener(t, function (e) { if (e.target.tagName === 'VIDEO') loading(true); }, true);
  });
  ['playing', 'pause', 'canplay', 'seeked', 'ended', 'error', 'emptied'].forEach(function (t) {
    document.addEventListener(t, function (e) {
      var v = e.target;
      if (v.tagName !== 'VIDEO') return;
      // canplay and seeked come before a paused-to-play video has frames again: those wait for playing.
      if ((t === 'canplay' || t === 'seeked') && !v.paused && v.readyState < 3) return;
      loading(false);
    }, true);
  });
  // Closing the player mid-load leaves no spinner over the page.
  setInterval(function () { if (spin && spin.style.opacity === '1' && !video()) loading(false); }, 1000);

  // The player first (before the page or the WebView moves focus): a button in focus (Close) keeps OK.
  window.addEventListener('keydown', function (e) {
    var v = video(), a = document.activeElement, b = cc();
    if (!v) return;
    if (b && a === b) {  // on CC: OK picks the next choice (the button's own), Up and Down go back to the video
      if (e.key === 'ArrowUp' || e.key === 'ArrowDown') { b.blur(); show(v); }
      else if (e.key === 'Enter' || e.key === ' ') { b.click(); setTimeout(function () { show(v); }, 50); }
      else if (!play(v, e.key)) return;
      e.preventDefault(); e.stopPropagation();
      return;
    }
    if (a && a !== v && (a.tagName === 'BUTTON' || a.tagName === 'A')) return;
    if (e.key === 'ArrowUp' && b) {
      b.focus({ preventScroll: true });
      show(v);
      e.preventDefault(); e.stopPropagation();
      return;
    }
    if (play(v, e.key)) { e.preventDefault(); e.stopPropagation(); }
  }, true);

  function first() {
    var auto = Array.prototype.filter.call(document.querySelectorAll('[autofocus]'), shown)[0];
    if (auto) return auto;
    var tabs = document.querySelector('[data-testid="tabs"]');
    var r = tabs && shown(tabs) ? tabs.getBoundingClientRect() : { top: 0, bottom: 0, left: 0, right: innerWidth };
    return nearest({ top: r.bottom, bottom: r.bottom, left: 0, right: 0 }, 'down');
  }

  // Then focus (the player's keys went first, above).
  window.addEventListener('keydown', function (e) {
    var dir = DIRS[e.key], a = document.activeElement;
    if (!dir || e.defaultPrevented) return;
    if (a && (a.tagName === 'INPUT' || a.tagName === 'TEXTAREA' || a.tagName === 'SELECT')
        && (dir === 'left' || dir === 'right')) return;
    e.preventDefault();
    var c = !a || a === document.body ? first() : nearest(a.getBoundingClientRect(), dir);
    if (!c) return;
    c.focus({ preventScroll: true });
    // Up and Down bring the item's row to the middle of the screen, Left and Right the item to the middle of its row.
    var v = dir === 'up' || dir === 'down';
    c.scrollIntoView({ behavior: 'smooth', block: v ? 'center' : 'nearest', inline: v ? 'nearest' : 'center' });
  });
})();
