'use strict';
const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const { paper, backtest, initial } = window.STREET_DATA;
const orders = window.STREET_ORDERS;
const fmtDate = (iso, year = false) =>
  new Date(iso.slice(0, 10) + 'T12:00:00Z').toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    ...(year ? { year: 'numeric' } : {}),
    timeZone: 'UTC',
  });
const money = (value, dp = 2) =>
  '$' + value.toLocaleString('en-US', { minimumFractionDigits: dp, maximumFractionDigits: dp });
const equity = (pct) => initial * (1 + pct / 100);
const pct = (n) => {
  const a = Math.abs(n);
  if (a > 0 && a < 0.0005) return n > 0 ? '<+0.001%' : '>−0.001%';
  return (n > 0 ? '+' : n < 0 ? '−' : '') + a.toFixed(a > 0 && a < 0.005 ? 3 : 2) + '%';
};
const tone = (n) => (n > 0 ? 'gain' : n < 0 ? 'loss' : 'neutral');
const average = (values) => values.reduce((a, b) => a + b, 0) / values.length;
const clamp = (x, min, max) => Math.max(min, Math.min(max, x));
const escapeHTML = (text) =>
  String(text).replace(
    /[<>&"']/g,
    (c) => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;', "'": '&#39;' })[c],
  );
function icon(id, extra = '') {
  return '<svg aria-hidden="true" class="ico ' + extra + '"><use href="#' + id + '"/></svg>';
}
function logo(name) {
  const provider = {
    Hy4: 'hunyuan',
    Qwen: 'qwen',
    Gemini: 'gemini',
    GLM: 'zai',
    DeepSeek: 'deepseek',
    GPT: 'openai',
    Grok: 'grok',
    Kimi: 'kimi',
    MiniMax: 'minimax',
    Claude: 'claude',
    Seed: 'bytedance',
  };
  const key = Object.keys(provider).find((k) => name.startsWith(k));
  if (!key) return '';
  const src = window.STREET_ICONS?.[provider[key]] || 'assets/providers/' + provider[key] + '.svg';
  return '<img class="model-icon ' + key + '" src="' + src + '" alt="">';
}
function rangeFill(input) {
  input.style.setProperty(
    '--progress',
    ((input.value - input.min) / (input.max - input.min)) * 100 + '%',
  );
}
function buttons(group, onSelect) {
  const all = $$(group + ' button');
  for (const button of all)
    button.onclick = () => {
      all.forEach((b) => b.setAttribute('aria-pressed', b === button));
      onSelect(button.dataset);
    };
}
function showDialog(dialog) {
  const last = $('dialog[open]');
  if (last) last.close();
  dialog.setAttribute('aria-label', dialog.querySelector('h2,h3')?.textContent || 'Details');
  dialog.showModal();
  dialog.scrollTop = 0;
}
function toggleMenu(open) {
  const button = $('.menu-button');
  if (button.getAttribute('aria-expanded') === String(open)) return;
  button.setAttribute('aria-expanded', open);
  $('#navigation').classList.toggle('visible', open);
  // Keep the click target attached until the document's outside-click handler runs.
  button.querySelector('use').setAttribute('href', open ? '#close' : '#menu');
}
$('.menu-button').onclick = () => toggleMenu(!$('#navigation').classList.contains('visible'));
document.addEventListener('click', (e) => {
  if (!e.target.closest('.menu-button')) toggleMenu(false);
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') toggleMenu(false);
});
for (const opener of $$('[data-dialog]'))
  opener.onclick = () => showDialog($('#' + opener.dataset.dialog));

const viewer = $('#figure-viewer');
const figureScroll = viewer.querySelector('.figure-scroll');
const zoomFigure = $('#figure-zoom');
function setFigureZoom(zoomed, x = 0.5, y = 0.5) {
  figureScroll.classList.toggle('zoomed', zoomed);
  zoomFigure.setAttribute('aria-pressed', zoomed);
  zoomFigure.textContent = zoomed ? 'Fit' : 'Zoom in';
  figureScroll.scrollTo(
    x * figureScroll.scrollWidth - figureScroll.clientWidth / 2,
    y * figureScroll.scrollHeight - figureScroll.clientHeight / 2,
  );
}
zoomFigure.onclick = () => setFigureZoom(!figureScroll.classList.contains('zoomed'));
for (const opener of $$('[data-figure]')) {
  opener.onclick = () => {
    const image = opener.querySelector('img').cloneNode();
    image.hidden = false;
    viewer.querySelector('h2').textContent = opener.dataset.figure;
    viewer.querySelector('.caption').textContent = image.alt;
    image.alt = '';
    image.onclick = (e) =>
      setFigureZoom(
        !figureScroll.classList.contains('zoomed'),
        e.offsetX / image.clientWidth,
        e.offsetY / image.clientHeight,
      );
    figureScroll.replaceChildren(image);
    showDialog(viewer);
    setFigureZoom(false);
  };
}

for (const dialog of $$('dialog')) {
  dialog.querySelector('.closer').onclick = () => dialog.close();
  dialog.addEventListener('click', (e) => {
    if (e.target.closest('a[href^="#"]')) dialog.close();
    if (e.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
      dialog.close();
  });
}
$('#copy-bib').onclick = async () => {
  const node = $('#bibtex'),
    feedback = $('#copy-bib span');
  let ok = false;
  try {
    await navigator.clipboard.writeText(node.textContent);
    ok = true;
  } catch {
    const range = document.createRange();
    range.selectNodeContents(node);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    ok = document.execCommand('copy');
    if (ok) selection.removeAllRanges();
  }
  feedback.textContent = ok ? 'Copied' : 'Select and copy the citation';
  setTimeout(() => (feedback.textContent = 'Copy BibTeX'), 2200);
};
