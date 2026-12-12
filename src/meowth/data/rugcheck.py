"""Async RugCheck API client for deterministic Solana token risk verification."""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx


class RugCheckError(RuntimeError):
    """Raised when RugCheck API fails or returns an unexpected payload."""


@dataclass(slots=True)
class RugCheckReport:
    mint: str
    score: int
    rugged: bool = False
    risks: list[str] = field(default_factory=list)
    creator_wallet: str | None = None
    lp_locked_pct: float | None = None
    insiders_detected: int = 0
    top_holders_pct: float | None = None


class RugCheckClient:
    """Queries api.rugcheck.xyz for token risk scores, LP lock status, and insider flags."""

    def __init__(
        self,
        base_url: str = "https://api.rugcheck.xyz",
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client
        self._owns_client = client is None
        self._timeout = timeout_seconds

    async def fetch_report(self, mint: str) -> RugCheckReport:
        client = self._client or httpx.AsyncClient(timeout=self._timeout)
        try:
            resp = await client.get(f"{self.base_url}/v1/tokens/{mint}/report/summary")
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RugCheckError(f"RugCheck fetch failed for {mint}: {exc}") from exc
        finally:
            if self._owns_client:
                await client.aclose()

        if not isinstance(data, dict):
            raise RugCheckError(f"Unexpected RugCheck payload for {mint}")

        raw_risks = data.get("risks") or []
        risk_names: list[str] = []
        for item in raw_risks:
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("description") or "").strip()
                if name:
                    risk_names.append(name)
            elif isinstance(item, str) and item.strip():
                risk_names.append(item.strip())

        lp_locked_pct: float | None = None
        markets = data.get("markets") or []
        if isinstance(markets, list) and markets:
            first_lp = (markets[0] or {}).get("lp") if isinstance(markets[0], dict) else None
            if isinstance(first_lp, dict) and first_lp.get("lpLockedPct") is not None:
                try:
                    lp_locked_pct = float(first_lp["lpLockedPct"])
                except (TypeError, ValueError):
                    lp_locked_pct = None
        elif data.get("lpLockedPct") is not None:
            try:
                lp_locked_pct = float(data["lpLockedPct"])
            except (TypeError, ValueError):
                lp_locked_pct = None

        insiders_raw = data.get("insidersDetected")
        if insiders_raw is None:
            networks = data.get("insiderNetworks") or []
            insiders_detected = len(networks) if isinstance(networks, list) else 0
        else:
            insiders_detected = int(insiders_raw or 0)

        top_holders_pct: float | None = None
        if data.get("topHoldersPct") is not None:
            try:
                val = float(data["topHoldersPct"])
                top_holders_pct = val / 100.0 if val > 1.0 else val
            except (TypeError, ValueError):
                top_holders_pct = None

        creator = data.get("creator") or data.get("creatorWallet")
        creator_wallet = (
            str(creator).strip() if isinstance(creator, str) and creator.strip() else None
        )

        score_raw = data.get("score_normalised")
        if score_raw is None:
            score_raw = data.get("score", 0)

        return RugCheckReport(
            mint=mint,
            score=int(score_raw or 0),
            rugged=bool(data.get("rugged", False)),
            risks=risk_names,
            creator_wallet=creator_wallet,
            lp_locked_pct=lp_locked_pct,
            insiders_detected=insiders_detected,
            top_holders_pct=top_holders_pct,
        )
