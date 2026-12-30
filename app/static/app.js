// Opens the logging sheets, checks VOR limits while typing, and filters Upkeep.
(() => {
  const $ = (s, el = document) => el.querySelector(s);

  function openSheet(btn) {
    const d = btn.dataset, dlg = $('#sheet-' + d.sheet);
    if (!dlg) return;
    const form = $('form', dlg);
    if (form) form.reset();
    if (form && form.dataset.action) form.action = form.dataset.action.replace('{id}', d.id);
    if (d.sheet === 'sign') {
      $('h2', dlg).textContent = d.name;
      $('[data-sub]', dlg).textContent = d.why;
      const hours = $('[name=done_hours]', dlg);
      $('[data-meter-label]', dlg).textContent = d.meter === 'hobbs' ? 'Hobbs' : 'Tach';
      hours.value = d.meter === 'hobbs' ? hours.dataset.hobbs : hours.dataset.tach;
      dlg.querySelectorAll('label[data-next]').forEach(l => {
        l.hidden = l.dataset.next !== d.next;
        $('input, select', l).required = !l.hidden;
      });
    } else if (d.sheet === 'close' || d.sheet === 'pilot') {
      $('[data-sub]', dlg).textContent = d.name;
    } else if (d.sheet === 'vor') {
      checkVor(form);
    }
    document.querySelectorAll('dialog[open]').forEach(o => o.close());
    dlg.showModal();
    // With a keyboard at hand, start in the first field. On a phone that would cover the form.
    if (form && matchMedia('(min-width:960px)').matches) $('input:not([type=hidden]), select', form).focus();
  }

  function checkVor(form) {
    const pick = $('[name=method]:checked', form), limit = +pick.dataset.limit, dual = pick.value === 'dual VOR';
    const one = $('[name=bearing_error]', form), two = $('[name=bearing_error_2]', form), text = $('[data-limit-text]', form);
    const a = parseFloat(one.value), b = parseFloat(two.value);
    two.required = dual;
    one.setCustomValidity('');
    if (isNaN(a) || (dual && isNaN(b))) {
      text.className = 's mut';
      text.textContent = dual ? `Nav 1 and Nav 2 must agree within ${limit}°` : `Limit is ${limit}° either way`;
      return;
    }
    const ok = dual ? Math.abs(a - b) <= limit : Math.abs(a) <= limit && (isNaN(b) || Math.abs(b) <= limit);
    text.className = 's ' + (ok ? 'ok' : 'overdue');
    text.textContent = ok ? 'Within limits' : `Out of limits (${limit}°). This check can't be logged as good.`;
    if (!ok) one.setCustomValidity(`Out of limits (${limit}°)`);
  }

  // A link to a folded section opens it.
  const unfold = () => {
    const el = location.hash && document.getElementById(location.hash.slice(1));
    if (el && el.tagName === 'DETAILS') { el.open = true; el.scrollIntoView(); }
  };
  addEventListener('hashchange', unfold);
  unfold();

  document.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) { if (e.target.matches('dialog')) e.target.close(); return; }
    if (b.dataset.sheet) openSheet(b);
    else if ('close' in b.dataset) b.closest('dialog').close();
    else if (b.dataset.href) { document.querySelectorAll('dialog[open]').forEach(o => o.close()); location.href = b.dataset.href; }
    else if ('print' in b.dataset) print();
    else if ('filter' in b.dataset) {
      const f = b.dataset.filter;
      document.querySelectorAll('[data-filter]').forEach(x => x.setAttribute('aria-pressed', x === b));
      document.querySelectorAll('[data-group]').forEach(g => {
        let shown = 0;
        g.querySelectorAll('[data-item]').forEach(i => { i.hidden = !!f && !i.dataset.item.split(' ').includes(f); shown += !i.hidden; });
        g.hidden = !shown;
      });
    }
  });
  // Left and right arrows turn the pages of a scan.
  document.addEventListener('keydown', e => {
    if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || e.target.closest('input, select, textarea, dialog')) return;
    const turn = e.key === 'ArrowLeft' ? $('a[rel=prev]') : e.key === 'ArrowRight' ? $('a[rel=next]') : null;
    if (turn) turn.click();
  });
  document.addEventListener('change', e => { if (e.target.matches('[data-go]')) e.target.form.requestSubmit(); });
  // Filling the last line of a list adds an empty one under it.
  document.addEventListener('input', e => {
    const set = e.target.closest('[data-rows]'), last = set && set.lastElementChild;
    if (!last || !last.contains(e.target) || !e.target.value) return;
    const next = last.cloneNode(true);
    next.querySelectorAll('input, textarea').forEach(i => { i.value = ''; });
    set.append(next);
  });
  document.addEventListener('input', e => { const f = e.target.closest('[data-vor]'); if (f) checkVor(f); });

  // One tap, one entry: the button rests while the page saves.
  document.addEventListener('submit', e => { const b = $('button:not([type=button])', e.target); if (b) setTimeout(() => { b.disabled = true; }); });
  addEventListener('pageshow', e => { if (e.persisted) location.reload(); });

  const tape = $('.tape'), now = $('.now');
  if (tape && now) tape.scrollLeft = now.offsetLeft - 165;

  const edit = location.hash === '#edit' && $('#edit');
  if (edit) { edit.open = true; edit.scrollIntoView(); }

  const toast = $('#toast');
  if (toast) {
    history.replaceState(null, '', location.pathname); // a reload shouldn't show it again
    setTimeout(() => { if (!toast.contains(document.activeElement)) toast.hidden = true; }, 10000);
  }
})();
