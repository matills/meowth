"""Deterministic post-entry on-chain tripwires (dev sell, CEX transfer, top-10 peel, LP drop)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from meowth.config import Settings
from meowth.models import PositionSnapshotRecord


@dataclass(slots=True)
class TripwireAlert:
    triggered: bool
    trigger_type: str = "none"
    reason: str = "OK"
    details: dict[str, Any] = field(default_factory=dict)


class OnChainTripwireEvaluator:
    """Compares entry vs. current on-chain holder & LP snapshots to force proactive rug exits."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def evaluate(
        self,
        entry: PositionSnapshotRecord,
        current: PositionSnapshotRecord,
    ) -> TripwireAlert:
        # 1. Dev transferred tokens directly to a known CEX deposit wallet
        if current.dev_sent_to_cex:
            return TripwireAlert(
                triggered=True,
                trigger_type="tripwire_dev_to_cex",
                reason="tripwire_dev_to_cex: dev transfirió tokens a un CEX conocido",
                details={"dev_wallet": current.dev_wallet},
            )

        # 2. Dev sold >= threshold (only meaningful if dev held >= min_share at entry)
        if entry.total_supply > 0 and entry.dev_balance > 0:
            dev_entry_share = entry.dev_balance / entry.total_supply
            if dev_entry_share >= self.settings.tripwire_dev_min_share:
                dev_drop_pct = (entry.dev_balance - current.dev_balance) / entry.dev_balance
                if dev_drop_pct >= self.settings.tripwire_dev_sell_pct:
                    return TripwireAlert(
                        triggered=True,
                        trigger_type="tripwire_dev_sold",
                        reason=(
                            f"tripwire_dev_sold: dev vendió {dev_drop_pct:.1%} de su tenencia "
                            f"(tenía {dev_entry_share:.1%} del supply)"
                        ),
                        details={
                            "dev_entry_share": dev_entry_share,
                            "dev_drop_pct": dev_drop_pct,
                        },
                    )

        # 3. Top-10 aggregate peel >= threshold OR >= N top-10 accounts emptied (>90% sold)
        if entry.top10_balances:
            entry_top10_total = sum(v for v in entry.top10_balances.values() if v > 0)
            curr_top10_total = sum(
                max(0.0, current.top10_balances.get(wallet, 0.0))
                for wallet in entry.top10_balances
            )
            emptied_wallets = [
                wallet
                for wallet, init_amt in entry.top10_balances.items()
                if init_amt > 0 and current.top10_balances.get(wallet, 0.0) <= init_amt * 0.10
            ]
            peel_pct = (
                (entry_top10_total - curr_top10_total) / entry_top10_total
                if entry_top10_total > 0
                else 0.0
            )
            if (
                peel_pct >= self.settings.tripwire_top10_peel_pct
                or len(emptied_wallets) >= self.settings.tripwire_top10_emptied_count
            ):
                return TripwireAlert(
                    triggered=True,
                    trigger_type="tripwire_top10_peel",
                    reason=(
                        f"tripwire_top10_peel: top-10 descargó {peel_pct:.1%} "
                        f"({len(emptied_wallets)} wallets vaciadas)"
                    ),
                    details={
                        "peel_pct": peel_pct,
                        "emptied_count": len(emptied_wallets),
                    },
                )

        # 4. Pool liquidity drop >= threshold
        if entry.liquidity_usd > 0 and current.liquidity_usd >= 0:
            lp_drop_pct = (entry.liquidity_usd - current.liquidity_usd) / entry.liquidity_usd
            if lp_drop_pct >= self.settings.tripwire_lp_drop_pct:
                return TripwireAlert(
                    triggered=True,
                    trigger_type="tripwire_lp_drop",
                    reason=(
                        f"tripwire_lp_drop: liquidez cayó {lp_drop_pct:.1%} "
                        f"(${current.liquidity_usd:,.0f} < ${entry.liquidity_usd:,.0f})"
                    ),
                    details={
                        "entry_liquidity_usd": entry.liquidity_usd,
                        "current_liquidity_usd": current.liquidity_usd,
                        "lp_drop_pct": lp_drop_pct,
                    },
                )

        return TripwireAlert(triggered=False)
