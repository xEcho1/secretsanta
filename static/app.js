// "Use a previous wishlist" picker
document.querySelectorAll('select.wish-autofill').forEach(function (sel) {
  var form = sel.closest('form');
  var data = JSON.parse(form.querySelector('script.wish-data').textContent);
  var area = form.querySelector('textarea.wishlist');
  sel.addEventListener('change', function () {
    if (sel.value === '') return;
    area.value = data[+sel.value].text;
    area.dispatchEvent(new Event('input', { bubbles: true }));
  });
});

// Toast messages: close button; success/info fade out by themselves, errors stay until closed
document.querySelectorAll('.toast').forEach(function (t) {
  var close = function () {
    t.classList.add('hide');
    setTimeout(function () { t.remove(); }, 300);
  };
  t.querySelector('.toast-close').addEventListener('click', close);
  if (!t.classList.contains('flash-error')) setTimeout(close, 6000);
});

// Wishlist autosave: saves after a short pause (no typing/scrolling), on leaving the field and when leaving the page
document.querySelectorAll('form.autosave').forEach(function (form) {
  var area = form.querySelector('textarea');
  var state = form.closest('section').querySelector('.save-state');
  var IDLE_MS = 2000, RETRY_MS = 8000;
  var saved = area.value, timer = null, inflight = false;

  var show = function (s) { state.dataset.state = s; state.textContent = state.dataset[s]; };
  var dirty = function () { return area.value !== saved; };
  var payload = function () { var fd = new FormData(form); fd.append('autosave', '1'); return fd; };

  var save = function () {
    clearTimeout(timer);
    if (!dirty()) { show('saved'); return; }
    if (inflight) { schedule(); return; }
    inflight = true; show('saving');
    var value = area.value;
    fetch(form.action, { method: 'POST', body: payload(), credentials: 'same-origin' })
      .then(function (r) { if (!r.ok) throw new Error(r.status); })
      .then(function () { saved = value; show(dirty() ? 'dirty' : 'saved'); if (dirty()) schedule(); })
      .catch(function () { show('error'); timer = setTimeout(save, RETRY_MS); })
      .finally(function () { inflight = false; });
  };
  var schedule = function () { clearTimeout(timer); timer = setTimeout(save, IDLE_MS); };
  // any activity postpones the save while there are unsaved changes
  var activity = function () { if (dirty() && state.dataset.state !== 'error') schedule(); };

  area.addEventListener('input', function () { show(dirty() ? 'dirty' : 'saved'); schedule(); });
  area.addEventListener('blur', save);
  ['keydown', 'pointerdown'].forEach(function (ev) { form.addEventListener(ev, activity); });
  window.addEventListener('scroll', activity, { passive: true });
  form.addEventListener('submit', function (e) { e.preventDefault(); save(); });

  // leaving the page / switching tabs: send whatever is unsaved in the background
  var flush = function () {
    if (!dirty()) return;
    if (navigator.sendBeacon && navigator.sendBeacon(form.action, payload())) { saved = area.value; show('saved'); }
  };
  window.addEventListener('pagehide', flush);
  document.addEventListener('visibilitychange', function () { if (document.visibilityState === 'hidden') flush(); });
});

// Anonymous chat: send without reloading and poll for new messages
document.querySelectorAll('section[data-poll]').forEach(function (sec) {
  var POLL_MS = 5000;
  var boxes = {};
  sec.querySelectorAll('.chat[data-kind]').forEach(function (c) { boxes[c.dataset.kind] = c; });
  var last = {};  // kind -> rendered message ids joined, to skip needless redraws

  var render = function (kind, msgs) {
    var box = boxes[kind];
    if (!box) return;
    var sig = msgs.map(function (m) { return m.id; }).join(',');
    if (last[kind] === sig) return;
    var atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    box.innerHTML = '';
    if (!msgs.length) {
      var p = document.createElement('p'); p.className = 'muted small'; p.textContent = sec.dataset.empty; box.appendChild(p);
    }
    msgs.forEach(function (m) {
      var d = document.createElement('div');
      d.className = 'msg' + (m.mine ? ' mine' : '');
      d.innerHTML = m.html;  // escaped + linkified on the server
      var t = document.createElement('span'); t.textContent = m.time; d.appendChild(t);
      box.appendChild(d);
    });
    if (atBottom || last[kind] === undefined || (msgs.length && msgs[msgs.length - 1].mine)) box.scrollTop = box.scrollHeight;
    last[kind] = sig;
  };
  var poll = function () {
    return fetch(sec.dataset.poll, { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) { if (data) Object.keys(data).forEach(function (k) { render(k, data[k]); }); })
      .catch(function () {});
  };

  Object.keys(boxes).forEach(function (k) { boxes[k].scrollTop = boxes[k].scrollHeight; });
  poll();
  setInterval(function () { if (document.visibilityState === 'visible') poll(); }, POLL_MS);
  document.addEventListener('visibilitychange', function () { if (document.visibilityState === 'visible') poll(); });

  sec.querySelectorAll('form.chat-form').forEach(function (form) {
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var input = form.querySelector('input[name="body"]');
      var btn = form.querySelector('button');
      if (!input.value.trim()) return;
      var fd = new FormData(form); fd.append('ajax', '1');
      btn.disabled = true;
      fetch(form.action, { method: 'POST', body: fd, credentials: 'same-origin' })
        .then(function (r) { if (!r.ok) throw new Error(r.status); input.value = ''; return poll(); })
        .catch(function () { alert(sec.dataset.error); })
        .finally(function () { btn.disabled = false; input.focus(); });
    });
  });
});

// Keep the scroll position when a form posts and the server redirects back to the same page
(function () {
  var KEY = 'wichtel-scroll';
  document.addEventListener('submit', function (e) {
    if (e.defaultPrevented) return;  // cancelled (confirm dialog, autosave, ajax chat)
    try { sessionStorage.setItem(KEY, JSON.stringify({ path: location.pathname, y: window.scrollY, t: Date.now() })); } catch (_) {}
  });
  var saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(KEY) || 'null'); sessionStorage.removeItem(KEY); } catch (_) {}
  if (saved && saved.path === location.pathname && Date.now() - saved.t < 15000) {
    var restore = function () { window.scrollTo(0, saved.y); };
    restore();
    window.addEventListener('load', restore);
    setTimeout(restore, 50);  // after the browser's own #anchor jump
  }
})();

// Copy buttons: data-copy="..." or the input next to the button
document.querySelectorAll('.copy').forEach(function (btn) {
  btn.addEventListener('click', function () {
    var input = btn.parentElement.querySelector('input');
    var text = btn.dataset.copy || (input && input.value) || '';
    var done = function () { var t = btn.textContent; btn.textContent = '✓'; setTimeout(function () { btn.textContent = t; }, 1200); };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done);
    } else {
      window.prompt('', text);
    }
  });
});
