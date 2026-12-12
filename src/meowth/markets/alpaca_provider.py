"""Alpaca US Equities market data & paper order provider (REST, async-first)."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx

from meowth.markets.base import AssetClass, MarketDataProvider, MarketQuote
from meowth.models import Candle, Side, Timeframe


class AlpacaEquityProvider(MarketDataProvider):
    """Fetches US stock L1 quotes and 1m/5m bars from Alpaca Data API and supports paper orders."""

    asset_class = AssetClass.EQUITY
    source_name = "alpaca"

    def __init__(
        self,
        *,
        api_key: str,
        secret_key: str,
        data_url: str = "https://data.alpaca.markets",
        trading_url: str = "https://paper-api.alpaca.markets",
        paper: bool = True,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._api_key = api_key
        self._secret_key = secret_key
        self.data_url = data_url.rstrip("/")
        self.trading_url = trading_url.rstrip("/")
        self.paper = paper
        self._client = client
        self._owns_client = client is None
        self._timeout = timeout_seconds

    def _headers(self) -> dict[str, str]:
        return {
            "APCA-API-KEY-ID": self._api_key,
            "APCA-API-SECRET-KEY": self._secret_key,
        }

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str | int] | None = None,
        json_body: dict[str, object] | None = None,
    ) -> dict:
        client = self._client or httpx.AsyncClient(timeout=self._timeout)
        try:
            resp = await client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
            )
            resp.raise_for_status()
            payload = resp.json()
            return payload if isinstance(payload, dict) else {}
        finally:
            if self._owns_client:
                await client.aclose()

    async def fetch_quote(self, symbol: str) -> MarketQuote:
        sym = symbol.upper()
        data = await self._request("GET", f"{self.data_url}/v2/stocks/{sym}/quotes/latest")
        quote = data.get("quote") or {}
        bid = float(quote.get("bp") or 0.0)
        ask = float(quote.get("ap") or 0.0)
        mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else max(bid, ask)
        return MarketQuote(
            symbol=sym,
            asset_class=self.asset_class,
            price_usd=mid,
            bid_usd=bid if bid > 0 else mid,
            ask_usd=ask if ask > 0 else mid,
            volume_24h_usd=50_000_000.0,
            source=self.source_name,
        )

    async def fetch_candles(
        self,
        symbol: str,
        *,
        timeframe: Timeframe = Timeframe.M5,
        limit: int = 100,
    ) -> list[Candle]:
        sym = symbol.upper()
        tf_str = "1Min" if timeframe == Timeframe.M1 else "5Min"
        data = await self._request(
            "GET",
            f"{self.data_url}/v2/stocks/{sym}/bars",
            params={"timeframe": tf_str, "limit": min(max(limit, 1), 1000)},
        )
        bars = data.get("bars") or []
        candles: list[Candle] = []
        for bar in bars:
            if not isinstance(bar, dict):
                continue
            ts_raw = str(bar.get("t") or "").replace("Z", "+00:00")
            if not ts_raw:
                continue
            close_f = float(bar.get("c") or 0.0)
            vol = float(bar.get("v") or 0.0)
            candles.append(
                Candle(
                    mint=sym,
                    timeframe=timeframe,
                    open_time=datetime.fromisoformat(ts_raw).astimezone(UTC),
                    open=float(bar.get("o") or close_f),
                    high=float(bar.get("h") or close_f),
                    low=float(bar.get("l") or close_f),
                    close=close_f,
                    volume_usd=vol * close_f,
                    liquidity_usd=50_000_000.0,
                )
            )
        return candles

    async def submit_paper_order(
        self,
        *,
        symbol: str,
        side: Side,
        notional_usd: float,
    ) -> dict:
        """Submit a market notional order strictly to Alpaca Paper Trading."""
        if not self.paper or "paper-api" not in self.trading_url:
            raise RuntimeError("submit_paper_order solo permite cuentas Alpaca Paper")
        return await self._request(
            "POST",
            f"{self.trading_url}/v2/orders",
            json_body={
                "symbol": symbol.upper(),
                "side": side.value.lower(),
                "type": "market",
                "time_in_force": "day",
                "notional": f"{notional_usd:.2f}",
            },
        )
