// Pump.fun 6H Paper Sprint bot: small-slice scalp on uncrowded setups.
//
// What the dev window taught (see docs/validation.md): most launches die, most
// graduations happen inside the creation slot where no order can reach them, and
// long holds bleed through the ~2.5% round-trip curve fees. Momentum chasing,
// early crossing, graduation riding, whale following, pyramiding into winners and
// building large positions slice by slice all lost more than they made. The
// least-bad entries were short scalps on coins that had attracted some real size
// but were not yet crowded, exited fast:
//
//   Entries (single slice, min(0.25 SOL, 97% of the 1%-of-reserve per-reply cap)):
//     - dip-reclaim: peak real reserve 8-15 SOL, price at least 25% below its
//       peak, and net buying with 4+ distinct buyers in the last ~350 slots;
//     - momentum: real reserve 1.5-55 SOL, 6+ distinct buyers and 10+ buys in
//       the last ~700 slots, sells under 35% of buys, no single buyer over 55%
//       of buy volume, price up 8%-220% over the window and still net buying in
//       the last ~210 slots - but skipped when it is already crowded (10+ SOL
//       reserve with 10+ buyers and little selling), which was adverse
//       selection in the dev window: by then the move was over.
//     Creator-sold coins are never touched; at most 2 entries per coin with a
//     700-slot cooldown. If the window is quiet and distinct-coin pace falls
//     behind the 20 round-trip guardrail, momentum thresholds relax in two
//     steps late in the window.
//   Exits: take-profit +20%, stop -10%, 900-slot time stop, stall exit when a
//     coin stops trading, and an exit at 80+ SOL reserve before graduation.
//     Sell slippage is wide (getting out matters more than basis points); buy
//     slippage is 9% so a coin that ran away during the 2-slot latency is
//     refused rather than chased.
//   Tournament rule: prizes need net PnL > 0, so if equity (cash plus net exit
//     value) is above 10.15 SOL after 60k slots and the guardrail is already
//     met, the bot stops opening positions and protects the positive score.
//
// Determinism: decisions use only event slots, reserves and fills. No clock, no
// environment, no Math.random. Candidate ordering is by score, then mint string.

import { LAMPORTS_PER_SOL, runBot, type Batch, type BotState, type OrderInput } from './vendor/makefun-bot.ts';

const SOL = Number(LAMPORTS_PER_SOL);
const WIN = 700; // main window, slots (~2.5 min at the dev window's ~4.7 slots/sec)
const WIN_FAST = 210;
const WIN_DIP = 350;
const RING_MAX = 240;

const SIZE_SOL = 0.25;
const MAX_DISTINCT = 60; // stop opening new coins after this many distinct buys
const BUY_SLIPPAGE_BPS = 900;
const SELL_SLIPPAGE_BPS = 10_000;

interface TradeTick {
  slot: number;
  buySol: number;
  sellSol: number;
  user: string;
  price: number;
}

interface MintTrack {
  createdSlot: number;
  creator: string;
  ticks: TradeTick[];
  lastTradeSlot: number;
  creatorSold: boolean;
  peakPrice: number;
  peakReserveSol: number;
  entries: number;
  cooldownUntil: number;
  entrySlot: number;
}

const tracks = new Map<string, MintTrack>();
const filledBuyMints = new Set<string>();
let firstSlot = -1;

function track(mint: string, slot: number): MintTrack {
  let t = tracks.get(mint);
  if (t === undefined) {
    t = {
      createdSlot: slot,
      creator: '',
      ticks: [],
      lastTradeSlot: slot,
      creatorSold: false,
      peakPrice: 0,
      peakReserveSol: 0,
      entries: 0,
      cooldownUntil: 0,
      entrySlot: -1,
    };
    tracks.set(mint, t);
  }
  return t;
}

interface WindowStats {
  buySol: number;
  sellSol: number;
  buys: number;
  uniqueBuyers: number;
  maxBuySol: number;
  priceChange: number;
}

function windowStats(t: MintTrack, slot: number, win: number, nowPrice: number): WindowStats {
  let buySol = 0;
  let sellSol = 0;
  let buys = 0;
  let maxBuySol = 0;
  let startPrice = NaN;
  const buyers = new Set<string>();
  for (const tick of t.ticks) {
    if (tick.slot <= slot - win) continue;
    if (Number.isNaN(startPrice)) startPrice = tick.price;
    if (tick.buySol > 0) {
      buySol += tick.buySol;
      buys += 1;
      buyers.add(tick.user);
      if (tick.buySol > maxBuySol) maxBuySol = tick.buySol;
    } else {
      sellSol += tick.sellSol;
    }
  }
  return {
    buySol,
    sellSol,
    buys,
    uniqueBuyers: buyers.size,
    maxBuySol,
    priceChange: Number.isNaN(startPrice) || startPrice <= 0 ? NaN : nowPrice / startPrice - 1,
  };
}

