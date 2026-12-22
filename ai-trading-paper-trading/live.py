#!/usr/bin/env python3
"""
Live paper trading on real Solana on-chain / DEX data. PAPER ONLY:
no wallet, no private keys, no signing, no real orders.

Data sources (all public, read-only, no API key):
  - GeckoTerminal : new/trending Solana pools, price, liquidity, volume, txns
  - DexScreener   : fallback discovery + pair data
  - RugCheck      : mint/freeze authority, top holders, LP locked %, risk score
  - Solana RPC    : independent authority + holder-concentration verification

Fail-closed rule: if any required risk datum is missing, the token is
BLOCKED. Unknown is never treated as safe.
"""
from __future__ import annotations

import argparse
import base64
import csv
import html
import json
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from app import Config, Token, risk_decision, rug_check, scout_score, slippage_pct, whale_score

BASE = Path(__file__).parent
STATE_PATH = BASE / "output" / "live_state.json"
JOURNAL_PATH = BASE / "output" / "live_journal.csv"
DASH_PATH = BASE / "output" / "live_dashboard.html"
SOLANA_RPCS = ["https://solana-rpc.publicnode.com",
               "https://api.mainnet-beta.solana.com"]
UA = {"User-Agent": "paper-mvp/0.2 (read-only paper trading)",
      "Accept": "application/json"}


class RateLimited(Exception):
    pass


