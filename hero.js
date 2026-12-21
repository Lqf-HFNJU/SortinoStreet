'use strict';

// Illustrative prices for the cover only. The printed chart and pointer trail
// share candle geometry. Only the pointer trail has moving averages.
(() => {
  const hero = $('.hero');
  const pitch = 10;
  const width = 7;
  const wicks = [4, 7, 3, 2, 6, 11, 4, 7, 2, 2, 9, 5, 1, 5, 8, 4, 3];
  const averages = [
    { period: 5, color: '#ef8c16' },
    { period: 12, color: '#338edc' },
  ];
  const closes = [
    249, 239, 242, 230, 226, 228, 214, 190, 181, 187, 189, 203, 202, 205, 194, 189, 162, 154,
    161, 150, 158, 166, 163, 145, 120, 117, 123, 116, 101, 82, 76, 70, 83, 106, 115, 110, 113,
    102, 98, 86, 66, 69, 54, 33, 30, 43, 52, 56, 50, 44,
  ];

  function candle(i, x, open, close) {
    const top = Math.min(open, close);
    const height = Math.max(1, Math.abs(close - open));
    const high = top - wicks[i % wicks.length];
    const low = top + height + wicks[(i * 7 + 3) % wicks.length];
    return { x, close, top, height, high, low, rising: close < open };
  }

  function movingAverage(series, period, visit) {
    let sum = 0;
    for (let i = 0; i < series.length; i++) {
      sum += series[i].close;
      if (i >= period) sum -= series[i - period].close;
      if (i >= period - 1) visit(series[i], sum / period);
    }
  }

  const skyline = closes.slice(1).map((close, i) => candle(i, 165 + pitch * i, closes[i], close));
  const bodies = skyline.map(({ x, top, height, high, low, rising }) =>
    `<g class="${rising ? 'gain' : 'loss'}" stroke="currentColor">
      <path d="M${x} ${high}V${low}"/>
      <rect x="${x - width / 2}" width="${width}" y="${top}" height="${height}" fill="currentColor" stroke="none"/>
    </g>`,
  );
  $('#candles').innerHTML = bodies.join('');

  const canvas = hero.querySelector('.candle-trail');
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const city = new Path2D(hero.querySelector('#city path').getAttribute('d'));
  const lifetime = 1000;
  const ticks = [
    7, 8, 4, -7, -10, -15, -9, -7, -8, -3, 12, 18, 12, 14, 8, 3, 7, -1, -9, -20, -16,
    -12, -14, -5, 7, 13, 11, 8, 10, 3,
  ];
  const bars = new Map();
  let previous, head, frame, started, textBounds, sky;

  function prepare(rect) {
    const scale = clamp(window.devicePixelRatio, 1, 2);
    canvas.width = Math.round(rect.width * scale);
    canvas.height = Math.round(rect.height * scale);
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    const svg = hero.querySelector('.sky');
    const art = svg.getBoundingClientRect();
    sky = {
      left: art.left - rect.left,
      top: art.top - rect.top,
      right: art.right - rect.left,
      sx: svg.viewBox.baseVal.width / art.width,
      sy: svg.viewBox.baseVal.height / art.height,
      scale,
    };
    const range = document.createRange();
    textBounds = $$('.intro > *').map((element) => {
      range.selectNodeContents(element);
      const box = range.getBoundingClientRect();
      return {
        left: box.left - rect.left,
        right: box.right - rect.left,
        top: box.top - rect.top,
        bottom: box.bottom - rect.top,
      };
    });
  }

  function fade(value) {
    const t = clamp(value, 0, 1);
    return (1 - t) ** 2 * (1 + 2 * t);
  }

  function contrast(x, y) {
    let distance = 90;
    for (const box of textBounds) {
      distance = Math.min(distance, Math.max(box.left - x, x - box.right, box.top - y, y - box.bottom));
    }
    return 1 - 0.8 * fade((distance - 8) / 54);
  }

  function onBuilding(x, y) {
    const u = (x - sky.left) * sky.sx;
    const v = (y - sky.top) * sky.sy;
    return u > 235 && x < sky.right && v > 0 && !ctx.isPointInPath(city, u * sky.scale, v * sky.scale);
  }

  // Suppress duplicate candles when the trail crosses the printed chart.
  function overlap(x, y) {
    const u = (x - sky.left) * sky.sx;
    const index = clamp((u - skyline[0].x) / pitch, 0, skyline.length - 1);
    const a = skyline[Math.floor(index)];
    const b = skyline[Math.ceil(index)];
    const level = a.close + (b.close - a.close) * (index % 1);
    const dx = (u - skyline[0].x - index * pitch) / sky.sx;
    return fade((Math.hypot(dx, y - sky.top - level / sky.sy) - 15) / 34);
  }

  function drawSeries(series) {
    for (const bar of series) {
      const { x, top, height, high, low, rising, dark, alpha } = bar;
      const green = dark ? '#6dffda' : '#00a477';
      const red = dark ? '#ff927a' : '#eb4958';
      ctx.globalAlpha = alpha;
      ctx.fillStyle = rising ? green : red;
      ctx.fillRect(x - 0.5, high, 1, top - high);
      ctx.fillRect(x - width / 2, top, width, height);
      ctx.fillRect(x - 0.5, top + height, 1, low - top - height);
    }
    for (const { period, color } of averages) {
      let last;
      ctx.lineWidth = 1.15;
      ctx.strokeStyle = color;
      movingAverage(series, period, (bar, y) => {
        if (last) {
          ctx.globalAlpha = Math.min(last.alpha, bar.alpha) * 0.88;
          ctx.beginPath();
          ctx.moveTo(last.x, last.y);
          ctx.lineTo(bar.x, y);
          ctx.stroke();
        }
        last = { x: bar.x, y, alpha: bar.alpha };
      });
    }
  }

  function draw(now) {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    const reveal = 1 - fade((now - started) / 110);
    let series = [];
    // Draw in time order even when the mouse moves right to left. A sharp jump
    // starts a separate series, keeping the averages from spanning empty space.
    for (const i of [...bars.keys()].sort((a, b) => a - b)) {
      const { x, y, time, strength, visibility, dark } = bars.get(i);
      if (now - time >= lifetime) {
        bars.delete(i);
        continue;
      }
      const left = bars.get(i - 1)?.y ?? y;
      const right = bars.get(i + 1)?.y ?? y;
      if (series.length && (series.at(-1).x !== x - pitch || Math.abs(left - y) > 25)) {
        drawSeries(series);
        series = [];
      }
      const open = Math.round(y + clamp((left - y) / 2, -6, 6) + ticks[i % ticks.length]);
      const close = Math.round(y + clamp((right - y) / 2, -6, 6) + ticks[(i + 1) % ticks.length]);
      const distance = Math.hypot(head.x - x, head.y - y);
      const alpha = reveal * strength * visibility * fade((now - time) / lifetime) * fade((distance - 110) / 310);
      series.push({ ...candle(i, x, open, close), dark, alpha });
    }
    drawSeries(series);
    frame = bars.size ? requestAnimationFrame(draw) : 0;
  }

  function add(i, y, time, strength) {
    const x = i * pitch + 0.5;
    const visibility = contrast(x, y) * (1 - overlap(x, y));
    bars.set(i, { x, y, time, strength, visibility, dark: onBuilding(x, y) });
  }

  function trace(event) {
    if (event.buttons || event.pointerType === 'touch' || reduced.matches) return;
    const rect = canvas.getBoundingClientRect();
    if (!textBounds) prepare(rect);
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const time = performance.now();
    const center = Math.round(x / pitch);

    // Interpolate fast sweeps and let the edges lag behind vertical movement.
    if (previous && time - previous.time < 220) {
      const steps = Math.abs(center - previous.center);
      const direction = Math.sign(center - previous.center);
      for (let step = 1; step < steps; step++) {
        add(previous.center + direction * step, previous.y + ((y - previous.y) * step) / steps, time, 1);
      }
    }
    for (let i = Math.max(0, center - 13); i <= center + 13; i++) {
      const distance = Math.abs(i - center);
      const strength = fade((Math.abs(i - x / pitch) - 2) / 12);
      const old = bars.get(i);
      if (old && strength < old.strength * fade((time - old.time) / lifetime)) continue;
      let value = y;
      if (distance && previous && old && time - old.time < 100) {
        const lag = Math.exp((old.time - time) / (distance * 20));
        value += clamp((old.y - y) * lag, -6 * distance, 6 * distance);
      }
      add(i, value, time, strength);
    }
    head = { center, x, y, time };
    previous = head;
    if (!frame) {
      started = time;
      frame = requestAnimationFrame(draw);
    }
  }

  function reset() {
    cancelAnimationFrame(frame);
    frame = 0;
    previous = null;
    textBounds = null;
    bars.clear();
    ctx.clearRect(0, 0, canvas.width, canvas.height);
  }

  hero.addEventListener('pointerenter', trace);
  hero.addEventListener('pointermove', trace);
  hero.addEventListener('pointerleave', () => {
    previous = null;
  });
  hero.addEventListener('pointercancel', reset);
  window.addEventListener('blur', reset);
  window.addEventListener('resize', reset);
  document.addEventListener('visibilitychange', reset);
  reduced.addEventListener('change', reset);
})();
