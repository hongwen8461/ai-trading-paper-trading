import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import Account, capped_whale, sell
from app import Token


def test_whale_cap_original_vs_control():
    # 原版上限 +20、對照版封頂 +10，扣分下限兩邊同為 -20
    assert capped_whale(20.0, 20.0) == 20.0
    assert capped_whale(20.0, 10.0) == 10.0
    assert capped_whale(7.5, 10.0) == 7.5
    assert capped_whale(-25.0, 10.0) == -20.0
    assert capped_whale(-25.0, 20.0) == -20.0


def test_dual_score_can_flip_entry_decision():
    # Scout 48 + Whale 20：原版總分 68 過 55 門檻，對照版 58 也過；
    # Scout 40 + Whale 20：原版 60 過，對照版 50 不過——這正是 A/B 要量的差異
    scout = 40.0
    assert scout + capped_whale(20.0, 20.0) >= 55
    assert scout + capped_whale(20.0, 10.0) < 55


def test_sell_full_close_records_trade_and_cooldown():
    acc = Account(cash=920.0)
    acc.positions["SOL:mint1"] = {
        "chain": "SOL", "mint": "mint1", "symbol": "TEST",
        "entry_time": "2026-12-22T00:00:00+00:00", "entry_price": 1.0,
        "qty": 80.0, "cost_usd": 80.0, "peak_price": 1.0,
        "tp1_done": False, "tp2_done": False, "realized_pnl": 0.0,
        "entry_scout": 50.0, "entry_whale_uncapped": 20.0,
        "entry_whale_capped10": 10.0,
    }
    tok = Token(symbol="TEST", price=0.8, liquidity_usd=100_000,
                volume_5m_usd=0, momentum_5m=0, top10_holder_pct=0.1,
                lp_locked_pct=1.0, mint_authority=False, freeze_authority=False,
                whale_net_usd=0, age_minutes=10, mint="mint1")
    sell(acc, "SOL:mint1", tok, 1.0, "STOP_LOSS")
    assert "SOL:mint1" not in acc.positions
    assert len(acc.closed_trades) == 1
    assert acc.closed_trades[0]["realized_pnl"] < 0
    assert acc.closed_trades[0]["entry_whale_capped10"] == 10.0
    assert "SOL:mint1" in acc.cooldown_until
    assert acc.cash > 920.0  # 賣出所得回到現金


def test_normalize_settings_auto_and_manual():
    from engine import normalize_settings, parse_tokens_arg
    assert normalize_settings(None) == {"mode": "auto", "watchlist": []}
    s = normalize_settings({"mode": "manual", "watchlist": [
        {"chain": "sol", "mint": "MintABC", "symbol": "ABC"},
        {"chain": "ETH", "mint": "0xABC", "symbol": "XYZ"},
        {"chain": "ETH", "mint": "0xabc"},          # 重複（大小寫）應去掉
        {"chain": "BTC", "mint": "nope"},           # 不支援的鏈去掉
        {"chain": "SOL", "mint": ""},               # 空地址去掉
    ]})
    assert s["mode"] == "manual"
    assert [(w["chain"], w["mint"]) for w in s["watchlist"]] == [
        ("SOL", "MintABC"), ("ETH", "0xabc")]
    assert parse_tokens_arg("SOL:MintABC, ETH:0xABC") == [
        {"chain": "SOL", "mint": "MintABC", "symbol": ""},
        {"chain": "ETH", "mint": "0xabc", "symbol": ""}]


def test_coin_watchlist_and_mainstream_score():
    from engine import COIN_PARAMS, mainstream_score, normalize_settings, parse_tokens_arg
    s = normalize_settings({"mode": "manual", "watchlist": [
        {"chain": "COIN", "mint": "btc"}, {"chain": "COIN", "mint": "LTC-USD"},
        {"chain": "COIN", "mint": "not a coin!"}]})
    assert [(w["chain"], w["mint"]) for w in s["watchlist"]] == [
        ("COIN", "BTC"), ("COIN", "LTC")]
    assert parse_tokens_arg("COIN:BTC,COIN:LTC")[1]["mint"] == "LTC"
    # 主流幣參數與鏈上代幣不同：門檻 35、停損 -4%、止盈 +6%/+12%
    assert COIN_PARAMS["entry_score"] == 35.0
    assert COIN_PARAMS["stop_pct"] == -0.04
    assert mainstream_score(0.0, 0.0, 1.0) < 35          # 沒動能不進場
    assert mainstream_score(0.005, 0.01, 1.5) >= 35     # 動能+量能達門檻
    assert mainstream_score(-0.005, -0.01, 1.0) < 35    # 下跌不做多
