import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from app import Config, Token, risk_decision, rug_check, run_demo, scout_score


def tok(**kw):
    base = dict(symbol="TEST", price=0.01, liquidity_usd=200_000, volume_5m_usd=50_000,
                momentum_5m=0.10, top10_holder_pct=0.20, lp_locked_pct=0.9,
                mint_authority=False, freeze_authority=False, whale_net_usd=5_000,
                age_minutes=30)
    base.update(kw)
    return Token(**base)


def test_rug_vetoes():
    cfg = Config()
    assert rug_check(tok(), cfg) == []
    assert rug_check(tok(mint_authority=True), cfg)
    assert rug_check(tok(top10_holder_pct=0.8), cfg)
    assert rug_check(tok(liquidity_usd=1_000), cfg)
    assert rug_check(tok(lp_locked_pct=0.1), cfg)


def test_risk_veto_and_sizing():
    cfg = Config()
    ok, size, _ = risk_decision(tok(), cfg, 1000, 0, 0.0, scout_score(tok()))
    assert ok and 0 < size <= 1000 * cfg.max_position_pct
    ok, _, why = risk_decision(tok(), cfg, 1000, 0, -0.06, 90)
    assert not ok and "halted" in why
    ok, _, _ = risk_decision(tok(momentum_5m=0.9), cfg, 1000, 0, 0.0, 90)
    assert not ok  # no chasing


def test_demo_deterministic_and_accounted():
    a = run_demo(Config(), seed=42, ticks=240)
    b = run_demo(Config(), seed=42, ticks=240)
    assert a.stats["final_equity"] == b.stats["final_equity"]
    assert a.stats["scanned"] > 0 and a.stats["blocked"] > 0
    assert abs(a.stats["final_equity"] - 1000 - a.stats["total_pnl"]) < 0.01
    assert len(a.equity_curve) == 240
