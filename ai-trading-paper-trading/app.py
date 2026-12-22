#!/usr/bin/env python3
"""
AI Trading Paper MVP — multi-agent, rule-based, paper trading only.

No wallet, no private keys, no real orders. Ever.
Pipeline: Scout -> RugCheck -> WhaleTracker -> Risk (veto) -> Paper -> Exit -> Journal
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import math
import random
import statistics
import sys
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path


# ---------------------------------------------------------------- config
@dataclass
class Config:
    initial_capital: float = 1000.0
    max_position_pct: float = 0.08        # single position <= 8% of equity
    max_concurrent: int = 3
    max_session_loss_pct: float = 0.05    # halt new entries at -5% session
    stop_loss_pct: float = -0.18
    take_profit_1_pct: float = 0.35       # sell 50%
    take_profit_2_pct: float = 0.80       # sell 50% of remainder
    trailing_stop_pct: float = 0.22       # from peak, after TP1
    time_stop_ticks: int = 90
    fee_pct: float = 0.0025               # per side
    min_liquidity_usd: float = 30_000
    max_top10_holder_pct: float = 0.45
    min_lp_locked_pct: float = 0.50
    min_scout_score: float = 55.0
    max_rugcheck_score: float = 30.0      # RugCheck normalised 0-100, higher=riskier
    max_hold_minutes: float = 360.0       # live time stop


@dataclass
class Token:
    symbol: str
    price: float
    liquidity_usd: float
    volume_5m_usd: float
    momentum_5m: float          # e.g. 0.12 = +12%
    top10_holder_pct: float     # 0..1
    lp_locked_pct: float        # 0..1
    mint_authority: bool
    freeze_authority: bool
    whale_net_usd: float        # + buying / - selling (5m)
    age_minutes: float
    volatility: float = 0.03
    regime: str = "chop"        # demo only: pump / dump / chop / rug
    rug_tick: int | None = None # demo only
    mint: str = ""              # live only
    pair_url: str = ""          # live only


@dataclass
class Position:
    symbol: str
    entry_tick: int
    entry_price: float
    qty: float
    cost_usd: float             # remaining cost basis
    peak_price: float
    tp1_done: bool = False
    tp2_done: bool = False
    realized_pnl: float = 0.0
    entry_reason: str = ""


@dataclass
class Event:
    tick: int
    agent: str
    action: str                 # SCAN/PASS/BLOCKED/BUY/SELL/HOLD/HALT
    symbol: str
    detail: str


# ---------------------------------------------------------------- agents
def scout_score(t: Token) -> float:
    """0..100. Momentum + volume velocity + freshness. Finds candidates only."""
    mom = max(-30.0, min(40.0, t.momentum_5m * 200))          # +20% -> +40
    vol_ratio = t.volume_5m_usd / max(t.liquidity_usd, 1.0)
    vol = max(0.0, min(35.0, vol_ratio * 70))
    fresh = 15.0 if t.age_minutes < 120 else (8.0 if t.age_minutes < 1440 else 0.0)
    liq = 10.0 if t.liquidity_usd >= 100_000 else (5.0 if t.liquidity_usd >= 30_000 else 0.0)
    return round(max(0.0, min(100.0, mom + vol + fresh + liq)), 1)


def rug_check(t: Token, cfg: Config) -> list[str]:
    """Hard vetoes. Non-empty list = BLOCKED, no exceptions."""
    reasons = []
    if t.mint_authority:
        reasons.append("mint authority not renounced")
    if t.freeze_authority:
        reasons.append("freeze authority enabled")
    if t.liquidity_usd < cfg.min_liquidity_usd:
        reasons.append(f"liquidity ${t.liquidity_usd:,.0f} < ${cfg.min_liquidity_usd:,.0f}")
    if t.top10_holder_pct > cfg.max_top10_holder_pct:
        reasons.append(f"top10 holders {t.top10_holder_pct:.0%} > {cfg.max_top10_holder_pct:.0%}")
    if t.lp_locked_pct < cfg.min_lp_locked_pct:
        reasons.append(f"LP locked {t.lp_locked_pct:.0%} < {cfg.min_lp_locked_pct:.0%}")
    return reasons


def whale_score(t: Token) -> float:
    """-20..+20 adjustment. Information only, never overrides Risk."""
    if t.liquidity_usd <= 0:
        return -20.0
    return round(max(-20.0, min(20.0, (t.whale_net_usd / t.liquidity_usd) * 100)), 1)


def risk_decision(t: Token, cfg: Config, equity: float, open_count: int,
                  session_pnl_pct: float, score: float) -> tuple[bool, float, str]:
    """Final veto + position sizing. Returns (approved, size_usd, reason)."""
    if session_pnl_pct <= -cfg.max_session_loss_pct:
        return False, 0.0, "session loss limit hit — halted"
    if open_count >= cfg.max_concurrent:
        return False, 0.0, "max concurrent positions"
    if score < cfg.min_scout_score:
        return False, 0.0, f"score {score} < {cfg.min_scout_score}"
    if t.momentum_5m > 0.60:
        return False, 0.0, "already +60% in 5m — no chasing"
    # Size by conviction, shrink for concentration / thin liquidity.
    size_pct = cfg.max_position_pct * (0.5 + 0.5 * min(score, 100) / 100)
    if t.top10_holder_pct > 0.30:
        size_pct *= 0.6
    if t.liquidity_usd < 60_000:
        size_pct *= 0.6
    size = min(equity * size_pct, t.liquidity_usd * 0.01)  # <=1% of pool
    if size < 10:
        return False, 0.0, "position too small after risk sizing"
    return True, round(size, 2), f"size {size_pct:.1%} of equity"


def slippage_pct(size_usd: float, liquidity_usd: float) -> float:
    return min(0.08, (size_usd / max(liquidity_usd, 1.0)) * 0.5)


# ---------------------------------------------------------------- demo market
NAMES = ["ZOPPY", "BLURK", "SNIXEL", "MOGLO", "VEXOO", "DROOPZ", "KAPPA", "NOODL",
         "PEPE2", "MOCHI", "TURBO", "WAGMI", "BONKO", "FROGG", "LAMBO", "DOGGO",
         "CHAD", "SIGMA", "BASED", "RETRO", "NEKO", "PUDGY", "ORBIT", "VOLTA"]


class DemoMarket:
    """Deterministic synthetic memecoin market. Includes pumps, dumps and rugs
    so the risk layer has something real to block. NOT market data."""

    def __init__(self, seed: int = 42, n_tokens: int = 24):
        self.rng = random.Random(seed)
        self.tick = 0
        self.tokens: dict[str, Token] = {}
        for i in range(n_tokens):
            sym = NAMES[i % len(NAMES)] + ("" if i < len(NAMES) else str(i // len(NAMES)))
            r = self.rng.random()
            regime = "pump" if r < 0.30 else ("dump" if r < 0.50 else ("rug" if r < 0.65 else "chop"))
            risky = regime == "rug" or self.rng.random() < 0.25
            self.tokens[sym] = Token(
                symbol=sym,
                price=round(self.rng.uniform(0.0001, 0.05), 6),
                liquidity_usd=self.rng.uniform(8_000, 400_000),
                volume_5m_usd=self.rng.uniform(1_000, 120_000),
                momentum_5m=self.rng.uniform(-0.05, 0.25),
                top10_holder_pct=self.rng.uniform(0.45, 0.85) if risky else self.rng.uniform(0.08, 0.40),
                lp_locked_pct=self.rng.uniform(0.0, 0.4) if risky else self.rng.uniform(0.6, 1.0),
                mint_authority=risky and self.rng.random() < 0.5,
                freeze_authority=risky and self.rng.random() < 0.3,
                whale_net_usd=self.rng.uniform(-20_000, 30_000),
                age_minutes=self.rng.uniform(5, 3000),
                volatility=self.rng.uniform(0.015, 0.06),
                regime=regime,
                rug_tick=self.rng.randint(40, 180) if regime == "rug" else None,
            )

    def step(self) -> list[Token]:
        self.tick += 1
        rng = self.rng
        for t in self.tokens.values():
            if t.regime == "rug" and t.rug_tick is not None and self.tick >= t.rug_tick:
                t.price *= rng.uniform(0.02, 0.20)          # liquidity pulled
                t.liquidity_usd *= 0.05
                t.momentum_5m = -0.90
                t.whale_net_usd = -abs(t.whale_net_usd) - 10_000
                continue
            drift = {"pump": 0.005, "dump": -0.009, "chop": -0.001, "rug": 0.008}[t.regime]
            if rng.random() < 0.02:                          # regime flip
                t.regime = rng.choice(["pump", "dump", "chop"])
            change = drift + rng.gauss(0, t.volatility)
            t.price = max(t.price * (1 + change), 1e-9)
            t.momentum_5m = max(-0.9, min(2.0, t.momentum_5m * 0.7 + change * 3))
            t.volume_5m_usd = max(200.0, t.volume_5m_usd * rng.uniform(0.7, 1.45)
                                  * (1 + abs(change) * 4))
            t.liquidity_usd = max(500.0, t.liquidity_usd * (1 + change * 0.3 + rng.gauss(0, 0.01)))
            t.whale_net_usd = t.whale_net_usd * 0.6 + rng.gauss(0, 8_000) + change * 60_000
            t.age_minutes += 1
        return list(self.tokens.values())


# ---------------------------------------------------------------- engine
@dataclass
class Result:
    cfg: Config
    equity_curve: list[float] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    closed_trades: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)


def run_demo(cfg: Config, seed: int = 42, ticks: int = 240) -> Result:
    market = DemoMarket(seed=seed)
    cash = cfg.initial_capital
    positions: dict[str, Position] = {}
    res = Result(cfg=cfg)
    scanned = passed = blocked = 0
    cooldown: dict[str, int] = {}
    halted = False

    def equity(tokens: dict[str, Token]) -> float:
        return cash + sum(p.qty * tokens[p.symbol].price for p in positions.values())

    def sell(tick: int, tok: Token, pos: Position, fraction: float, reason: str):
        nonlocal cash
        qty = pos.qty * fraction
        gross = qty * tok.price
        slip = slippage_pct(gross, tok.liquidity_usd)
        proceeds = gross * (1 - slip - cfg.fee_pct)
        cost_part = pos.cost_usd * fraction
        pnl = proceeds - cost_part
        cash += proceeds
        pos.qty -= qty
        pos.cost_usd -= cost_part
        pos.realized_pnl += pnl
        res.events.append(Event(tick, "EXIT", "SELL", tok.symbol,
                                f"{reason}: sold {fraction:.0%} @ {tok.price:.6f}, "
                                f"pnl ${pnl:+.2f} (slip {slip:.2%})"))
        if pos.qty <= 1e-12 or fraction >= 0.999:
            res.closed_trades.append({
                "symbol": tok.symbol, "entry_tick": pos.entry_tick, "exit_tick": tick,
                "entry_price": pos.entry_price, "exit_price": tok.price,
                "realized_pnl": round(pos.realized_pnl, 2), "reason": reason})
            positions.pop(tok.symbol, None)
            cooldown[tok.symbol] = tick + 30

    for tick in range(1, ticks + 1):
        tokens = {t.symbol: t for t in market.step()}

        # ---- exits first, always
        for sym in list(positions):
            pos, tok = positions[sym], tokens[sym]
            pos.peak_price = max(pos.peak_price, tok.price)
            ret = tok.price / pos.entry_price - 1
            if ret <= cfg.stop_loss_pct:
                sell(tick, tok, pos, 1.0, "STOP_LOSS")
            elif tok.liquidity_usd < cfg.min_liquidity_usd * 0.5:
                sell(tick, tok, pos, 1.0, "LIQUIDITY_COLLAPSE")
            elif not pos.tp1_done and ret >= cfg.take_profit_1_pct:
                pos.tp1_done = True
                sell(tick, tok, pos, 0.5, "TP1 scale 50% (breakeven armed)")
            elif pos.tp1_done and not pos.tp2_done and ret >= cfg.take_profit_2_pct:
                pos.tp2_done = True
                if sym in positions:
                    sell(tick, tok, pos, 0.5, "TP2 scale 50%")
            elif pos.tp1_done and tok.price <= pos.entry_price * 1.01:
                sell(tick, tok, pos, 1.0, "BREAKEVEN_STOP")
            elif pos.tp1_done and tok.price <= pos.peak_price * (1 - cfg.trailing_stop_pct):
                sell(tick, tok, pos, 1.0, "TRAILING_STOP")
            elif tick - pos.entry_tick >= cfg.time_stop_ticks:
                sell(tick, tok, pos, 1.0, "TIME_STOP")

        # ---- entries
        eq = equity(tokens)
        session_pnl_pct = eq / cfg.initial_capital - 1
        if session_pnl_pct <= -cfg.max_session_loss_pct and not halted:
            halted = True
            res.events.append(Event(tick, "RISK", "HALT", "-",
                                    f"session {session_pnl_pct:.1%} — no new entries"))
        candidates = sorted(tokens.values(), key=scout_score, reverse=True)[:6]
        for tok in candidates:
            if tok.symbol in positions or cooldown.get(tok.symbol, 0) > tick:
                continue
            scanned += 1
            score = scout_score(tok)
            reasons = rug_check(tok, cfg)
            if reasons:
                blocked += 1
                if score >= cfg.min_scout_score:   # only log interesting blocks
                    res.events.append(Event(tick, "RUG", "BLOCKED", tok.symbol,
                                            f"score {score}: " + "; ".join(reasons)))
                continue
            passed += 1
            adj = whale_score(tok)
            ok, size, why = risk_decision(tok, cfg, eq, len(positions),
                                          session_pnl_pct, score + adj)
            if not ok:
                continue
            size = min(size, cash * 0.95)
            if size < 10:
                continue
            slip = slippage_pct(size, tok.liquidity_usd)
            fill = tok.price * (1 + slip)
            qty = size * (1 - cfg.fee_pct) / fill
            cash -= size
            positions[tok.symbol] = Position(
                symbol=tok.symbol, entry_tick=tick, entry_price=fill, qty=qty,
                cost_usd=size, peak_price=fill,
                entry_reason=f"scout {score} whale {adj:+.0f} {why}")
            res.events.append(Event(tick, "RISK", "BUY", tok.symbol,
                                    f"${size:.2f} @ {fill:.6f} (slip {slip:.2%}) "
                                    f"scout {score} whale {adj:+.0f}"))
        res.equity_curve.append(round(equity(tokens), 2))

    # ---- force-close at end for clean accounting
    tokens = market.tokens
    for sym in list(positions):
        sell(ticks, tokens[sym], positions[sym], 1.0, "END_OF_RUN")
    final = round(cash, 2)
    if res.equity_curve:
        res.equity_curve[-1] = final
    pnls = [t["realized_pnl"] for t in res.closed_trades]
    peak, max_dd = cfg.initial_capital, 0.0
    for v in res.equity_curve:
        peak = max(peak, v)
        max_dd = min(max_dd, v / peak - 1 if peak else 0.0)
    res.stats = {
        "mode": "demo (synthetic market, not real data)",
        "seed": seed, "ticks": ticks,
        "initial_capital": cfg.initial_capital, "final_equity": final,
        "total_pnl": round(final - cfg.initial_capital, 2),
        "total_return_pct": round((final / cfg.initial_capital - 1) * 100, 2),
        "scanned": scanned, "passed_rug_check": passed, "blocked": blocked,
        "closed_trades": len(pnls),
        "win_rate_pct": round(100 * sum(1 for p in pnls if p > 0) / len(pnls), 1) if pnls else 0.0,
        "avg_trade_pnl": round(statistics.mean(pnls), 2) if pnls else 0.0,
        "best_trade": max(pnls) if pnls else 0.0,
        "worst_trade": min(pnls) if pnls else 0.0,
        "max_drawdown_pct": round(max_dd * 100, 2),
        "halted": halted,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    return res


# ---------------------------------------------------------------- live scan (read-only)
def live_scan(query: str = "SOL", cfg: Config | None = None) -> list[dict]:
    """Read-only DexScreener snapshot scored by Scout + partial RugCheck.
    DexScreener does not provide mint/freeze authority or holder concentration,
    so live results are NEVER auto-traded — they are a watchlist only."""
    cfg = cfg or Config()
    url = "https://api.dexscreener.com/latest/dex/search?q=" + urllib.parse.quote(query)
    req = urllib.request.Request(url, headers={"User-Agent": "paper-mvp/0.1"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    out = []
    for p in (data.get("pairs") or []):
        if p.get("chainId") != "solana":
            continue
        try:
            tok = Token(
                symbol=(p.get("baseToken") or {}).get("symbol", "?"),
                price=float(p.get("priceUsd") or 0),
                liquidity_usd=float((p.get("liquidity") or {}).get("usd") or 0),
                volume_5m_usd=float((p.get("volume") or {}).get("m5") or 0),
                momentum_5m=float((p.get("priceChange") or {}).get("m5") or 0) / 100,
                top10_holder_pct=0.0, lp_locked_pct=1.0,      # unknown -> not checked
                mint_authority=False, freeze_authority=False,  # unknown -> not checked
                whale_net_usd=0.0, age_minutes=9999)
        except (TypeError, ValueError):
            continue
        reasons = [r for r in rug_check(tok, cfg) if "liquidity" in r]
        out.append({"symbol": tok.symbol, "price_usd": tok.price,
                    "liquidity_usd": tok.liquidity_usd, "volume_5m_usd": tok.volume_5m_usd,
                    "momentum_5m_pct": round(tok.momentum_5m * 100, 2),
                    "scout_score": scout_score(tok),
                    "blocked_reasons": reasons,
                    "unchecked": ["mint/freeze authority", "holder concentration", "LP lock"],
                    "url": p.get("url")})
    return sorted(out, key=lambda x: x["scout_score"], reverse=True)[:20]


# ---------------------------------------------------------------- outputs
def write_outputs(res: Result, outdir: Path) -> dict[str, Path]:
    outdir.mkdir(parents=True, exist_ok=True)
    paths = {}
    p = outdir / "summary.json"
    p.write_text(json.dumps({"stats": res.stats, "config": asdict(res.cfg),
                             "closed_trades": res.closed_trades}, indent=2, ensure_ascii=False),
                 encoding="utf-8")
    paths["summary"] = p
    p = outdir / "journal.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["tick", "agent", "action", "symbol", "detail"])
        for e in res.events:
            w.writerow([e.tick, e.agent, e.action, e.symbol, e.detail])
    paths["journal"] = p
    p = outdir / "dashboard.html"
    p.write_text(render_dashboard(res), encoding="utf-8")
    paths["dashboard"] = p
    return paths


def _svg_curve(curve: list[float], w: int = 720, h: int = 180) -> str:
    if len(curve) < 2:
        return ""
    lo, hi = min(curve), max(curve)
    span = (hi - lo) or 1.0
    pts = " ".join(f"{i * w / (len(curve) - 1):.1f},{h - 8 - (v - lo) / span * (h - 16):.1f}"
                   for i, v in enumerate(curve))
    color = "#0a7d4f" if curve[-1] >= curve[0] else "#c0392b"
    return (f'<svg viewBox="0 0 {w} {h}" width="100%"><polyline fill="none" '
            f'stroke="{color}" stroke-width="2" points="{pts}"/></svg>')


def render_dashboard(res: Result) -> str:
    s = res.stats
    esc = html.escape
    cards = "".join(
        f'<div class="card"><div class="k">{esc(k)}</div><div class="v">{esc(str(v))}</div></div>'
        for k, v in [("Final equity", f"${s['final_equity']:,.2f}"),
                     ("Total PnL", f"${s['total_pnl']:+,.2f} ({s['total_return_pct']:+.2f}%)"),
                     ("Scanned / Blocked", f"{s['scanned']} / {s['blocked']}"),
                     ("Closed trades", s["closed_trades"]),
                     ("Win rate", f"{s['win_rate_pct']}%"),
                     ("Max drawdown", f"{s['max_drawdown_pct']}%")])
    trades = "".join(
        f"<tr><td>{esc(t['symbol'])}</td><td>{t['entry_tick']}→{t['exit_tick']}</td>"
        f"<td class='{'pos' if t['realized_pnl'] >= 0 else 'neg'}'>${t['realized_pnl']:+.2f}</td>"
        f"<td>{esc(t['reason'])}</td></tr>" for t in res.closed_trades) or \
        "<tr><td colspan='4'>No closed trades</td></tr>"
    log = "\n".join(f"[{e.tick:>3}] {e.agent:<5} {e.action:<7} {e.symbol:<8} {e.detail}"
                    for e in res.events[-120:])
    return f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI Trading Paper MVP</title><style>
body{{font-family:system-ui,sans-serif;margin:24px;background:#f7f8fa;color:#14202e}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}}
.card{{background:#fff;border:1px solid #dde3ea;border-radius:12px;padding:14px}}
.k{{font-size:12px;color:#66788c}}.v{{font-size:20px;font-weight:700;margin-top:4px}}
.panel{{background:#fff;border:1px solid #dde3ea;border-radius:12px;padding:16px;margin-top:16px}}
table{{width:100%;border-collapse:collapse}}td,th{{padding:6px 8px;border-bottom:1px solid #edf0f4;text-align:left}}
.pos{{color:#0a7d4f}}.neg{{color:#c0392b}}pre{{overflow:auto;font-size:12px;line-height:1.5}}
.warn{{background:#fff7e6;border:1px solid #f0d9a0;border-radius:12px;padding:12px;margin-top:16px}}
</style></head><body>
<h1>AI Trading Paper MVP</h1>
<p>Scout → RugCheck → Whale → <b>Risk veto</b> → Paper → Exit → Journal</p>
<div class="cards">{cards}</div>
<div class="panel"><h2>Equity curve</h2>{_svg_curve(res.equity_curve)}</div>
<div class="panel"><h2>Closed trades</h2><table>
<tr><th>Symbol</th><th>Ticks</th><th>PnL</th><th>Exit reason</th></tr>{trades}</table></div>
<div class="panel"><h2>Agent log (last 120)</h2><pre>{esc(log)}</pre></div>
<div class="warn"><b>模擬盤提醒：</b>{esc(s['mode'])}。結果不代表真實市場表現，
更不是收益保證。實盤前必須用真實資料長時間驗證滑點、流動性與最大回撤。</div>
</body></html>"""


# ---------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AI trading paper-trading MVP (no real orders)")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--ticks", type=int, default=240)
    ap.add_argument("--capital", type=float, default=1000.0)
    ap.add_argument("--outdir", default=str(Path(__file__).parent / "output"))
    ap.add_argument("--live-scan", metavar="QUERY", nargs="?", const="SOL",
                    help="read-only DexScreener watchlist scan (never trades)")
    args = ap.parse_args(argv)
    cfg = Config(initial_capital=args.capital)

    if args.live_scan:
        try:
            rows = live_scan(args.live_scan, cfg)
        except Exception as e:  # network/API failure must be explicit
            print(f"live scan failed: {e}", file=sys.stderr)
            return 2
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        print("\nNOTE: watchlist only — mint/freeze/holder/LP checks not available "
              "from DexScreener, so nothing here is approved to trade.", file=sys.stderr)
        return 0

    res = run_demo(cfg, seed=args.seed, ticks=args.ticks)
    paths = write_outputs(res, Path(args.outdir))
    print(json.dumps(res.stats, indent=2, ensure_ascii=False))
    for name, p in paths.items():
        print(f"{name}: {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