def http_json(url: str, data: bytes | None = None, timeout: float = 25.0):
    headers = dict(UA)
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RateLimited(url) from e
        raise


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def fnum(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------- discovery
def _gecko_token(pool: dict) -> Token | None:
    a = pool.get("attributes") or {}
    rel = ((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}
    mint = str(rel.get("id", "")).removeprefix("solana_")
    price = fnum(a.get("base_token_price_usd"))
    if not mint or price <= 0:
        return None
    vol = a.get("volume_usd") or {}
    chg = a.get("price_change_percentage") or {}
    txns = (a.get("transactions") or {}).get("m5") or {}
    buys, sells = fnum(txns.get("buys")), fnum(txns.get("sells"))
    vol5 = fnum(vol.get("m5")) or fnum(vol.get("h1")) / 12
    # Whale proxy: net buy pressure scaled by 5m volume (labelled estimate).
    whale = vol5 * (buys - sells) / (buys + sells) if (buys + sells) > 0 else 0.0
    age = 9999.0
    created = a.get("pool_created_at")
    if created:
        try:
            age = max(0.0, (datetime.now(timezone.utc)
                            - datetime.fromisoformat(created.replace("Z", "+00:00"))
                            ).total_seconds() / 60)
        except ValueError:
            pass
    name = str(a.get("name", "?")).split("/")[0].strip() or "?"
    return Token(symbol=name[:16], price=price,
                 liquidity_usd=fnum(a.get("reserve_in_usd")),
                 volume_5m_usd=vol5,
                 momentum_5m=fnum(chg.get("m5")) / 100,
                 top10_holder_pct=1.0, lp_locked_pct=0.0,      # unknown until RugCheck
                 mint_authority=True, freeze_authority=True,    # fail-closed defaults
                 whale_net_usd=whale, age_minutes=age,
                 mint=mint, pair_url=f"https://www.geckoterminal.com/solana/pools/{a.get('address','')}")


def discover_gecko(limit_pages: int = 3) -> list[Token]:
    out: dict[str, Token] = {}
    for kind in ("new_pools", "trending_pools"):
        for page in range(1, limit_pages + 1):
            url = (f"https://api.geckoterminal.com/api/v2/networks/solana/{kind}"
                   f"?page={page}")
            data = http_json(url, timeout=20)
            for pool in data.get("data") or []:
                tok = _gecko_token(pool)
                if tok and (tok.mint not in out
                            or tok.liquidity_usd > out[tok.mint].liquidity_usd):
                    out[tok.mint] = tok
            time.sleep(0.3)
    return list(out.values())


def discover_dexscreener() -> list[Token]:
    mints: list[str] = []
    for url in ("https://api.dexscreener.com/token-profiles/latest/v1",
                "https://api.dexscreener.com/token-boosts/latest/v1"):
        data = http_json(url, timeout=30)
        for row in data if isinstance(data, list) else []:
            if row.get("chainId") == "solana" and row.get("tokenAddress"):
                mints.append(row["tokenAddress"])
    return fetch_dex_pairs(sorted(set(mints))[:60])


def fetch_dex_pairs(mints: list[str]) -> list[Token]:
    out: dict[str, Token] = {}
    for i in range(0, len(mints), 30):
        batch = ",".join(mints[i:i + 30])
        data = http_json(f"https://api.dexscreener.com/tokens/v1/solana/{batch}",
                         timeout=30)
        pairs = data if isinstance(data, list) else (data.get("pairs") or [])
        for p in pairs:
            base = p.get("baseToken") or {}
            mint, price = base.get("address", ""), fnum(p.get("priceUsd"))
            if not mint or price <= 0:
                continue
            txns = (p.get("txns") or {}).get("m5") or {}
            buys, sells = fnum(txns.get("buys")), fnum(txns.get("sells"))
            vol5 = fnum((p.get("volume") or {}).get("m5"))
            age = 9999.0
            if p.get("pairCreatedAt"):
                age = max(0.0, (time.time() * 1000 - fnum(p["pairCreatedAt"])) / 60000)
            tok = Token(symbol=str(base.get("symbol", "?"))[:16], price=price,
                        liquidity_usd=fnum((p.get("liquidity") or {}).get("usd")),
                        volume_5m_usd=vol5,
                        momentum_5m=fnum((p.get("priceChange") or {}).get("m5")) / 100,
                        top10_holder_pct=1.0, lp_locked_pct=0.0,
                        mint_authority=True, freeze_authority=True,
                        whale_net_usd=(vol5 * (buys - sells) / (buys + sells)
                                       if (buys + sells) > 0 else 0.0),
                        age_minutes=age, mint=mint, pair_url=p.get("url", ""))
            if mint not in out or tok.liquidity_usd > out[mint].liquidity_usd:
                out[mint] = tok
    return list(out.values())


# --------------------------------------------------------------- on-chain risk
def rugcheck_report(mint: str) -> dict:
    """Full RugCheck report + summary. Raises on failure (caller blocks)."""
    full = http_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report", timeout=20)
    time.sleep(0.35)  # free tier ~3 req/s; stay well under
    summary = http_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary",
                        timeout=20)
    return {"full": full, "summary": summary, "fetched_at": now_iso()}


def apply_rugcheck(tok: Token, report: dict) -> dict:
    """Fill risk fields on tok from RugCheck. Returns extracted facts.
    Missing fields stay at fail-closed defaults and are reported."""
    full, summary = report.get("full") or {}, report.get("summary") or {}
    token_info = full.get("token") or {}
    facts: dict = {"source": "rugcheck", "missing": []}
    if "mintAuthority" in token_info:
        tok.mint_authority = bool(token_info.get("mintAuthority"))
    else:
        facts["missing"].append("mintAuthority")
    if "freezeAuthority" in token_info:
        tok.freeze_authority = bool(token_info.get("freezeAuthority"))
    else:
        facts["missing"].append("freezeAuthority")
    holders = full.get("topHolders") or []
    if holders:
        # Exclude pool vault accounts (markets[].liquidityA/B): the pool itself
        # is usually the largest "holder" and is not insider concentration.
        pool_accounts = set()
        for m in full.get("markets") or []:
            if isinstance(m, dict):
                pool_accounts.update(x for x in (m.get("liquidityA"),
                                                 m.get("liquidityB")) if x)
        real = [h for h in holders if isinstance(h, dict)
                and h.get("address") not in pool_accounts]
        facts["excluded_pool_accounts"] = len(holders) - len(real)
        # RugCheck pct is a percentage (e.g. 12.5 = 12.5%).
        pcts = [fnum(h.get("pct")) for h in real[:10]]
        tok.top10_holder_pct = min(1.0, sum(pcts) / 100) if pcts else 1.0
        facts["top10_pct"] = round(tok.top10_holder_pct * 100, 2)
    else:
        facts["missing"].append("topHolders")
    if "lpLockedPct" in summary:
        tok.lp_locked_pct = max(0.0, min(1.0, fnum(summary.get("lpLockedPct")) / 100))
        facts["lp_locked_pct"] = round(tok.lp_locked_pct * 100, 2)
    else:
        facts["missing"].append("lpLockedPct")
    facts["score_normalised"] = summary.get("score_normalised")
    facts["risks"] = [r.get("name") for r in (summary.get("risks") or [])
                      if isinstance(r, dict)]
    return facts


def rpc(method: str, params: list):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                          "params": params}).encode()
    last_err: Exception | None = None
    for endpoint in SOLANA_RPCS:
        try:
            data = http_json(endpoint, data=payload, timeout=20)
        except Exception as e:  # try next public endpoint
            last_err = e
            continue
        if data.get("error"):
            raise RuntimeError(f"RPC {method}: {data['error']}")
        return data.get("result")
    raise RuntimeError(f"all RPC endpoints failed: {last_err}")


