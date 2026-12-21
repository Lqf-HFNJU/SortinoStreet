'use strict';

// Native controls hold the data and serve as the fallback without popover support.
const choiceSync = new WeakMap();
function syncChoice(select) {
  choiceSync.get(select)?.();
}

function setupChoice(select) {
  if (!('showPopover' in HTMLElement.prototype)) return;
  const id = select.id;
  const options = [...select.options];
  const label = select.getAttribute('aria-label');
  const trigger = document.createElement('button');
  const list = document.createElement('div');
  const glyph = {
    session: 'calendar',
    'model-filter': 'models',
    'day-filter': 'calendar',
    'asset-filter': 'tag',
    'status-filter': 'sliders',
  }[id];
  const dates = id === 'session' || id === 'day-filter';
  const weekday = new Intl.DateTimeFormat('en-US', { weekday: 'short', timeZone: 'UTC' });
  function parts(option) {
    const val = option.value;
    if (dates && val !== '') {
      const iso = id === 'session' ? paper.dates[Number(val)] : val;
      return [option.text, weekday.format(new Date(iso + 'T12:00:00Z'))];
    }
    if (id === 'asset-filter' && val.startsWith('O:')) {
      const [, name, expiry, side, strike] = val.match(/^O:([A-Z]+)(\d{6})([CP])(\d+)$/) || [];
      if (name)
        return [
          name + ' $' + Number(strike) / 1000 + (side === 'C' ? ' call' : ' put'),
          fmtDate('20' + expiry.slice(0, 2) + '-' + expiry.slice(2, 4) + '-' + expiry.slice(4)),
        ];
    }
    return [option.text, ''];
  }
  const prefix = (option) => (id === 'model-filter' && option.value ? logo(option.value) : icon(glyph));
  list.id = id + '-list';
  list.className = 'choice-list';
  list.popover = 'auto';
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', label);
  trigger.type = 'button';
  trigger.id = id + '-trigger';
  trigger.className = 'choice-trigger';
  trigger.setAttribute('role', 'combobox');
  trigger.setAttribute('aria-controls', list.id);
  trigger.setAttribute('aria-haspopup', 'listbox');
  trigger.setAttribute('aria-expanded', 'false');
  trigger.innerHTML =
    '<span class="choice-prefix"></span><span class="choice-value"></span>' +
    icon('chevron', 'choice-arrow');
  let active = -1,
    query = '',
    typedAt = 0;
  const open = () => list.matches(':popover-open');
  const items = options.map((option, i) => {
    const el = document.createElement('div');
    el.id = list.id + '-' + i;
    el.setAttribute('role', 'option');
    const [text, meta] = parts(option);
    const symbol = id === 'model-filter' || i === 0 ? prefix(option) : '';
    el.innerHTML =
      symbol +
      '<span>' +
      escapeHTML(text) +
      '</span>' +
      (meta ? '<small>' + escapeHTML(meta) + '</small>' : '') +
      icon('check', 'chosen');
    el.onclick = () => choose(i);
    list.append(el);
    return el;
  });
  function sync() {
    const option = select.selectedOptions[0];
    const [text] = parts(option);
    if (trigger.dataset.value === option.value) return;
    trigger.dataset.value = option.value;
    trigger.querySelector('.choice-prefix').innerHTML = prefix(option);
    trigger.querySelector('.choice-value').textContent = text;
    trigger.setAttribute('aria-label', label + ', ' + text);
    trigger.title = option.text;
    items.forEach((item, i) => item.setAttribute('aria-selected', i === select.selectedIndex));
  }
  function choose(i) {
    list.hidePopover();
    trigger.focus({ preventScroll: true });
    if (select.selectedIndex === i) return;
    select.selectedIndex = i;
    select.dispatchEvent(new Event('change', { bubbles: true }));
  }
  function highlight(i) {
    active = clamp(i, 0, items.length - 1);
    items.forEach((item, j) => item.classList.toggle('active', j === active));
    trigger.setAttribute('aria-activedescendant', items[active].id);
    const item = items[active];
    if (item.offsetTop < list.scrollTop + 5) list.scrollTop = item.offsetTop - 5;
    if (item.offsetTop + item.offsetHeight > list.scrollTop + list.clientHeight - 5)
      list.scrollTop = item.offsetTop + item.offsetHeight - list.clientHeight + 5;
  }
  function place() {
    const r = trigger.getBoundingClientRect(),
      margin = 12,
      gap = 7;
    const viewH = window.innerHeight,
      viewW = document.documentElement.clientWidth;
    const above = r.top - 85,
      below = viewH - r.bottom - margin - gap;
    const up = below < Math.min(270, list.scrollHeight) && above > below;
    const width = Math.min(
      viewW - margin * 2,
      Math.max(r.width, id === 'model-filter' ? 236 : id === 'asset-filter' ? 222 : 196),
    );
    const x = id === 'session' ? r.right - width : r.left;
    list.style.width = width + 'px';
    list.style.left = clamp(x, margin, viewW - width - margin) + 'px';
    const row = items[0].offsetHeight;
    const maxItems = id === 'model-filter' ? 9 : 8;
    const room = Math.max(1, Math.floor(((up ? above : below) - 19) / row));
    list.style.maxHeight = Math.min(room, maxItems) * row + 19 + 'px';
    list.style.top = (up ? r.top - list.offsetHeight - gap : r.bottom + gap) + 'px';
  }
  function show() {
    list.classList.remove('by-key');
    list.showPopover();
    place();
    trigger.setAttribute('aria-expanded', 'true');
    query = '';
    highlight(select.selectedIndex);
  }
  list.addEventListener('beforetoggle', (event) => {
    if (event.newState === 'closed') {
      trigger.setAttribute('aria-expanded', 'false');
      trigger.removeAttribute('aria-activedescendant');
    }
  });
  list.onmousedown = (e) => e.preventDefault();
  list.onpointermove = () => list.classList.remove('by-key');
  trigger.popoverTargetElement = list;
  trigger.onclick = (e) => {
    e.preventDefault();
    if (open()) list.hidePopover();
    else show();
  };
  trigger.onkeydown = (e) => {
    if (e.key === 'Tab') {
      if (open()) list.hidePopover();
      return;
    }
    if (e.key === 'Escape' && open()) {
      e.preventDefault();
      e.stopPropagation();
      list.hidePopover();
      return;
    }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (['Enter', ' '].includes(e.key)) {
      e.preventDefault();
      if (open()) choose(active);
      else show();
      return;
    }
    const direction = { ArrowDown: 1, ArrowUp: -1, Home: -Infinity, End: Infinity }[e.key];
    if (direction !== undefined) {
      e.preventDefault();
      if (!open()) show();
      list.classList.add('by-key');
      highlight(active + direction);
    } else if (e.key.length === 1) {
      e.preventDefault();
      if (!open()) show();
      const now = performance.now();
      query = (now - typedAt < 750 ? query : '') + e.key.toLowerCase();
      typedAt = now;
      const i = options.findIndex((o) => parts(o)[0].toLowerCase().startsWith(query));
      if (i >= 0) {
        list.classList.add('by-key');
        highlight(i);
      }
    }
  };
  window.addEventListener('resize', () => {
    if (open()) place();
  });
  document.addEventListener(
    'scroll',
    (e) => {
      if (!open() || e.target === list) return;
      if (e.target === document || e.target.contains(trigger)) {
        const rect = trigger.getBoundingClientRect();
        if (rect.bottom < 60 || rect.top > window.innerHeight) list.hidePopover();
        else place();
      }
    },
    true,
  );
  select.hidden = true;
  select.after(trigger, list);
  choiceSync.set(select, sync);
  sync();
}
