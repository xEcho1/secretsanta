// "Use a previous wishlist" picker
document.querySelectorAll('select.wish-autofill').forEach(function (sel) {
  var form = sel.closest('form');
  var data = JSON.parse(form.querySelector('script.wish-data').textContent);
  var area = form.querySelector('textarea.wishlist');
  sel.addEventListener('change', function () {
    if (sel.value === '') return;
    area.value = data[+sel.value].text;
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