def rpc_mint_authorities(mint: str) -> tuple[bool, bool]:
    """Parse SPL Mint account directly from chain (independent verification).
    Layout: mint_authority COption (4+32) | supply u64 | decimals u8 |
    is_initialized u8 | freeze_authority COption (4+32)."""
    result = rpc("getAccountInfo", [mint, {"encoding": "base64"}])
    value = (result or {}).get("value")
    if not value:
        raise RuntimeError("mint account not found")
    raw = base64.b64decode(value["data"][0])
    if len(raw) < 82:
        raise RuntimeError(f"mint account too short: {len(raw)} bytes")
    mint_auth = struct.unpack_from("<I", raw, 0)[0] != 0
    freeze_auth = struct.unpack_from("<I", raw, 46)[0] != 0
    return mint_auth, freeze_auth


def rpc_top10_pct(mint: str) -> float:
    """Top-10 token-account share of supply. Note: pool vaults can appear
    here, so this is a conservative (overstated) concentration estimate."""
    supply = rpc("getTokenSupply", [mint])
    total = fnum(((supply or {}).get("value") or {}).get("uiAmount"))
    largest = rpc("getTokenLargestAccounts", [mint])
    accounts = (largest or {}).get("value") or []
    if total <= 0 or not accounts:
        raise RuntimeError("supply/largest accounts unavailable")
    return min(1.0, sum(fnum(a.get("uiAmount")) for a in accounts[:10]) / total)


# --------------------------------------------------------------- live paper engine
@dataclass
class LivePosition:
    mint: str
    symbol: str
    entry_time: str
    entry_price: float
    qty: float
    cost_usd: float
    peak_price: float
    tp1_done: bool = False
    tp2_done: bool = False
    realized_pnl: float = 0.0
    pair_url: str = ""


@dataclass
class LiveState:
    cash: float
    initial_capital: float
    day: str = ""
    day_start_equity: float = 0.0
    positions: dict = field(default_factory=dict)      # mint -> LivePosition dict
    closed_trades: list = field(default_factory=list)
    equity_history: list = field(default_factory=list) # [iso, equity]
    cooldown_until: dict = field(default_factory=dict) # mint -> epoch
    rug_cache: dict = field(default_factory=dict)      # mint -> {report, epoch}
    stats: dict = field(default_factory=dict)

    @classmethod
    def load(cls, cfg: Config) -> "LiveState":
        if STATE_PATH.exists():
            raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            return cls(**raw)
        return cls(cash=cfg.initial_capital, initial_capital=cfg.initial_capital)

    def save(self):
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False),
                              encoding="utf-8")


def log_event(agent: str, action: str, symbol: str, detail: str):
    JOURNAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    new = not JOURNAL_PATH.exists()
    with JOURNAL_PATH.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_utc", "agent", "action", "symbol", "detail"])
        w.writerow([now_iso(), agent, action, symbol, detail])
    print(f"{agent:<5} {action:<7} {symbol:<10} {detail}")


def _sell(state: LiveState, cfg: Config, pos: LivePosition, tok: Token,
          fraction: float, reason: str):
    qty = pos.qty * fraction
    gross = qty * tok.price
    slip = slippage_pct(gross, tok.liquidity_usd)
    proceeds = gross * (1 - slip - cfg.fee_pct)
    cost_part = pos.cost_usd * fraction
    pnl = proceeds - cost_part
    state.cash += proceeds
    pos.qty -= qty
    pos.cost_usd -= cost_part
    pos.realized_pnl += pnl
    log_event("EXIT", "SELL", pos.symbol,
              f"{reason}: sold {fraction:.0%} @ {tok.price:.8f} pnl ${pnl:+.2f} "
              f"(slip {slip:.2%}) mint={pos.mint}")
    if pos.qty <= 1e-12 or fraction >= 0.999:
        state.closed_trades.append({
            "symbol": pos.symbol, "mint": pos.mint, "entry_time": pos.entry_time,
            "exit_time": now_iso(), "entry_price": pos.entry_price,
            "exit_price": tok.price, "realized_pnl": round(pos.realized_pnl, 2),
            "reason": reason})
        state.positions.pop(pos.mint, None)
        state.cooldown_until[pos.mint] = time.time() + 3600


