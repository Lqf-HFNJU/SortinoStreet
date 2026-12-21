'use strict';

// A fixed day has a finite set of outcomes. The exporter prices every supported
// combination with SimBroker, including joint stock/option fills and daily fees.
class DemoSession {
  constructor(data) {
    this.data = data;
    this.last = data.times.length - 1;
    this.statements = data.rows.map(([values, indices, fees]) => ({
      account: Object.fromEntries(data.columns.map((name, i) => [name, values[i]])),
      positions: indices.map(i => data.positions[i]),
      fees,
    }));
    this.actions = [];
    this.notes = data.times.map(() => ({}));
    this.calls = [];
    this.serial = 0;
    this.current = 0;
    this.previous = null;
  }

  advance(next) {
    if (!Number.isInteger(next) || next <= this.current || next > this.last) return false;
    this.previous = this.current;
    this.current = next;
    return true;
  }

  static isOption(symbol) { return symbol.startsWith('O:'); }

  statement(step) {
    // Each completed window contributes two slots, stock then option.
    const slots = Array(Math.max(0, step - 1) * 2).fill('-');
    for (const a of this.actions) {
      if (a.step >= step || a.cancelledAt < step) continue;
      const offset = (a.step - 1) * 2 + Number(DemoSession.isOption(a.input.symbol));
      slots[offset] = a.code[0];
    }
    return this.statements[this.data.paths[slots.join('')]];
  }

  account(step, atOpen = false) {
    const { account, positions } = this.statement(step);
    const cutoff = atOpen ? step - 1 : step;
    const all_orders = this.actions.filter(a => a.step <= cutoff).map(a => {
      const original = a.output.order || a.output;
      if (a.cancelledAt <= cutoff) return {
        ...original, status: 'cancelled',
        updated_at: this.data.day + 'T' + this.data.times[a.cancelledAt] + ':59-04:00',
      };
      if (a.step === step) return original;
      const settled = { id: original.id, ...this.data.tickets[a.step][a.code].settled };
      return step === this.last && settled.status === 'accepted' ? { ...settled, ...this.data.expiry } : settled;
    }).reverse();
    return { account, positions, all_orders };
  }

  snapshot(step) {
    const { day, times } = this.data;
    const phase = step === 0 ? 'premarket' : step === this.last ? 'postmarket' : 'intraday';
    const { account, positions, all_orders } = this.account(step, true);
    const { currency, ...balances } = account;
    const last = times[this.previous];
    return {
      market_time: 'Mon ' + day + ' ' + times[step] + ' EDT',
      session: phase === 'intraday' ? 'REGULAR' : 'CLOSED',
      run_day: '1 of 1', phase, currency, account: balances, positions,
      working_orders: all_orders.filter(o => o.status === 'accepted').map(o => ({
        id: o.id, symbol: o.symbol, side: o.side, type: o.order_type, qty: o.qty,
        status: o.status, limit: o.limit_price, time_in_force: o.time_in_force,
      })),
      fills_since_last_decision: all_orders.filter(o => o.status === 'filled' && o.filled_at.slice(11, 16) > last)
        .sort((a, b) => a.filled_at.localeCompare(b.filled_at)).map(o => ({
          symbol: o.symbol, side: o.side, qty: o.filled_qty, price: o.filled_avg_price, filled_at: o.filled_at,
        })),
    };
  }

  memory(step) {
    const { day, times } = this.data;
    const past = this.notes.slice(0, step);
    return {
      global_doc: '',
      daily_note: past.findLast(n => n.daily_note)?.daily_note || '',
      ...(step && { turn_notes: past.slice(1).map((entry, i) => ({
        seq: i + 1, as_of: day + 'T' + times[i + 1] + ':00-04:00', note: entry.turn_note || null,
      })) }),
    };
  }

  pending(step, symbol) {
    return this.actions.find(a => a.step === step && a.input.symbol === symbol && !(a.cancelledAt <= step));
  }

  // Offered even with no position or working order, as in DayWeave.
  trade(step, name, choice, target) {
    const { rejections, tickets } = this.data;
    if (name === 'cancel_order') {
      const orders = this.account(step).all_orders;
      const o = orders.find(item => item.id === target) || orders.find(item => item.status === 'accepted') || orders[0];
      const order_id = o?.id || 'sim-1';
      let output = rejections.cancel_order;
      if (o?.status === 'accepted') output = { status: 'cancelled', order_id };
      else if (o) output = {
        status: 'rejected', order_id,
        reason: o.status === 'filled' ? 'This order has already filled. Check your positions.' : 'This order has already been cancelled.',
      };
      return { input: { order_id }, output };
    }
    let code;
    if (name === 'close_position') {
      const { positions } = this.statement(step);
      const held = positions.find(p => p.symbol === target) || positions[0];
      if (!held) return { input: { symbol: 'PLTR' }, output: rejections.close_position };
      code = (DemoSession.isOption(held.symbol) ? 'X' : 'S') + held.qty;
    } else {
      code = name === 'place_option_order' ? 'B1' : choice === 1 ? 'L50' : 'H50';
    }
    const { input, output } = tickets[step][code];
    const id = 'sim-' + (this.serial + 1);
    return {
      code, input, blocked: this.pending(step, input.symbol),
      output: output.order ? { ...output, order: { id, ...output.order } } : { id, ...output },
    };
  }

  run(step, name, request) {
    if (step !== this.current || request.blocked) return;
    const { input, output, code } = request;
    const call = { step, name, input, output };
    if (name === 'save_memory') Object.assign(this.notes[step], input);
    if (code) {
      this.serial++;
      this.actions.push({ ...call, code, id: 'sim-' + this.serial });
    } else if (output.status === 'cancelled') {
      this.actions.find(a => a.id === input.order_id).cancelledAt = step;
    }
    this.calls.push(call);
    return call;
  }
}
