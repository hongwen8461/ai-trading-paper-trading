import base64
import struct
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))
from app import Token
from live import _gecko_token, apply_rugcheck, rpc_mint_authorities


def make_token():
    return Token(symbol="T", price=0.01, liquidity_usd=100_000, volume_5m_usd=10_000,
                 momentum_5m=0.05, top10_holder_pct=1.0, lp_locked_pct=0.0,
                 mint_authority=True, freeze_authority=True, whale_net_usd=0,
                 age_minutes=30, mint="Mint111")


def test_apply_rugcheck_fills_and_reports_missing():
    tok = make_token()
    facts = apply_rugcheck(tok, {
        "full": {"token": {"mintAuthority": None, "freezeAuthority": None},
                 "markets": [{"liquidityA": "PoolVault", "liquidityB": "OtherVault"}],
                 "topHolders": [{"address": "PoolVault", "pct": 87},
                                {"address": "A", "pct": 10},
                                {"address": "B", "pct": 5}]},
        "summary": {"lpLockedPct": 80, "score_normalised": 5, "risks": []}})
    assert tok.mint_authority is False and tok.freeze_authority is False
    assert tok.top10_holder_pct == 0.15 and tok.lp_locked_pct == 0.8
    assert facts["missing"] == []

    tok2 = make_token()
    facts2 = apply_rugcheck(tok2, {"full": {}, "summary": {}})
    assert tok2.mint_authority is True  # fail-closed default preserved
    assert facts2["missing"]


def test_rpc_mint_authority_parsing():
    raw = bytearray(82)
    struct.pack_into("<I", raw, 0, 0)    # no mint authority
    struct.pack_into("<I", raw, 46, 1)   # freeze authority present
    fake = {"value": {"data": [base64.b64encode(bytes(raw)).decode(), "base64"]}}
    with patch("live.rpc", return_value=fake):
        assert rpc_mint_authorities("Mint111") == (False, True)


def test_gecko_token_parsing_fail_closed():
    pool = {"attributes": {"name": "ABC / SOL", "address": "Pool111",
                           "base_token_price_usd": "0.001", "reserve_in_usd": "50000",
                           "volume_usd": {"m5": "4000"},
                           "price_change_percentage": {"m5": "12.5"},
                           "transactions": {"m5": {"buys": 30, "sells": 10}},
                           "pool_created_at": "2026-12-21T00:00:00Z"},
            "relationships": {"base_token": {"data": {"id": "solana_Mint111"}}}}
    tok = _gecko_token(pool)
    assert tok.mint == "Mint111" and tok.symbol == "ABC"
    assert tok.momentum_5m == 0.125 and tok.whale_net_usd > 0
    assert tok.mint_authority is True and tok.top10_holder_pct == 1.0
