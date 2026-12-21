'use strict';
(() => {
  const data = window.STREET_DEMO;
  const { times, estimates, windows } = data;
  const stages = ['Pre-market', 'Market open', 'Midday', 'Last decision', 'Post-market'];
  const shortStages = ['Pre', 'Open', 'Midday', 'Last', 'Post'];
  const briefings = [
    '15 minutes to the opening bell. Review the overnight news.',
    'The market is open. Check the opening moves against your trading plan.',
    'Review your fills, check your exposure and reassess your positions.',
    '30 minutes to the closing bell. Check working orders and decide what to hold overnight.',
    'The market is closed. Reconcile your fills and review the day’s P&L.',
  ];
  const last = times.length - 1;
  const defaults = ['get_quote', 'get_bars', 'get_account_status', 'get_account_status', 'get_account_status'];
  const layerNames = { daily_note: 'Daily plan', turn_note: 'Recent note', global_doc: 'Cross-day lesson' };
  const research = ['get_quote', 'get_bars', 'get_universe', 'get_macro', 'get_news', 'get_fundamentals',
    'get_derivatives', 'query_options'];
  const web = ['web_search', 'web_fetch'];
  const trading = ['place_equity_order', 'place_option_order', 'cancel_order', 'close_position'];
  const extensions = ['load_skill', 'run_bash', 'save_memory', 'estimate_trade_cost'];
  const labels = {
    get_universe: ['models', 'Universe', 'Discover the stocks and ETFs available to this account.'],
    get_macro: ['pulse', 'Market', 'Compare three broad market ETFs against their previous closes.'],
    get_quote: ['pulse', 'Quotes', 'Compare Palantir (PLTR) with the Nasdaq-100 ETF (QQQ).'],
    get_news: ['file', 'News', 'Read two selected headlines published before this window.'],
    get_fundamentals: ['models', 'Company', 'Inspect Palantir’s company profile and valuation.'],
    get_bars: ['pulse', 'Price bars', 'Read PLTR candles up to the current decision window.'],
    get_derivatives: ['models', 'Derivatives', 'Find the nearest expiry, strikes near the share price and related ETFs.'],
    query_options: ['tag', 'Options', 'Inspect the PLTR $175 call expiring on September 18.'],
    web_search: ['search', 'Search', 'Paper only. Try a preset news search using two archived results.'],
    web_fetch: ['external', 'Read page', 'Paper only. Read a short summary of the first archived search result.'],
    load_skill: ['journal', 'Skill', 'Read an excerpt from the DayWeave options playbook before placing a single-leg order.'],
    run_bash: ['terminal', 'Analysis', 'Inspect a precomputed Python example using this window’s PLTR prices.'],
    estimate_trade_cost: ['sliders', 'Fees', 'Compare estimated fees for 50 PLTR shares or one call contract.'],
    place_equity_order: ['tag', 'Stock order', 'Choose a limit price for a simulated purchase of 50 PLTR shares.'],
    place_option_order: ['tag', 'Option order', 'Buy one PLTR Sep 18 $175 call. The limit is the premium per share for a 100-share contract.'],
    get_account_status: ['history', 'Account', 'Inspect balances, holdings and the order history for this account.'],
    close_position: ['tag', 'Close position', 'Submit a market order to close a filled stock or option position.'],
    cancel_order: ['close', 'Cancel order', 'Withdraw a working order by its ID. Already filled orders cannot be cancelled.'],
    save_memory: ['journal', 'Memory', ''],
  };
  const $desk = name => $('#demo-' + name);
  const escape = escapeHTML;
  const price = value => money(value, Math.max(2, (String(value).split('.')[1] || '').length));
  const json = value => '<pre>' + escape(JSON.stringify(value, null, 2)) + '</pre>';
  const filled = order => order.status === 'filled';
  const working = order => order.status === 'accepted';
  const ticker = symbol => DemoSession.isOption(symbol) ? 'PLTR $175 C' : symbol;
  const holdings = positions => positions.map(p => p.qty + ' ' + ticker(p.symbol)).join(' · ') || 'None';
  const amount = value => '<span class="' + tone(value) + '">' +
    (value > 0 ? '+' : value < 0 ? '−' : '') + money(Math.abs(value)) + '</span>';
  const change = value => '<span class="' + tone(value) + '">' + pct(value) + '</span>';
  const line = (key, value) => '<div><dt>' + key + '</dt><dd>' + value + '</dd></div>';
  const rows = (...pairs) => '<dl>' + pairs.map(([key, value]) => line(key, value)).join('') + '</dl>';
  let session, step, selected, choices, target, layer, raw, request;
  const storageKey = 'sortinostreet-demo-v2-' + data.day;
  let history = [];
  const intraday = () => step > 0 && step < last;
  const account = () => session.account(step);
  const action = (name, label) => '<button data-pick="' + name + '">' + label + ' ' + icon('arrow') + '</button>';

  function memoryExample() {
    if (layer === 'global_doc') return 'Distinguish an order acknowledgement from a fill. Reconcile working orders before the final decision.';
    if (layer === 'daily_note') return session.memory(step).daily_note ||
      'Compare PLTR with QQQ. Check the $175 call and review any working orders at midday.';
    if (step === last - 1) return 'Check for late fills and reconcile the closing account after fees.';
    if (account().all_orders.some(working)) return 'Confirm the order status at ' + times[step + 1] + ' before taking further action.';
    return 'Review PLTR and its September 18 call again at ' + times[step + 1] + '.';
  }

  function payload() {
    if (selected === 'get_account_status')
      return { input: { view: ['account', 'positions', 'all_orders'] }, output: account() };
    if (selected === 'save_memory')
      return { input: { [layer]: session.notes[step][layer] || memoryExample() },
        output: { saved: [layer.split('_')[0]] } };
    if (selected === 'estimate_trade_cost') return estimates[step][choices[step].estimate];
    if (trading.includes(selected)) return session.trade(step, selected, choices[step].limit, target);
    return data.static[windows[step][selected]];
  }

  function renderGuide({ positions, all_orders: orders }) {
    const guide = $desk('guide');
    const notes = session.notes[step];
    let prompt;
    if (step === 0) prompt = notes.daily_note ? 'Trading plan saved.' : action('save_memory', 'Write your trading plan');
    else if (step === last) prompt = notes.global_doc ? 'Lesson saved for the next session.' :
      action('save_memory', 'Record a lesson');
    else if (orders.some(o => working(o) && o.submitted_at.slice(11,16) === times[step]))
      prompt = 'Order submitted. ' + action('save_memory', 'Leave a note');
    else if (orders.some(working))
      prompt = action('cancel_order', 'Review a working order');
    else if (positions.length)
      prompt = action('close_position', 'Preview a closing order');
    else prompt = action('place_equity_order', 'Try a limit order');
    guide.innerHTML = escape(briefings[step]) + ' ' + prompt;
    $desk('next').innerHTML = (step === last ? 'Closing Recap' : 'Next · ' + times[step + 1]) + icon('arrow');
  }

  function renderState() {
    const status = account();
    const { account: a, all_orders: orders, positions } = status;
    $desk('equity').textContent = money(a.equity);
    $desk('balances').innerHTML =
      line('Cash', money(a.cash)) + line('Day P&L', amount(a.day_pl)) +
      line('Positions', holdings(positions)) + line('Working orders', orders.filter(working).length) +
      (step === last ? line('Fees paid', money(session.statement(step).fees)) : '');
    const fills = session.snapshot(step).fills_since_last_decision;
    $desk('fills').hidden = !fills.length;
    $desk('fills').innerHTML = '<div class="desk-label">New fills</div>' + fills.map(f =>
      '<div><time>' + f.filled_at.slice(11,16) + '</time> ' + f.side.toUpperCase() + ' ' + f.qty + ' ' +
      ticker(f.symbol) + ' @ ' + price(f.price) + '</div>').join('');
    const notes = session.notes.slice(0, step + 1);
    const daily = notes.findLastIndex(n => n.daily_note);
    const items = notes.map((n, i) => Object.entries(n)
      .filter(([key]) => key !== 'daily_note' || i === daily)
      .map(([key, text]) => '<div><b>' + layerNames[key] + ' · ' + times[i] + '</b><p>' + escape(text) + '</p></div>').join('')).join('');
    $desk('memory').innerHTML = items || '<p>No notes yet. Use <code>save_memory</code> to write one.</p>';
    $desk('memory').scrollTop = $desk('memory').scrollHeight;
    $desk('trace').querySelector('span').textContent = session.calls.length;
    renderGuide(status);
  }
  function candleChart(result) {
    const { bars, summary: s } = result;
    if (bars.length === 1) return rows(['PLTR · opening minute', change(s.window_change_pct)],
      ['Open / close', price(s.open) + ' / ' + price(s.close)], ['Low / high', price(s.low) + ' / ' + price(s.high)],
      ['Volume', s.volume.toLocaleString('en-US') + ' shares']) + '<p>Only the 09:30 bar is available so far.</p>';
    const y = v => 82 - (v - s.low) / (s.high - s.low) * 75;
    const w = 450 / bars.length;
    const candles = bars.map(({ t, o, c, h, l }, i) => {
      const x = w * (i + 0.5);
      return `<g class="${c >= o ? 'gain' : 'loss'}" stroke="currentColor" fill="currentColor">
        <title>${t.slice(11,16)} · Open ${o} / High ${h} / Low ${l} / Close ${c}</title>
        <path d="M${x} ${y(l)}V${y(h)}"/><rect x="${x-w*.28}" y="${Math.min(y(o),y(c))}" width="${w*.56}" height="${Math.max(1, Math.abs(y(c)-y(o)))}"/></g>`;
    }).join('');
    return `<div class="desk-quote"><b>PLTR · ${result.timeframe}</b> ${price(s.close)} ${change(s.window_change_pct)}</div>
      <svg class="desk-bars" viewBox="0 0 450 90" role="img" aria-label="PLTR price bars. Low ${s.low}, high ${s.high}.">${candles}</svg>
      <div class="desk-range"><span>${bars[0].t.slice(11,16)}</span><span>${step === 0 ? 'Sep 11 · prior session' : result.last_bar ? 'Last bar partial' : 'Regular session'}</span><span>${result.last_bar ? times[step] : '16:00'}</span></div>`;
  }
  function preview({ name, output: o }) {
    if (name === 'get_quote' || name === 'get_macro') {
      const quotes = o.equity_indices || o;
      return Object.entries(quotes).map(([symbol, q]) =>
        '<div class="desk-quote"><b>' + symbol + '</b>' + price(q.last ?? q.price) + change(q.change_pct) + '</div>'
      ).join('') + '<p>Change since the previous close.' +
        (step === last ? ' These after-hours quotes can differ from the regular close used for your account.' : '') + '</p>';
    }
    if (name === 'get_bars') return candleChart(o);
    if (name === 'get_news') return o.items.map(item =>
      '<div class="desk-article"><b>' + item.time.slice(11, 16) + ' · ' + escape(item.source) +
      '</b><p>' + escape(item.title) + '</p></div>').join('');
    if (name === 'get_universe') return [['Stocks', o.stocks], ['Sector & index ETFs', o.sector_index_etfs],
      ['Single-stock ETFs', o.stocks.flatMap(s => s.single_stock_etfs)]].map(([label, group]) =>
      '<p><b>' + label + ' · ' + group.length + '</b><br>' + group.map(item => escape(item.symbol)).join(' · ') + '</p>').join('');
    if (name === 'get_fundamentals') return rows(['Company', 'Palantir · ' + o.profile.exchange],
      ['P/E (TTM)', o.valuation.pe_ttm], ['EPS (TTM)', money(o.valuation.eps_ttm)],
      ['Net margin', o.valuation.net_margin_pct + '%'], ['Return on equity', o.valuation.roe_pct + '%']);
    if (name === 'get_derivatives') {
      const exp = o.options.expiries[0];
      return rows(['PLTR spot', price(o.options.spot)], ['Expiry', exp.date],
        ['Nearby strikes', exp.strikes.near_spot.map(v => money(v)).join(' · ')],
        ['Related ETFs', o.etfs.map(e => escape(e.symbol)).join(' · ')]);
    }
    if (name === 'query_options') {
      const q = Object.values(o)[0];
      return rows(['PLTR · Sep 18 · $175 call', money(q.last)], ['Implied volatility', pct(q.iv * 100).replace('+','')],
        ['Delta / Gamma', q.delta + ' / ' + q.gamma], ['Theta / Vega', q.theta + ' / ' + q.vega],
        ['Last trade', fmtDate(q.last_trade_time) + ' · ' + q.last_trade_time.slice(11,16)]) +
        (q.price_freshness === 'prior_session' ? '<p>Previous session. The options market has yet to open.</p>' : '');
    }
    if (name === 'web_search') return o.results.map(item =>
      '<div class="desk-article"><b>benzinga.com · archive</b><p>' + escape(item.title) + '</p></div>').join('');
    if (name === 'web_fetch') return '<div class="desk-article"><b>benzinga.com · archive</b><p>' +
      escape(o.content.replace(/^# /, '')) + '</p></div>';
    if (name === 'load_skill') return '<p><b>Options strategies · single-leg orders</b></p>' +
      '<p>Each order covers one leg. Multiple legs can fill separately.</p>' +
      rows(['Contract size', '100 shares'], ['Order type in this demo', 'limit'],
        ['Open a long call', 'buy_to_open'], ['Close a long call', 'sell_to_close']) +
      '<p>See JSON for the playbook excerpt.</p>';
    if (name === 'run_bash') return rows(['Exit code', o.exit_code],
      [step === 0 ? 'PLTR · since prior close' : 'PLTR · bar window', change(Number(o.stdout))]) +
      '<p>' + (step === 0 ? 'The calculation compares the pre-market quote with Friday’s close.' :
        'The calculation compares the first open and last close returned by get_bars in this window.') + '</p>';
    if (name === 'estimate_trade_cost') return rows(['Quantity', o.contracts ? '1 contract' : o.qty + ' shares'],
      ['Order value', money(o.notional ?? o.value)], ['Commission', money(o.commission)], ['Estimated fee', money(o.total)]) +
      '<p>Only fills incur fees. The simulated account settles them after the close.</p>';
    if (name === 'get_account_status') return rows(['Net equity', money(o.account.equity)], ['Cash', money(o.account.cash)],
      ['Day P&L', amount(o.account.day_pl)],
      ...o.positions.map(p => [p.qty + ' ' + ticker(p.symbol), money(p.market_value)]),
      ...o.all_orders.map(a => [a.side.toUpperCase() + ' ' + a.qty + ' ' + ticker(a.symbol),
        filled(a) ? a.filled_at.slice(11, 16) + ' · ' + price(a.filled_avg_price) : a.status])) +
      '<p>' + (o.all_orders.length ? 'Only filled orders change your position.' : 'No orders yet.') + '</p>';
    if (name === 'save_memory') return '<p class="desk-ok">' + icon('check') + ' Saved · ' + layerNames[layer] +
      '</p><p>' + (layer === 'global_doc' ? 'This lesson will be available at the next pre-market window.' :
        step === last ? 'The daily plan clears before the next session.' :
        'Your next conversation at ' + times[step + 1] + ' will include this note.') + '</p>';
    if (o.status === 'rejected') return '<p class="desk-rejected">Rejected</p><p>' + escape(o.reason) + '</p>';
    if (name === 'cancel_order') return '<p class="desk-ok">Cancelled · ' + o.order_id +
      '</p><p>This order is no longer working. No shares or contracts filled.</p>';
    const order = o.order || o;
    return rows(['Status', 'Submitted · ' + order.id], ['Order', order.side.toUpperCase() + ' ' + order.qty + ' ' + ticker(order.symbol)],
      ['Type', order.limit_price ? 'Limit · ' + money(order.limit_price) : 'Market'],
      [DemoSession.isOption(order.symbol) ? 'Filled contracts' : 'Filled shares', order.filled_qty]) +
      '<p>Check the ' + times[step + 1] + ' account for fills.</p>';
  }

  function idle() {
    const facility = selected === 'save_memory' ? 'Memory' : selected === 'load_skill' ? 'Skills' :
      selected === 'run_bash' ? 'Sandbox' : 'SortinoStreet';
    return '<div class="desk-idle" aria-label="Ready to call ' + selected + '">' +
      '<div class="desk-route" aria-hidden="true"><span>' + icon('terminal') + 'Agent</span><i></i><span>' +
      icon('models') + 'DayWeave</span><i></i><span>' + icon(labels[selected][0]) + facility + '</span></div>' +
      '<p>Run the tool to see its response.</p></div>';
  }

  function result(name) {
    return session.calls.findLast(c => {
      if (c.step !== step || c.name !== name) return false;
      if (name === 'get_account_status') return JSON.stringify(c.output) === JSON.stringify(account());
      if (name === 'estimate_trade_cost') return c.output === estimates[step][choices[step].estimate].output;
      if (name === 'save_memory' && name === selected) return layer in c.input;
      if (trading.includes(name) && name === selected) {
        if (JSON.stringify(c.input) !== JSON.stringify(request.input)) return false;
        if (c.output.status === 'rejected') return request.output.status === 'rejected';
        if (name === 'cancel_order') return !account().all_orders.some(o => working(o) && o.id === c.input.order_id);
        return request.blocked?.id === (c.output.order || c.output).id;
      }
      return true;
    });
  }
  function renderResponse() {
    const editing = selected === 'save_memory' && $desk('note').value.trim() !== session.notes[step][layer];
    const call = !editing && result(selected);
    const output = $desk('response');
    $desk('format').hidden = !call;
    [...$desk('format').children].forEach((button, index) => button.setAttribute('aria-pressed', index === Number(raw)));
    output.innerHTML = editing && session.notes[step][layer] ? '<p>Unsaved changes. Run the tool to update this note.</p>' :
      !call ? idle() : raw ? json(call.output) : preview(call);
    output.scrollTop = 0;
  }
  function renderTools() {
    const group = (title, names) => '<div class="desk-group"><div class="desk-label">' + title + '</div>' +
      names.map(name => {
        const [symbol, label] = labels[name];
        return '<button data-pick="' + name + '" aria-label="' + name + '" aria-pressed="' + (name === selected) + '">' +
          icon(symbol) + '<code>' + name + '</code><span>' + label + '</span>' + (result(name) ? icon('check') : '') + '</button>';
      }).join('') + '</div>';
    const broker = ['get_account_status', ...(intraday() ? trading : [])];
    $desk('tools').innerHTML = '<div>' + group('Market data', research) + group('Web · paper only', web) +
      '</div><div>' + group(intraday() ? 'Account & orders' : 'Account', broker) + group('DayWeave', extensions) + '</div>';
  }
  function options(label, key, items, current, disabled = false) {
    return '<div class="desk-prices" role="group" aria-label="' + label + '">' + items.map(([value, text]) =>
      '<button data-' + key + '="' + value + '" aria-pressed="' + (value === current) + '" ' +
      (disabled ? 'disabled' : '') + '>' + text + '</button>').join('') + '</div>';
  }
  function parameters() {
    const { input, blocked } = request;
    let buttons = '';
    if (selected === 'save_memory') {
      const keys = step === 0 ? ['daily_note'] : [step === last ? 'global_doc' : 'turn_note', 'daily_note'];
      if (keys.length > 1) buttons = options('Memory layer', 'layer', keys.map(k => [k, layerNames[k]]), layer);
      return buttons + '<label for="demo-note">' + layer + '</label><textarea id="demo-note" rows="3" maxlength="220"></textarea>';
    }
    if (selected === 'estimate_trade_cost' || selected === 'place_equity_order') {
      const estimate = selected === 'estimate_trade_cost';
      const bids = estimates[step].slice(0, 2).map(({ input }, i) => [i, money(input.limit_price)]);
      if (estimate) bids.push([2, '1 call']);
      const key = estimate ? 'estimate' : 'limit';
      buttons = options('Select a PLTR order', key, bids, choices[step][key], Boolean(blocked));
    }
    if (selected === 'close_position') {
      const { positions } = account();
      if (positions.length > 1) buttons = options('Holding', 'target', positions.map(p =>
        [p.symbol, ticker(p.symbol)]), input.symbol);
    }
    if (selected === 'cancel_order') {
      const orders = account().all_orders.filter(working);
      if (orders.length > 1 || (orders.length && !orders.some(o => o.id === input.order_id)))
        buttons = options('Working order', 'target', orders.map(o =>
        [o.id, o.id + ' · ' + ticker(o.symbol)]), input.order_id);
    }
    return buttons + '<code>' + escape(JSON.stringify(input, null, 2).replace(/\n */g, ' ')) + '</code>';
  }

  function hint() {
    if (selected === 'save_memory') {
      if (layer === 'global_doc') return 'Write a lesson for the next day. The daily plan and recent notes will clear.';
      if (layer === 'daily_note') return 'Write or revise the daily plan. It lasts until the next trading day.';
      return 'Write a short note for the next window at ' + times[step + 1] + ' ET.';
    }
    if (selected === 'get_bars' && step === 0) return 'Before the open, regular-session bars end at the previous close on September 11.';
    if (selected === 'get_bars' && step === 1) return 'Read the first minute of trading in PLTR. Orders can fill from the next minute.';
    if (selected === 'estimate_trade_cost' && step === 0 && choices[step].estimate === 2)
      return 'The estimate uses the previous session’s last premium. Options have yet to open.';
    if (request.blocked) return 'This demo supports one working order per instrument in each window. Cancel ' +
      request.blocked.id + ' to replace it.';
    if (selected === 'cancel_order' && request.output.status === 'rejected')
      return account().all_orders.some(working) ? 'Select another working order to cancel it.' :
        'There is no working order. Run this example to see how the broker responds.';
    if (selected === 'close_position' && !account().positions.length)
      return 'There is no position yet. Try the call now or check again after a fill.';
    return labels[selected][2];
  }

  function select(name, keepTarget = false) {
    selected = name;
    if (!keepTarget) {
      target = null;
      if (selected === 'close_position') {
        const positions = account().positions;
        target = positions.find(p => !session.pending(step, p.symbol))?.symbol || positions[0]?.symbol;
      }
      if (selected === 'save_memory') layer = step === 0 ? 'daily_note' : step === last ? 'global_doc' : 'turn_note';
    }
    raw = false;
    request = payload();
    renderTools();
    $desk('function').textContent = name;
    $desk('hint').textContent = hint();
    const locked = Boolean(request.blocked);
    $desk('run').disabled = locked;
    $desk('run').innerHTML = locked ? icon('check') + 'Pending' : icon('play') + 'Run tool';
    $desk('params').innerHTML = parameters();
    if (selected === 'save_memory') {
      $desk('note').value = request.input[layer];
      $desk('note').oninput = e => {
        $desk('run').disabled = !e.target.value.trim();
        raw = false;
        renderResponse();
      };
    }
    renderResponse();
  }
  function renderWindow() {
    step = session.current;
    $('.desk-times').innerHTML = stages.map((stage, index) =>
      '<button aria-label="' + stage + ' ' + times[index] + ' ET" data-window="' + index + '" aria-pressed="' + (index === step) + '"' +
      (index < step ? ' disabled title="Past window · see Activity Log">' + icon('lock') : '><i></i>') +
      '<span class="long">' + stage + '</span><span class="short">' + shortStages[index] + '</span><time>' + times[index] + '</time></button>').join('');
    renderState();
    select(defaults[step]);
  }
  function advance(i) {
    if (!session.advance(i)) return;
    record({ advance: i });
    renderWindow();
  }
  function run() {
    if (selected === 'save_memory') request.input = { [layer]: $desk('note').value.trim() };
    const call = session.run(step, selected, request);
    if (!call) return;
    record({ name: selected, ...choices[step], target, ...(selected === 'save_memory' && { layer, note: request.input[layer] }) });
    if (selected === 'cancel_order') target = call.input.order_id;
    if (trading.includes(selected)) select(selected, true);
    else {
      renderTools();
      renderResponse();
    }
    renderState();
    $desk('announcement').textContent = 'Call ' + session.calls.length + ' completed. ' + selected + ' response available.';
    if ($desk('response').getBoundingClientRect().bottom > innerHeight && matchMedia('(max-width:760px)').matches)
      $('.desk-main').scrollIntoView({ block: 'start' });
    if (!matchMedia('(prefers-reduced-motion: reduce)').matches)
      $desk('response').animate([{ opacity: 0.2, transform: 'translateY(5px)' }, { opacity: 1, transform: 'none' }], 240);
  }
  // Keep the same clock on reload in this tab. Replay only the visitor's
  // selections, resolving all balances and responses from the frozen data.
  function record(event) {
    history.push(event);
    try { sessionStorage.setItem(storageKey, JSON.stringify(history)); }
    catch { /* Storage may be unavailable when the offline file is opened locally. */ }
  }
  function start(saved) {
    session = new DemoSession(data);
    choices = times.map(() => ({ limit: 0, estimate: 0 }));
    step = 0;
    history = [];
    for (const event of saved) {
      if (event.advance !== undefined) {
        if (!session.advance(event.advance)) break;
        step = session.current;
      } else {
        const { name, limit, estimate, note } = event;
        if (!Object.hasOwn(labels, name) || (trading.includes(name) && !intraday())) break;
        if (![0, 1].includes(limit) || ![0, 1, 2].includes(estimate)) break;
        selected = name;
        choices[step] = { limit, estimate };
        target = event.target;
        layer = event.layer;
        if (name === 'save_memory' && (!Object.hasOwn(layerNames, layer) || typeof note !== 'string')) break;
        const savedCall = payload();
        if (name === 'save_memory') savedCall.input = { [layer]: note };
        if (!session.run(step, name, savedCall)) break;
      }
      history.push(event);
    }
    renderWindow();
  }
  function reset() {
    try { sessionStorage.removeItem(storageKey); } catch { /* In-memory session. */ }
    start([]);
    $desk('announcement').textContent = 'Session reset.';
  }
  function inspect(title, html) {
    const dialog = $desk('inspect');
    dialog.querySelector('h2').textContent = title;
    $desk('inspect-body').innerHTML = html;
    showDialog(dialog);
  }
  $desk('context').onclick = () => inspect('Agent snapshot · ' + times[step] + ' ET',
    '<p>DayWeave starts each window with a new conversation. You receive this account snapshot and your saved notes. Use the tools to look up prices and news.</p>' +
    json(session.snapshot(step)) + '<h3>Your memory</h3>' + json(session.memory(step)));
  $desk('trace').onclick = () => inspect('Activity Log',
    '<p>Past windows are read-only. Use Reset Session to start again before the opening bell.</p>' +
    (session.calls.length ? [...session.calls].reverse().map((call, i) =>
      '<details' + (i === 0 ? ' open' : '') + '><summary>' + times[call.step] + ' · ' + call.name +
      '</summary><b>Input</b>' + json(call.input) + '<b>Output</b>' + json(call.output) + '</details>'
    ).join('') : '<p>Run a tool to record its input and output here.</p>'));
  function review() {
    const a = account();
    const lesson = session.notes[step].global_doc;
    inspect('Closing Recap',
      rows(['Closing equity', money(a.account.equity)], ['Day P&L', amount(a.account.day_pl)],
        ['Fees paid', money(session.statement(step).fees)], ['Filled orders', a.all_orders.filter(filled).length],
        ['Positions carried forward', holdings(a.positions)]) +
      '<h3>Next session</h3><p>Cash and positions carry forward. DayWeave clears today’s plan and recent notes.</p>' +
      (lesson ? '<blockquote>' + escape(lesson) + '</blockquote>' : '<p>No cross-day lesson saved. You can still write one in the post-market window.</p>') +
      '<button class="btn primary" id="demo-restart">Reset Session</button>');
    $desk('restart').onclick = () => { $desk('inspect').close(); reset(); revealWindow(); };
  }
  function revealWindow() {
    const desk = $('.desk');
    if (desk.getBoundingClientRect().top < 60 || desk.getBoundingClientRect().bottom > innerHeight)
      desk.scrollIntoView({ block: 'start' });
  }
  $desk('next').onclick = () => {
    if (step === last) return review();
    advance(step + 1);
    revealWindow();
  };
  $desk('run').onclick = run;
  $desk('reset').onclick = reset;
  $('.desk').addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    const d = button.dataset;
    if (d.window !== undefined && Number(d.window) > step) {
      advance(Number(d.window));
      $('.desk-times [aria-pressed="true"]').focus({ preventScroll: true });
    }
    if (d.pick) {
      const shortcut = Boolean(button.closest('.desk-foot'));
      select(d.pick);
      const focus = shortcut ? $desk('note') || $desk('run') : $('#demo-tools [aria-pressed="true"]');
      focus.focus({ preventScroll: true });
      if ((shortcut || matchMedia('(max-width:760px)').matches) &&
          ($('.desk-main').getBoundingClientRect().top < 74 || $desk('run').getBoundingClientRect().bottom > innerHeight))
        $('.desk-main').scrollIntoView({ block: 'start' });
    }
    if (d.limit !== undefined || d.estimate !== undefined || d.layer || d.target) {
      if (d.target) target = d.target;
      if (d.layer) layer = d.layer;
      if (d.limit !== undefined || d.estimate !== undefined) {
        const value = Number(d.limit ?? d.estimate);
        const choice = choices[step];
        choice.estimate = value;
        if (value < 2 && !session.pending(step, 'PLTR')) choice.limit = value;
      }
      select(selected, true);
      $('.desk-prices [aria-pressed="true"]')?.focus({ preventScroll: true });
    }
    if (button.parentElement === $desk('format')) {
      raw = button === $desk('format').lastElementChild;
      renderResponse();
    }
  });
  let saved = [];
  try { saved = JSON.parse(sessionStorage.getItem(storageKey) || '[]'); } catch { /* Fresh session. */ }
  start(Array.isArray(saved) ? saved : []);
})();