def run_cycle(cfg: Config, max_candidates: int = 25, verify_rpc: bool = True) -> dict:
    state = LiveState.load(cfg)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    prices: dict[str, Token] = {}

    # ---- refresh open positions first (exits before entries, always)
    if state.positions:
        try:
            for tok in fetch_dex_pairs(list(state.positions)):
                prices[tok.mint] = tok
        except Exception as e:
            log_event("DATA", "ERROR", "-", f"position price refresh failed: {e}")
    for mint in list(state.positions):
        pos = LivePosition(**state.positions[mint])
        tok = prices.get(mint)
        if tok is None:
            log_event("DATA", "STALE", pos.symbol,
                      "no live price this cycle — holding, not guessing")
            state.positions[mint] = asdict(pos)
            continue
        pos.peak_price = max(pos.peak_price, tok.price)
        ret = tok.price / pos.entry_price - 1
        held_min = (datetime.now(timezone.utc)
                    - datetime.fromisoformat(pos.entry_time)).total_seconds() / 60
        if ret <= cfg.stop_loss_pct:
            _sell(state, cfg, pos, tok, 1.0, "STOP_LOSS")
        elif tok.liquidity_usd < cfg.min_liquidity_usd * 0.5:
            _sell(state, cfg, pos, tok, 1.0, "LIQUIDITY_COLLAPSE")
        elif not pos.tp1_done and ret >= cfg.take_profit_1_pct:
            pos.tp1_done = True
            _sell(state, cfg, pos, tok, 0.5, "TP1 scale 50% (breakeven armed)")
        elif pos.tp1_done and not pos.tp2_done and ret >= cfg.take_profit_2_pct:
            pos.tp2_done = True
            _sell(state, cfg, pos, tok, 0.5, "TP2 scale 50%")
        elif pos.tp1_done and tok.price <= pos.entry_price * 1.01:
            _sell(state, cfg, pos, tok, 1.0, "BREAKEVEN_STOP")
        elif pos.tp1_done and tok.price <= pos.peak_price * (1 - cfg.trailing_stop_pct):
            _sell(state, cfg, pos, tok, 1.0, "TRAILING_STOP")
        elif held_min >= cfg.max_hold_minutes:
            _sell(state, cfg, pos, tok, 1.0, "TIME_STOP")
        else:
            log_event("EXIT", "HOLD", pos.symbol,
                      f"ret {ret:+.1%} held {held_min:.0f}m")
        if mint in state.positions:
            state.positions[mint] = asdict(pos)

    equity = state.cash + sum(
        LivePosition(**p).qty * prices[m].price
        for m, p in state.positions.items() if m in prices)
    if state.day != today:
        state.day, state.day_start_equity = today, equity
    day_pnl_pct = equity / state.day_start_equity - 1 if state.day_start_equity else 0.0

    # ---- discovery
    discovered: list[Token] = []
    errors = []
    try:
        discovered = discover_gecko()
    except Exception as e:
        errors.append(f"geckoterminal: {e}")
    if len(discovered) < 10:
        try:
            known = {t.mint for t in discovered}
            discovered += [t for t in discover_dexscreener() if t.mint not in known]
        except Exception as e:
            errors.append(f"dexscreener: {e}")
    for e in errors:
        log_event("DATA", "ERROR", "-", e)

    candidates = sorted(
        (t for t in discovered
         if t.mint not in state.positions
         and state.cooldown_until.get(t.mint, 0) < time.time()
         and t.liquidity_usd >= cfg.min_liquidity_usd),
        key=scout_score, reverse=True)[:max_candidates]

    scanned = blocked = entered = skipped = 0
    for tok in candidates:
        scanned += 1
        score = scout_score(tok)
        if score < 30:
            # Not remotely tradeable; don't spend RugCheck quota on it.
            skipped += 1
            log_event("SCOUT", "PASS", tok.symbol,
                      f"scout {score} < 30 — skipped rugcheck")
            continue
        # RugCheck (cached 10 min), fail-closed on any error/missing field.
        cached = state.rug_cache.get(tok.mint)
        if cached and time.time() - cached.get("epoch", 0) < 600:
            report = cached["report"]
        else:
            try:
                report = rugcheck_report(tok.mint)
                state.rug_cache[tok.mint] = {"report": report, "epoch": time.time()}
            except RateLimited:
                log_event("RUG", "BLOCKED", tok.symbol, "rugcheck rate-limited — stopping scan")
                blocked += 1
                break
            except Exception as e:
                blocked += 1
                log_event("RUG", "BLOCKED", tok.symbol,
                          f"rugcheck unavailable ({e}) — fail-closed mint={tok.mint}")
                continue
        facts = apply_rugcheck(tok, report)
        reasons = rug_check(tok, cfg)
        if facts["missing"]:
            reasons.append("missing data: " + ",".join(facts["missing"]))
        score_norm = facts.get("score_normalised")
        if score_norm is None or fnum(score_norm, 999) > cfg.max_rugcheck_score:
            reasons.append(f"rugcheck score {score_norm} > {cfg.max_rugcheck_score}")
        # Independent on-chain verification of authorities.
        if verify_rpc and not reasons:
            try:
                m_auth, f_auth = rpc_mint_authorities(tok.mint)
                if m_auth != tok.mint_authority or f_auth != tok.freeze_authority:
                    reasons.append("RPC authority mismatch vs RugCheck")
                if m_auth:
                    reasons.append("RPC: mint authority present")
                if f_auth:
                    reasons.append("RPC: freeze authority present")
            except Exception as e:
                reasons.append(f"RPC verification unavailable ({e}) — fail-closed")
        if reasons:
            blocked += 1
            log_event("RUG", "BLOCKED", tok.symbol,
                      f"scout {score} liq ${tok.liquidity_usd:,.0f}: "
                      + "; ".join(reasons) + f" mint={tok.mint}")
            continue
        adj = whale_score(tok)
        ok, size, why = risk_decision(tok, cfg, equity, len(state.positions),
                                      day_pnl_pct, score + adj)
        if not ok:
            log_event("RISK", "PASS", tok.symbol, f"scout {score} whale {adj:+.0f}: {why}")
            continue
        size = min(size, state.cash * 0.95)
        if size < 10:
            continue
        slip = slippage_pct(size, tok.liquidity_usd)
        fill = tok.price * (1 + slip)
        pos = LivePosition(mint=tok.mint, symbol=tok.symbol, entry_time=now_iso(),
                           entry_price=fill, qty=size * (1 - cfg.fee_pct) / fill,
                           cost_usd=size, peak_price=fill, pair_url=tok.pair_url)
        state.cash -= size
        state.positions[tok.mint] = asdict(pos)
        entered += 1
        log_event("RISK", "BUY", tok.symbol,
                  f"${size:.2f} @ {fill:.8f} (slip {slip:.2%}) scout {score} "
                  f"whale {adj:+.0f} rugscore {score_norm} "
                  f"top10 {facts.get('top10_pct')}% lpLocked {facts.get('lp_locked_pct')}% "
                  f"mint={tok.mint}")

    equity = state.cash + sum(
        LivePosition(**p).qty * prices[m].price
        for m, p in state.positions.items() if m in prices) \
        + sum(LivePosition(**p).cost_usd
              for m, p in state.positions.items() if m not in prices)
    state.equity_history.append([now_iso(), round(equity, 2)])
    state.equity_history = state.equity_history[-5000:]
    state.stats = {
        "updated_at": now_iso(), "equity": round(equity, 2),
        "cash": round(state.cash, 2), "open_positions": len(state.positions),
        "closed_trades": len(state.closed_trades),
        "total_pnl": round(equity - state.initial_capital, 2),
        "day_pnl_pct": round(day_pnl_pct * 100, 2),
        "last_cycle": {"discovered": len(discovered), "scanned": scanned,
                       "blocked": blocked, "entered": entered,
                       "skipped_low_score": skipped, "errors": errors},
    }
    if len(state.rug_cache) > 50:  # keep state file bounded
        for mint in sorted(state.rug_cache,
                           key=lambda m: state.rug_cache[m].get("epoch", 0))[:-50]:
            state.rug_cache.pop(mint)
    state.save()
    render_live_dashboard(state)
    return state.stats