/** Net SOL a full exit would return right now, after curve fees and one tx fee. */
function exitValueSol(state: BotState, mint: string): number | null {
  const pos = state.positions.get(mint);
  const curve = state.curves.get(mint);
  if (pos === undefined || curve === undefined) return null;
  const vq = Number(curve.virtual_quote_reserves) / SOL;
  const vt = Number(curve.virtual_token_reserves);
  const tokens = Number(pos.token_amount);
  if (vq <= 0 || vt <= 0 || tokens <= 0) return null;
  const gross = (vq * tokens) / (vt + tokens);
  const feeBps = state.hello.fees.protocol_bps_fallback + state.hello.fees.creator_bps_fallback;
  return gross * (1 - feeBps / 10_000) - Number(state.txFeeLamports()) / SOL;
}

function positionPnl(state: BotState, mint: string): number | null {
  const pos = state.positions.get(mint);
  const exit = exitValueSol(state, mint);
  if (pos === undefined || exit === null) return null;
  const cost = Number(pos.cost_lamports) / SOL;
  return cost > 0 ? exit / cost - 1 : null;
}

function hasPending(state: BotState, mint: string, side: 'buy' | 'sell'): boolean {
  for (const p of state.pending.values()) {
    if (p.order.mint === mint && p.order.side === side) return true;
  }
  return false;
}

