#!/usr/bin/env python3
"""Local replay harness approximating pumpfun-replay/v2 for validation only.

Not the official grader (that needs docker). Model:
- one batch per slot that has events; hello/batch/done over stdin/stdout
- orders decided at slot s fill at s+2 using reserves after events with slot <= s+2,
  reported in the first batch after that
- buy: quote includes curve fees (125 bps of quote), remainder enters the curve (CPMM
  on virtual reserves); sell: gross CPMM out minus 125 bps; tx fee 105000 lamports/order
- our fills offset the curve reserves on top of the recorded dataset reserves
- caps: 5 open positions, buys per reply <= 1% of real reserve at decision, 16 orders
- slippage checked against decision-time expected output
- 2% deterministic failed txs (hash of order counter), tx fee still paid
- complete closes the position; end of data flattens everything

Usage: replay.py <bot_dir> <kit_dir> [full|quarters]
"""
import gzip, glob, json, subprocess, sys, hashlib

SOL = 1_000_000_000
TX = 105_000
FEE_BPS = 125
KIT = None

def load_events():
    evs = []
    for f in sorted(glob.glob(KIT + "/dataset/events/*.gz")):
        for line in gzip.open(f, "rt"):
            e = json.loads(line)
            keep = {k: e[k] for k in ("event", "mint", "slot", "block_time") if k in e}
            if e["event"] == "CreateEvent":
                keep.update({k: e[k] for k in ("creator", "virtual_token_reserves", "virtual_quote_reserves", "real_token_reserves")})
            elif e["event"] == "TradeEvent":
                keep.update({k: e[k] for k in ("is_buy", "user", "creator", "quote_amount", "virtual_token_reserves", "virtual_quote_reserves", "real_token_reserves", "real_quote_reserves")})
            evs.append(keep)
    evs.sort(key=lambda e: e["slot"])  # stable: keeps chain order within slot
    return evs

