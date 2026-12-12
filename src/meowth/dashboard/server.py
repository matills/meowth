"""Lightweight HTTP dashboard server (JSON API + TradingView Lightweight Charts UI)."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from meowth.storage.db import TradingDatabase

STATIC_DIR = Path(__file__).parent / "static"


def build_dashboard_payload(
    db: TradingDatabase,
    path: str,
    query: dict[str, list[str]],
) -> tuple[int, dict | list]:
    if path == "/api/status":
        approved = db.get_approved_tokens()
        trades = db.get_recent_trades(limit=500)
        equity = db.get_equity_curve(limit=2)
        currency = db.get_state("currency", "SOL") or "SOL"
        realized = [
            t
            for t in trades
            if t.get("status") in ("CLOSED", "PARTIAL") and t.get("pnl_sol") is not None
        ]
        wins = sum(1 for t in realized if float(t["pnl_sol"] or 0.0) > 0)
        losses = sum(1 for t in realized if float(t["pnl_sol"] or 0.0) <= 0)
        gross_pnl = sum(float(t["pnl_sol"] or 0.0) for t in realized)
        latest_eq = equity[-1] if equity else None
        total_llm_spend_usd = db.get_total_llm_spend_usd()
        ref_sol_usd = (
            float(latest_eq["sol_price_usd"])
            if latest_eq and float(latest_eq.get("sol_price_usd") or 0.0) > 0
            else 150.0
        )
        llm_cost_unit = (
            total_llm_spend_usd
            if currency == "USD"
            else (total_llm_spend_usd / max(ref_sol_usd, 1.0))
        )
        net_pnl_after_llm = gross_pnl - llm_cost_unit
        return HTTPStatus.OK, {
            "paused": db.get_state("manual_pause", "false") == "true",
            "currency": currency,
            "market_label": db.get_state("market_label", "SOLANA"),
            "trades_count": db.count_rows("trades"),
            "wins": wins,
            "losses": losses,
            "win_rate": (wins / len(realized)) if realized else 0.0,
            "gross_pnl": gross_pnl,
            "net_pnl_after_llm": net_pnl_after_llm,
            "equity_sol": float(latest_eq["total_equity_sol"]) if latest_eq else 10.0,
            "open_positions": int(latest_eq["open_positions"]) if latest_eq else 0,
            "rejections_count": db.count_rows("rejections"),
            "post_mortems_count": db.count_rows("post_mortems"),
            "adaptations_count": db.count_rows("adaptations"),
            "daily_llm_spend_usd": db.get_daily_llm_spend_usd(),
            "total_llm_spend_usd": total_llm_spend_usd,
            "approved_mints": [t.mint for t in approved],
            "approved_tokens": [
                {
                    "mint": t.mint,
                    "symbol": t.symbol,
                    "dex": t.dex,
                    "liquidity_usd": t.liquidity_usd,
                    "rugcheck_score": t.rugcheck_score,
                    "bundle_pct": t.bundle_pct,
                    "smart_wallet_hits": t.smart_wallet_hits,
                }
                for t in approved
            ],
            "last_data_ts": db.get_state("last_data_ts"),
        }
    if path == "/api/equity":
        return HTTPStatus.OK, db.get_equity_curve(limit=500)
    if path == "/api/trades":
        return HTTPStatus.OK, db.get_recent_trades(limit=100)
    if path == "/api/rejections":
        return HTTPStatus.OK, db.get_recent_rejections(limit=100)
    if path == "/api/post-mortems":
        return HTTPStatus.OK, db.get_recent_post_mortems(limit=50)
    if path == "/api/adaptations":
        return HTTPStatus.OK, db.get_recent_adaptations(limit=50)
    if path == "/api/audit":
        mint = (query.get("mint") or [""])[0].strip()
        if not mint:
            return HTTPStatus.BAD_REQUEST, {"error": "Missing required query param: mint"}
        token = db.get_token(mint)
        snap = db.get_latest_position_snapshot(mint)
        rejs = [r for r in db.get_recent_rejections(limit=200) if r.get("mint") == mint]
        if token is None and not rejs:
            return HTTPStatus.NOT_FOUND, {"error": f"Token not audited yet: {mint}"}
        return HTTPStatus.OK, {
            "mint": mint,
            "token": token.model_dump(mode="json") if token is not None else None,
            "latest_snapshot": snap.model_dump(mode="json") if snap is not None else None,
            "rejections": rejs,
        }
    if path == "/api/candles":
        mint = (query.get("mint") or [""])[0]
        timeframe = (query.get("timeframe") or ["5m"])[0]
        if not mint:
            mints = db.get_approved_mints()
            mint = mints[0] if mints else ""
        if not mint:
            return HTTPStatus.OK, []
        candles = db.get_recent_candles(mint, timeframe=timeframe, limit=300)
        return HTTPStatus.OK, [
            {
                "time": int(c.open_time.timestamp()),
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume_usd,
            }
            for c in candles
        ]
    return HTTPStatus.NOT_FOUND, {"error": "Not found"}


def create_dashboard_server(
    db: TradingDatabase,
    host: str = "0.0.0.0",
    port: int = 8080,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer exposing the dashboard UI and JSON endpoints."""

    class DashboardHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, data: object) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                html_bytes = (STATIC_DIR / "index.html").read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            status, payload = build_dashboard_payload(db, parsed.path, parse_qs(parsed.query))
            self._send_json(status, payload)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/api/pause":
                db.set_state("manual_pause", "true")
                self._send_json(HTTPStatus.OK, {"paused": True})
                return
            if parsed.path == "/api/resume":
                db.set_state("manual_pause", "false")
                self._send_json(HTTPStatus.OK, {"paused": False})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), DashboardHandler)
