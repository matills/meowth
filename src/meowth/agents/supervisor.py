"""Supervisor agent (LLM): audits closed trades, post-mortems, and devil's advocate veto."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import httpx
import structlog

from meowth.llm.client import BudgetedLLMClient, LLMBudgetExceededError
from meowth.models import PipelineStage, Rejection, Signal, TokenCandidate
from meowth.storage.db import TradingDatabase

logger = structlog.get_logger(__name__)

SUPERVISOR_SYSTEM_PROMPT = (
    "Eres el Supervisor de un sistema de trading en Solana. "
    "Audita las estadísticas recientes de trades, post-mortems de pérdidas y rechazos, "
    "y propón ajustes prudentes. NUNCA apliques cambios automáticamente: solo propón "
    'para aprobación humana. Responde SOLO JSON válido: {"summary": str, '
    '"loss_patterns": [str], "proposed_adjustments": '
    '[{"param": str, "current": str, "suggested": str, "reason": str}]}.'
)

DEVILS_ADVOCATE_SYSTEM_PROMPT = (
    "Eres el oficial de riesgo 'Abogado del Diablo' (bear veto) antes de ejecutar una compra. "
    "Tu único trabajo es detectar banderas rojas graves comparando el candidato y la señal "
    "contra las lecciones de post-mortems históricos de pérdidas. "
    "Veta SOLO ante riesgos concretos y claros. Responde SOLO JSON válido: "
    '{"veto": bool, "reason": str breve, "risk_flags": [str]}.'
)


@dataclass(slots=True)
class SupervisorReport:
    summary: str
    loss_patterns: list[str]
    proposed_adjustments: list[dict[str, str]]
    used_llm: bool = True


@dataclass(slots=True)
class DevilAdvocateDecision:
    approved: bool
    reason: str = "OK"
    risk_flags: list[str] = field(default_factory=list)
    used_llm: bool = True


class SupervisorAgent:
    """Reads DuckDB performance/post-mortem history for human reviews and bear entry vetoes."""

    def __init__(self, *, db: TradingDatabase, llm: BudgetedLLMClient | None = None) -> None:
        self.db = db
        self.llm = llm

    async def veto_entry(
        self,
        token: TokenCandidate,
        signal: Signal,
        *,
        post_mortem_limit: int = 10,
    ) -> DevilAdvocateDecision:
        """Run a devil's advocate check using recent DuckDB post-mortems before opening a trade."""
        if self.llm is None:
            return DevilAdvocateDecision(
                approved=True,
                reason="Supervisor LLM desactivado",
                used_llm=False,
            )

        payload = {
            "candidate": {
                "mint": token.mint,
                "symbol": token.symbol,
                "dex": token.dex,
                "liquidity_usd": token.liquidity_usd,
                "top_holder_pct": token.top_holder_pct,
                "top10_holders_pct": token.top10_holders_pct,
                "rugcheck_score": token.rugcheck_score,
                "bundle_pct": token.bundle_pct,
                "smart_wallet_hits": token.smart_wallet_hits,
            },
            "signal": {
                "strategy": signal.strategy_name,
                "reason": signal.reason,
                "confidence": signal.confidence,
            },
            "recent_post_mortems": self.db.get_recent_post_mortems(limit=post_mortem_limit),
        }

        try:
            resp = await self.llm.complete_json(
                role="supervisor_veto",
                system_prompt=DEVILS_ADVOCATE_SYSTEM_PROMPT,
                user_prompt=json.dumps(payload, sort_keys=True, default=str),
                mint=token.mint,
            )
        except LLMBudgetExceededError:
            return DevilAdvocateDecision(
                approved=True,
                reason="Tope diario de LLM alcanzado: continuando sin veto IA",
                used_llm=False,
            )
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("supervisor_veto_transient_error", mint=token.mint, error=str(exc))
            return DevilAdvocateDecision(
                approved=True,
                reason="Error temporal de LLM: continuando sin veto IA",
                used_llm=False,
            )

        data = resp.content
        veto = bool(data.get("veto", False))
        reason = str(data.get("reason", "OK"))
        flags = [str(x) for x in data.get("risk_flags", [])]

        if veto:
            msg = f"RECHAZADA: Supervisor Devil's Advocate ({reason})"
            self.db.insert_rejection(
                Rejection(
                    mint=token.mint,
                    stage=PipelineStage.ANALYST,
                    reason=msg,
                    details={"risk_flags": flags, "strategy": signal.strategy_name},
                )
            )
            return DevilAdvocateDecision(
                approved=False,
                reason=msg,
                risk_flags=flags,
                used_llm=True,
            )

        return DevilAdvocateDecision(
            approved=True,
            reason=reason,
            risk_flags=flags,
            used_llm=True,
        )

    async def generate_review(self) -> SupervisorReport:
        stats = {
            "total_trades": self.db.count_rows("trades"),
            "total_rejections": self.db.count_rows("rejections"),
            "total_post_mortems": self.db.count_rows("post_mortems"),
            "daily_llm_spend_usd": self.db.get_daily_llm_spend_usd(),
            "total_llm_spend_usd": self.db.get_total_llm_spend_usd(),
            "recent_trades": self.db.get_recent_trades(limit=25),
            "recent_rejections": self.db.get_recent_rejections(limit=25),
            "recent_post_mortems": self.db.get_recent_post_mortems(limit=25),
        }

        if self.llm is None:
            return SupervisorReport(
                summary=(
                    f"Resumen sin LLM: {stats['total_trades']} trades, "
                    f"{stats['total_rejections']} rechazos, "
                    f"{stats['total_post_mortems']} post-mortems, "
                    f"gasto LLM hoy ${stats['daily_llm_spend_usd']:.4f} "
                    f"(total ${stats['total_llm_spend_usd']:.4f})."
                ),
                loss_patterns=[],
                proposed_adjustments=[],
                used_llm=False,
            )

        try:
            resp = await self.llm.complete_json(
                role="supervisor",
                system_prompt=SUPERVISOR_SYSTEM_PROMPT,
                user_prompt=json.dumps(stats, default=str),
                use_cache=False,
            )
        except LLMBudgetExceededError:
            return SupervisorReport(
                summary="Tope diario de LLM alcanzado: revisión pospuesta.",
                loss_patterns=[],
                proposed_adjustments=[],
                used_llm=False,
            )

        data = resp.content
        return SupervisorReport(
            summary=str(data.get("summary", "")),
            loss_patterns=[str(x) for x in data.get("loss_patterns", [])],
            proposed_adjustments=list(data.get("proposed_adjustments", [])),
            used_llm=True,
        )
