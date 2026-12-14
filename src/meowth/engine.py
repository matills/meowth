"""24/7 TradingEngine orchestrating Scout -> Analyst -> Strategist -> Risk -> Executor."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog

from meowth.agents.analyst import AnalystAgent
from meowth.agents.pulse import SocialPulseMonitor
from meowth.agents.scout import ScoutAgent
from meowth.agents.supervisor import SupervisorAgent
from meowth.alerts.telegram import TelegramNotifier
from meowth.config import Settings
from meowth.data.ingestor import MarketDataIngestor
from meowth.data.jupiter import LAMPORTS_PER_SOL, WSOL_MINT, JupiterQuoteError
from meowth.data.solana_rpc import OnChainInspectionError
from meowth.execution.paper import PaperExecutor
from meowth.models import (
    EquitySnapshot,
    OrderRequest,
    PositionSnapshotRecord,
    PostMortemRecord,
    Side,
    Timeframe,
    TokenCandidate,
    TradeRecord,
    TradeStatus,
)
from meowth.risk.manager import PortfolioState, RiskManager
from meowth.risk.self_improver import SelfImprover
from meowth.risk.tripwires import OnChainTripwireEvaluator
from meowth.storage.db import TradingDatabase
from meowth.strategies.base import Strategy

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class OpenPositionMeta:
    mint: str
    entry_price_sol: float
    entry_liquidity_usd: float
    opened_at: datetime
    peak_price_sol: float
    strategy_name: str
    tp1_taken: bool = False
    tp2_taken: bool = False
    entry_snapshot: PositionSnapshotRecord | None = None
    last_tripwire_check: datetime | None = None
    last_pulse_check: datetime | None = None


@dataclass(slots=True)
class CycleSummary:
    ingested_tokens: int = 0
    signals_generated: int = 0
    trades_executed: int = 0
    rejections_logged: int = 0
    rug_exits: int = 0
    partial_exits: int = 0
    post_mortems_logged: int = 0


def _classify_post_mortem(exit_reason: str, status: TradeStatus) -> tuple[str, str]:
    reason_lower = exit_reason.lower()
    if status == TradeStatus.TRAPPED:
        return (
            "trapped",
            "Sin liquidez de salida: exigir mayor liquidez mínima o verificar LP lock/RugCheck.",
        )
    if "tripwire_dev" in reason_lower:
        return (
            "dev_dump",
            "Venta o transferencia del creador detectada: endurecer filtro de dev/top-10.",
        )
    if "tripwire_top10" in reason_lower:
        return (
            "whale_peel",
            "Descarga coordinada de top-10: revisar filtro de concentración y bundles en Scout.",
        )
    if "rug_alert" in reason_lower or "tripwire_lp" in reason_lower:
        return (
            "rug_liquidity",
            "Caída abrupta de liquidez: exigir LP bloqueado o mayor edad mínima del token.",
        )
    if "social_pulse" in reason_lower or "kol_deleted" in reason_lower:
        return (
            "social_fade",
            "Caída de tracción social/KOL: evitar entradas sin confirmación de volumen sostenido.",
        )
    if "stop_loss" in reason_lower:
        return (
            "stop_loss",
            "Stop-loss activado: revisar calidad de ruptura y slippage de entrada.",
        )
    if "max_hold" in reason_lower:
        return (
            "max_hold",
            "Tiempo máximo alcanzado sin tendencia: revisar momentum antes de entrar.",
        )
    return ("other", f"Cierre negativo ({exit_reason}): auditar condiciones de entrada.")


class TradingEngine:
    """Single-writer 24/7 paper trading engine with deterministic Risk veto and rug tripwires."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: TradingDatabase,
        scout: ScoutAgent,
        analyst: AnalystAgent,
        ingestor: MarketDataIngestor,
        strategy: Strategy,
        risk: RiskManager,
        executor: PaperExecutor,
        notifier: TelegramNotifier | None = None,
        supervisor: SupervisorAgent | None = None,
        pulse: SocialPulseMonitor | None = None,
        tripwires: OnChainTripwireEvaluator | None = None,
        self_improver: SelfImprover | None = None,
        enable_onchain_tripwires: bool = False,
        timeframe: Timeframe = Timeframe.M5,
        rug_liquidity_drop_pct: float | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.scout = scout
        self.analyst = analyst
        self.ingestor = ingestor
        self.strategy = strategy
        self.risk = risk
        self.executor = executor
        self.notifier = notifier
        self.supervisor = supervisor
        self.pulse = pulse
        self.tripwires = tripwires or OnChainTripwireEvaluator(settings)
        self.self_improver = self_improver or SelfImprover(
            settings=settings, db=db, strategies=[strategy]
        )
        self.enable_onchain_tripwires = enable_onchain_tripwires
        self.timeframe = timeframe
        self.rug_liquidity_drop_pct = (
            rug_liquidity_drop_pct
            if rug_liquidity_drop_pct is not None
            else settings.tripwire_lp_drop_pct
        )

        self._peak_equity_sol = settings.paper_initial_capital_sol
        self._daily_pnl_sol = 0.0
        self._consecutive_rpc_errors = 0
        self._open_meta: dict[str, OpenPositionMeta] = {}
        self._entry_timestamps: list[datetime] = []
        self._last_exit_at: dict[str, datetime] = {}

    def _portfolio_state(self, positions_value_sol: float, now: datetime) -> PortfolioState:
        total_eq = self.executor.cash_sol + positions_value_sol
        self._peak_equity_sol = max(self._peak_equity_sol, total_eq)
        last_ts_raw = self.db.get_state("last_data_ts")
        last_ts = datetime.fromisoformat(last_ts_raw) if last_ts_raw else None
        paused = self.db.get_state("manual_pause", "false") == "true"

        cutoff_1h = now - timedelta(hours=1)
        cutoff_24h = now - timedelta(hours=24)
        self._entry_timestamps = [ts for ts in self._entry_timestamps if ts >= cutoff_24h]
        entries_last_hour = sum(1 for ts in self._entry_timestamps if ts >= cutoff_1h)
        entries_today = len(self._entry_timestamps)

        return PortfolioState(
            total_equity_sol=total_eq,
            peak_equity_sol=self._peak_equity_sol,
            daily_pnl_sol=self._daily_pnl_sol,
            open_positions_count=len(self._open_meta),
            total_exposure_sol=positions_value_sol,
            last_data_ts=last_ts,
            consecutive_rpc_errors=self._consecutive_rpc_errors,
            manually_paused=paused,
            entries_last_hour=entries_last_hour,
            entries_today=entries_today,
            last_exit_by_mint=dict(self._last_exit_at),
        )

    async def _notify(self, text: str) -> None:
        if self.notifier is not None and self.notifier.enabled:
            try:
                await self.notifier.send_message(text)
            except Exception as exc:  # pragma: no cover
                logger.warning("telegram_send_failed", error=str(exc))

    def _maybe_record_post_mortem(
        self,
        rec: TradeRecord,
        exit_reason: str,
        current: datetime,
    ) -> bool:
        pnl = rec.pnl_sol if rec.pnl_sol is not None else 0.0
        is_loss_or_incident = (
            pnl < 0.0
            or rec.status == TradeStatus.TRAPPED
            or exit_reason.startswith(("rug_alert", "tripwire_"))
        )
        if not is_loss_or_incident:
            return False
        category, lesson = _classify_post_mortem(exit_reason, rec.status)
        self.db.insert_post_mortem(
            PostMortemRecord(
                ts=current,
                trade_id=rec.trade_id,
                mint=rec.mint,
                strategy_name=rec.strategy_name,
                pnl_sol=pnl,
                pnl_pct=rec.pnl_pct or 0.0,
                exit_reason=exit_reason,
                category=category,
                lesson=lesson,
                metadata={"status": rec.status.value, "fees_sol": rec.fees_sol},
            )
        )
        return True

    async def _capture_snapshot(
        self,
        mint: str,
        *,
        kind: str,
        token: TokenCandidate | None,
        liquidity_usd: float,
        current: datetime,
    ) -> PositionSnapshotRecord:
        if self.enable_onchain_tripwires:
            try:
                snap = await self.scout.inspector.snapshot_holders(
                    mint,
                    kind=kind,
                    dev_wallet=token.dev_wallet if token is not None else None,
                    liquidity_usd=liquidity_usd,
                    check_cex=bool(token and token.dev_wallet and kind != "entry"),
                    now=current,
                )
                self.db.insert_position_snapshot(snap)
                return snap
            except OnChainInspectionError as exc:
                logger.warning("tripwire_snapshot_failed", mint=mint, error=str(exc))
        snap = PositionSnapshotRecord(
            ts=current,
            mint=mint,
            kind=kind,
            dev_wallet=token.dev_wallet if token is not None else None,
            liquidity_usd=liquidity_usd,
        )
        self.db.insert_position_snapshot(snap)
        return snap

    async def run_cycle(
        self,
        *,
        discover_mints: list[str] | None = None,
        now: datetime | None = None,
    ) -> CycleSummary:
        current = now or datetime.now(UTC)
        summary = CycleSummary()

        # 1. Optional Scout discovery pass (only scan mints not already approved)
        if discover_mints:
            already_approved = set(self.db.get_approved_mints())
            new_mints = [m for m in discover_mints if m not in already_approved]
            if new_mints:
                approved, rejected = await self.scout.scan_mints(new_mints, now=current)
                summary.rejections_logged += len(rejected)
                for token in approved:
                    assessment = await self.analyst.evaluate_candidate(token)
                    if not assessment.approved:
                        token.status = "rejected_analyst"
                        self.db.upsert_token(token)
                        summary.rejections_logged += 1

        # 2. Ingest latest ticks & 1m/5m candles for approved tokens
        approved_tokens = self.db.get_approved_tokens()
        mints = [t.mint for t in approved_tokens]
        summary.ingested_tokens = await self.ingestor.ingest_mints(mints, now=current)

        token_by_mint = {t.mint: t for t in approved_tokens}
        latest_prices: dict[str, float] = {}
        latest_liq: dict[str, float] = {}

        for mint in mints:
            candles = self.db.get_recent_candles(mint, timeframe=self.timeframe.value, limit=100)
            if candles:
                latest_prices[mint] = candles[-1].close
                latest_liq[mint] = candles[-1].liquidity_usd

        # 3. Monitor open positions: Tripwires + Stop Loss + TP Ladder + Trailing + Pulse + SELL
        for mint in list(self._open_meta.keys()):
            meta = self._open_meta[mint]
            tok = token_by_mint.get(mint)
            tok_dec = tok.decimals if tok is not None else 6
            price = latest_prices.get(mint, meta.entry_price_sol)
            liq = latest_liq.get(mint, meta.entry_liquidity_usd)

            # Validate the DexScreener candle price against an executable Jupiter sell quote.
            # A bogus candle tick must never trigger take-profits or inflate mark-to-market equity.
            price_verified = True
            held_tokens = self.executor.positions_tokens.get(mint, 0.0)
            if held_tokens > 0:
                try:
                    exit_quote = await self.executor.get_quote(
                        mint,
                        WSOL_MINT,
                        max(1, int(held_tokens * (10**tok_dec))),
                        input_decimals=tok_dec,
                        output_decimals=9,
                    )
                    if exit_quote.price_sol > 0:
                        qp = exit_quote.price_sol
                        price = min(price, qp) if price > 0 else qp
                        latest_prices[mint] = price
                except JupiterQuoteError:
                    price_verified = False
            meta.peak_price_sol = max(meta.peak_price_sol, price)

            exit_reason: str | None = None
            is_tripwire_exit = False

            # 3a. On-chain tripwires (dev sell / CEX transfer / top-10 peel / LP drop)
            if meta.entry_snapshot is not None and (
                meta.last_tripwire_check is None
                or (current - meta.last_tripwire_check).total_seconds()
                >= self.settings.tripwire_poll_seconds
            ):
                curr_snap = await self._capture_snapshot(
                    mint,
                    kind="poll",
                    token=tok,
                    liquidity_usd=liq,
                    current=current,
                )
                meta.last_tripwire_check = current
                alert = self.tripwires.evaluate(meta.entry_snapshot, curr_snap)
                if alert.triggered:
                    exit_reason = alert.reason
                    is_tripwire_exit = True
                    summary.rug_exits += 1

            # Fallback LP rug drop check if entry_snapshot was absent
            if exit_reason is None and (
                meta.entry_liquidity_usd > 0
                and liq < meta.entry_liquidity_usd * (1.0 - self.rug_liquidity_drop_pct)
            ):
                exit_reason = (
                    f"rug_alert_liquidity_drop ({liq:,.0f} < {meta.entry_liquidity_usd:,.0f})"
                )
                is_tripwire_exit = True
                summary.rug_exits += 1

            gain_from_entry = (
                (price - meta.entry_price_sol) / meta.entry_price_sol
                if meta.entry_price_sol > 0
                else 0.0
            )
            peak_gain = (
                (meta.peak_price_sol - meta.entry_price_sol) / meta.entry_price_sol
                if meta.entry_price_sol > 0
                else 0.0
            )

            # 3b. Hard Stop Loss
            if exit_reason is None and price <= meta.entry_price_sol * (
                1.0 - self.settings.risk_stop_loss_pct
            ):
                exit_reason = "stop_loss"

            # 3c. Scaled Take-Profit Ladder (TP1 -> partial 50%, TP2 -> partial 50% of remainder)
            if (
                exit_reason is None
                and price_verified
                and not meta.tp1_taken
                and gain_from_entry >= self.settings.risk_tp1_pct
            ):
                part_rec = await self.executor.execute_order(
                    OrderRequest(
                        signal_id="tp1",
                        mint=mint,
                        side=Side.SELL,
                        amount_sol=0.0,
                        strategy_name=meta.strategy_name,
                        reason=f"take_profit_1 (+{gain_from_entry:.0%})",
                        sell_fraction=self.settings.risk_tp1_sell_fraction,
                    ),
                    token_decimals=tok_dec,
                )
                summary.trades_executed += 1
                if part_rec.status == TradeStatus.PARTIAL:
                    meta.tp1_taken = True
                    summary.partial_exits += 1
                    if part_rec.pnl_sol is not None:
                        self._daily_pnl_sol += part_rec.pnl_sol
                    await self._notify(
                        f"PARTIAL TP1 {mint[:8]} | sold {self.settings.risk_tp1_sell_fraction:.0%} "
                        f"| PnL: {(part_rec.pnl_sol or 0.0):+.4f} SOL"
                    )
                    continue
            elif (
                exit_reason is None
                and price_verified
                and meta.tp1_taken
                and not meta.tp2_taken
                and gain_from_entry >= self.settings.risk_tp2_pct
            ):
                part_rec = await self.executor.execute_order(
                    OrderRequest(
                        signal_id="tp2",
                        mint=mint,
                        side=Side.SELL,
                        amount_sol=0.0,
                        strategy_name=meta.strategy_name,
                        reason=f"take_profit_2 (+{gain_from_entry:.0%})",
                        sell_fraction=self.settings.risk_tp2_sell_fraction,
                    ),
                    token_decimals=tok_dec,
                )
                summary.trades_executed += 1
                if part_rec.status == TradeStatus.PARTIAL:
                    meta.tp2_taken = True
                    summary.partial_exits += 1
                    if part_rec.pnl_sol is not None:
                        self._daily_pnl_sol += part_rec.pnl_sol
                    await self._notify(
                        f"PARTIAL TP2 {mint[:8]} | sold {self.settings.risk_tp2_sell_fraction:.0%} "
                        f"| PnL: {(part_rec.pnl_sol or 0.0):+.4f} SOL"
                    )
                    continue

            # 3d. Trailing Stop on runner (after TP1)
            if (
                exit_reason is None
                and meta.tp1_taken
                and price <= meta.peak_price_sol * (1.0 - self.settings.risk_trailing_stop_pct)
            ):
                exit_reason = f"trailing_stop_runner (pico +{peak_gain:.1%})"

            # 3e. Periodic Social/X Pulse check (exit-only safeguard)
            if (
                exit_reason is None
                and self.pulse is not None
                and tok is not None
                and (
                    meta.last_pulse_check is None
                    or (current - meta.last_pulse_check)
                    >= timedelta(minutes=self.settings.pulse_interval_minutes)
                )
            ):
                hold_min = (current - meta.opened_at).total_seconds() / 60.0
                pulse_res = await self.pulse.check_position(
                    tok,
                    entry_price_sol=meta.entry_price_sol,
                    current_price_sol=price,
                    hold_minutes=hold_min,
                )
                meta.last_pulse_check = current
                if pulse_res.should_exit:
                    exit_reason = f"social_pulse_{pulse_res.status}: {pulse_res.reason}"

            # 3f. Max hold time & deterministic Strategy SELL
            if exit_reason is None and (current - meta.opened_at) >= timedelta(
                hours=self.settings.risk_max_hold_hours
            ):
                exit_reason = "max_hold_time"
            elif exit_reason is None:
                tf_val = self.timeframe.value
                candles = self.db.get_recent_candles(mint, timeframe=tf_val, limit=100)
                sig = self.strategy.evaluate(mint, candles, has_open_position=True)
                if sig is not None and sig.side == Side.SELL:
                    self.db.insert_signal(sig)
                    summary.signals_generated += 1
                    exit_reason = sig.reason

            if exit_reason is not None:
                rec = await self.executor.execute_order(
                    OrderRequest(
                        signal_id="exit",
                        mint=mint,
                        side=Side.SELL,
                        amount_sol=0.0,
                        strategy_name=meta.strategy_name,
                        reason=exit_reason,
                    ),
                    token_decimals=tok_dec,
                )
                summary.trades_executed += 1
                if rec.status in (TradeStatus.CLOSED, TradeStatus.TRAPPED):
                    self._open_meta.pop(mint, None)
                    self._last_exit_at[mint] = current
                    if rec.pnl_sol is not None:
                        self._daily_pnl_sol += rec.pnl_sol
                    category, _ = _classify_post_mortem(exit_reason, rec.status)
                    if self._maybe_record_post_mortem(rec, exit_reason, current):
                        summary.post_mortems_logged += 1
                    self.self_improver.record_closed_trade(
                        rec, exit_reason=exit_reason, category=category, now=current
                    )
                    prefix = "🚨 TRIPWIRE SELL" if is_tripwire_exit else "SELL"
                    await self._notify(
                        f"{prefix} {mint[:8]} ({rec.status.value}) | {exit_reason} | "
                        f"PnL: {(rec.pnl_sol or 0.0):+.4f} SOL"
                    )

        # 4. Evaluate new BUY entries through Strategist -> Supervisor Veto -> Risk -> Executor
        for mint in mints:
            if mint in self._open_meta:
                continue
            if not self.self_improver.is_strategy_allowed(self.strategy.name, now=current):
                continue
            candles = self.db.get_recent_candles(mint, timeframe=self.timeframe.value, limit=100)
            sig = self.strategy.evaluate(mint, candles, has_open_position=False)
            if sig is None or sig.side != Side.BUY:
                continue

            self.db.insert_signal(sig)
            summary.signals_generated += 1

            pos_val = sum(
                qty * latest_prices.get(m, 0.0)
                for m, qty in self.executor.positions_tokens.items()
            )
            portfolio = self._portfolio_state(pos_val, current)
            desired_sol = portfolio.total_equity_sol * self.settings.risk_max_position_pct

            tok = token_by_mint[mint]
            tok_dec = tok.decimals
            try:
                quote = await self.executor.get_quote(
                    WSOL_MINT,
                    mint,
                    max(1, int(desired_sol * LAMPORTS_PER_SOL)),
                    output_decimals=tok_dec,
                )
                self._consecutive_rpc_errors = 0
            except JupiterQuoteError as exc:
                self._consecutive_rpc_errors += 1
                logger.warning("jupiter_quote_error", mint=mint, error=str(exc))
                continue

            order = OrderRequest(
                signal_id=sig.signal_id,
                mint=mint,
                side=Side.BUY,
                amount_sol=desired_sol,
                strategy_name=sig.strategy_name,
                reason=sig.reason,
                quote=quote,
            )
            decision = self.risk.evaluate_entry(order, tok, portfolio, now=current)
            if not decision.approved:
                self.db.insert_rejection(decision.to_rejection(mint))
                summary.rejections_logged += 1
                if decision.kill_switch_triggered:
                    await self._notify(f"🛑 KILL SWITCH: {decision.reason}")
                continue

            # Optional Devil's Advocate LLM veto (only after passing all deterministic checks)
            if self.supervisor is not None:
                veto_res = await self.supervisor.veto_entry(tok, sig)
                if not veto_res.approved:
                    summary.rejections_logged += 1
                    continue

            order.amount_sol = decision.approved_amount_sol
            rec = await self.executor.execute_order(order, token_decimals=tok_dec)
            summary.trades_executed += 1
            if rec.status == TradeStatus.OPEN:
                entry_liq = latest_liq.get(mint, tok.liquidity_usd)
                entry_snap = await self._capture_snapshot(
                    mint,
                    kind="entry",
                    token=tok,
                    liquidity_usd=entry_liq,
                    current=current,
                )
                self._entry_timestamps.append(current)
                self._open_meta[mint] = OpenPositionMeta(
                    mint=mint,
                    entry_price_sol=rec.filled_price_sol,
                    entry_liquidity_usd=entry_liq,
                    opened_at=current,
                    peak_price_sol=rec.filled_price_sol,
                    strategy_name=sig.strategy_name,
                    entry_snapshot=entry_snap,
                    last_tripwire_check=current,
                    last_pulse_check=current,
                )
                await self._notify(
                    f"BUY {tok.symbol} | {rec.amount_sol:.3f} SOL | {sig.reason}"
                )

        # 5. Record equity curve snapshot
        positions_val = sum(
            qty * latest_prices.get(m, 0.0) for m, qty in self.executor.positions_tokens.items()
        )
        total_eq = self.executor.cash_sol + positions_val
        self._peak_equity_sol = max(self._peak_equity_sol, total_eq)
        dd = (
            (self._peak_equity_sol - total_eq) / self._peak_equity_sol
            if self._peak_equity_sol > 0
            else 0.0
        )
        self.db.insert_equity_snapshot(
            EquitySnapshot(
                ts=current,
                mode=self.settings.trading_mode,
                cash_sol=self.executor.cash_sol,
                positions_value_sol=positions_val,
                total_equity_sol=total_eq,
                drawdown_pct=dd,
                open_positions=len(self._open_meta),
            )
        )
        return summary

    async def run_forever(
        self,
        interval_seconds: int = 60,
        *,
        scout_every_n_cycles: int = 10,
        seed_mints: list[str] | None = None,
    ) -> None:
        logger.info("trading_engine_started", mode=self.settings.trading_mode.value)
        cycle_idx = 0
        while True:
            try:
                discover: list[str] | None = None
                if scout_every_n_cycles > 0 and cycle_idx % scout_every_n_cycles == 0:
                    boosted = await self.scout.dexscreener.fetch_latest_boosted_solana_mints()
                    combined = list(dict.fromkeys((seed_mints or []) + boosted))
                    discover = combined

                summary = await self.run_cycle(discover_mints=discover)
                logger.info(
                    "engine_cycle_completed",
                    cycle=cycle_idx,
                    ingested=summary.ingested_tokens,
                    signals=summary.signals_generated,
                    trades=summary.trades_executed,
                    rejections=summary.rejections_logged,
                    rug_exits=summary.rug_exits,
                    partial_exits=summary.partial_exits,
                    post_mortems=summary.post_mortems_logged,
                )
            except Exception as exc:  # pragma: no cover
                logger.exception("engine_cycle_error", error=str(exc))
            cycle_idx += 1
            await asyncio.sleep(interval_seconds)