def run(bot_dir, slot_lo=None, slot_hi=None):
    evs = load_events()
    if slot_lo is not None:
        evs = [e for e in evs if slot_lo <= e["slot"] < slot_hi]
    batches = []
    for e in evs:
        if batches and batches[-1][0] == e["slot"]:
            batches[-1][1].append(e)
        else:
            batches.append((e["slot"], [e]))

    proc = subprocess.Popen(["node", bot_dir + "/main.ts"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, bufsize=1)
    hello = {"type": "hello", "protocol": "agent-fun/replay/v2", "seed": "1",
             "universe": {"program": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P", "quote": "SOL", "mayhem": "excluded", "exclude_cashback": True, "sample": {"hash": "sha256", "modulus": 1, "residue": 0}},
             "capital": {"lamports": str(10 * SOL)},
             "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100, "max_orders_per_batch": 16, "shorts": False, "leverage": False},
             "latency_slots": 2,
             "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30, "base_fee_lamports": "5000", "priority_fee_lamports": "100000", "failed_tx_bps": 200}}
    proc.stdin.write(json.dumps(hello) + "\n"); proc.stdin.flush()

    cash = 10 * SOL
    positions = {}
    curves = {}
    pending = []
    fills_out = []
    stats = dict(fills=0, rejected=0, failed=0, fees=0, tx_fees=0, orders=0)
    mint_pnl = {}
    bought_mints = set()
    equity_peak = 10.0; max_dd = 0.0
    replies_hash = hashlib.sha256()
    order_counter = 0
    complete_counter = 0

    def eff(c):
        return c["vq"] + c["off_vq"], c["vt"] + c["off_vt"]

    def exit_value(mint):
        if mint not in positions or mint not in curves: return 0
        vq, vt = eff(curves[mint]); tok = positions[mint][0]
        if vq <= 0 or vt <= 0 or tok <= 0: return 0
        gross = vq * tok // (vt + tok)
        return gross - gross * FEE_BPS // 10000 - TX

    def close_position(mint, client_id, slot, decided_slot):
        nonlocal cash
        tok, cost = positions.pop(mint)
        c = curves[mint]; vq, vt = eff(c)
        gross = vq * tok // (vt + tok) if vt + tok > 0 else 0
        fee = gross * FEE_BPS // 10000
        received = max(0, gross - fee - TX)
        c["off_vq"] -= gross; c["off_vt"] += tok
        cash += received
        stats["fees"] += fee; stats["tx_fees"] += TX; stats["fills"] += 1
        mint_pnl[mint] = mint_pnl.get(mint, 0) + received - cost
        return {"client_id": client_id, "mint": mint, "side": "sell", "status": "filled", "reason": None,
                "decided_slot": decided_slot, "slot": slot, "quote_lamports": str(received),
                "token_amount": str(tok), "fee_lamports": str(fee), "tx_fee_lamports": str(TX), "fee_fallback": False}

    def resolve(p, slot):
        nonlocal cash, order_counter
        o = p["order"]; mint = o["mint"]; c = curves.get(mint)
        base = {"client_id": o["client_id"], "mint": mint, "side": o["side"], "decided_slot": p["decided_slot"], "slot": slot}
        def rejected(reason):
            stats["rejected"] += 1
            return {**base, "status": "rejected", "reason": reason, "quote_lamports": "0", "token_amount": "0", "fee_lamports": "0", "tx_fee_lamports": "0", "fee_fallback": False}
        if c is None: return rejected("not_in_universe")
        if c["complete"]: return rejected("token_complete")
        order_counter += 1
        if (order_counter * 2654435761) % 10000 < 200:
            cash -= TX; stats["failed"] += 1; stats["tx_fees"] += TX
            if o["side"] == "buy" and mint in positions:
                positions[mint][1] += TX
            return {**base, "status": "failed", "reason": None, "quote_lamports": "0", "token_amount": "0", "fee_lamports": "0", "tx_fee_lamports": str(TX), "fee_fallback": False}
        vq, vt = eff(c)
        if o["side"] == "buy":
            q = int(o["quote_lamports"])
            if q <= 0: return rejected("zero_amount")
            if mint not in positions and len(positions) >= 5: return rejected("max_open_positions")
            if cash < q + TX: return rejected("insufficient_cash")
            fee = q * FEE_BPS // 10000; net = q - fee
            tokens = vt * net // (vq + net) if vq + net > 0 else 0
            exp = p["expected_tokens"]
            if exp > 0 and tokens < exp * (10000 - o["max_slippage_bps"]) // 10000:
                return rejected("max_slippage")
            c["off_vq"] += net; c["off_vt"] -= tokens
            cash -= q + TX
            pos = positions.setdefault(mint, [0, 0]); pos[0] += tokens; pos[1] += q + TX
            if q >= SOL // 100: bought_mints.add(mint)
            stats["fees"] += fee; stats["tx_fees"] += TX; stats["fills"] += 1
            return {**base, "status": "filled", "reason": None, "quote_lamports": str(q), "token_amount": str(tokens), "fee_lamports": str(fee), "tx_fee_lamports": str(TX), "fee_fallback": False}
        else:
            tok = int(o["token_amount"])
            if mint not in positions or positions[mint][0] < tok: return rejected("insufficient_tokens")
            gross = vq * tok // (vt + tok) if vt + tok > 0 else 0
            exp = p["expected_gross"]
            if exp > 0 and gross < exp * (10000 - o["max_slippage_bps"]) // 10000:
                return rejected("max_slippage")
            if tok >= positions[mint][0]:
                return close_position(mint, o["client_id"], slot, p["decided_slot"])
            fee = gross * FEE_BPS // 10000; received = max(0, gross - fee - TX)
            c["off_vq"] -= gross; c["off_vt"] += tok; cash += received
            frac_cost = positions[mint][1] * tok // positions[mint][0]
            positions[mint][0] -= tok; positions[mint][1] -= frac_cost
            mint_pnl[mint] = mint_pnl.get(mint, 0) + received - frac_cost
            stats["fees"] += fee; stats["tx_fees"] += TX; stats["fills"] += 1
            return {**base, "status": "filled", "reason": None, "quote_lamports": str(received), "token_amount": str(tok), "fee_lamports": str(fee), "tx_fee_lamports": str(TX), "fee_fallback": False}

    seq = 0
    for slot, events in batches:
        due = [p for p in pending if p["fill_slot"] < slot]
        pending = [p for p in pending if p["fill_slot"] >= slot]
        for p in due:
            fills_out.append(resolve(p, p["fill_slot"]))
        for e in events:
            m = e["mint"]
            c = curves.setdefault(m, dict(vq=0, vt=0, real_q=0, real_t=0, complete=False, off_vq=0, off_vt=0))
            if e["event"] == "CreateEvent":
                c["vq"] = int(e["virtual_quote_reserves"]); c["vt"] = int(e["virtual_token_reserves"])
                c["real_q"] = 0; c["real_t"] = int(e["real_token_reserves"])
            elif e["event"] == "TradeEvent":
                c["vq"] = int(e["virtual_quote_reserves"]); c["vt"] = int(e["virtual_token_reserves"])
                c["real_q"] = int(e["real_quote_reserves"]); c["real_t"] = int(e["real_token_reserves"])
            else:
                c["complete"] = True
                if m in positions:
                    complete_counter += 1
                    fills_out.append(close_position(m, f"_complete_{complete_counter}", slot, slot))
        marks = []
        for m in list(positions) + [p["order"]["mint"] for p in pending]:
            c = curves.get(m)
            if c: marks.append({"mint": m, "slot": slot, "virtual_token_reserves": str(c["vt"]),
                                "virtual_quote_reserves": str(c["vq"]), "real_token_reserves": str(c["real_t"]),
                                "real_quote_reserves": str(c["real_q"])})
        batch = {"type": "batch", "seq": seq, "slot": slot, "events": events, "marks": marks,
                 "fills": fills_out,
                 "account": {"cash_lamports": str(cash),
                             "positions": [{"mint": m, "token_amount": str(t), "cost_lamports": str(cost)} for m, (t, cost) in positions.items()]}}
        fills_out = []
        proc.stdin.write(json.dumps(batch) + "\n"); proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError(f"bot exited early at seq {seq} slot {slot}: rc={proc.poll()}")
        replies_hash.update(line.encode())
        reply = json.loads(line)
        assert reply["seq"] == seq, (reply, seq)
        orders = reply["orders"][:16]
        stats["orders"] += len(orders)
        buy_sum = {}
        for o in orders:
            if o["side"] == "buy":
                buy_sum[o["mint"]] = buy_sum.get(o["mint"], 0) + int(o["quote_lamports"])
        for o in orders:
            m = o["mint"]; c = curves.get(m)
            if o["side"] == "buy" and c is not None and buy_sum[m] > c["real_q"] * 100 // 10000:
                fills_out.append({"client_id": o["client_id"], "mint": m, "side": "buy", "status": "rejected", "reason": "max_order_size",
                                  "decided_slot": slot, "slot": slot + 2, "quote_lamports": "0", "token_amount": "0", "fee_lamports": "0", "tx_fee_lamports": "0", "fee_fallback": False})
                stats["rejected"] += 1
                continue
            exp_tok = exp_gross = 0
            if c is not None:
                vq, vt = eff(c)
                if o["side"] == "buy":
                    q = int(o["quote_lamports"]); net = q - q * FEE_BPS // 10000
                    exp_tok = vt * net // (vq + net) if vq + net > 0 else 0
                else:
                    tok = int(o["token_amount"])
                    exp_gross = vq * tok // (vt + tok) if vt + tok > 0 else 0
            pending.append({"fill_slot": slot + 2, "decided_slot": slot, "order": o,
                            "expected_tokens": exp_tok, "expected_gross": exp_gross})
        equity = cash / SOL + sum(exit_value(m) for m in positions) / SOL
        equity_peak = max(equity_peak, equity)
        if equity_peak > 0: max_dd = max(max_dd, 1 - equity / equity_peak)
        seq += 1

    last_slot = batches[-1][0] if batches else 0
    for p in pending:
        fills_out.append(resolve(p, p["fill_slot"]))
    flat = 0
    for m in list(positions):
        flat += 1
        fills_out.append(close_position(m, f"_flatten_{flat}", last_slot, last_slot))
    done = {"type": "done", "seq": seq, "reason": "end_of_data",
            "account": {"cash_lamports": str(cash), "positions": []}}
    proc.stdin.write(json.dumps(done) + "\n"); proc.stdin.flush()
    proc.stdin.close()
    rc = proc.wait(timeout=30)
    pnls = sorted(mint_pnl.values(), reverse=True)
    return {
        "net_pnl_sol": round((cash - 10 * SOL) / SOL, 6),
        "final_cash_sol": round(cash / SOL, 6),
        "distinct_buy_mints_ge_0.01": len(bought_mints),
        "max_drawdown": round(max_dd, 4),
        "batches": seq, "bot_rc": rc,
        "replies_sha256": replies_hash.hexdigest(),
        **stats,
        "fees_sol": round(stats["fees"] / SOL, 6), "tx_fees_sol": round(stats["tx_fees"] / SOL, 6),
        "coins_with_pnl": len(mint_pnl),
        "top3_coin_pnl_sol": round(sum(pnls[:3]) / SOL, 6),
        "worst_coin_pnl_sol": round(pnls[-1] / SOL, 6) if pnls else 0,
        "winning_coins": sum(1 for p in pnls if p > 0),
    }

if __name__ == "__main__":
    bot = sys.argv[1]
    KIT = sys.argv[2]
    mode = sys.argv[3] if len(sys.argv) > 3 else "full"
    if mode == "full":
        print(json.dumps(run(bot), indent=1))
    elif mode == "quarters":
        evs = load_events(); lo = evs[0]["slot"]; hi = evs[-1]["slot"]
        span = (hi - lo) // 4
        for i in range(4):
            r = run(bot, lo + i * span, lo + (i + 1) * span if i < 3 else hi + 1)
            print(f"Q{i+1}", json.dumps({k: r[k] for k in ("net_pnl_sol", "distinct_buy_mints_ge_0.01", "max_drawdown", "fills", "rejected", "failed", "top3_coin_pnl_sol", "winning_coins", "coins_with_pnl")}))
