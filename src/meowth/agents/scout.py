"""Scout agent: discovers graduated Solana pairs and applies deterministic hard filters."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

import structlog

from meowth.config import Settings
from meowth.data.dexscreener import ALLOWED_DEXS, DexPairSnapshot, DexScreenerClient
from meowth.data.jupiter import JupiterQuoteClient
from meowth.data.rugcheck import RugCheckClient, RugCheckError, RugCheckReport
from meowth.data.solana_rpc import (
    OnChainInspectionError,
    OnChainTokenInspector,
    count_smart_wallet_hits,
    estimate_bundle_cluster_pct,
)
from meowth.models import PipelineStage, Rejection, TokenCandidate
from meowth.storage.db import TradingDatabase

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class AuditCheckItem:
    name: str
    passed: bool
    detail: str


@dataclass(slots=True)
class TokenAuditReport:
    """Standalone deterministic security & rug-risk audit report for a Solana mint."""

    mint: str
    symbol: str = "UNKNOWN"
    passed: bool = False
    risk_level: str = "high"
    checks: list[AuditCheckItem] = field(default_factory=list)
    metrics: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "mint": self.mint,
            "symbol": self.symbol,
            "passed": self.passed,
            "risk_level": self.risk_level,
            "checks": [
                {"name": c.name, "passed": c.passed, "detail": c.detail}
                for c in self.checks
            ],
            "metrics": self.metrics,
        }


class ScoutAgent:
    """Filters candidate Solana tokens with hard on-chain & liquidity rules before LLM/Strategy."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: TradingDatabase,
        dexscreener: DexScreenerClient,
        inspector: OnChainTokenInspector,
        jupiter: JupiterQuoteClient,
        rugcheck: RugCheckClient | None = None,
        max_top_holder_pct: float = 0.25,
        max_top10_pct: float | None = None,
        max_bundle_pct: float | None = None,
        max_wash_ratio: float | None = None,
        smart_wallets: Sequence[str] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.dexscreener = dexscreener
        self.inspector = inspector
        self.jupiter = jupiter
        self.rugcheck = rugcheck
        self.max_top_holder_pct = max_top_holder_pct
        self.max_top10_pct = (
            max_top10_pct if max_top10_pct is not None else settings.scout_max_top10_pct
        )
        self.max_bundle_pct = (
            max_bundle_pct if max_bundle_pct is not None else settings.scout_max_bundle_pct
        )
        self.max_wash_ratio = (
            max_wash_ratio if max_wash_ratio is not None else settings.scout_max_wash_ratio
        )
        self.smart_wallets = (
            list(smart_wallets) if smart_wallets is not None else settings.smart_wallets
        )

    def _reject(self, mint: str, reason: str, details: dict | None = None) -> Rejection:
        rejection = Rejection(
            mint=mint,
            stage=PipelineStage.SCOUT,
            reason=reason,
            details=details or {},
        )
        self.db.insert_rejection(rejection)
        return rejection

    async def _fetch_rugcheck_optional(self, mint: str) -> RugCheckReport | None:
        if self.rugcheck is None or not self.settings.rugcheck_enabled:
            return None
        try:
            return await self.rugcheck.fetch_report(mint)
        except RugCheckError as exc:
            logger.warning("rugcheck_unavailable", mint=mint, error=str(exc))
            return None

    async def evaluate_pair(
        self,
        pair: DexPairSnapshot,
        *,
        now: datetime | None = None,
    ) -> tuple[TokenCandidate | None, Rejection | None]:
        current = now or datetime.now(UTC)

        # 1. Graduated DEX only (Raydium, Orca, Meteora, PumpSwap)
        if pair.dex not in ALLOWED_DEXS:
            return None, self._reject(
                pair.mint,
                f"RECHAZADA: DEX no permitido ({pair.dex})",
                {"dex": pair.dex},
            )

        # 2. Minimum liquidity
        if pair.liquidity_usd < self.settings.risk_min_liquidity_usd:
            return None, self._reject(
                pair.mint,
                (
                    f"RECHAZADA: liquidez USD {pair.liquidity_usd:,.0f}, "
                    f"mínimo USD {self.settings.risk_min_liquidity_usd:,.0f}"
                ),
                {"liquidity_usd": pair.liquidity_usd},
            )

        # 3. Minimum age (>= 60 min by default)
        if pair.created_at is None:
            return None, self._reject(pair.mint, "RECHAZADA: fecha de creación desconocida")

        age_minutes = (current - pair.created_at).total_seconds() / 60.0
        if age_minutes < self.settings.risk_min_token_age_minutes:
            return None, self._reject(
                pair.mint,
                (
                    f"RECHAZADA: edad del token {age_minutes:.0f}m, "
                    f"mínimo {self.settings.risk_min_token_age_minutes}m"
                ),
                {"age_minutes": age_minutes},
            )

        # 4. Wash-trading anomaly gate (volume_h1 / liquidity ratio)
        wash_ratio = (pair.volume_h1_usd / pair.liquidity_usd) if pair.liquidity_usd > 0 else 0.0
        if wash_ratio > self.max_wash_ratio:
            return None, self._reject(
                pair.mint,
                (
                    f"RECHAZADA: posible wash trading (vol 1h/liq {wash_ratio:.1f}x > "
                    f"límite {self.max_wash_ratio:.1f}x)"
                ),
                {"wash_ratio": wash_ratio},
            )

        # 5. On-chain security checks (mint/freeze authority & top holder concentration)
        try:
            security = await self.inspector.inspect_mint(pair.mint)
        except OnChainInspectionError as exc:
            return None, self._reject(
                pair.mint,
                f"RECHAZADA: error en inspección on-chain ({exc})",
            )

        if not security.mint_authority_revoked:
            return None, self._reject(pair.mint, "RECHAZADA: mint authority activa")

        if not security.freeze_authority_revoked:
            return None, self._reject(pair.mint, "RECHAZADA: freeze authority activa")

        if (
            security.top_holder_pct is not None
            and security.top_holder_pct > self.max_top_holder_pct
        ):
            return None, self._reject(
                pair.mint,
                (
                    f"RECHAZADA: top holder concentra {security.top_holder_pct:.1%}, "
                    f"límite {self.max_top_holder_pct:.1%}"
                ),
                {"top_holder_pct": security.top_holder_pct},
            )

        if (
            security.top10_holders_pct is not None
            and security.top10_holders_pct > self.max_top10_pct
        ):
            return None, self._reject(
                pair.mint,
                (
                    f"RECHAZADA: top 10 holders concentran {security.top10_holders_pct:.1%}, "
                    f"límite {self.max_top10_pct:.1%}"
                ),
                {"top10_holders_pct": security.top10_holders_pct},
            )

        # 6. Optional RugCheck verification (rugged flag, score threshold, creator wallet)
        rc_report = await self._fetch_rugcheck_optional(pair.mint)
        effective_top10 = security.top10_holders_pct
        if rc_report is not None:
            if effective_top10 is None and rc_report.top_holders_pct is not None:
                effective_top10 = rc_report.top_holders_pct
                if effective_top10 > self.max_top10_pct:
                    return None, self._reject(
                        pair.mint,
                        (
                            f"RECHAZADA: top holders (RugCheck) concentran "
                            f"{effective_top10:.1%}, límite {self.max_top10_pct:.1%}"
                        ),
                        {"top10_holders_pct": effective_top10},
                    )
            if rc_report.rugged:
                return None, self._reject(
                    pair.mint,
                    "RECHAZADA: marcado como rugged en RugCheck",
                    {"rugcheck_score": rc_report.score, "risks": rc_report.risks},
                )
            if rc_report.score > self.settings.rugcheck_max_score:
                return None, self._reject(
                    pair.mint,
                    (
                        f"RECHAZADA: RugCheck score {rc_report.score}, "
                        f"máximo {self.settings.rugcheck_max_score}"
                    ),
                    {"rugcheck_score": rc_report.score, "risks": rc_report.risks},
                )

        # 7. Deterministic sniper bundle / cluster detection
        bundle_pct = estimate_bundle_cluster_pct(
            security.largest_accounts,
            security.total_supply,
        )
        if bundle_pct > self.max_bundle_pct:
            return None, self._reject(
                pair.mint,
                (
                    f"RECHAZADA: bundle/snipers estimados {bundle_pct:.1%}, "
                    f"límite {self.max_bundle_pct:.1%}"
                ),
                {"bundle_pct": bundle_pct},
            )

        # 8. Jupiter sellability (honeypot) & buy price impact check
        sell_check = await self.jupiter.check_sellable(
            pair.mint,
            token_decimals=security.decimals,
            slippage_bps=int(self.settings.risk_max_price_impact_pct * 10_000),
        )
        if not sell_check.sellable:
            return None, self._reject(
                pair.mint,
                sell_check.reason,
                {"roundtrip_loss_pct": sell_check.roundtrip_loss_pct},
            )

        if (
            sell_check.buy_quote is not None
            and sell_check.buy_quote.price_impact_pct > self.settings.risk_max_price_impact_pct
        ):
            impact = sell_check.buy_quote.price_impact_pct
            return None, self._reject(
                pair.mint,
                (
                    f"RECHAZADA: slippage estimado {impact:.1%}, "
                    f"límite {self.settings.risk_max_price_impact_pct:.1%}"
                ),
                {"price_impact_pct": impact},
            )

        # 9. Smart wallet overlap scoring (deterministic signal metadata)
        smart_hits = count_smart_wallet_hits(security.largest_accounts.keys(), self.smart_wallets)

        candidate = TokenCandidate(
            mint=pair.mint,
            symbol=pair.symbol,
            name=pair.name,
            decimals=security.decimals,
            pool_address=pair.pool_address,
            dex=pair.dex,
            created_at=pair.created_at,
            liquidity_usd=pair.liquidity_usd,
            mint_authority_revoked=True,
            freeze_authority_revoked=True,
            top_holder_pct=security.top_holder_pct,
            top10_holders_pct=effective_top10,
            dev_wallet=rc_report.creator_wallet if rc_report is not None else None,
            rugcheck_score=rc_report.score if rc_report is not None else None,
            bundle_pct=bundle_pct,
            smart_wallet_hits=smart_hits,
            status="approved",
            updated_at=current,
        )
        self.db.upsert_token(candidate)
        return candidate, None

    async def scan_mints(
        self,
        mints: list[str],
        *,
        now: datetime | None = None,
    ) -> tuple[list[TokenCandidate], list[Rejection]]:
        """Fetch pairs for the given mints, pick highest-liquidity pair per mint, and filter."""
        pairs = await self.dexscreener.fetch_token_pairs(mints)
        best_by_mint: dict[str, DexPairSnapshot] = {}
        for pair in pairs:
            prev = best_by_mint.get(pair.mint)
            if prev is None or pair.liquidity_usd > prev.liquidity_usd:
                best_by_mint[pair.mint] = pair

        approved: list[TokenCandidate] = []
        rejected: list[Rejection] = []
        for pair in best_by_mint.values():
            cand, rej = await self.evaluate_pair(pair, now=now)
            if cand is not None:
                approved.append(cand)
            if rej is not None:
                rejected.append(rej)
        return approved, rejected

    async def audit_token(
        self,
        mint: str,
        *,
        now: datetime | None = None,
    ) -> TokenAuditReport:
        """Run the full deterministic security checklist without mutating trading state."""
        current = now or datetime.now(UTC)
        checks: list[AuditCheckItem] = []
        metrics: dict[str, object] = {}
        symbol = "UNKNOWN"

        # DexScreener pair metadata
        pairs = await self.dexscreener.fetch_token_pairs([mint])
        pair: DexPairSnapshot | None = None
        for p in pairs:
            if p.mint == mint and (pair is None or p.liquidity_usd > pair.liquidity_usd):
                pair = p

        if pair is None:
            checks.append(AuditCheckItem("dex_pair", False, "No se encontró par en DexScreener"))
        else:
            symbol = pair.symbol
            metrics["dex"] = pair.dex
            metrics["liquidity_usd"] = pair.liquidity_usd
            metrics["volume_h1_usd"] = pair.volume_h1_usd
            checks.append(
                AuditCheckItem(
                    "allowed_dex",
                    pair.dex in ALLOWED_DEXS,
                    f"DEX={pair.dex}",
                )
            )
            checks.append(
                AuditCheckItem(
                    "min_liquidity",
                    pair.liquidity_usd >= self.settings.risk_min_liquidity_usd,
                    (
                        f"liq=${pair.liquidity_usd:,.0f} "
                        f"(min ${self.settings.risk_min_liquidity_usd:,.0f})"
                    ),
                )
            )
            age_min = (
                (current - pair.created_at).total_seconds() / 60.0
                if pair.created_at is not None
                else -1.0
            )
            metrics["age_minutes"] = round(age_min, 1)
            checks.append(
                AuditCheckItem(
                    "min_age",
                    age_min >= self.settings.risk_min_token_age_minutes,
                    f"edad={age_min:.0f}m (min {self.settings.risk_min_token_age_minutes}m)",
                )
            )
            wash_ratio = (
                pair.volume_h1_usd / pair.liquidity_usd if pair.liquidity_usd > 0 else 0.0
            )
            metrics["wash_ratio"] = round(wash_ratio, 2)
            checks.append(
                AuditCheckItem(
                    "wash_trading",
                    wash_ratio <= self.max_wash_ratio,
                    f"vol1h/liq={wash_ratio:.2f}x (max {self.max_wash_ratio:.1f}x)",
                )
            )

        # On-chain RPC inspection
        decimals = 6
        try:
            security = await self.inspector.inspect_mint(mint)
            decimals = security.decimals
            bundle_pct = estimate_bundle_cluster_pct(
                security.largest_accounts, security.total_supply
            )
            smart_hits = count_smart_wallet_hits(
                security.largest_accounts.keys(), self.smart_wallets
            )
            metrics.update(
                {
                    "decimals": security.decimals,
                    "top_holder_pct": security.top_holder_pct,
                    "top10_holders_pct": security.top10_holders_pct,
                    "bundle_pct": round(bundle_pct, 4),
                    "smart_wallet_hits": smart_hits,
                }
            )
            checks.append(
                AuditCheckItem(
                    "mint_authority",
                    security.mint_authority_revoked,
                    "revocada" if security.mint_authority_revoked else "ACTIVA",
                )
            )
            checks.append(
                AuditCheckItem(
                    "freeze_authority",
                    security.freeze_authority_revoked,
                    "revocada" if security.freeze_authority_revoked else "ACTIVA",
                )
            )
            checks.append(
                AuditCheckItem(
                    "top_holder",
                    security.top_holder_pct is None
                    or security.top_holder_pct <= self.max_top_holder_pct,
                    f"{(security.top_holder_pct or 0.0):.1%} (max {self.max_top_holder_pct:.1%})",
                )
            )
            checks.append(
                AuditCheckItem(
                    "top10_holders",
                    security.top10_holders_pct is None
                    or security.top10_holders_pct <= self.max_top10_pct,
                    f"{(security.top10_holders_pct or 0.0):.1%} (max {self.max_top10_pct:.1%})",
                )
            )
            checks.append(
                AuditCheckItem(
                    "bundle_cluster",
                    bundle_pct <= self.max_bundle_pct,
                    f"{bundle_pct:.1%} (max {self.max_bundle_pct:.1%})",
                )
            )
        except OnChainInspectionError as exc:
            checks.append(AuditCheckItem("solana_rpc", False, str(exc)))

        # RugCheck optional
        rc_report = await self._fetch_rugcheck_optional(mint)
        if rc_report is not None:
            metrics["rugcheck_score"] = rc_report.score
            metrics["rugcheck_rugged"] = rc_report.rugged
            metrics["rugcheck_risks"] = rc_report.risks
            metrics["lp_locked_pct"] = rc_report.lp_locked_pct
            checks.append(
                AuditCheckItem(
                    "rugcheck",
                    (not rc_report.rugged) and rc_report.score <= self.settings.rugcheck_max_score,
                    f"score={rc_report.score}, rugged={rc_report.rugged}",
                )
            )

        # Jupiter anti-honeypot simulation
        sell_check = await self.jupiter.check_sellable(
            mint,
            token_decimals=decimals,
            slippage_bps=int(self.settings.risk_max_price_impact_pct * 10_000),
        )
        metrics["roundtrip_loss_pct"] = sell_check.roundtrip_loss_pct
        if sell_check.buy_quote is not None:
            metrics["buy_price_impact_pct"] = sell_check.buy_quote.price_impact_pct
        checks.append(
            AuditCheckItem(
                "jupiter_sellable",
                sell_check.sellable,
                sell_check.reason,
            )
        )
        impact_ok = (
            sell_check.buy_quote is None
            or sell_check.buy_quote.price_impact_pct <= self.settings.risk_max_price_impact_pct
        )
        checks.append(
            AuditCheckItem(
                "price_impact",
                impact_ok,
                (
                    f"{sell_check.buy_quote.price_impact_pct:.2%}"
                    if sell_check.buy_quote is not None
                    else "N/A"
                ),
            )
        )

        failed_count = sum(1 for c in checks if not c.passed)
        passed = failed_count == 0
        risk_level = "low" if passed else ("medium" if failed_count == 1 else "high")
        return TokenAuditReport(
            mint=mint,
            symbol=symbol,
            passed=passed,
            risk_level=risk_level,
            checks=checks,
            metrics=metrics,
        )
