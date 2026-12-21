'use strict';
(() => {
  const { series, dates, minutes } = paper;
  const count = minutes.length,
    last = count * dates.length - 1;
  const colors = [
    '#087e65',
    '#8154be',
    '#3871ce',
    '#bd681b',
    '#4998a6',
    '#444855',
    '#ac769d',
    '#d44849',
    '#bb542e',
    '#778494',
    '#919289',
  ];
  const entries = orders.map((row, id) => {
    const day = dates.indexOf(row.time.slice(0, 10)),
      minute = row.time.slice(11, 16);
    const tick =
      day * count + clamp(Number(minute.slice(0, 2)) * 60 + Number(minute.slice(3)) - 570, 0, count - 1);
    return { ...row, id, day, tick, afterClose: row.time.slice(11) > '16:00:00' };
  });
  const plot = $('#chart'),
    canvas = $('#chart canvas'),
    surface = document.createElement('canvas');
  const slider = $('#paper-slider'),
    session = $('#session'),
    hint = $('#hover-note');
  let start = 0,
    end = last,
    tick = last,
    model = -1,
    usd = false,
    showRefs = true,
    preview = -1,
    highlighted = -1;
  let box,
    replay = null,
    speed = 1,
    drag = null;
  let modelOrders = [],
    noteId;
  const noteType = { order: 'Order rationale', summary: 'Model comment', parent: 'Related order note' };
  const noteText = (o) =>
    o.reason ? '“' + o.reason + '”' : 'No reliable explanation was recorded for this order.';
  const briefSymbol = (symbol) =>
    symbol.replace(
      /^O:([A-Z]+)(\d{6})([CP])(\d+)$/,
      (_, ticker, date, side, price) => ticker + ' ' + side + ' $' + +price / 1000,
    );
  let labels = [];
  const dayAt = (t) => Math.floor(t / count);
  const stamp = (t) => fmtDate(dates[dayAt(t)]) + ' · ' + minutes[t % count] + ' ET';
  const format = (n) => (usd ? money(equity(n)) : pct(n));
  const xAt = (t) => box.left + ((t - start) / (end - start)) * box.width;
  const yAt = (v) => box.top + ((box.high - v) / (box.high - box.low)) * box.height;
  const isVisible = (i) => (i < 8 ? model < 0 || model === i : showRefs || i === 10);
  function selectorEntries(select, data, values = data) {
    data.forEach((name, i) => select.add(new Option(name, values[i])));
  }
  selectorEntries(
    session,
    dates.map((d) => fmtDate(d)),
    dates.map((d, i) => i),
  );
  function createLegend() {
    for (const [i, s] of series.entries()) {
      const el = document.createElement(i < 8 ? 'button' : 'div');
      el.className = 'legend-row';
      el.innerHTML =
        '<span class="key" style="--ink:' +
        colors[i] +
        '"></span>' +
        logo(s.name) +
        '<span>' +
        s.name +
        '</span><span class="reading"></span>';
      if (i < 8) {
        el.title = 'Select ' + s.name + ' to see its orders';
        el.onclick = () => {
          model = model === i ? -1 : i;
          preview = -1;
          highlighted = -1;
          refresh();
          if (!theater.open && matchMedia('(max-width:940px)').matches) $('#paper').scrollIntoView();
        };
        el.addEventListener('pointerenter', (e) => {
          if (e.pointerType === 'mouse' && model < 0) {
            preview = i;
            background();
            render(tick);
          }
        });
        el.addEventListener('pointerleave', () => {
          if (preview === i) {
            preview = -1;
            background();
            render(tick);
          }
        });
      }
      $(i < 8 ? '#agents' : '#baselines').append(el);
    }
    labels = $$('.legend-row .reading');
  }
  function activeSeries() {
    return series.map((s, i) => i).filter(isVisible);
  }
  function scale() {
    let min = 0,
      max = 0;
    for (const i of activeSeries()) {
      const vals = series[i].values;
      for (let t = start; t <= end; t++) {
        min = Math.min(min, vals[t]);
        max = Math.max(max, vals[t]);
      }
    }
    const h = plot.clientHeight,
      w = plot.clientWidth;
    const spacing = Math.max(0.005, (max - min) / (h > 330 ? 6 : 5));
    const basis = 10 ** Math.floor(Math.log10(spacing));
    const step = [1, 1.5, 2, 2.5, 4, 5, 7.5, 10].map((s) => s * basis).find((s) => s >= spacing);
    const low = Math.floor(min / step) * step,
      high = Math.max(step, Math.ceil(max / step) * step);
    const pad = usd ? 78 : step < 0.1 ? 66 : step < 0.5 ? 56 : 46;
    box = {
      w,
      h,
      low,
      high,
      step,
      top: 14,
      left: pad,
      width: w - pad - 13,
      height: h - 49,
      ratio: Math.min(window.devicePixelRatio || 1, 3),
    };
    for (const elem of [canvas, surface]) {
      elem.width = Math.round(w * box.ratio);
      elem.height = Math.round(h * box.ratio);
      elem.getContext('2d').setTransform(box.ratio, 0, 0, box.ratio, 0, 0);
    }
  }
  function line(ctx, x, y, x2, y2, color, dashes = [], width = 1) {
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.setLineDash(dashes);
    ctx.beginPath();
    ctx.moveTo(x, y);
    ctx.lineTo(x2, y2);
    ctx.stroke();
  }
  function background() {
    const { low, high, step, left, top, height, width, w, h } = box;
    const ctx = surface.getContext('2d');
    ctx.clearRect(0, 0, w, h);
    ctx.font = '11.5px Mono, monospace';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = '#676b68';
    for (let k = 0; k <= Math.round((high - low) / step); k++) {
      const val = low + k * step,
        y = yAt(val);
      const n = Math.abs(val) < 1e-8 ? 0 : val;
      const label = usd ? money(equity(n), 0) : parseFloat(n.toFixed(4)) + '%';
      ctx.fillText(label, left - 10, y);
      line(ctx, left, y, left + width, y, '#e5e6e2', [3, 4]);
    }
    const all = start === 0 && end === last,
      maxTicks = Math.max(3, Math.floor(width / 72));
    const days =
      width > 1020
        ? dates.map((d, i) => i)
        : width > 590
          ? [0, 2, 4, 6, 8, 10, 12, 14]
          : width > 380
            ? [0, 3, 6, 9, 12, 14]
            : width > 226
              ? [0, 5, 10, 14]
              : [0, 7, 14];
    const hours =
      maxTicks >= 7 ? [0, 60, 120, 180, 240, 300, 390] : width > 210 ? [0, 130, 260, 390] : [0, 195, 390];
    const ticks = all ? days.map((d) => (d === 14 ? last : d * count)) : hours.map((m) => m + start);
    ticks.forEach((t, i) => {
      const x = xAt(t);
      line(ctx, x, top, x, height + top, '#edeee9', [2, 4]);
      ctx.textAlign = i === 0 ? 'left' : i === ticks.length - 1 ? 'right' : 'center';
      const label = all ? fmtDate(dates[dayAt(t)]) : minutes[t % count];
      ctx.fillText(label, i === ticks.length - 1 ? left + width : x, h - 12);
    });
    ctx.lineJoin = 'round';
    for (const i of activeSeries()
      .reverse()
      .sort((a, b) => (a === preview) - (b === preview))) {
      const values = series[i].values;
      ctx.globalAlpha = preview >= 0 && i !== preview ? 0.15 : 1;
      ctx.lineWidth = i === preview ? 2.5 : i < 8 ? 1.65 : i === 10 ? 1.1 : 1.6;
      ctx.strokeStyle = colors[i];
      ctx.setLineDash(i === 10 ? [2, 4] : i >= 8 ? [6, 4] : []);
      ctx.beginPath();
      for (let t = start; t <= end; t++) {
        if (t === start) ctx.moveTo(xAt(t), yAt(values[t]));
        else ctx.lineTo(xAt(t), yAt(values[t]));
      }
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }
  function render(t) {
    const ctx = canvas.getContext('2d');
    const { left, width, h, w, top, height } = box;
    ctx.clearRect(0, 0, w, h);
    ctx.drawImage(surface, 0, 0, w, h);
    const x = xAt(t);
    if (t !== end) {
      ctx.fillStyle = 'rgba(255,255,253,.73)';
      ctx.fillRect(x, top - 4, width + left - x + 6, height + 8);
      line(ctx, x, top - 5, x, top + height + 5, '#747671', [3, 3]);
    }
    for (const i of activeSeries().reverse()) {
      const s = series[i];
      if (i === 10 || (preview >= 0 && preview !== i)) continue;
      ctx.beginPath();
      ctx.arc(x, yAt(s.values[t]), i === model || i === preview ? 4 : 3.3, 0, Math.PI * 2);
      ctx.fillStyle = colors[i];
      ctx.fill();
      ctx.lineWidth = 1.1;
      ctx.strokeStyle = '#fff';
      ctx.setLineDash([]);
      ctx.stroke();
    }
    for (const [i, label] of labels.entries()) {
      const val = series[i].values[t];
      label.textContent = format(val);
      label.className = 'reading ' + tone(val);
    }
    $('#paper-time').textContent = stamp(t);
    slider.value = t;
    slider.setAttribute('aria-valuetext', stamp(t));
    rangeFill(slider);
  }
  function orderMarkers() {
    $('#markers').replaceChildren();
    hint.hidden = true;
    if (model < 0) return;
    const groups = [];
    for (const order of modelOrders) {
      const lastGroup = groups.at(-1);
      if (lastGroup && xAt(order.tick) - xAt(lastGroup[0].tick) < 20) lastGroup.push(order);
      else groups.push([order]);
    }
    groups.forEach((group) => {
      const chosen = group[0];
      const b = document.createElement('button');
      const x = xAt(chosen.tick),
        y = yAt(series[model].values[chosen.tick]);
      const mixed = group.some((o) => o.side !== chosen.side);
      b.className = 'marker ' + (mixed ? 'neutral' : chosen.side === 'buy' ? 'gain' : 'loss');
      b.dataset.ids = group.map((o) => o.id).join(',');
      b.style.left = x + 'px';
      b.style.top = clamp(y, 12, box.h - 35) + 'px';
      b.textContent = group.length > 1 ? group.length : chosen.side[0].toUpperCase();
      const txt =
        group.length > 1
          ? group.length + ' orders nearby · Click to step through'
          : fmtDate(chosen.time) +
            ' · ' +
            chosen.time.slice(11) +
            ' ET · ' +
            chosen.side.toUpperCase() +
            ' ' +
            chosen.symbol +
            (chosen.timeKind === 'fill' ? ' (first fill)' : '');
      b.setAttribute('aria-label', 'View ' + txt);
      b.onfocus = b.onpointerenter = () => {
        hint.textContent = txt;
        hint.hidden = false;
        hint.style.left = clamp(x - hint.offsetWidth / 2, 0, box.w - hint.offsetWidth) + 'px';
        hint.style.top = (y < 70 ? y + 19 : y - 16 - hint.offsetHeight) + 'px';
      };
      b.onblur = b.onpointerleave = () => (hint.hidden = true);
      b.onclick = () => {
        hint.hidden = true;
        selectOrder(group[(group.findIndex((o) => o.id === noteId) + 1) % group.length]);
      };
      $('#markers').append(b);
    });
  }
  function selectOrder(order) {
    highlighted = order.id;
    seek(order.tick);
  }
  function updateNote(at = tick) {
    if (!modelOrders.length) return;
    // The chart samples whole minutes. Keep the selected receipt when times coincide.
    const exact = modelOrders.find((o) => o.id === highlighted && o.tick === at);
    const current = exact || modelOrders.findLast((o) => o.tick <= at);
    const id = current?.id ?? -1;
    if (noteId === id) return;
    noteId = id;
    const index = modelOrders.indexOf(current);
    $('#note-position').textContent = index + 1 + ' / ' + modelOrders.length;
    $('#earlier').disabled = index <= 0;
    $('#later').disabled = index >= modelOrders.length - 1;
    $('#earlier').onclick = () => selectOrder(modelOrders[index - 1]);
    $('#later').onclick = () => selectOrder(modelOrders[index + 1]);
    for (const el of $$('.marker')) {
      const ids = el.dataset.ids.split(',').map(Number);
      const active = ids.includes(id);
      el.classList.toggle('selected', active);
      // Point at the exact receipt in a cluster even when several marks overlap.
      const order = active ? current : entries[ids[0]];
      el.style.left = xAt(order.tick) + 'px';
      el.style.top = clamp(yAt(series[model].values[order.tick]), 12, box.h - 35) + 'px';
    }
    const label = $('#note-label'),
      quote = $('#note-quote'),
      link = $('#note-ticket');
    link.hidden = !current;
    if (!current) {
      label.textContent = series[model].name;
      quote.textContent = 'No orders yet in this view. Use the right arrow to jump to the first one.';
      return;
    }
    const o = current;
    const kind = o.afterClose
      ? 'Submitted after close'
      : o.timeKind === 'fill'
        ? 'First fill'
        : o.linked
          ? 'Linked exit submitted'
          : 'Submitted';
    label.innerHTML =
      escapeHTML(o.model) +
      ' &nbsp; <span class="' +
      (o.side === 'buy' ? 'gain' : 'loss') +
      '">' +
      o.side.toUpperCase() +
      ' ' +
      o.qty +
      ' ' +
      escapeHTML(briefSymbol(o.symbol)) +
      '</span> · ' +
      kind +
      ' ' +
      fmtDate(o.time) +
      ', ' +
      o.time.slice(11) +
      ' ET';
    quote.textContent =
      (o.inferredLink
        ? 'Inferred match to an earlier order. '
        : o.reasonKind
          ? noteType[o.reasonKind] + ' · '
          : '') + noteText(o);
    link.onclick = () => openOrders(modelOrders, o.id);
  }
  function refresh() {
    if (!plot.clientWidth) return;
    syncChoice(session);
    slider.min = start;
    slider.max = end;
    $('#baselines').classList.toggle('muted', !showRefs);
    $('#toggle-bench').textContent = showRefs ? 'Hide ETFs' : 'Show ETFs';
    $$('#agents button').forEach((b, i) => {
      b.setAttribute('aria-pressed', i === model);
      b.classList.toggle('muted', model !== -1 && i !== model);
    });
    $('.unit-heading').textContent = usd ? 'Equity' : 'Return';
    const footer = $('#chart-footer');
    modelOrders = entries.filter(
      (o) => o.model === series[model]?.name && o.tick >= start && o.tick <= end,
    );
    noteId = undefined;
    $('#chart-note').hidden = !modelOrders.length;
    if (model < 0) {
      footer.innerHTML =
        '<span>Drag the timeline to replay. Select a model to see its orders.</span><a class="link" href="#orders">Order Blotter ' +
        icon('arrow') +
        '</a>';
      footer.querySelector('a').onclick = () => {
        stop();
        resetFilters();
      };
    } else {
      const matched = modelOrders;
      footer.innerHTML =
        '<button class="link" id="reset-focus">← All models</button><span><b class="gain">B</b> Buy &nbsp; <b class="loss">S</b> Sell &nbsp; # Orders nearby</span>';
      $('#reset-focus').onclick = () => {
        model = -1;
        highlighted = -1;
        refresh();
      };
      if (matched.length) {
        const view = document.createElement('button');
        view.className = 'link';
        view.innerHTML =
          'View ' + matched.length + (matched.length === 1 ? ' order' : ' orders') + ' ' + icon('arrow');
        view.onclick = () => openOrders(matched);
        footer.append(view);
      } else footer.insertAdjacentHTML('beforeend', '<span>No orders</span>');
    }
    scale();
    background();
    orderMarkers();
    render(tick);
    updateNote();
  }
  function stop() {
    if (replay === null) return;
    cancelAnimationFrame(replay);
    replay = null;
    $('#replay').innerHTML = icon('play');
    $('#replay').title = 'Play replay';
    $('#replay').setAttribute('aria-label', 'Play replay');
  }
  function seek(t) {
    stop();
    tick = clamp(t, start, end);
    render(tick);
    updateNote();
  }
  function zoom(day) {
    stop();
    session.value = day;
    start = day === '' ? 0 : Number(day) * count;
    end = day === '' ? last : start + count - 1;
    tick = end;
    highlighted = -1;
    refresh();
  }
  $('#replay').onclick = () => {
    if (replay !== null) {
      stop();
      return;
    }
    if (tick === end) {
      tick = start;
      highlighted = -1;
    }
    // A frame timestamp can predate the click. Use the animation clock throughout.
    let at = null,
      position = tick;
    function frame(now) {
      const rate = ((end - start > count ? 210 : 36) * speed) / 1000;
      if (at !== null) position += Math.max(0, now - at) * rate;
      at = now;
      const time = clamp(Math.floor(position), start, end);
      if (tick !== time) {
        tick = time;
        render(tick);
        updateNote();
      }
      if (tick === end) {
        stop();
        return;
      }
      replay = requestAnimationFrame(frame);
    }
    $('#replay').innerHTML = icon('pause');
    $('#replay').title = 'Pause replay';
    $('#replay').setAttribute('aria-label', 'Pause replay');
    render(tick);
    updateNote();
    replay = requestAnimationFrame(frame);
  };
  $('#speed').onclick = (e) => {
    speed = speed === 4 ? 0.5 : speed * 2;
    e.currentTarget.textContent = speed + '×';
  };
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stop();
  });
  slider.oninput = () => seek(+slider.value);
  session.onchange = () => zoom(session.value);
  buttons('#units', ({ unit }) => {
    usd = unit === 'usd';
    refresh();
  });
  $('#toggle-bench').onclick = () => {
    showRefs = !showRefs;
    refresh();
  };
  function locate(e) {
    const offset = e.clientX - canvas.getBoundingClientRect().left;
    return clamp(Math.round(start + ((offset - box.left) / box.width) * (end - start)), start, end);
  }
  canvas.onpointerdown = (e) => {
    if (!e.isPrimary || e.button !== 0) return;
    canvas.setPointerCapture(e.pointerId);
    drag = e.pointerId;
    seek(locate(e));
  };
  canvas.onpointermove = (e) => {
    if (e.pointerId === drag) seek(locate(e));
    else if (e.pointerType === 'mouse' && replay === null) {
      const t = locate(e);
      render(t);
      updateNote(t);
    }
  };
  canvas.onpointerleave = () => {
    if (replay === null) {
      render(tick);
      updateNote();
    }
  };
  canvas.onlostpointercapture = () => (drag = null);
  const theater = $('#theater'),
    container = $('.paper-box'),
    homeSlot = $('#paper .caption');
  $('#expand-plot').onclick = () => {
    theater.append(container);
    showDialog(theater);
    refresh();
  };
  theater.addEventListener('close', () => {
    if (!theater.open) {
      homeSlot.before(container);
      refresh();
    }
  });
  theater.addEventListener('click', (e) => {
    if (e.target.closest('a[href="#orders"]')) theater.close();
  });

  const filters = ['model', 'day', 'asset', 'status'].map((id) => $('#' + id + '-filter'));
  const [modelInput, dayInput, assetInput, statusInput] = filters;
  selectorEntries(
    modelInput,
    series.slice(0, 8).map((s) => s.name),
  );
  selectorEntries(
    dayInput,
    dates.map((d) => fmtDate(d)),
    dates,
  );
  const symbols = [...new Set(entries.map((o) => o.symbol))].sort();
  selectorEntries(assetInput, symbols);
  let matching = entries,
    page = 0,
    selected = 0,
    subset = null;
  const size = 6;
  function resetFilters() {
    subset = null;
    filters.forEach((el) => (el.value = ''));
    filterOrders();
  }
  function filterOrders() {
    const side = statusInput.value;
    matching = entries.filter(
      (o) =>
        (!modelInput.value || o.model === modelInput.value) &&
        (!dayInput.value || o.time.startsWith(dayInput.value)) &&
        (!assetInput.value || o.symbol === assetInput.value) &&
        (!side || (side === 'traded' ? o.fills > 0 : side === 'open' ? !o.fills : o.side === side)),
    );
    page = 0;
    selected = matching[0]?.id;
    renderOrders();
  }
  function openOrders(list, id = list[0].id) {
    stop();
    if (theater.open) theater.close();
    filters.forEach((el) => (el.value = ''));
    modelInput.value = list[0].model;
    if (list.every((o) => o.day === list[0].day)) dayInput.value = dates[list[0].day];
    subset = list;
    matching = list;
    selected = id;
    page = Math.floor(list.findIndex((o) => o.id === id) / size);
    renderOrders();
    requestAnimationFrame(() =>
      $(matchMedia('(max-width:760px)').matches ? '#ticket' : '#orders').scrollIntoView(),
    );
  }
  for (const select of filters)
    select.onchange = () => {
      subset = null;
      filterOrders();
    };
  $('#clear-orders').onclick = resetFilters;
  $('#prev').onclick = () => {
    page--;
    selected = matching[page * size].id;
    renderOrders();
  };
  $('#next').onclick = () => {
    page++;
    selected = matching[page * size].id;
    renderOrders();
  };
  function renderOrders() {
    filters.forEach(syncChoice);
    $('#clear-orders').hidden = !subset && !filters.some((el) => el.value);
    const list = $('#order-rows'),
      from = page * size,
      to = Math.min(from + size, matching.length);
    list.replaceChildren();
    for (const o of matching.slice(from, to)) {
      const row = document.createElement('button');
      row.className = 'order-row';
      row.setAttribute('aria-pressed', o.id === selected);
      row.innerHTML =
        '<span>' +
        fmtDate(o.time) +
        '<small>' +
        o.time.slice(11) +
        (o.timeKind === 'fill' ? '*' : '') +
        '</small></span><span>' +
        logo(o.model) +
        escapeHTML(o.model) +
        '</span><span class="' +
        (o.side === 'buy' ? 'gain' : 'loss') +
        '">' +
        o.side +
        '</span><span>' +
        escapeHTML(briefSymbol(o.symbol)) +
        '</span><span>' +
        o.status +
        '</span>';
      row.onclick = () => {
        selected = o.id;
        for (const b of list.children) b.setAttribute('aria-pressed', b === row);
        renderTicket(o);
        if (matchMedia('(max-width: 760px)').matches) $('#ticket').scrollIntoView({ block: 'nearest' });
      };
      list.append(row);
    }
    $('#prev').disabled = page === 0;
    $('#next').disabled = to >= matching.length;
    $('#count').textContent = matching.length
      ? from + 1 + '–' + to + ' of ' + matching.length + (subset ? ' from chart' : ' orders')
      : '0 orders';
    if (!matching.length)
      list.innerHTML = '<div class="empty">No matching orders. Try another date or symbol.</div>';
    renderTicket(entries[selected]);
  }
  function renderTicket(o) {
    const ticket = $('#ticket');
    ticket.replaceChildren();
    if (!o) {
      ticket.innerHTML = '<button class="link">Show all orders</button>';
      ticket.querySelector('button').onclick = resetFilters;
      return;
    }
    const time = (t) => fmtDate(t) + ', ' + t.slice(11) + ' ET';
    const first = o.timeKind === 'fill';
    const desc = o.linked ? 'Linked exit' : o.orderClass === 'simple' ? '' : o.orderClass.toUpperCase();
    const kind = o.type === 'exit' ? 'Exit order' : o.type.charAt(0).toUpperCase() + o.type.slice(1);
    const fields = [
      ['Submitted', first ? 'Time unavailable' : time(o.time)],
      [
        'Order type',
        kind +
          (o.limit != null ? ' @ ' + money(o.limit) : o.stop != null ? ' @ ' + money(o.stop) : '') +
          (desc ? ' · ' + desc : ''),
      ],
      [
        'Status',
        o.status[0].toUpperCase() + o.status.slice(1) + (o.fills ? ' · ' + o.filledQty + ' filled' : ''),
      ],
    ];
    if (o.symbol.startsWith('O:')) fields.unshift(['Contract', o.symbol]);
    if (o.fills) {
      fields.push(['First fill', time(o.filledAt)]);
      if (o.lastFillAt !== o.filledAt) fields.push(['Last fill', time(o.lastFillAt)]);
      fields.push([
        'Avg. fill price',
        money(o.price, Math.abs(o.price - Number(o.price.toFixed(2))) > 1e-6 ? 4 : 2),
      ]);
    }

    ticket.innerHTML =
      '<div class="model-tag">' +
      logo(o.model) +
      escapeHTML(o.model) +
      '</div>' +
      '<h3><span class="' +
      (o.side === 'buy' ? 'gain' : 'loss') +
      '">' +
      (o.side === 'buy' ? 'Buy' : 'Sell') +
      '</span> ' +
      escapeHTML(o.qty ?? money(o.notional)) +
      ' ' +
      escapeHTML(briefSymbol(o.symbol)) +
      '</h3>' +
      '<dl>' +
      fields.map(([k, v]) => '<div><dt>' + k + '</dt><dd>' + escapeHTML(v) + '</dd></div>').join('') +
      '</dl>' +
      '<h4>' +
      (noteType[o.reasonKind] || 'Order rationale') +
      '</h4><blockquote></blockquote>' +
      (o.inferredLink
        ? '<p class="note">Related order inferred from the instrument, side and quantity.</p>'
        : '') +
      (o.afterClose
        ? '<p class="note">Submitted after hours. The chart shows the 16:00 close.</p>'
        : '') +
      '<button class="link" id="locate-order">Show on chart ' +
      icon('arrow', 'up') +
      '</button>';
    ticket.querySelector('blockquote').textContent = noteText(o);
    $('#locate-order').onclick = () => {
      model = series.findIndex((s) => s.name === o.model);
      preview = -1;
      zoom(o.day);
      highlighted = o.id;
      tick = o.tick;
      refresh();
      $('#paper').scrollIntoView();
    };
  }
  [session, ...filters].forEach(setupChoice);
  createLegend();
  renderOrders();
  refresh();
  new ResizeObserver(() => refresh()).observe(plot);
  document.fonts.ready.then(refresh);
})();
