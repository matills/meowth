"""Periodic Social/X pulse exit monitor for open positions (uses pluggable LLM client)."""

from __future__ import annotations

import json
from dataclasses import dataclass

import httpx
import structlog

from meowth.llm.client import BudgetedLLMClient, LLMBudgetExceededError
from meowth.models import TokenCandidate
from meowth.storage.db import TradingDatabase

logger = structlog.get_logger(__name__)

PULSE_SYSTEM_PROMPT = (
    "Eres un monitor de riesgo social para posiciones abiertas en Solana. "
    "Evalúa si el impulso social en X/redes sigue activo, se está enfriando, murió por completo "
    "o si un KOL promotor borró su publicación sobre el token. "
    "Responde SOLO JSON válido: "
    '{"status": "active"|"fading"|"dead"|"kol_deleted", '
    '"kol_deleted": bool, "confidence": float (0.0-1.0), "reason": str breve}.'
)


@dataclass(slots=True)
class SocialPulseResult:
    status: str = "active"
    should_exit: bool = False
    kol_deleted: bool = False
    confidence: float = 0.0
    reason: str = "OK"
    used_llm: bool = False


class SocialPulseMonitor:
    """Checks social/X momentum periodically on open positions as an exit-only safeguard."""

    def __init__(
        self,
        *,
        db: TradingDatabase,
        llm: BudgetedLLMClient | None = None,
        min_exit_confidence: float = 0.70,
    ) -> None:
        self.db = db
        self.llm = llm
        self.min_exit_confidence = min_exit_confidence

    async def check_position(
        self,
        token: TokenCandidate,
        *,
        entry_price_sol: float,
        current_price_sol: float,
        hold_minutes: float,
        social_context: str = "",
    ) -> SocialPulseResult:
        if self.llm is None:
            return SocialPulseResult(reason="LLM desactivado", used_llm=False)

        pnl_pct = (
            (current_price_sol - entry_price_sol) / entry_price_sol
            if entry_price_sol > 0
            else 0.0
        )
        payload = {
            "mint": token.mint,
            "symbol": token.symbol,
            "name": token.name,
            "hold_minutes": round(hold_minutes, 1),
            "unrealized_pnl_pct": round(pnl_pct, 4),
            "social_context": social_context,
        }

        try:
            resp = await self.llm.complete_json(
                role="social_pulse",
                system_prompt=PULSE_SYSTEM_PROMPT,
                user_prompt=json.dumps(payload, sort_keys=True),
                mint=token.mint,
                use_cache=False,
            )
        except LLMBudgetExceededError:
            return SocialPulseResult(reason="Tope diario de LLM alcanzado", used_llm=False)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("social_pulse_transient_error", mint=token.mint, error=str(exc))
            return SocialPulseResult(reason="Error temporal de LLM", used_llm=False)

        data = resp.content
        status = str(data.get("status", "active")).lower()
        kol_deleted = bool(data.get("kol_deleted", False)) or status == "kol_deleted"
        confidence = float(data.get("confidence", 0.0))
        reason = str(data.get("reason", "Sin detalle"))

        should_exit = (kol_deleted or status == "dead") and confidence >= self.min_exit_confidence
        return SocialPulseResult(
            status=status,
            should_exit=should_exit,
            kol_deleted=kol_deleted,
            confidence=confidence,
            reason=reason,
            used_llm=True,
        )
