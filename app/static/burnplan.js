// Shows the flights burnplan put after the # and lets the owner save them. Nothing is stored until Save.
(() => {
  const form = document.querySelector('[data-burns]'), list = document.querySelector('[data-list]');
  const flights = new URLSearchParams(location.hash.slice(1)).getAll('f');
  for (const f of flights) {
    const [, tail, date, from, to, gal] = f.split('~');
    if (!gal) continue;
    const row = document.createElement('div'), box = document.createElement('div'), h = document.createElement('h3'), p = document.createElement('p');
    const input = document.createElement('input');
    row.className = 'row';
    h.textContent = `${from || '?'} → ${to || '?'}`;
    p.textContent = `${date}, ${tail}, ${gal} gallons used`;
    input.type = 'hidden'; input.name = 'f'; input.value = f;
    box.append(h, p); row.append(box, input); list.append(row);
  }
  const any = list.children.length > 0;
  form.hidden = !any;
  document.querySelector('[data-none]').hidden = any;
})();
