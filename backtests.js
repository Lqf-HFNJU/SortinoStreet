'use strict';
(() => {
  const { models, dates, baselines } = backtest;
  const range = $('#history-slider'),
    n = dates.length;
  const intervals = { 20: '20 min', 60: '1 hour', 120: '2 hours', 390: 'Daily' };
  const refColors = ['#925f35', '#666d81'];
  const runColors = ['#308a86', '#bf6633', '#7464c7', '#c14d65', '#6197c9'];
  let interval = '20',
    day = n,
    cards = [];
  const date = (i) => (i ? fmtDate(dates[i - 1], true) : 'Starting cash');
  function dataFor(m) {
    const rows = m.intervals[interval];
    const paths = rows.map((row) => [0, ...row.values]);
    const mean = paths[0].map((_, i) => average(paths.map((a) => a[i])));
    return { m, rows, paths, mean };
  }
  function graph(data, large = false, withRefs = false) {
    const { paths, mean } = data;
    const series = paths.concat([mean]);
    if (withRefs) baselines.forEach((s) => series.push([0, ...s.values]));
    const flat = series.flat(),
      high = Math.max(0.1, ...flat),
      low = Math.min(-0.1, ...flat);
    const w = large ? 760 : 344,
      h = large ? 232 : 116;
    const y = (v) => +(6 + ((h - 12) * (high - v)) / (high - low)).toFixed(2);
    const grid = [y(high), y(0), y(low)]
      .map((v) => '<path d="M0 ' + v + 'H' + w + '" stroke="#d9dcd6" stroke-dasharray="3 4"/>')
      .join('');
    const colorOf = (i) =>
      i === paths.length ? '#1a231f' : i < paths.length ? runColors[i] : refColors[i - paths.length - 1];
    const lines = series.map((s, i) => {
      const main = i === paths.length,
        ref = i > paths.length;
      const points = s.map((v, t) => ((t / n) * w).toFixed(1) + ',' + y(v)).join(' ');
      const color = colorOf(i);
      const opacity = large ? 1 : main ? 1 : 0.69;
      return (
        '<polyline data-line="' +
        i +
        '" vector-effect="non-scaling-stroke" stroke="' +
        color +
        '" stroke-width="' +
        (main ? 2.35 : large ? 1.55 : 1.15) +
        '" points="' +
        points +
        '" opacity="' +
        opacity +
        '" ' +
        (ref ? 'stroke-dasharray="5 3"' : '') +
        '/>'
      );
    });
    const tags = series
      .map((s, i) => '<circle r="' + (i === paths.length ? 3.7 : 2.5) + '" fill="' + colorOf(i) + '"/>')
      .join('');
    const markup =
      '<svg aria-hidden="true" class="spark" viewBox="0 0 ' +
      w +
      ' ' +
      h +
      '" preserveAspectRatio="none" fill="none" stroke-linejoin="round">' +
      grid +
      lines.join('') +
      '<rect class="future" fill="#fffefa" fill-opacity=".77" height="' +
      h +
      '"/><line class="bt-cursor" y1="0" y2="' +
      h +
      '" stroke="#959995" stroke-dasharray="2 3"/>' +
      tags +
      '</svg>';
    function update(el, t) {
      const x = (w * t) / n;
      const shade = el.querySelector('.future'),
        cursor = el.querySelector('.bt-cursor');
      shade.setAttribute('x', x);
      shade.setAttribute('width', w - x);
      cursor.setAttribute('x1', x);
      cursor.setAttribute('x2', x);
      el.querySelectorAll('circle').forEach((dot, i) => {
        dot.setAttribute('cx', x);
        dot.setAttribute('cy', y(series[i][t]));
      });
    }
    if (!large) return { markup, update };
    const ticks = [1, 32, 64, 96, n]
      .map((t) => '<span style="left:' + (t / n) * 100 + '%">' + fmtDate(dates[t - 1]) + '</span>')
      .join('');
    const guide = [high, 0, low]
      .filter((v) => v === 0 || Math.abs(v) / (high - low) > 0.13)
      .map((v) => '<span style="top:' + (y(v) / h) * 100 + '%">' + money(equity(v), 0) + '</span>')
      .join('');
    return { markup, update, ticks, guide };
  }
  function values(el, v, dp = 0) {
    el.textContent = money(equity(v), dp);
    const other = el.nextElementSibling;
    other.textContent = pct(v);
    other.className = tone(v);
  }
  function card(data) {
    const { m, paths, mean } = data,
      chart = graph(data);
    const el = document.createElement('button');
    el.className = 'panel multiple';
    el.setAttribute('aria-label', 'Compare runs for ' + m.name);
    el.innerHTML =
      '<span class="model-tag">' +
      logo(m.name) +
      m.name +
      icon('expand') +
      '</span>' +
      '<span class="mean-line"><strong></strong><span></span></span>' +
      chart.markup +
      '<span class="run-bars">' +
      paths
        .map(
          (_, i) =>
            '<span class="run-bar"><span>R' +
            (i + 1) +
            '</span><i><b></b></i><span class="run-val"></span><span></span></span>',
        )
        .join('') +
      '</span>';
    const net = el.querySelector('strong'),
      bars = [...el.querySelectorAll('.run-bar')];
    el.onclick = () => openModel(data);
    $('#multiples').append(el);
    const peak = Math.max(...paths.flat().map(Math.abs), 0.001);
    return (t) => {
      chart.update(el, t);
      values(net, mean[t]);
      bars.forEach((row, i) => {
        const val = paths[i][t],
          bar = row.querySelector('b');
        values(row.querySelector('.run-val'), val);
        bar.className = tone(val);
        bar.style.width = (Math.abs(val) / peak) * 50 + '%';
        bar.style.left = 50 + (Math.min(0, val) / peak) * 50 + '%';
      });
    };
  }
  function focusPath(index) {
    $$('#runs polyline').forEach((p) => {
      p.style.opacity = index === -1 || Number(p.dataset.line) === index ? '1' : '.13';
    });
  }
  function openModel(data) {
    const { m, paths, rows, mean } = data,
      el = $('#runs');
    const metric = (v) => (v == null ? '—' : v.toFixed(2));
    const rowHTML = rows
      .map(
        (row, i) =>
          '<tr><th><i style="--ink:' +
          runColors[i] +
          '"></i>R' +
          row.run +
          '</th>' +
          '<td></td><td></td><td>' +
          metric(row.sortino) +
          '</td><td>' +
          metric(row.sharpe) +
          '</td><td>' +
          row.mdd.toFixed(2) +
          '%</td><td>' +
          row.orders +
          '</td></tr>',
      )
      .join('');
    el.innerHTML =
      '<div class="kicker">' +
      intervals[interval] +
      ' decisions · ' +
      rows.length +
      ' runs</div>' +
      '<h2>' +
      logo(m.name) +
      m.name +
      '</h2><div class="bt-top"><div class="mean-line"><strong></strong><span></span></div><label><input type="checkbox" id="compare"> SPY &amp; QQQ</label></div>' +
      '<div class="bt-figure"><div id="detail-axis"></div><div id="detail-plot"></div><div id="detail-ticks"></div></div><div class="history-rail"><output id="detail-date" for="detail-time" class="when"></output><input id="detail-time" type="range" aria-label="Model session" min="0" max="' +
      n +
      '" value="' +
      day +
      '"></div>' +
      '<div class="ref-row"><span><i></i>Mean equity</span><span class="ref-val" hidden></span></div>' +
      '<div class="table-flow"><table><thead><tr><th>Run</th><th>Equity</th><th>Return</th><th>Sortino</th><th>Sharpe</th><th>Max DD</th><th>Orders</th></tr></thead><tbody>' +
      rowHTML +
      '</tbody></table></div>' +
      '<p class="caption">Equity and return follow the selected date. Ratios, maximum drawdown and filled orders cover all 127 sessions. ' +
      (rows.some((r) => r.sortino == null)
        ? 'A dash indicates an undefined ratio for an all-cash run.'
        : '') +
      '</p>';
    const slider = $('#detail-time'),
      plot = $('#detail-plot'),
      rowsUI = $$('#runs tbody tr');
    let chart;
    function setDay(t) {
      chart.update(plot, t);
      slider.value = t;
      slider.setAttribute('aria-valuetext', date(t));
      rangeFill(slider);
      $('#detail-date').textContent = date(t);
      values($('#runs strong'), mean[t], 2);
      rowsUI.forEach((row, i) => values(row.cells[1], paths[i][t], 2));
      $('.ref-val').innerHTML = baselines
        .map(
          (b, i) =>
            '<span style="color:' +
            refColors[i] +
            '">' +
            b.name +
            ' ' +
            pct(t ? b.values[t - 1] : 0) +
            '</span>',
        )
        .join('');
    }
    function draw() {
      const show = $('#compare').checked;
      chart = graph(data, true, show);
      plot.innerHTML = chart.markup;
      $('#detail-axis').innerHTML = chart.guide;
      $('#detail-ticks').innerHTML = chart.ticks;
      $('.ref-val').hidden = !show;
      setDay(+slider.value);
    }
    $('#compare').onchange = draw;
    slider.oninput = () => setDay(+slider.value);
    plot.onpointermove = plot.onpointerdown = (e) => {
      if (e.pointerType !== 'mouse' && !e.buttons) return;
      const r = plot.getBoundingClientRect();
      setDay(clamp(Math.round(((e.clientX - r.left) * n) / r.width), 0, n));
    };
    rowsUI.forEach((row, i) => {
      row.onpointerenter = () => focusPath(i);
      row.onpointerleave = () => focusPath(-1);
    });
    draw();
    showDialog($('#detail'));
  }
  function moveDay() {
    day = Number(range.value);
    rangeFill(range);
    $('#history-date').textContent = date(day);
    range.setAttribute('aria-valuetext', date(day));
    $('#history-day').textContent = day + ' / ' + n;
    cards.forEach((update) => update(day));
  }
  function build() {
    $('#multiples').replaceChildren();
    const ordered = models.map(dataFor).sort((a, b) => b.mean[n] - a.mean[n]);
    cards = ordered.map(card);
    moveDay();
  }
  buttons('#intervals', ({ min }) => {
    interval = min;
    build();
  });
  range.oninput = moveDay;
  build();
})();
