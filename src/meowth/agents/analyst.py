"""Analyst agent (LLM): scores candidate tokens that already passed Scout hard filters."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

import httpx
import structlog

from meowth.llm.client import BudgetedLLMClient, LLMBudgetExceededError
from meowth.models import PipelineStage, Rejection, TokenCandidate
from meowth.storage.db import TradingDatabase

logger = structlog.get_logger(__name__)

ANALYST_SYSTEM_PROMPT = (
    "Eres un analista cuantitativo de riesgo de tokens en Solana. "
    "Evalúa el candidato que ya pasó los filtros duros on-chain y responde SOLO JSON válido "
    'con las claves: {"score": int (0-10), "rug_risk": "low"|"medium"|"high", '
    '"approved": bool, "rationale": str breve}.'
)


@dataclass(slots=True)
class AnalystAssessment:
    approved: bool
    score: int
    rug_risk: str
    rationale: str
    used_llm: bool = True
    skipped_no_change: bool = False


class AnalystAgent:
    """Evaluates candidate quality/sentiment via LLM with no-change diffing & budget fallback."""

    def __init__(
        self,
        *,
        db: TradingDatabase,
        llm: BudgetedLLMClient | None = None,
        min_score: int = 6,
    ) -> None:
        self.db = db
        self.llm = llm
        self.min_score = min_score
        self._last_eval_by_mint: dict[str, tuple[str, AnalystAssessment]] = {}

    @staticmethod
    def _state_fingerprint(token: TokenCandidate, context_summary: str) -> str:
        """Bucket objective state so idle/unchanged cycles skip redundant LLM calls."""
        payload = {
            "symbol": token.symbol,
            "dex": token.dex,
            "liq_bucket_k": round(token.liquidity_usd / 5_000.0),
            "top_holder": round(token.top_holder_pct, 2)
            if token.top_holder_pct is not None
            else None,
            "top10": round(token.top10_holders_pct, 2)
            if token.top10_holders_pct is not None
            else None,
            "rugcheck": token.rugcheck_score,
            "bundle": round(token.bundle_pct, 2) if token.bundle_pct is not None else None,
            "smart_hits": token.smart_wallet_hits,
            "context": context_summary.strip(),
        }
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    async def evaluate_candidate(
        self,
        token: TokenCandidate,
        *,
        context_summary: str = "",
    ) -> AnalystAssessment:
        if self.llm is None:
            return AnalystAssessment(
                approved=True,
                score=7,
                rug_risk="unknown",
                rationale="LLM desactivado: operando con reglas deterministas.",
                used_llm=False,
            )

        fingerprint = self._state_fingerprint(token, context_summary)
        prev = self._last_eval_by_mint.get(token.mint)
        if prev is not None and prev[0] == fingerprint:
            cached_eval = prev[1]
            return AnalystAssessment(
                approved=cached_eval.approved,
                score=cached_eval.score,
                rug_risk=cached_eval.rug_risk,
                rationale=f"no_change: {cached_eval.rationale}",
                used_llm=False,
                skipped_no_change=True,
            )

        user_payload = {
            "mint": token.mint,
            "symbol": token.symbol,
            "name": token.name,
            "dex": token.dex,
            "liquidity_usd": token.liquidity_usd,
            "top_holder_pct": token.top_holder_pct,
            "top10_holders_pct": token.top10_holders_pct,
            "rugcheck_score": token.rugcheck_score,
            "bundle_pct": token.bundle_pct,
            "smart_wallet_hits": token.smart_wallet_hits,
            "context": context_summary,
        }

        try:
            resp = await self.llm.complete_json(
                role="analyst",
                system_prompt=ANALYST_SYSTEM_PROMPT,
                user_prompt=json.dumps(user_payload, sort_keys=True),
                mint=token.mint,
            )
        except LLMBudgetExceededError:
            # Per plan: if daily LLM budget is exceeded, continue with pure deterministic rules
            return AnalystAssessment(
                approved=True,
                score=7,
                rug_risk="unknown",
                rationale="Tope diario de LLM alcanzado: continuando sin filtro IA.",
                used_llm=False,
            )
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("analyst_llm_transient_error", mint=token.mint, error=str(exc))
            return AnalystAssessment(
                approved=True,
                score=7,
                rug_risk="unknown",
                rationale="Error temporal de LLM: continuando con reglas deterministas.",
                used_llm=False,
            )

        data = resp.content
        score = int(data.get("score", 0))
        rug_risk = str(data.get("rug_risk", "high")).lower()
        rationale = str(data.get("rationale", "Sin justificación"))
        approved = (
            bool(data.get("approved", False))
            and score >= self.min_score
            and rug_risk != "high"
        )

        if not approved:
            msg = f"RECHAZADA: Analista LLM score={score}, riesgo={rug_risk} ({rationale})"
            self.db.insert_rejection(
                Rejection(
                    mint=token.mint,
                    stage=PipelineStage.ANALYST,
                    reason=msg,
                    details={"score": score, "rug_risk": rug_risk},
                )
            )

        result = AnalystAssessment(
            approved=approved,
            score=score,
            rug_risk=rug_risk,
            rationale=rationale,
            used_llm=True,
        )
        self._last_eval_by_mint[token.mint] = (fingerprint, result)
        return result
