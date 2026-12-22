#!/usr/bin/env python3
"""
GitHub Actions 版雙模擬盤引擎：鏈上代幣原版 vs 對照版（A/B）。

- 每 5 分鐘由 GitHub Actions 執行一次（見 .github/workflows/paper-trading.yml）
- 兩個帳戶看同一份候選名單、同一份安全檢查結果，唯一差異是 Whale 加分上限：
  原版 +20、對照版 +10（扣分下限兩邊同為 -20）。這樣差距才能歸因於封頂本身。
- 每筆候選同時記錄 Whale 未封頂分與 +10 封頂分（雙分數紀錄）。
- SOL 鏈：GeckoTerminal 發現 + RugCheck + Solana RPC 驗證（重用 live.py）
- ETH 鏈：GeckoTerminal 發現 + GoPlus 安全檢查
- Fail-closed：安全資料缺失或 API 失敗一律擋下，不把「未知」當安全。
- 純模擬：不接錢包、無私鑰、不下真單。狀態存在 data/state.json，由 Actions commit 回 repo。
- 注意：Actions 版沒有每 1 分鐘持倉監控，出場檢查跟掃描一樣每 5 分鐘一次。
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from app import Config, Token, risk_decision, rug_check, scout_score, slippage_pct, whale_score
from live import (RateLimited, apply_rugcheck, discover_gecko, fetch_dex_pairs,
                  fnum, http_json, now_iso, rpc_mint_authorities, rugcheck_report)

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "data" / "state.json"
SETTINGS_PATH = ROOT / "data" / "settings.json"
CFG = Config()
ENTRY_SCORE = 55.0
MAX_CANDIDATES = 15          # 每輪最多評估的候選數
MAX_SAFETY_CHECKS = 10       # 每輪最多做的安全檢查數（兩帳戶共用同一份結果）
COOLDOWN_SEC = 3600          # 平倉後同一代幣冷卻 1 小時

ACCOUNTS = {
    "original": {"label": "鏈上代幣模擬盤（原版）", "whale_cap": 20.0},
    "control": {"label": "鏈上代幣模擬盤（對照版）", "whale_cap": 10.0},
}


def capped_whale(whale: float, cap: float) -> float:
    """Whale 加分封頂；扣分下限固定 -20。"""
    return round(max(-20.0, min(cap, whale)), 1)


# ---------------------------------------------------------------- settings
def normalize_settings(raw) -> dict:
    """選幣設定：mode=auto（AI 自選掃描）或 manual（只跑 watchlist 裡的幣）。"""
    raw = raw if isinstance(raw, dict) else {}
    mode = raw.get("mode") if raw.get("mode") in ("auto", "manual") else "auto"
    watchlist, seen = [], set()
    for item in raw.get("watchlist") or []:
        if not isinstance(item, dict):
            continue
        chain = str(item.get("chain", "")).upper()
        mint = str(item.get("mint", "")).strip()
        if chain == "ETH":
            mint = mint.lower()
        if chain == "COIN":
            mint = mint.upper().removesuffix("-USD")
            if not re.fullmatch(r"[A-Z0-9]{2,10}", mint):
                continue
        if chain not in ("SOL", "ETH", "COIN") or not mint or f"{chain}:{mint}" in seen:
            continue
        seen.add(f"{chain}:{mint}")
        watchlist.append({"chain": chain, "mint": mint,
                          "symbol": (mint if chain == "COIN"
                                     else str(item.get("symbol", ""))[:16])})
    return {"mode": mode, "watchlist": watchlist[:20]}


def load_settings() -> dict:
    if SETTINGS_PATH.exists():
        try:
            return normalize_settings(json.loads(SETTINGS_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return {"mode": "auto", "watchlist": []}


def parse_tokens_arg(text: str) -> list[dict]:
    """解析 'SOL:mint,ETH:0x...' 格式（GitHub Actions 手動執行用）。"""
    items = []
    for part in (text or "").split(","):
        part = part.strip()
        if ":" in part:
            chain, mint = part.split(":", 1)
            items.append({"chain": chain, "mint": mint})
    return normalize_settings({"mode": "manual", "watchlist": items})["watchlist"]


# ------------------------------------------------------------------ state
@dataclass
class Account:
    cash: float = 1000.0
    initial_capital: float = 1000.0
    positions: dict = field(default_factory=dict)     # "CHAIN:mint" -> position dict
    closed_trades: list = field(default_factory=list)
    equity_history: list = field(default_factory=list)  # [[iso, equity], ...]
    cooldown_until: dict = field(default_factory=dict)
    day: str = ""
    day_start_equity: float = 0.0
    stats: dict = field(default_factory=dict)


@dataclass
class State:
    accounts: dict = field(default_factory=dict)      # key -> Account dict
    decisions: list = field(default_factory=list)     # 最近一輪候選決策（含雙分數）
    safety_cache: dict = field(default_factory=dict)  # "CHAIN:mint" -> {epoch, reasons, facts}
    updated_at: str = ""
    cycle: int = 0
    last_cycle: dict = field(default_factory=dict)

    @classmethod
    def load(cls) -> "State":
        if STATE_PATH.exists():
            raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            return cls(**raw)
        return cls(accounts={k: asdict(Account()) for k in ACCOUNTS})

    def save(self):
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False),
                              encoding="utf-8")


def account_equity(acc: Account, prices: dict) -> float:
    total = acc.cash
    for key, pos in acc.positions.items():
        tok = prices.get(key)
        total += pos["qty"] * tok.price if tok else pos["cost_usd"]
    return total


# ------------------------------------------------------------- mainstream
# 主流幣本身（BTC、LTC、ETH、SOL、DOGE…，Coinbase 美元現貨）：
# 波動比鏈上小代幣小很多，所以用獨立參數（沿用主流幣模擬盤設定），只做多。
COIN_PARAMS = {"entry_score": 35.0, "stop_pct": -0.04, "tp1_pct": 0.06,
               "tp2_pct": 0.12, "trailing_pct": 0.03, "max_hold_minutes": 1440.0}
TOKEN_PARAMS = {"entry_score": ENTRY_SCORE, "stop_pct": CFG.stop_loss_pct,
                "tp1_pct": CFG.take_profit_1_pct, "tp2_pct": CFG.take_profit_2_pct,
                "trailing_pct": CFG.trailing_stop_pct,
                "max_hold_minutes": CFG.max_hold_minutes}


def mainstream_score(mom_5m: float, mom_1h: float, vol_ratio: float) -> float:
    """主流幣做多分 0..100：1 小時動能為主、5 分鐘動能與量能輔助。"""
    score = (max(0.0, min(50.0, mom_1h * 2500))       # 1h +2% -> 50
             + max(0.0, min(30.0, mom_5m * 3000))     # 5m +1% -> 30
             + max(0.0, min(20.0, (vol_ratio - 0.5) * 20)))
    return round(score, 1)


def fetch_coin(symbol: str) -> Token:
    """Coinbase 公開行情：ticker + 5 分鐘 K 線。查不到就丟例外（fail-closed）。"""
    symbol = symbol.upper()
    ticker = http_json(f"https://api.exchange.coinbase.com/products/{symbol}-USD/ticker",
                       timeout=20)
    price = fnum(ticker.get("price"))
    candles = http_json(
        f"https://api.exchange.coinbase.com/products/{symbol}-USD/candles?granularity=300",
        timeout=20)
    if price <= 0 or not isinstance(candles, list) or len(candles) < 13:
        raise RuntimeError(f"Coinbase {symbol}-USD 行情不足")
    # candle: [time, low, high, open, close, volume]，最新在最前
    close_now = fnum(candles[0][4]) or price
    close_5m = fnum(candles[1][4])
    close_1h = fnum(candles[12][4])
    mom_5m = close_now / close_5m - 1 if close_5m > 0 else 0.0
    mom_1h = close_now / close_1h - 1 if close_1h > 0 else 0.0
    vol_now = fnum(candles[0][5]) * price
    vol_avg = (sum(fnum(c[5]) for c in candles[1:13]) / 12) * price
    vol_ratio = vol_now / vol_avg if vol_avg > 0 else 1.0
    tok = Token(symbol=symbol, price=price, liquidity_usd=10_000_000,
                volume_5m_usd=vol_now, momentum_5m=mom_5m,
                top10_holder_pct=0.0, lp_locked_pct=1.0,
                mint_authority=False, freeze_authority=False,
                whale_net_usd=0.0, age_minutes=9999.0, mint=symbol,
                pair_url=f"https://www.coinbase.com/price/{symbol.lower()}")
    tok.mom_1h = mom_1h          # type: ignore[attr-defined]
    tok.vol_ratio = vol_ratio    # type: ignore[attr-defined]
    return tok


# --------------------------------------------------------------- discovery
def _gecko_eth_token(pool: dict) -> Token | None:
    a = pool.get("attributes") or {}
    rel = ((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}
    mint = str(rel.get("id", "")).removeprefix("eth_").lower()
    price = fnum(a.get("base_token_price_usd"))
    if not mint.startswith("0x") or price <= 0:
        return None
    vol = a.get("volume_usd") or {}
    chg = a.get("price_change_percentage") or {}
    txns = (a.get("transactions") or {}).get("m5") or {}
    buys, sells = fnum(txns.get("buys")), fnum(txns.get("sells"))
    vol5 = fnum(vol.get("m5")) or fnum(vol.get("h1")) / 12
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
                 volume_5m_usd=vol5, momentum_5m=fnum(chg.get("m5")) / 100,
                 top10_holder_pct=1.0, lp_locked_pct=0.0,
                 mint_authority=True, freeze_authority=True,
                 whale_net_usd=whale, age_minutes=age, mint=mint,
                 pair_url=f"https://www.geckoterminal.com/eth/pools/{a.get('address', '')}")


def discover_eth(limit_pages: int = 2) -> list[Token]:
    out: dict[str, Token] = {}
    for kind in ("trending_pools", "new_pools"):
        for page in range(1, limit_pages + 1):
            url = f"https://api.geckoterminal.com/api/v2/networks/eth/{kind}?page={page}"
            data = http_json(url, timeout=20)
            for pool in data.get("data") or []:
                tok = _gecko_eth_token(pool)
                if tok and (tok.mint not in out
                            or tok.liquidity_usd > out[tok.mint].liquidity_usd):
                    out[tok.mint] = tok
            time.sleep(0.3)
    return list(out.values())


def fetch_prices(keys: list[str]) -> dict:
    """持倉價格：DexScreener 分鏈查詢。回傳 {"CHAIN:mint": Token}。"""
    prices: dict[str, Token] = {}
    sol = [k.split(":", 1)[1] for k in keys if k.startswith("SOL:")]
    eth = [k.split(":", 1)[1] for k in keys if k.startswith("ETH:")]
    for key in keys:
        if key.startswith("COIN:"):
            prices[key] = fetch_coin(key.split(":", 1)[1])
    if sol:
        for tok in fetch_dex_pairs(sol):
            prices[f"SOL:{tok.mint}"] = tok
    for i in range(0, len(eth), 30):
        batch = ",".join(eth[i:i + 30])
        data = http_json(f"https://api.dexscreener.com/tokens/v1/ethereum/{batch}",
                         timeout=30)
        pairs = data if isinstance(data, list) else (data.get("pairs") or [])
        for p in pairs:
            base = p.get("baseToken") or {}
            mint, price = str(base.get("address", "")).lower(), fnum(p.get("priceUsd"))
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
                        age_minutes=age, mint=mint,
                        pair_url=p.get("url", ""))
            key = f"ETH:{mint}"
            if key not in prices or tok.liquidity_usd > prices[key].liquidity_usd:
                prices[key] = tok
    return prices


# ------------------------------------------------------------- safety checks
def check_sol(tok: Token) -> tuple[list[str], dict]:
    report = rugcheck_report(tok.mint)
    facts = apply_rugcheck(tok, report)
    reasons = rug_check(tok, CFG)
    if facts["missing"]:
        reasons.append("missing data: " + ",".join(facts["missing"]))
    score_norm = facts.get("score_normalised")
    if score_norm is None or fnum(score_norm, 999) > CFG.max_rugcheck_score:
        reasons.append(f"rugcheck score {score_norm} > {CFG.max_rugcheck_score}")
    if not reasons:
        m_auth, f_auth = rpc_mint_authorities(tok.mint)
        if m_auth != tok.mint_authority or f_auth != tok.freeze_authority:
            reasons.append("RPC authority mismatch vs RugCheck")
        if m_auth:
            reasons.append("RPC: mint authority present")
        if f_auth:
            reasons.append("RPC: freeze authority present")
    return reasons, {"top10_pct": facts.get("top10_pct"),
                     "lp_locked_pct": facts.get("lp_locked_pct"),
                     "rugcheck_score": score_norm}


def check_eth(tok: Token) -> tuple[list[str], dict]:
    data = http_json("https://api.gopluslabs.io/api/v1/token_security/1"
                     f"?contract_addresses={tok.mint}", timeout=20)
    result = (data.get("result") or {}).get(tok.mint)
    if not result:
        return ["GoPlus: no data — fail-closed"], {}
    reasons = []
    for field_name, label in (("is_honeypot", "honeypot"), ("is_mintable", "mintable"),
                              ("hidden_owner", "hidden_owner"),
                              ("owner_change_balance", "owner_change_balance")):
        value = result.get(field_name)
        if value is None or value == "":
            reasons.append(f"GoPlus missing {field_name} — fail-closed")
        elif str(value) == "1":
            reasons.append(f"GoPlus: {label}")
    for tax_field in ("buy_tax", "sell_tax"):
        tax = result.get(tax_field)
        if tax is None or tax == "":
            reasons.append(f"GoPlus missing {tax_field} — fail-closed")
        elif fnum(tax) > 0.10:
            reasons.append(f"GoPlus: {tax_field} {fnum(tax):.0%} > 10%")
    holders = result.get("holders") or []
    top10 = None
    if holders:
        top10 = round(sum(fnum(h.get("percent")) for h in holders[:10]) * 100, 2)
        tok.top10_holder_pct = min(1.0, top10 / 100)
        if tok.top10_holder_pct > CFG.max_top10_holder_pct:
            reasons.append(f"top10 holders {top10}% > {CFG.max_top10_holder_pct:.0%}")
    else:
        reasons.append("GoPlus missing holders — fail-closed")
    tok.mint_authority = str(result.get("is_mintable")) == "1"
    tok.freeze_authority = False
    tok.lp_locked_pct = 1.0  # GoPlus 版不查 LP 鎖定，倉位仍受流動性 1% 上限約束
    return reasons, {"top10_pct": top10, "holder_count": result.get("holder_count")}


# ------------------------------------------------------------------- exits
def sell(acc: Account, key: str, tok: Token, fraction: float, reason: str):
    pos = acc.positions[key]
    qty = pos["qty"] * fraction
    gross = qty * tok.price
    slip = slippage_pct(gross, tok.liquidity_usd)
    proceeds = gross * (1 - slip - CFG.fee_pct)
    cost_part = pos["cost_usd"] * fraction
    pos["realized_pnl"] = round(pos["realized_pnl"] + proceeds - cost_part, 4)
    acc.cash += proceeds
    pos["qty"] -= qty
    pos["cost_usd"] -= cost_part
    if fraction >= 0.999 or pos["qty"] <= 1e-12:
        acc.closed_trades.append({
            "symbol": pos["symbol"], "chain": pos["chain"], "mint": pos["mint"],
            "entry_time": pos["entry_time"], "exit_time": now_iso(),
            "entry_price": pos["entry_price"], "exit_price": tok.price,
            "realized_pnl": round(pos["realized_pnl"], 2), "reason": reason,
            "entry_scout": pos.get("entry_scout"),
            "entry_whale_uncapped": pos.get("entry_whale_uncapped"),
            "entry_whale_capped10": pos.get("entry_whale_capped10"),
        })
        acc.positions.pop(key, None)
        acc.cooldown_until[key] = time.time() + COOLDOWN_SEC


def run_exits(acc: Account, prices: dict):
    for key in list(acc.positions):
        pos = acc.positions[key]
        tok = prices.get(key)
        if tok is None:
            continue  # 抓不到價就持有，不拿舊價出場
        pos["last_price"] = tok.price
        pos["peak_price"] = max(pos["peak_price"], tok.price)
        ret = tok.price / pos["entry_price"] - 1
        held_min = (datetime.now(timezone.utc)
                    - datetime.fromisoformat(pos["entry_time"])).total_seconds() / 60
        prm = pos.get("params") or TOKEN_PARAMS
        if ret <= prm["stop_pct"]:
            sell(acc, key, tok, 1.0, f"STOP_LOSS 停損 {prm['stop_pct']:.0%}")
        elif pos.get("chain") != "COIN" and tok.liquidity_usd < CFG.min_liquidity_usd * 0.5:
            sell(acc, key, tok, 1.0, "LIQUIDITY_COLLAPSE 流動性崩落")
        elif not pos["tp1_done"] and ret >= prm["tp1_pct"]:
            pos["tp1_done"] = True
            sell(acc, key, tok, 0.5, f"TP1 +{prm['tp1_pct']:.0%} 分批止盈 50%")
        elif pos["tp1_done"] and not pos["tp2_done"] and ret >= prm["tp2_pct"]:
            pos["tp2_done"] = True
            sell(acc, key, tok, 0.5, f"TP2 +{prm['tp2_pct']:.0%} 分批止盈")
        elif pos["tp1_done"] and tok.price <= pos["entry_price"] * 1.01:
            sell(acc, key, tok, 1.0, "BREAKEVEN_STOP 保本出場")
        elif pos["tp1_done"] and tok.price <= pos["peak_price"] * (1 - prm["trailing_pct"]):
            sell(acc, key, tok, 1.0, "TRAILING_STOP 移動停利")
        elif held_min >= prm["max_hold_minutes"]:
            sell(acc, key, tok, 1.0, "TIME_STOP 時間停損")


# ------------------------------------------------------------------- cycle
def run_cycle(mode_override: str | None = None,
              tokens_override: list[dict] | None = None) -> dict:
    settings = load_settings()
    if mode_override in ("auto", "manual"):
        settings["mode"] = mode_override
    if tokens_override:
        settings = {"mode": "manual", "watchlist": tokens_override}
    state = State.load()
    accounts = {k: Account(**state.accounts[k]) for k in ACCOUNTS}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    errors: list[str] = []

    # 1) 持倉出場（先出場、後進場）
    held_keys = sorted({k for acc in accounts.values() for k in acc.positions})
    prices: dict[str, Token] = {}
    if held_keys:
        try:
            prices = fetch_prices(held_keys)
        except Exception as e:
            errors.append(f"position prices: {e}")
    for acc in accounts.values():
        run_exits(acc, prices)
        equity = account_equity(acc, prices)
        if acc.day != today:
            acc.day, acc.day_start_equity = today, equity

    # 2) 發現候選（兩帳戶共用同一份名單，A/B 才公平）
    discovered: list[tuple[str, Token]] = []
    if settings["mode"] == "manual":
        # 我選幣：只抓 watchlist 裡的幣（仍要過安全檢查與 55 分門檻，不保證進場）
        keys = [f"{w['chain']}:{w['mint']}" for w in settings["watchlist"]]
        try:
            found = fetch_prices(keys)
        except Exception as e:
            found = {}
            errors.append(f"watchlist prices: {e}")
        for w in settings["watchlist"]:
            tok = found.get(f"{w['chain']}:{w['mint']}")
            if tok is None:
                errors.append(f"watchlist not found: {w['chain']}:{w['mint']}")
            else:
                if w.get("symbol"):
                    tok.symbol = w["symbol"]
                discovered.append((w["chain"], tok))
    else:
        # AI 自選：掃描 SOL / ETH 鏈熱門與新池
        try:
            discovered += [("SOL", t) for t in discover_gecko(limit_pages=2)]
        except Exception as e:
            errors.append(f"geckoterminal solana: {e}")
        try:
            discovered += [("ETH", t) for t in discover_eth(limit_pages=2)]
        except Exception as e:
            errors.append(f"geckoterminal eth: {e}")

    held = {k for acc in accounts.values() for k in acc.positions}
    candidates = sorted(
        ((chain, t) for chain, t in discovered
         if f"{chain}:{t.mint}" not in held
         and (settings["mode"] == "manual"
              or t.liquidity_usd >= CFG.min_liquidity_usd)),
        key=lambda ct: scout_score(ct[1]), reverse=True)[:MAX_CANDIDATES]

    # 3) 安全檢查（共用結果）+ 雙分數 + 兩帳戶各自決策
    decisions = []
    checks_done = 0
    for chain, tok in candidates:
        key = f"{chain}:{tok.mint}"
        if chain == "COIN":
            scout = mainstream_score(tok.momentum_5m,
                                     getattr(tok, "mom_1h", 0.0),
                                     getattr(tok, "vol_ratio", 1.0))
            whale = 0.0
        else:
            scout = scout_score(tok)
            whale = whale_score(tok)
        threshold = COIN_PARAMS["entry_score"] if chain == "COIN" else ENTRY_SCORE
        row = {"chain": chain, "symbol": tok.symbol, "mint": tok.mint,
               "price": tok.price, "liquidity_usd": round(tok.liquidity_usd),
               "scout": scout, "whale_uncapped": whale,
               "whale_capped10": capped_whale(whale, 10.0),
               "total_uncapped": round(scout + capped_whale(whale, 20.0), 1),
               "total_capped10": round(scout + capped_whale(whale, 10.0), 1),
               "pair_url": tok.pair_url, "threshold": threshold,
               "decision": "", "reason": ""}
        if chain != "COIN" and scout < 30:
            row.update(decision="PASS", reason="Scout < 30，不浪費安全檢查額度")
            decisions.append(row)
            continue
        cached = state.safety_cache.get(key)
        if cached and time.time() - cached.get("epoch", 0) < 600:
            reasons, facts = cached["reasons"], cached["facts"]
            tok.top10_holder_pct = min(1.0, fnum(facts.get("top10_pct"), 100) / 100)
            tok.lp_locked_pct = fnum(facts.get("lp_locked_pct"), 0) / 100 if chain == "SOL" else 1.0
            tok.mint_authority = tok.freeze_authority = False
        elif checks_done >= MAX_SAFETY_CHECKS:
            row.update(decision="PASS", reason="本輪安全檢查額度已滿，下輪再看")
            decisions.append(row)
            continue
        else:
            checks_done += 1
            try:
                if chain == "COIN":
                    reasons, facts = [], {"source": "coinbase",
                                          "mom_1h_pct": round(getattr(tok, "mom_1h", 0) * 100, 2)}
                elif chain == "SOL":
                    reasons, facts = check_sol(tok)
                else:
                    reasons, facts = check_eth(tok)
            except RateLimited:
                reasons, facts = ["API rate-limited — fail-closed"], {}
            except Exception as e:
                reasons, facts = [f"safety check unavailable ({e}) — fail-closed"], {}
            state.safety_cache[key] = {"epoch": time.time(), "reasons": reasons,
                                       "facts": facts}
        row["facts"] = facts
        if reasons:
            row.update(decision="BLOCKED", reason="；".join(reasons))
            decisions.append(row)
            continue

        entered = []
        for acc_key, meta in ACCOUNTS.items():
            acc = accounts[acc_key]
            if key in acc.positions or acc.cooldown_until.get(key, 0) > time.time():
                continue
            total = round(scout + capped_whale(whale, meta["whale_cap"]), 1)
            equity = account_equity(acc, prices)
            day_pnl_pct = equity / acc.day_start_equity - 1 if acc.day_start_equity else 0.0
            ok, size, why = risk_decision(
                tok, replace(CFG, min_scout_score=threshold), equity,
                len(acc.positions), day_pnl_pct, total)
            if not ok:
                continue
            size = min(size, acc.cash * 0.95)
            if size < 10:
                continue
            slip = slippage_pct(size, tok.liquidity_usd)
            fill = tok.price * (1 + slip)
            acc.cash -= size
            acc.positions[key] = {
                "chain": chain, "mint": tok.mint, "symbol": tok.symbol,
                "entry_time": now_iso(), "entry_price": fill,
                "qty": size * (1 - CFG.fee_pct) / fill, "cost_usd": size,
                "peak_price": fill, "last_price": tok.price,
                "tp1_done": False, "tp2_done": False, "realized_pnl": 0.0,
                "pair_url": tok.pair_url, "entry_scout": scout,
                "entry_whale_uncapped": whale,
                "entry_whale_capped10": capped_whale(whale, 10.0),
                "entry_total": total,
                "params": COIN_PARAMS if chain == "COIN" else TOKEN_PARAMS,
            }
            entered.append(meta["label"])
        row.update(decision="ENTER" if entered else "PASS",
                   reason=("進場：" + "、".join(entered)) if entered
                   else f"總分未達 {threshold:.0f} 或風控否決")
        decisions.append(row)

    # 4) 結算與存檔
    state.cycle += 1
    state.updated_at = now_iso()
    state.decisions = decisions
    state.last_cycle = {"mode": settings["mode"],
                        "watchlist": settings["watchlist"],
                        "discovered": len(discovered), "candidates": len(candidates),
                        "safety_checks": checks_done, "errors": errors}
    for acc_key, acc in accounts.items():
        equity = account_equity(acc, prices)
        wins = sum(1 for t in acc.closed_trades if t["realized_pnl"] > 0)
        acc.stats = {
            "label": ACCOUNTS[acc_key]["label"],
            "whale_cap": ACCOUNTS[acc_key]["whale_cap"],
            "equity": round(equity, 2), "cash": round(acc.cash, 2),
            "total_pnl": round(equity - acc.initial_capital, 2),
            "total_pnl_pct": round((equity / acc.initial_capital - 1) * 100, 2),
            "open_positions": len(acc.positions),
            "closed_trades": len(acc.closed_trades),
            "win_rate_pct": round(wins / len(acc.closed_trades) * 100, 1)
                            if acc.closed_trades else None,
        }
        acc.equity_history.append([state.updated_at, round(equity, 2)])
        acc.equity_history = acc.equity_history[-2000:]
        acc.closed_trades = acc.closed_trades[-200:]
        state.accounts[acc_key] = asdict(acc)
    if len(state.safety_cache) > 60:
        for key in sorted(state.safety_cache,
                          key=lambda k: state.safety_cache[k].get("epoch", 0))[:-60]:
            state.safety_cache.pop(key)
    state.save()
    summary = {k: accounts[k].stats for k in ACCOUNTS}
    print(json.dumps({"cycle": state.cycle, "updated_at": state.updated_at,
                      "last_cycle": state.last_cycle, "accounts": summary},
                     ensure_ascii=False, indent=2))
    return summary


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="雙模擬盤跑一輪（原版 vs 對照版）")
    parser.add_argument("--mode", choices=["auto", "manual"], default=None,
                        help="auto=AI自選掃描；manual=只跑指定幣（預設讀 data/settings.json）")
    parser.add_argument("--tokens", default="",
                        help="manual 時指定幣，格式 COIN:BTC,COIN:LTC,SOL:mint,ETH:0x...（逗號分隔）")
    args = parser.parse_args()
    run_cycle(mode_override=args.mode,
              tokens_override=parse_tokens_arg(args.tokens) or None)
