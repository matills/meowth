"""Bounded, deterministic, paper-only self-improvement loop driven by trade post-mortems."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog

from meowth.config import Settings
from meowth.models import AdaptationRecord, TradeRecord, TradingMode
from meowth.storage.db import TradingDatabase
from meowth.strategies.base import Strategy

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class StrategyStats:
    wins: int = 0
    losses: int = 0
    consecutive_losses: int = 0
    consecutive_wins: int = 0
    net_pnl: float = 0.0


class SelfImprover:
    """Adapts entry selectivity, sizing, and safety gates within strict bounds in PAPER mode."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: TradingDatabase,
        strategies: list[Strategy] | None = None,
        enabled: bool = True,
        strategy_bench_minutes: int = 60,
        loss_streak_to_adapt: int = 2,
    ) -> None:
        self.settings = settings
        self.db = db
        self.strategies = {s.name: s for s in (strategies or [])}
        self.enabled = enabled
        self.strategy_bench_minutes = strategy_bench_minutes
        self.loss_streak_to_adapt = loss_streak_to_adapt

        # Hard ceilings / baselines (self-improver NEVER exceeds initial risk ceilings)
        self._baseline_pos_pct = settings.risk_max_position_pct
        self._recent_outcomes: deque[tuple[float, str]] = deque(maxlen=10)
        self._strategy_stats: dict[str, StrategyStats] = {}
        self._benched_until: dict[str, datetime] = {}

    def is_strategy_allowed(self, strategy_name: str, *, now: datetime | None = None) -> bool:
        if not self.enabled:
            return True
        until = self._benched_until.get(strategy_name)
        if until is None:
            return True
        current = now or datetime.now(UTC)
        if current >= until:
            self._benched_until.pop(strategy_name, None)
            return True
        return False

    def _log_adaptation(
        self,
        *,
        ts: datetime,
        trigger: str,
        target: str,
        param: str,
        old_value: str,
        new_value: str,
        reason: str,
    ) -> AdaptationRecord:
        rec = AdaptationRecord(
            ts=ts,
            trigger=trigger,
            target=target,
            param=param,
            old_value=old_value,
            new_value=new_value,
            reason=reason,
        )
        self.db.insert_adaptation(rec)
        logger.info(
            "self_improver_adapted",
            trigger=trigger,
            target=target,
            param=param,
            old_value=old_value,
            new_value=new_value,
            reason=reason,
        )
        return rec

    def _tighten_strategy(self, strategy_name: str, now: datetime) -> AdaptationRecord | None:
        strat = self.strategies.get(strategy_name)
        if strat is None:
            return None
        if hasattr(strat, "volume_mult"):
            old_v = float(strat.volume_mult)
            new_v = round(min(3.0, old_v + 0.25), 2)
            if new_v > old_v:
                strat.volume_mult = new_v
                return self._log_adaptation(
                    ts=now,
                    trigger="strategy_loss_streak",
                    target=strategy_name,
                    param="volume_mult",
                    old_value=f"{old_v:.2f}",
                    new_value=f"{new_v:.2f}",
                    reason="Exigir mayor confirmación de volumen tras racha de pérdidas",
                )
        if hasattr(strat, "oversold"):
            old_v = float(strat.oversold)
            new_v = round(max(18.0, old_v - 2.0), 1)
            if new_v < old_v:
                strat.oversold = new_v
                return self._log_adaptation(
                    ts=now,
                    trigger="strategy_loss_streak",
                    target=strategy_name,
                    param="oversold",
                    old_value=f"{old_v:.1f}",
                    new_value=f"{new_v:.1f}",
                    reason="Exigir sobreventa RSI más extrema tras racha de pérdidas",
                )
        if hasattr(strat, "min_volume_ratio"):
            old_v = float(strat.min_volume_ratio)
            new_v = round(min(2.8, old_v + 0.25), 2)
            if new_v > old_v:
                strat.min_volume_ratio = new_v
                return self._log_adaptation(
                    ts=now,
                    trigger="strategy_loss_streak",
                    target=strategy_name,
                    param="min_volume_ratio",
                    old_value=f"{old_v:.2f}",
                    new_value=f"{new_v:.2f}",
                    reason="Exigir mayor volumen al recuperar VWAP tras racha de pérdidas",
                )
        return None

    def record_closed_trade(
        self,
        trade: TradeRecord,
        *,
        exit_reason: str,
        category: str = "other",
        now: datetime | None = None,
    ) -> list[AdaptationRecord]:
        """Inspect a closed trade outcome and apply bounded paper-mode adaptations."""
        if not self.enabled or self.settings.trading_mode != TradingMode.PAPER:
            return []

        current = now or datetime.now(UTC)
        pnl = trade.pnl_sol if trade.pnl_sol is not None else 0.0
        self._recent_outcomes.append((pnl, category))

        st = self._strategy_stats.setdefault(trade.strategy_name, StrategyStats())
        st.net_pnl += pnl
        if pnl > 0:
            st.wins += 1
            st.consecutive_wins += 1
            st.consecutive_losses = 0
        else:
            st.losses += 1
            st.consecutive_losses += 1
            st.consecutive_wins = 0

        applied: list[AdaptationRecord] = []

        # 1. Rug / Dev dump / Whale peel / Trapped -> immediately harden on-chain safety gates
        if category in ("rug_liquidity", "dev_dump", "whale_peel", "trapped"):
            old_liq = self.settings.risk_min_liquidity_usd
            new_liq = round(min(250_000.0, old_liq * 1.20), 2)
            if new_liq > old_liq:
                self.settings.risk_min_liquidity_usd = new_liq
                applied.append(
                    self._log_adaptation(
                        ts=current,
                        trigger=category,
                        target="settings",
                        param="risk_min_liquidity_usd",
                        old_value=f"{old_liq:.0f}",
                        new_value=f"{new_liq:.0f}",
                        reason=f"Incidente {category} ({exit_reason}): subir liquidez mínima",
                    )
                )
            old_top10 = self.settings.scout_max_top10_pct
            new_top10 = round(max(0.20, old_top10 - 0.03), 3)
            if new_top10 < old_top10:
                self.settings.scout_max_top10_pct = new_top10
                applied.append(
                    self._log_adaptation(
                        ts=current,
                        trigger=category,
                        target="settings",
                        param="scout_max_top10_pct",
                        old_value=f"{old_top10:.3f}",
                        new_value=f"{new_top10:.3f}",
                        reason=f"Incidente {category}: exigir menor concentración top-10",
                    )
                )
            old_lp = self.settings.tripwire_lp_drop_pct
            new_lp = round(max(0.15, old_lp - 0.03), 3)
            if new_lp < old_lp:
                self.settings.tripwire_lp_drop_pct = new_lp
                applied.append(
                    self._log_adaptation(
                        ts=current,
                        trigger=category,
                        target="settings",
                        param="tripwire_lp_drop_pct",
                        old_value=f"{old_lp:.3f}",
                        new_value=f"{new_lp:.3f}",
                        reason=f"Incidente {category}: disparar salida por caída de LP antes",
                    )
                )

        # 2. Strategy loss streak -> tighten entry threshold & bench strategy if >= 3 losses
        if st.consecutive_losses >= self.loss_streak_to_adapt:
            strat_adapt = self._tighten_strategy(trade.strategy_name, current)
            if strat_adapt is not None:
                applied.append(strat_adapt)

        if st.consecutive_losses >= max(3, self.loss_streak_to_adapt + 1):
            bench_until = current + timedelta(minutes=self.strategy_bench_minutes)
            self._benched_until[trade.strategy_name] = bench_until
            st.consecutive_losses = 0
            applied.append(
                self._log_adaptation(
                    ts=current,
                    trigger="strategy_bench",
                    target=trade.strategy_name,
                    param="enabled_until",
                    old_value="active",
                    new_value=bench_until.isoformat(),
                    reason=(
                        f"Estrategia pausada {self.strategy_bench_minutes}m tras racha de pérdidas"
                    ),
                )
            )

        # 3. Repeated stop-losses in recent window -> reduce position size defensively
        recent_sl = sum(
            1 for p, cat in list(self._recent_outcomes)[-5:] if p < 0 and cat == "stop_loss"
        )
        if pnl < 0 and category == "stop_loss" and recent_sl >= 2:
            old_pos = self.settings.risk_max_position_pct
            new_pos = round(max(0.005, old_pos * 0.80), 4)
            if new_pos < old_pos:
                self.settings.risk_max_position_pct = new_pos
                applied.append(
                    self._log_adaptation(
                        ts=current,
                        trigger="repeated_stop_loss",
                        target="settings",
                        param="risk_max_position_pct",
                        old_value=f"{old_pos:.4f}",
                        new_value=f"{new_pos:.4f}",
                        reason="Reducir tamaño de posición defensivamente tras múltiples stop-loss",
                    )
                )

        # 4. Positive recovery -> restore position size smoothly back up to baseline ceiling
        if (
            pnl > 0
            and st.consecutive_wins >= 2
            and self.settings.risk_max_position_pct < self._baseline_pos_pct
        ):
            old_pos = self.settings.risk_max_position_pct
            new_pos = round(min(self._baseline_pos_pct, old_pos * 1.15), 4)
            if new_pos > old_pos:
                self.settings.risk_max_position_pct = new_pos
                applied.append(
                    self._log_adaptation(
                        ts=current,
                        trigger="positive_recovery",
                        target="settings",
                        param="risk_max_position_pct",
                        old_value=f"{old_pos:.4f}",
                        new_value=f"{new_pos:.4f}",
                        reason="Racha ganadora confirmada: restaurar sizing hacia baseline",
                    )
                )

        return applied