await runBot({
  onBatch(state: BotState, batch: Batch): OrderInput[] {
    const slot = batch.slot;
    if (firstSlot < 0) firstSlot = slot;
    const elapsed = slot - firstSlot;
    const orders: OrderInput[] = [];
    const maxOrders = state.hello.caps.max_orders_per_batch;

    // Equity estimate for the protect-a-positive-score rule.
    let equitySol = Number(state.cash) / SOL;
    for (const mint of state.positions.keys()) {
      const v = exitValueSol(state, mint);
      if (v !== null) equitySol += v;
    }
    const protect = equitySol > 10.15 && elapsed > 60_000;

    // Fold fills: guardrail counting and cooldowns.
    for (const f of batch.fills) {
      const t = track(f.mint, slot);
      if (f.status === 'filled' && f.side === 'buy' && Number(f.quote_lamports) >= 0.01 * SOL) {
        filledBuyMints.add(f.mint);
      }
      if (f.status === 'filled' && f.side === 'sell' && !f.client_id.startsWith('_')) {
        t.cooldownUntil = slot + WIN;
      }
      if (f.status !== 'filled' && f.side === 'buy' && !state.positions.has(f.mint) && !hasPending(state, f.mint, 'buy')) {
        t.cooldownUntil = Math.max(t.cooldownUntil, slot + WIN_FAST);
      }
    }

    // Fold events into per-mint tracks.
    const traded = new Set<string>();
    for (const e of batch.events) {
      if (e.event === 'CreateEvent') {
        const t = track(e.mint, slot);
        t.createdSlot = e.slot;
        t.creator = e.creator;
      } else if (e.event === 'TradeEvent') {
        const t = track(e.mint, slot);
        if (t.creator === '') t.creator = e.creator;
        const vq = Number(e.virtual_quote_reserves);
        const vt = Number(e.virtual_token_reserves);
        const amount = Number(e.quote_amount) / SOL;
        const tick: TradeTick = {
          slot: e.slot,
          buySol: e.is_buy ? amount : 0,
          sellSol: e.is_buy ? 0 : amount,
          user: e.user,
          price: vt > 0 ? vq / vt : 0,
        };
        t.ticks.push(tick);
        if (t.ticks.length > RING_MAX) t.ticks.splice(0, t.ticks.length - RING_MAX);
        t.lastTradeSlot = e.slot;
        if (!e.is_buy && e.user === t.creator) t.creatorSold = true;
        if (tick.price > t.peakPrice) t.peakPrice = tick.price;
        const reserveSol = Number(e.real_quote_reserves) / SOL;
        if (reserveSol > t.peakReserveSol) t.peakReserveSol = reserveSol;
        traded.add(e.mint);
      }
    }

    // ---- Exits for held positions. ----
    for (const [mint, pos] of state.positions) {
      if (orders.length >= maxOrders) break;
      const curve = state.curves.get(mint);
      const t = track(mint, slot);
      if (curve === undefined || curve.complete || hasPending(state, mint, 'sell')) continue;
      const pnl = positionPnl(state, mint);
      if (pnl === null) continue;
      const reserveSol = Number(curve.real_quote_reserves) / SOL;
      const heldSlots = t.entrySlot >= 0 ? slot - t.entrySlot : 0;
      const shouldExit =
        pnl <= -0.1 ||
        pnl >= 0.2 ||
        reserveSol >= 80 ||
        heldSlots > 900 ||
        (heldSlots > 500 && slot - t.lastTradeSlot > 500);
      if (shouldExit) {
        orders.push({ side: 'sell', mint, token_amount: pos.token_amount, max_slippage_bps: SELL_SLIPPAGE_BPS });
      }
    }

    // ---- New entries. ----
    const distinct = filledBuyMints.size;
    if (protect && distinct >= 24) return orders;
    const tier = elapsed > 70_000 && distinct < 22 ? 2 : elapsed > 30_000 && distinct < 14 ? 1 : 0;

    interface Candidate {
      mint: string;
      score: number;
    }
    const candidates: Candidate[] = [];
    let slotsFree = state.hello.caps.max_open_positions - state.committedPositionCount();
    if (slotsFree > 0 && distinct < MAX_DISTINCT) {
      for (const mint of traded) {
        if (state.positions.has(mint) || hasPending(state, mint, 'buy')) continue;
        const curve = state.curves.get(mint);
        const t = tracks.get(mint);
        if (curve === undefined || t === undefined || curve.complete) continue;
        if (t.creatorSold || t.entries >= 2 || slot < t.cooldownUntil) continue;
        const age = slot - t.createdSlot;
        const reserveSol = Number(curve.real_quote_reserves) / SOL;
        const capSol = Number(state.maxBuyLamports(mint)) / SOL;
        if (capSol < 0.015) continue;
        const vq = Number(curve.virtual_quote_reserves);
        const vt = Number(curve.virtual_token_reserves);
        const price = vt > 0 ? vq / vt : 0;
        if (price <= 0) continue;
        const win = windowStats(t, slot, WIN, price);
        const fast = windowStats(t, slot, WIN_FAST, price);
        const dipWin = windowStats(t, slot, WIN_DIP, price);

        // Dip-reclaim on a coin that once attracted real size, but not so much
        // that the reclaim is already crowded.
        const dip = t.peakPrice > 0 ? price / t.peakPrice - 1 : 0;
        const dipReclaim =
          t.peakReserveSol >= 8 &&
          t.peakReserveSol < 15 &&
          dip <= -0.25 &&
          reserveSol >= 2 &&
          dipWin.uniqueBuyers >= 4 &&
          dipWin.buySol > dipWin.sellSol &&
          dipWin.buySol >= 0.3;
        // Broad momentum, skipped once crowded.
        const minReserve = tier === 2 ? 0.8 : tier === 1 ? 1.0 : 1.5;
        const minBuyers = tier === 2 ? 3 : tier === 1 ? 4 : 6;
        const momentum =
          age >= 100 &&
          age <= 20_000 &&
          reserveSol >= minReserve &&
          reserveSol <= 55 &&
          win.uniqueBuyers >= minBuyers &&
          win.buys >= (tier === 0 ? 10 : 6) &&
          win.buySol >= Math.max(0.8, 0.18 * reserveSol) &&
          win.sellSol <= 0.35 * win.buySol &&
          win.maxBuySol <= 0.55 * win.buySol &&
          !Number.isNaN(win.priceChange) &&
          win.priceChange >= (tier === 0 ? 0.08 : 0) &&
          win.priceChange <= 2.2 &&
          fast.buySol > fast.sellSol;
        const crowded = reserveSol >= 10 && win.uniqueBuyers >= 10 && win.sellSol <= 0.25 * win.buySol;

        if (!dipReclaim && !(momentum && !crowded)) continue;
        const score = (dipReclaim ? 2 + Math.min(t.peakReserveSol, 40) / 40 : 0) + (momentum ? 1 + win.uniqueBuyers / 20 : 0);
        candidates.push({ mint, score });
      }
    }
    candidates.sort((a, b) => b.score - a.score || (a.mint < b.mint ? -1 : 1));

    for (const c of candidates) {
      if (orders.length >= maxOrders || slotsFree <= 0) break;
      const capSol = Number(state.maxBuyLamports(c.mint)) / SOL;
      const slice = Math.min(SIZE_SOL, capSol * 0.97);
      if (slice < 0.015) continue;
      if (state.freeCashLamports() < BigInt(Math.floor((slice + 0.01) * SOL))) continue;
      orders.push({
        side: 'buy',
        mint: c.mint,
        quote_lamports: BigInt(Math.floor(slice * SOL)),
        max_slippage_bps: BUY_SLIPPAGE_BPS,
      });
      const t = track(c.mint, slot);
      t.entries += 1;
      t.entrySlot = slot;
      slotsFree -= 1;
    }

    return orders;
  },
});
