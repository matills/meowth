"""Optional CCXT crypto exchange market data provider (supports 100+ CEXs)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from meowth.markets.base import AssetClass, MarketDataProvider, MarketQuote
from meowth.models import Candle, Timeframe


def normalize_ccxt_symbol(symbol: str) -> str:
    """Convert compact symbols like BTCUSDT into CCXT slash notation (BTC/USDT)."""
    sym = symbol.strip().upper()
    if "/" in sym:
        return sym
    for quote in ("USDT", "USDC", "USD", "BUSD", "EUR"):
        if sym.endswith(quote) and len(sym) > len(quote):
            return f"{sym[:-len(quote)]}/{quote}"
    return sym


class CCXTMarketProvider(MarketDataProvider):
    """Unified Crypto CEX MarketDataProvider backed by CCXT (optional extra `markets`)."""

    asset_class = AssetClass.CRYPTO_CEX

    def __init__(
        self,
        exchange_id: str = "binance",
        *,
        exchange: Any | None = None,
        enable_rate_limit: bool = True,
    ) -> None:
        self.exchange_id = exchange_id.lower()
        self.source_name = f"ccxt:{self.exchange_id}"
        if exchange is not None:
            self._exchange = exchange
        else:
            try:
                import ccxt  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "CCXT es opcional. Instala con: uv sync --extra markets"
                ) from exc
            exchange_cls = getattr(ccxt, self.exchange_id, None)
            if exchange_cls is None:
                raise ValueError(f"Exchange CCXT no soportado: {self.exchange_id}")
            self._exchange = exchange_cls({"enableRateLimit": enable_rate_limit})

    async def fetch_quote(self, symbol: str) -> MarketQuote:
        ccxt_sym = normalize_ccxt_symbol(symbol)
        ticker = await asyncio.to_thread(self._exchange.fetch_ticker, ccxt_sym)
        last = float(ticker.get("last") or ticker.get("close") or 0.0)
        bid = float(ticker.get("bid") or last)
        ask = float(ticker.get("ask") or last)
        quote_vol = float(ticker.get("quoteVolume") or 0.0)
        return MarketQuote(
            symbol=symbol.upper(),
            asset_class=self.asset_class,
            price_usd=last,
            bid_usd=bid if bid > 0 else last,
            ask_usd=ask if ask > 0 else last,
            volume_24h_usd=quote_vol,
            source=self.source_name,
        )

    async def fetch_candles(
        self,
        symbol: str,
        *,
        timeframe: Timeframe = Timeframe.M5,
        limit: int = 100,
    ) -> list[Candle]:
        ccxt_sym = normalize_ccxt_symbol(symbol)
        tf_str = "1m" if timeframe == Timeframe.M1 else "5m"
        raw = await asyncio.to_thread(self._exchange.fetch_ohlcv, ccxt_sym, tf_str, None, limit)
        candles: list[Candle] = []
        for row in raw or []:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            ts_ms, o, h, low_p, c, vol = row[:6]
            close_f = float(c)
            candles.append(
                Candle(
                    mint=symbol.upper(),
                    timeframe=timeframe,
                    open_time=datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=UTC),
                    open=float(o),
                    high=float(h),
                    low=float(low_p),
                    close=close_f,
                    volume_usd=float(vol) * close_f,
                    liquidity_usd=10_000_000.0,
                )
            )
        return candles