def render_live_dashboard(state: LiveState):
    s = state.stats
    esc = html.escape
    pos_rows = "".join(
        f"<tr><td>{esc(p['symbol'])}</td><td>${p['cost_usd']:.2f}</td>"
        f"<td>{p['entry_price']:.8f}</td><td>{esc(p['entry_time'][:19])}</td>"
        f"<td><a href='{esc(p.get('pair_url',''))}'>pair</a></td></tr>"
        for p in state.positions.values()) or "<tr><td colspan='5'>No open positions</td></tr>"
    trade_rows = "".join(
        f"<tr><td>{esc(t['symbol'])}</td>"
        f"<td class='{'pos' if t['realized_pnl'] >= 0 else 'neg'}'>${t['realized_pnl']:+.2f}</td>"
        f"<td>{esc(t['reason'])}</td><td>{esc(t['exit_time'][:19])}</td></tr>"
        for t in state.closed_trades[-50:]) or "<tr><td colspan='4'>No closed trades yet</td></tr>"
    curve = [v for _, v in state.equity_history]
    svg = ""
    if len(curve) >= 2:
        lo, hi, w, h = min(curve), max(curve), 720, 160
        span = (hi - lo) or 1.0
        pts = " ".join(f"{i*w/(len(curve)-1):.1f},{h-8-(v-lo)/span*(h-16):.1f}"
                       for i, v in enumerate(curve))
        svg = (f'<svg viewBox="0 0 {w} {h}" width="100%"><polyline fill="none" '
               f'stroke="#2563eb" stroke-width="2" points="{pts}"/></svg>')
    DASH_PATH.parent.mkdir(parents=True, exist_ok=True)
    DASH_PATH.write_text(f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Live Paper Trading</title><style>
body{{font-family:system-ui,sans-serif;margin:24px;background:#f7f8fa;color:#14202e}}
.panel{{background:#fff;border:1px solid #dde3ea;border-radius:12px;padding:16px;margin-top:16px}}
table{{width:100%;border-collapse:collapse}}td,th{{padding:6px 8px;border-bottom:1px solid #edf0f4;text-align:left}}
.pos{{color:#0a7d4f}}.neg{{color:#c0392b}}.warn{{background:#fff7e6;border:1px solid #f0d9a0;border-radius:12px;padding:12px;margin-top:16px}}
</style></head><body><h1>即時模擬盤（真實鏈上資料）</h1>
<p>更新：{esc(str(s.get('updated_at','')))}｜權益 ${s.get('equity',0):,.2f}｜
現金 ${s.get('cash',0):,.2f}｜總損益 ${s.get('total_pnl',0):+,.2f}｜
持倉 {s.get('open_positions',0)}｜已平倉 {s.get('closed_trades',0)}</p>
<div class="panel"><h2>Equity</h2>{svg or '<p>尚無足夠歷史</p>'}</div>
<div class="panel"><h2>Open positions</h2><table>
<tr><th>Symbol</th><th>Cost</th><th>Entry</th><th>Since (UTC)</th><th></th></tr>{pos_rows}</table></div>
<div class="panel"><h2>Closed trades</h2><table>
<tr><th>Symbol</th><th>PnL</th><th>Reason</th><th>Exit (UTC)</th></tr>{trade_rows}</table></div>
<div class="warn"><b>模擬盤：</b>資料來自 GeckoTerminal / DexScreener / RugCheck / Solana RPC，
但沒有真實下單。模擬成交未包含真實 MEV、優先費與賣不掉的極端情況，結果不可直接推論實盤。</div>
</body></html>""", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live paper trading (real data, no real orders)")
    ap.add_argument("--once", action="store_true", help="run one cycle (default)")
    ap.add_argument("--loop", action="store_true", help="keep cycling")
    ap.add_argument("--interval", type=int, default=120, help="seconds between cycles")
    ap.add_argument("--cycles", type=int, default=0, help="max cycles in loop (0=forever)")
    ap.add_argument("--capital", type=float, default=1000.0)
    ap.add_argument("--max-candidates", type=int, default=25)
    ap.add_argument("--no-rpc-verify", action="store_true",
                    help="skip Solana RPC authority verification (not recommended)")
    ap.add_argument("--reset", action="store_true", help="reset paper account state")
    args = ap.parse_args(argv)
    cfg = Config(initial_capital=args.capital)
    if args.reset and STATE_PATH.exists():
        STATE_PATH.unlink()
        print("paper state reset")
    cycle = 0
    while True:
        cycle += 1
        print(f"--- cycle {cycle} {now_iso()} ---")
        try:
            stats = run_cycle(cfg, max_candidates=args.max_candidates,
                              verify_rpc=not args.no_rpc_verify)
            print(json.dumps(stats, indent=2, ensure_ascii=False))
        except RateLimited as e:
            print(f"rate limited: {e} — backing off", file=sys.stderr)
            if not args.loop:
                return 2
        except Exception as e:
            print(f"cycle failed: {type(e).__name__}: {e}", file=sys.stderr)
            if not args.loop:
                return 1
        if not args.loop or (args.cycles and cycle >= args.cycles):
            return 0
        time.sleep(max(30, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
