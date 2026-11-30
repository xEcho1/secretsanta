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
