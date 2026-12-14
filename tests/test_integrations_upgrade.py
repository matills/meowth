"""Tests for integrated upgrades: RugCheck, bundles, tripwires, TP ladder, LLM hygiene,
locked-test split, CCXT/Alpaca adapters, Net PnL gate-check, and audit API."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from meowth.agents.analyst import AnalystAgent
from meowth.agents.pulse import SocialPulseMonitor
from meowth.agents.scout import ScoutAgent
from meowth.agents.supervisor import SupervisorAgent
from meowth.backtest.engine import BacktestConfig, BacktestEngine
from meowth.backtest.reports import format_split_validation_report
from meowth.cli import cmd_gate_check
from meowth.config import Settings
from meowth.dashboard.server import build_dashboard_payload
from meowth.data.dexscreener import DexPairSnapshot, DexScreenerClient
from meowth.data.ingestor import MarketDataIngestor
from meowth.data.jupiter import WSOL_MINT, JupiterQuoteClient
from meowth.data.rugcheck import RugCheckClient
from meowth.data.solana_rpc import (
    OnChainTokenInspector,
    count_smart_wallet_hits,
    estimate_bundle_cluster_pct,
)
from meowth.engine import TradingEngine
from meowth.execution.paper import PaperExecutor
from meowth.llm.client import BudgetedLLMClient
from meowth.llm.providers import OpenAICompatibleLLMClient
from meowth.markets.alpaca_provider import AlpacaEquityProvider
from meowth.markets.ccxt_provider import CCXTMarketProvider, normalize_ccxt_symbol
from meowth.models import (
    Candle,
    LLMCallRecord,
    OrderRequest,
    PositionSnapshotRecord,
    PostMortemRecord,
    Quote,
    Side,
    Signal,
    Timeframe,
    TokenCandidate,
    TradeRecord,
    TradeStatus,
)
from meowth.risk.manager import PortfolioState, RiskManager
from meowth.risk.tripwires import OnChainTripwireEvaluator
from meowth.storage.db import TradingDatabase
from meowth.strategies.base import Strategy
from meowth.strategies.implementations import MomentumBreakoutStrategy

VALID_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def _mock_rpc_with_holders(
    holders: list[dict[str, str]],
    *,
    total_supply: str = "1000000000",
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body["method"]
        if method == "getAccountInfo":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "value": {
                            "data": {
                                "parsed": {
                                    "info": {
                                        "decimals": 6,
                                        "mintAuthority": None,
                                        "freezeAuthority": None,
                                        "supply": total_supply,
                                    }
                                }
                            }
                        }
                    },
                },
            )
        if method == "getTokenLargestAccounts":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "result": {"value": holders}},
            )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": []}})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _mock_jup_sellable() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["inputMint"] == WSOL_MINT:
            return httpx.Response(
                200,
                json={"inAmount": "100000000", "outAmount": "50000000", "priceImpactPct": "0.005"},
            )
        return httpx.Response(
            200,
            json={"inAmount": "50000000", "outAmount": "99000000", "priceImpactPct": "0.005"},
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _healthy_pair(now: datetime, *, vol_h1: float = 40_000.0) -> DexPairSnapshot:
    return DexPairSnapshot(
        mint=VALID_MINT,
        symbol="MEOW",
        name="Meowth Token",
        pool_address="Pool111",
        dex="raydium",
        price_usd=1.0,
        price_sol=0.005,
        liquidity_usd=150_000.0,
        volume_h1_usd=vol_h1,
        created_at=now - timedelta(hours=5),
    )


# ---------------------------------------------------------------------------
# 1. RugCheck, Bundle Detection, Wash Trading, Smart Wallets & Audit Token
# ---------------------------------------------------------------------------


async def test_scout_rugcheck_bundles_wash_trading_and_smart_wallets(
    settings: Settings, db: TradingDatabase
) -> None:
    now = datetime.now(UTC)

    # Pure unit check for bundle cluster heuristic & smart wallet hits
    bundled = {"w1": 60.0, "w2": 60.5, "w3": 59.5, "w4": 60.0, "w5": 20.0}
    assert estimate_bundle_cluster_pct(bundled, 1000.0) == pytest.approx(0.24, abs=0.001)
    assert count_smart_wallet_hits(bundled.keys(), ["w2", "w5", "w99"]) == 2

    # Case A: RugCheck rejects rugged token
    def rc_rugged(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "score": 5000,
                "rugged": True,
                "risks": [{"name": "Rugged LP"}],
                "creator": "Dev1",
            },
        )

    healthy_holders = [
        {"address": "SmartW1", "amount": "50000000"},
        {"address": "Holder2", "amount": "30000000"},
    ]
    async with (
        _mock_rpc_with_holders(healthy_holders) as rpc_http,
        _mock_jup_sellable() as jup_http,
        httpx.AsyncClient(transport=httpx.MockTransport(rc_rugged)) as rc_http,
    ):
        scout = ScoutAgent(
            settings=settings,
            db=db,
            dexscreener=DexScreenerClient(),
            inspector=OnChainTokenInspector("https://rpc.test", client=rpc_http),
            jupiter=JupiterQuoteClient(client=jup_http),
            rugcheck=RugCheckClient(client=rc_http),
        )
        cand, rej = await scout.evaluate_pair(_healthy_pair(now), now=now)
        assert cand is None
        assert rej is not None
        assert "RugCheck" in rej.reason

    # Case B: Wash-trading ratio rejected before RPC
    async with (
        _mock_rpc_with_holders(healthy_holders) as rpc_http,
        _mock_jup_sellable() as jup_http,
    ):
        scout = ScoutAgent(
            settings=settings,
            db=db,
            dexscreener=DexScreenerClient(),
            inspector=OnChainTokenInspector("https://rpc.test", client=rpc_http),
            jupiter=JupiterQuoteClient(client=jup_http),
        )
        cand, rej = await scout.evaluate_pair(_healthy_pair(now, vol_h1=5_000_000.0), now=now)
        assert cand is None
        assert rej is not None
        assert "wash trading" in rej.reason

    # Case C: Coordinated bundle rejected (>20%)
    bundle_holders = [
        {"address": "Snip1", "amount": "70000000"},
        {"address": "Snip2", "amount": "70500000"},
        {"address": "Snip3", "amount": "69500000"},
    ]
    async with _mock_rpc_with_holders(bundle_holders) as rpc_http, _mock_jup_sellable() as jup_http:
        scout = ScoutAgent(
            settings=settings,
            db=db,
            dexscreener=DexScreenerClient(),
            inspector=OnChainTokenInspector("https://rpc.test", client=rpc_http),
            jupiter=JupiterQuoteClient(client=jup_http),
        )
        cand, rej = await scout.evaluate_pair(_healthy_pair(now), now=now)
        assert cand is None
        assert rej is not None
        assert "bundle/snipers" in rej.reason

    # Case D: Clean token with RugCheck OK + Smart wallet hit + audit_token standalone report
    def rc_clean(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "score": 120,
                "rugged": False,
                "risks": [],
                "creator": "DevWalletClean",
                "lpLockedPct": 98.5,
            },
        )

    def dex_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "chainId": "solana",
                    "dexId": "raydium",
                    "pairAddress": "Pool111",
                    "baseToken": {"address": VALID_MINT, "symbol": "MEOW", "name": "Meowth"},
                    "priceUsd": "1.0",
                    "priceNative": "0.005",
                    "liquidity": {"usd": 150_000.0},
                    "volume": {"h1": 40_000.0},
                    "pairCreatedAt": int((now - timedelta(hours=5)).timestamp() * 1000),
                }
            ],
        )

    async with (
        _mock_rpc_with_holders(healthy_holders) as rpc_http,
        _mock_jup_sellable() as jup_http,
        httpx.AsyncClient(transport=httpx.MockTransport(rc_clean)) as rc_http,
        httpx.AsyncClient(transport=httpx.MockTransport(dex_ok)) as dex_http,
    ):
        scout = ScoutAgent(
            settings=settings,
            db=db,
            dexscreener=DexScreenerClient(client=dex_http),
            inspector=OnChainTokenInspector("https://rpc.test", client=rpc_http),
            jupiter=JupiterQuoteClient(client=jup_http),
            rugcheck=RugCheckClient(client=rc_http),
            smart_wallets=["SmartW1", "OtherSmart"],
        )
        cand, rej = await scout.evaluate_pair(_healthy_pair(now), now=now)
        assert rej is None
        assert cand is not None
        assert cand.rugcheck_score == 120
        assert cand.dev_wallet == "DevWalletClean"
        assert cand.smart_wallet_hits == 1

        audit = await scout.audit_token(VALID_MINT, now=now)
        assert audit.passed is True
        assert audit.risk_level == "low"
        assert audit.metrics["smart_wallet_hits"] == 1
        assert audit.metrics["rugcheck_score"] == 120


# ---------------------------------------------------------------------------
# 2. On-Chain Tripwires & RiskManager Rate Limits / Cooldown
# ---------------------------------------------------------------------------


def test_tripwires_trigger_on_dev_sell_cex_top10_peel_and_lp_drop(settings: Settings) -> None:
    evaluator = OnChainTripwireEvaluator(settings)
    entry = PositionSnapshotRecord(
        mint=VALID_MINT,
        kind="entry",
        total_supply=1_000_000.0,
        dev_wallet="Dev1",
        dev_balance=50_000.0,  # 5% of supply
        liquidity_usd=100_000.0,
        top10_balances={"w1": 40_000.0, "w2": 40_000.0, "w3": 40_000.0, "w4": 80_000.0},
    )

    # Clean state -> no trigger
    clean = entry.model_copy(update={"kind": "poll"})
    assert evaluator.evaluate(entry, clean).triggered is False

    # Dev sells 25% (>= 20% threshold)
    dev_dump = entry.model_copy(update={"dev_balance": 37_000.0})
    a_dev = evaluator.evaluate(entry, dev_dump)
    assert a_dev.triggered is True
    assert a_dev.trigger_type == "tripwire_dev_sold"

    # Dev transfers to CEX
    dev_cex = entry.model_copy(update={"dev_sent_to_cex": True})
    a_cex = evaluator.evaluate(entry, dev_cex)
    assert a_cex.triggered is True
    assert a_cex.trigger_type == "tripwire_dev_to_cex"

    # 3 top-10 wallets emptied (>90% drop each)
    peel = entry.model_copy(
        update={"top10_balances": {"w1": 0.0, "w2": 100.0, "w3": 0.0, "w4": 80_000.0}}
    )
    a_peel = evaluator.evaluate(entry, peel)
    assert a_peel.triggered is True
    assert a_peel.trigger_type == "tripwire_top10_peel"

    # Liquidity drops 35% (>= 30%)
    lp_drop = entry.model_copy(update={"liquidity_usd": 65_000.0})
    a_lp = evaluator.evaluate(entry, lp_drop)
    assert a_lp.triggered is True
    assert a_lp.trigger_type == "tripwire_lp_drop"


def test_risk_manager_enforces_rate_limits_and_token_cooldown(settings: Settings) -> None:
    now = datetime.now(UTC)
    rm = RiskManager(settings)
    tok = TokenCandidate(
        mint="MintCool",
        symbol="COOL",
        liquidity_usd=100_000.0,
        mint_authority_revoked=True,
        freeze_authority_revoked=True,
        created_at=now - timedelta(hours=5),
    )
    order = OrderRequest(
        signal_id="s1",
        mint="MintCool",
        side=Side.BUY,
        amount_sol=0.2,
        strategy_name="breakout",
        reason="test",
        quote=Quote(
            input_mint="SOL",
            output_mint="MintCool",
            in_amount=200_000_000,
            out_amount=1_000_000,
            price_sol=0.0002,
            price_impact_pct=0.005,
        ),
    )

    p_hourly = PortfolioState(
        total_equity_sol=10.0,
        peak_equity_sol=10.0,
        daily_pnl_sol=0.0,
        open_positions_count=0,
        total_exposure_sol=0.0,
        last_data_ts=now,
        entries_last_hour=settings.risk_max_entries_per_hour,
    )
    assert "horario" in rm.evaluate_entry(order, tok, p_hourly, now=now).reason

    p_daily = PortfolioState(
        total_equity_sol=10.0,
        peak_equity_sol=10.0,
        daily_pnl_sol=0.0,
        open_positions_count=0,
        total_exposure_sol=0.0,
        last_data_ts=now,
        entries_today=settings.risk_max_entries_per_day,
    )
    assert "diario" in rm.evaluate_entry(order, tok, p_daily, now=now).reason

    p_cooldown = PortfolioState(
        total_equity_sol=10.0,
        peak_equity_sol=10.0,
        daily_pnl_sol=0.0,
        open_positions_count=0,
        total_exposure_sol=0.0,
        last_data_ts=now,
        last_exit_by_mint={"MintCool": now - timedelta(hours=2)},
    )
    assert "cooldown" in rm.evaluate_entry(order, tok, p_cooldown, now=now).reason


# ---------------------------------------------------------------------------
# 3. Partial Sells, TP Ladder, Trailing Runner & Post-Mortems
# ---------------------------------------------------------------------------


class _BuyOnceStrategy(Strategy):
    name = "buy_once"

    def evaluate(
        self,
        mint: str,
        candles: Sequence[Candle],
        *,
        has_open_position: bool = False,
    ) -> Signal | None:
        if not has_open_position and candles:
            return Signal(mint=mint, strategy_name=self.name, side=Side.BUY, reason="entry")
        return None


async def test_paper_executor_partial_sell_and_engine_tp_ladder_with_post_mortem(
    settings: Settings, db: TradingDatabase
) -> None:
    now = datetime.now(UTC)
    db.upsert_token(
        TokenCandidate(
            mint=VALID_MINT,
            symbol="MOON",
            liquidity_usd=120_000.0,
            mint_authority_revoked=True,
            freeze_authority_revoked=True,
            created_at=now - timedelta(hours=6),
            status="approved",
        )
    )

    state = {"price_sol": 0.005, "liq": 120_000.0}

    def dex_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "chainId": "solana",
                    "dexId": "raydium",
                    "pairAddress": "PoolM",
                    "baseToken": {"address": VALID_MINT, "symbol": "MOON", "name": "Moon"},
                    "priceUsd": str(state["price_sol"] * 200.0),
                    "priceNative": str(state["price_sol"]),
                    "liquidity": {"usd": state["liq"]},
                    "volume": {"h1": 50_000.0},
                    "pairCreatedAt": int((now - timedelta(hours=6)).timestamp() * 1000),
                }
            ],
        )

    def jup_handler(request: httpx.Request) -> httpx.Response:
        in_amt = int(request.url.params["amount"])
        if request.url.params["inputMint"] == WSOL_MINT:
            # 1 SOL = 1 / price_sol tokens (6 decimals vs 9 decimals)
            tokens_atomic = int((in_amt / 1e9) / state["price_sol"] * 1e6)
            return httpx.Response(
                200,
                json={
                    "inAmount": str(in_amt),
                    "outAmount": str(tokens_atomic),
                    "priceImpactPct": "0.005",
                },
            )
        sol_lamports = int((in_amt / 1e6) * state["price_sol"] * 1e9)
        return httpx.Response(
            200,
            json={
                "inAmount": str(in_amt),
                "outAmount": str(sol_lamports),
                "priceImpactPct": "0.005",
            },
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(dex_handler)) as dex_http,
        httpx.AsyncClient(transport=httpx.MockTransport(jup_handler)) as jup_http,
    ):
        dex = DexScreenerClient(client=dex_http)
        jup = JupiterQuoteClient(client=jup_http)
        executor = PaperExecutor(
            settings=settings,
            db=db,
            jupiter=jup,
            confirm_delay_seconds=0.0,
            tx_failure_rate=0.0,
        )
        engine = TradingEngine(
            settings=settings,
            db=db,
            scout=ScoutAgent(
                settings=settings,
                db=db,
                dexscreener=dex,
                inspector=OnChainTokenInspector("https://rpc.test"),
                jupiter=jup,
            ),
            analyst=AnalystAgent(db=db, llm=None),
            ingestor=MarketDataIngestor(db=db, dexscreener=dex),
            strategy=_BuyOnceStrategy(),
            risk=RiskManager(settings),
            executor=executor,
        )

        # Cycle 1: entry at 0.005 SOL
        s1 = await engine.run_cycle(now=now)
        assert s1.trades_executed == 1
        init_tokens = executor.positions_tokens[VALID_MINT]
        assert init_tokens > 0

        # Cycle 2: price doubles (+110%) -> TP1 sells 50%, runner remains open!
        state["price_sol"] = 0.0105
        s2 = await engine.run_cycle(now=now + timedelta(minutes=5))
        assert s2.partial_exits == 1
        assert executor.positions_tokens[VALID_MINT] == pytest.approx(init_tokens * 0.5, rel=0.02)

        # Cycle 3: price hits +210% -> TP2 sells 50% of remaining (25% of original left)
        state["price_sol"] = 0.016
        s3 = await engine.run_cycle(now=now + timedelta(minutes=10))
        assert s3.partial_exits == 1
        assert executor.positions_tokens[VALID_MINT] == pytest.approx(init_tokens * 0.25, rel=0.02)

        # Cycle 4: price pulls back 30% from peak -> trailing stop closes final runner
        state["price_sol"] = 0.011
        s4 = await engine.run_cycle(now=now + timedelta(minutes=15))
        assert s4.trades_executed == 1
        assert VALID_MINT not in executor.positions_tokens

        # Cycle 5: token is now in 24h cooldown -> re-entry blocked by RiskManager!
        s5 = await engine.run_cycle(now=now + timedelta(minutes=20))
        assert s5.rejections_logged == 1
        assert VALID_MINT not in executor.positions_tokens


async def test_engine_onchain_dev_dump_tripwire_exits_and_logs_post_mortem(
    settings: Settings, db: TradingDatabase
) -> None:
    now = datetime.now(UTC)
    db.upsert_token(
        TokenCandidate(
            mint=VALID_MINT,
            symbol="DEVX",
            liquidity_usd=120_000.0,
            mint_authority_revoked=True,
            freeze_authority_revoked=True,
            dev_wallet="DevAddr1",
            created_at=now - timedelta(hours=6),
            status="approved",
        )
    )

    dev_state = {"bal": "50000000"}  # 5% of 1_000_000_000 supply

    def rpc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body["method"]
        if method == "getAccountInfo":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "value": {
                            "data": {
                                "parsed": {
                                    "info": {
                                        "decimals": 6,
                                        "mintAuthority": None,
                                        "freezeAuthority": None,
                                        "supply": "1000000000",
                                    }
                                }
                            }
                        }
                    },
                },
            )
        if method == "getTokenLargestAccounts":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "value": [
                            {"address": "DevAddr1", "amount": dev_state["bal"]},
                            {"address": "Holder2", "amount": "40000000"},
                        ]
                    },
                },
            )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": []})

    def dex_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "chainId": "solana",
                    "dexId": "raydium",
                    "pairAddress": "PoolD",
                    "baseToken": {"address": VALID_MINT, "symbol": "DEVX", "name": "Dev"},
                    "priceUsd": "1.0",
                    "priceNative": "0.005",
                    "liquidity": {"usd": 120_000.0},
                    "volume": {"h1": 40_000.0},
                    "pairCreatedAt": int((now - timedelta(hours=6)).timestamp() * 1000),
                }
            ],
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(rpc_handler)) as rpc_http,
        httpx.AsyncClient(transport=httpx.MockTransport(dex_handler)) as dex_http,
        _mock_jup_sellable() as jup_http,
    ):
        dex = DexScreenerClient(client=dex_http)
        jup = JupiterQuoteClient(client=jup_http)
        engine = TradingEngine(
            settings=settings,
            db=db,
            scout=ScoutAgent(
                settings=settings,
                db=db,
                dexscreener=dex,
                inspector=OnChainTokenInspector("https://rpc.test", client=rpc_http),
                jupiter=jup,
            ),
            analyst=AnalystAgent(db=db, llm=None),
            ingestor=MarketDataIngestor(db=db, dexscreener=dex),
            strategy=_BuyOnceStrategy(),
            risk=RiskManager(settings),
            executor=PaperExecutor(
                settings=settings,
                db=db,
                jupiter=jup,
                confirm_delay_seconds=0.0,
                tx_failure_rate=0.0,
            ),
            enable_onchain_tripwires=True,
        )

        # Cycle 1: opens position & persists entry on-chain snapshot
        s1 = await engine.run_cycle(now=now)
        assert s1.trades_executed == 1
        assert db.get_latest_position_snapshot(VALID_MINT, kind="entry") is not None

        # Cycle 2 (30s later): dev dumps 30% of holdings while price/LP haven't crashed yet!
        dev_state["bal"] = "35000000"
        s2 = await engine.run_cycle(now=now + timedelta(seconds=30))
        assert s2.rug_exits == 1
        assert s2.post_mortems_logged == 1
        pms = db.get_recent_post_mortems(limit=5)
        assert len(pms) == 1
        assert pms[0]["category"] == "dev_dump"


# ---------------------------------------------------------------------------
# 4. LLM Hygiene: Analyst no_change, Supervisor Devil's Advocate, Social Pulse
# ---------------------------------------------------------------------------


async def test_llm_hygiene_no_change_devils_advocate_and_social_pulse(
    db: TradingDatabase,
) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        body = json.loads(request.content)
        sys_msg = body["messages"][0]["content"]
        if "Abogado del Diablo" in sys_msg:
            content = (
                '{"veto": true, "reason": "mismo patrón de dev dump", '
                '"risk_flags": ["dev_dump"]}'
            )
        elif "monitor de riesgo social" in sys_msg:
            content = (
                '{"status": "kol_deleted", "kol_deleted": true, '
                '"confidence": 0.92, "reason": "KOL borró el post principal"}'
            )
        else:
            content = '{"score": 8, "rug_risk": "low", "approved": true, "rationale": "ok"}'
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 40},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        raw = OpenAICompatibleLLMClient(
            provider="grok", model="grok-4", api_key="test", client=http_client
        )
        llm = BudgetedLLMClient(raw, db=db, daily_budget_usd=5.0)

        # 4a. Analyst no_change skips second call for unchanged candidate
        analyst = AnalystAgent(db=db, llm=llm)
        tok = TokenCandidate(mint=VALID_MINT, symbol="MEOW", liquidity_usd=100_000.0)
        r1 = await analyst.evaluate_candidate(tok)
        r2 = await analyst.evaluate_candidate(tok)
        assert r1.used_llm is True
        assert r2.used_llm is False
        assert r2.skipped_no_change is True
        assert calls["count"] == 1

        # 4b. Supervisor Devil's Advocate consumes DuckDB post-mortems & vetoes entry
        db.insert_post_mortem(
            PostMortemRecord(
                mint="PrevRug",
                strategy_name="breakout",
                pnl_sol=-0.15,
                pnl_pct=-0.75,
                exit_reason="tripwire_dev_sold",
                category="dev_dump",
                lesson="Dev dumped 30%",
            )
        )
        sup = SupervisorAgent(db=db, llm=llm)
        sig = Signal(mint=VALID_MINT, strategy_name="breakout", side=Side.BUY, reason="breakout")
        veto = await sup.veto_entry(tok, sig)
        assert veto.approved is False
        assert "dev_dump" in veto.risk_flags

        # 4c. SocialPulseMonitor triggers exit when KOL deletes post with high confidence
        pulse = SocialPulseMonitor(db=db, llm=llm)
        pr = await pulse.check_position(
            tok, entry_price_sol=0.005, current_price_sol=0.006, hold_minutes=65.0
        )
        assert pr.should_exit is True
        assert pr.kol_deleted is True


# ---------------------------------------------------------------------------
# 5. Backtest Train/Val/Locked-Test Split + CCXT & Alpaca Market Adapters
# ---------------------------------------------------------------------------


def test_backtest_train_val_locked_test_split_report() -> None:
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    prices = [1.0 + (i % 15) * 0.02 for i in range(150)]
    candles = [
        Candle(
            mint="ETHUSDT",
            timeframe=Timeframe.M5,
            open_time=start + timedelta(minutes=5 * i),
            open=p,
            high=p * 1.01,
            low=p * 0.99,
            close=p,
            volume_usd=2500.0 if i % 7 == 0 else 900.0,
            liquidity_usd=5_000_000.0,
        )
        for i, p in enumerate(prices)
    ]
    bt = BacktestEngine(BacktestConfig(initial_capital_sol=10_000.0, network_fee_sol=0.0))
    report = bt.run_train_val_test_split(MomentumBreakoutStrategy(), "ETHUSDT", candles)
    assert len(report.checks) == 4
    assert len(report.train.equity_curve) == 90
    assert len(report.validation.equity_curve) == 30
    assert len(report.locked_test.equity_curve) == 30
    text = format_split_validation_report(report, currency="USD")
    assert "SPLIT 60/20/20" in text
    assert "Locked Test OOS" in text


async def test_ccxt_and_alpaca_market_providers() -> None:
    assert normalize_ccxt_symbol("BTCUSDT") == "BTC/USDT"
    assert normalize_ccxt_symbol("ETH/USDC") == "ETH/USDC"

    class _FakeCCXTExchange:
        def fetch_ticker(self, symbol: str) -> dict:
            assert symbol == "BTC/USDT"
            return {"last": 95000.0, "bid": 94995.0, "ask": 95005.0, "quoteVolume": 1e9}

        def fetch_ohlcv(self, symbol: str, timeframe: str, since: object, limit: int) -> list:
            return [[1700000000000, 94900.0, 95100.0, 94850.0, 95000.0, 12.5]]

    ccxt_prov = CCXTMarketProvider("kraken", exchange=_FakeCCXTExchange())
    q = await ccxt_prov.fetch_quote("BTCUSDT")
    assert q.price_usd == 95000.0
    assert q.source == "ccxt:kraken"
    bars = await ccxt_prov.fetch_candles("BTCUSDT", timeframe=Timeframe.M5, limit=10)
    assert len(bars) == 1
    assert bars[0].close == 95000.0

    def alpaca_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/quotes/latest"):
            return httpx.Response(200, json={"quote": {"bp": 140.0, "ap": 140.2}})
        if request.url.path.endswith("/bars"):
            return httpx.Response(
                200,
                json={
                    "bars": [
                        {
                            "t": "2026-12-10T14:30:00Z",
                            "o": 139.5,
                            "h": 140.5,
                            "l": 139.2,
                            "c": 140.1,
                            "v": 10000,
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/v2/orders"):
            return httpx.Response(200, json={"id": "ord-1", "status": "accepted"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(alpaca_handler)) as client:
        alp = AlpacaEquityProvider(api_key="k", secret_key="s", paper=True, client=client)
        aq = await alp.fetch_quote("NVDA")
        assert aq.price_usd == pytest.approx(140.1)
        ac = await alp.fetch_candles("NVDA", timeframe=Timeframe.M5)
        assert len(ac) == 1
        ord_res = await alp.submit_paper_order(symbol="NVDA", side=Side.BUY, notional_usd=200.0)
        assert ord_res["id"] == "ord-1"


# ---------------------------------------------------------------------------
# 6. Net PnL Post-API in gate-check & Dashboard /api/audit + /api/post-mortems
# ---------------------------------------------------------------------------


def test_gate_check_net_pnl_post_api_and_dashboard_audit_endpoints(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_file = tmp_path / "gate.duckdb"
    with TradingDatabase(db_file) as db:
        db.init_schema()
        db.set_state("currency", "USD")
        db.upsert_token(
            TokenCandidate(
                mint=VALID_MINT,
                symbol="MEOW",
                liquidity_usd=200_000.0,
                mint_authority_revoked=True,
                freeze_authority_revoked=True,
                rugcheck_score=80,
                smart_wallet_hits=2,
                status="approved",
            )
        )
        db.upsert_trade(
            TradeRecord(
                mint=VALID_MINT,
                side=Side.SELL,
                status=TradeStatus.CLOSED,
                strategy_name="breakout",
                reason="tp",
                qty_tokens=100.0,
                amount_sol=120.0,
                quoted_price_sol=1.2,
                filled_price_sol=1.2,
                pnl_sol=100.0,
                pnl_pct=0.25,
            )
        )
        db.insert_llm_call(
            LLMCallRecord(
                role="analyst",
                provider="grok",
                model="grok-4",
                mint=VALID_MINT,
                prompt_hash="h1",
                input_tokens=1000,
                output_tokens=200,
                cost_usd=45.0,
            )
        )
        db.insert_post_mortem(
            PostMortemRecord(
                mint=VALID_MINT,
                strategy_name="breakout",
                pnl_sol=-5.0,
                pnl_pct=-0.1,
                exit_reason="stop_loss",
                category="stop_loss",
                lesson="Tighten entry",
            )
        )

        # Dashboard endpoints
        code, st = build_dashboard_payload(db, "/api/status", {})
        assert code == 200
        assert isinstance(st, dict)
        assert st["gross_pnl"] == pytest.approx(100.0)
        assert st["total_llm_spend_usd"] == pytest.approx(45.0)
        assert st["net_pnl_after_llm"] == pytest.approx(55.0)
        assert st["post_mortems_count"] == 1

        code_pm, pms = build_dashboard_payload(db, "/api/post-mortems", {})
        assert code_pm == 200
        assert isinstance(pms, list) and len(pms) == 1

        code_au, audit = build_dashboard_payload(db, "/api/audit", {"mint": [VALID_MINT]})
        assert code_au == 200
        assert isinstance(audit, dict)
        assert audit["token"]["rugcheck_score"] == 80

    # CLI gate-check verifies net PnL post-API
    assert cmd_gate_check(str(db_file)) == 0
    out = capsys.readouterr().out
    assert "Retorno neto post-API > 0" in out
    assert "+55.0000 USD" in out


def test_self_improver_adapts_on_losses_benches_strategy_and_recovers(
    settings: Settings, db: TradingDatabase
) -> None:
    from meowth.risk.self_improver import SelfImprover

    now = datetime.now(UTC)
    strat = MomentumBreakoutStrategy(volume_mult=1.8)
    improver = SelfImprover(settings=settings, db=db, strategies=[strat], loss_streak_to_adapt=2)

    def _loss(reason: str, cat: str, idx: int) -> None:
        rec = TradeRecord(
            mint=f"M{idx}",
            side=Side.SELL,
            status=TradeStatus.CLOSED,
            strategy_name=strat.name,
            reason=reason,
            qty_tokens=10.0,
            amount_sol=0.1,
            quoted_price_sol=0.01,
            filled_price_sol=0.01,
            pnl_sol=-0.05,
            pnl_pct=-0.20,
            exit_reason=reason,
        )
        improver.record_closed_trade(rec, exit_reason=reason, category=cat, now=now)

    # 1. Rug incident immediately hardens liquidity & top-10 limits
    init_liq = settings.risk_min_liquidity_usd
    _loss("tripwire_dev_sold", "dev_dump", 1)
    assert settings.risk_min_liquidity_usd > init_liq

    # 2. Second & third consecutive losses tighten volume_mult, cut size, and bench strategy
    _loss("stop_loss", "stop_loss", 2)
    assert strat.volume_mult > 1.8
    _loss("stop_loss", "stop_loss", 3)
    assert settings.risk_max_position_pct < 0.02
    assert improver.is_strategy_allowed(strat.name, now=now + timedelta(minutes=10)) is False
    assert improver.is_strategy_allowed(strat.name, now=now + timedelta(minutes=65)) is True

    # 3. Adaptations persisted in DuckDB & exposed via dashboard endpoint
    code, adapts = build_dashboard_payload(db, "/api/adaptations", {})
    assert code == 200
    assert isinstance(adapts, list) and len(adapts) >= 4

    # 4. Positive winning streak recovers position size back toward baseline
    reduced_pos = settings.risk_max_position_pct
    for i in range(2):
        win = TradeRecord(
            mint=f"W{i}",
            side=Side.SELL,
            status=TradeStatus.CLOSED,
            strategy_name=strat.name,
            reason="tp",
            qty_tokens=10.0,
            amount_sol=0.3,
            quoted_price_sol=0.03,
            filled_price_sol=0.03,
            pnl_sol=0.10,
            pnl_pct=0.50,
            exit_reason="take_profit",
        )
        improver.record_closed_trade(
            win, exit_reason="take_profit", category="other", now=now + timedelta(minutes=70)
        )
    assert settings.risk_max_position_pct > reduced_pos
    assert settings.risk_max_position_pct <= 0.02


async def test_bogus_candle_price_does_not_trigger_tp_or_inflate_equity(
    settings: Settings, db: TradingDatabase
) -> None:
    now = datetime.now(UTC)
    db.upsert_token(
        TokenCandidate(
            mint=VALID_MINT,
            symbol="BOGUS",
            liquidity_usd=120_000.0,
            mint_authority_revoked=True,
            freeze_authority_revoked=True,
            created_at=now - timedelta(hours=6),
            status="approved",
        )
    )
    state = {"dex_price": 0.005}

    def dex_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "chainId": "solana",
                    "dexId": "raydium",
                    "pairAddress": "PoolB",
                    "baseToken": {"address": VALID_MINT, "symbol": "BOGUS", "name": "Bogus"},
                    "priceUsd": "1.0",
                    "priceNative": str(state["dex_price"]),
                    "liquidity": {"usd": 120_000.0},
                    "volume": {"h1": 50_000.0},
                    "pairCreatedAt": int((now - timedelta(hours=6)).timestamp() * 1000),
                }
            ],
        )

    def jup_handler(request: httpx.Request) -> httpx.Response:
        # Executable price is always a flat 0.005 SOL/token regardless of DexScreener glitches.
        in_amt = int(request.url.params["amount"])
        if request.url.params["inputMint"] == WSOL_MINT:
            out = int((in_amt / 1e9) / 0.005 * 1e6)
        else:
            out = int((in_amt / 1e6) * 0.005 * 1e9)
        return httpx.Response(
            200,
            json={"inAmount": str(in_amt), "outAmount": str(out), "priceImpactPct": "0.005"},
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(dex_handler)) as dex_http,
        httpx.AsyncClient(transport=httpx.MockTransport(jup_handler)) as jup_http,
    ):
        dex = DexScreenerClient(client=dex_http)
        jup = JupiterQuoteClient(client=jup_http)
        executor = PaperExecutor(
            settings=settings, db=db, jupiter=jup, confirm_delay_seconds=0.0, tx_failure_rate=0.0
        )
        engine = TradingEngine(
            settings=settings,
            db=db,
            scout=ScoutAgent(
                settings=settings,
                db=db,
                dexscreener=dex,
                inspector=OnChainTokenInspector("https://rpc.test"),
                jupiter=jup,
            ),
            analyst=AnalystAgent(db=db, llm=None),
            ingestor=MarketDataIngestor(db=db, dexscreener=dex),
            strategy=_BuyOnceStrategy(),
            risk=RiskManager(settings),
            executor=executor,
        )
        await engine.run_cycle(now=now)
        assert executor.positions_tokens[VALID_MINT] > 0
        init_tokens = executor.positions_tokens[VALID_MINT]

        # DexScreener glitches to a 60x price; executable quote is unchanged.
        state["dex_price"] = 0.30
        s2 = await engine.run_cycle(now=now + timedelta(minutes=5))
        assert s2.partial_exits == 0
        assert executor.positions_tokens[VALID_MINT] == pytest.approx(init_tokens)
        last_eq = db.get_equity_curve(limit=1)[-1]
        assert last_eq["total_equity_sol"] < settings.paper_initial_capital_sol * 1.05
