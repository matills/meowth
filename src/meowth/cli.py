"""CLI entrypoint for database initialization, config validation, and backups."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading

import httpx
import structlog

from meowth.agents.analyst import AnalystAgent
from meowth.agents.pulse import SocialPulseMonitor
from meowth.agents.scout import ScoutAgent
from meowth.agents.supervisor import SupervisorAgent
from meowth.alerts.telegram import TelegramNotifier
from meowth.backtest.engine import BacktestConfig, BacktestEngine
from meowth.backtest.reports import format_metrics_summary, format_split_validation_report
from meowth.config import Settings
from meowth.dashboard.server import create_dashboard_server
from meowth.data.dexscreener import DexScreenerClient
from meowth.data.ingestor import MarketDataIngestor
from meowth.data.jupiter import LAMPORTS_PER_SOL, WSOL_MINT, JupiterQuoteClient
from meowth.data.rugcheck import RugCheckClient
from meowth.data.solana_rpc import OnChainTokenInspector
from meowth.data.watchlist import ESTABLISHED_SOLANA_MINTS, USDC_MINT
from meowth.engine import TradingEngine
from meowth.execution.multi_asset_paper import MultiAssetPaperExecutor
from meowth.execution.paper import PaperExecutor
from meowth.llm.providers import build_llm_client
from meowth.markets.alpaca_provider import AlpacaEquityProvider
from meowth.markets.base import MarketDataProvider
from meowth.markets.binance import DEFAULT_CRYPTO_SYMBOLS, BinanceMarketProvider
from meowth.markets.ccxt_provider import CCXTMarketProvider
from meowth.markets.stocks import DEFAULT_EQUITY_SYMBOLS, YahooEquityProvider
from meowth.models import Timeframe
from meowth.multi_engine import MultiAssetEngine
from meowth.risk.manager import RiskManager
from meowth.storage.db import TradingDatabase
from meowth.strategies.implementations import (
    MeanReversionStrategy,
    MomentumBreakoutStrategy,
    VwapTrendStrategy,
)

logger = structlog.get_logger(__name__)


def cmd_init_db(settings: Settings) -> int:
    with TradingDatabase(settings.duckdb_path) as db:
        db.init_schema()
        tables = db.list_tables()
    logger.info("duckdb_initialized", path=str(settings.duckdb_path), tables=tables)
    print(f"DuckDB listo en {settings.duckdb_path} ({len(tables)} tablas: {', '.join(tables)})")
    return 0


def cmd_backup_parquet(settings: Settings) -> int:
    with TradingDatabase(settings.duckdb_path, read_only=True) as db:
        target = db.export_parquet_backup(settings.parquet_backup_dir)
    logger.info("parquet_backup_completed", target=str(target))
    print(f"Backup Parquet generado en {target}")
    return 0


def cmd_check_config(settings: Settings) -> int:
    print(f"Modo: {settings.trading_mode.value}")
    print(f"DuckDB: {settings.duckdb_path}")
    print(f"RPC: {settings.solana_rpc_url}")
    print(f"Jupiter: {settings.jupiter_api_url}")
    print(f"Telegram configurado: {'sí' if settings.telegram_enabled else 'no'}")
    print(
        f"LLM: provider={settings.llm_provider}, "
        f"daily_budget=${settings.llm_daily_budget_usd:.2f}"
    )
    print(
        f"Riesgo: max_pos={settings.risk_max_position_pct:.0%}, "
        f"max_open={settings.risk_max_open_positions}, "
        f"max_exp={settings.risk_max_total_exposure_pct:.0%}, "
        f"max_impact={settings.risk_max_price_impact_pct:.0%}"
    )
    return 0


def cmd_scout_scan(settings: Settings, mints: list[str] | None = None) -> int:
    async def _run() -> tuple[int, int]:
        with TradingDatabase(settings.duckdb_path) as db:
            db.init_schema()
            dex = DexScreenerClient(base_url=settings.dexscreener_api_url)
            if mints:
                target_mints = mints
            else:
                boosted = await dex.fetch_latest_boosted_solana_mints()
                target_mints = list(dict.fromkeys(ESTABLISHED_SOLANA_MINTS + boosted))
            scout = ScoutAgent(
                settings=settings,
                db=db,
                dexscreener=dex,
                inspector=OnChainTokenInspector(settings.solana_rpc_url),
                jupiter=JupiterQuoteClient(base_url=settings.jupiter_api_url),
                rugcheck=RugCheckClient(base_url=settings.rugcheck_api_url)
                if settings.rugcheck_enabled
                else None,
            )
            approved, rejected = await scout.scan_mints(target_mints)
            return len(approved), len(rejected)

    ok_count, rej_count = asyncio.run(_run())
    print(f"Scout completado: {ok_count} aprobados, {rej_count} rechazados")
    return 0


def cmd_audit_token(settings: Settings, mint: str, *, as_json: bool = False) -> int:
    async def _run() -> dict[str, object]:
        with TradingDatabase(settings.duckdb_path) as db:
            db.init_schema()
            scout = ScoutAgent(
                settings=settings,
                db=db,
                dexscreener=DexScreenerClient(base_url=settings.dexscreener_api_url),
                inspector=OnChainTokenInspector(settings.solana_rpc_url),
                jupiter=JupiterQuoteClient(base_url=settings.jupiter_api_url),
                rugcheck=RugCheckClient(base_url=settings.rugcheck_api_url)
                if settings.rugcheck_enabled
                else None,
            )
            report = await scout.audit_token(mint)
            return report.to_dict()

    payload = asyncio.run(_run())
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
        return 0

    status_label = "APROBADO" if payload["passed"] else "RECHAZADO"
    print(
        f"=== AUDIT TOKEN {payload['symbol']} ({payload['mint']}) ===\n"
        f"Resultado: {status_label} | Riesgo: {payload['risk_level']}"
    )
    for chk in payload["checks"]:  # type: ignore[union-attr]
        mark = "OK" if chk["passed"] else "FAIL"
        print(f"  [{mark:4}] {chk['name']:20} -> {chk['detail']}")
    return 0


def cmd_ingest_once(settings: Settings) -> int:
    async def _run() -> int:
        with TradingDatabase(settings.duckdb_path) as db:
            db.init_schema()
            ingestor = MarketDataIngestor(
                db=db,
                dexscreener=DexScreenerClient(base_url=settings.dexscreener_api_url),
            )
            return await ingestor.ingest_mints()

    count = asyncio.run(_run())
    print(f"Ingesta completada: {count} tokens actualizados (ticks + velas 1m/5m)")
    return 0


def cmd_test_connections(settings: Settings) -> int:
    async def _run() -> int:
        failures = 0

        # 1. Solana RPC (Helius / QuickNode / public)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(
                    settings.solana_rpc_url,
                    json={"jsonrpc": "2.0", "id": 1, "method": "getSlot", "params": []},
                )
                r.raise_for_status()
                slot = r.json().get("result")
            print(f"[OK] Solana RPC conectado (slot={slot})")
        except Exception as exc:
            failures += 1
            print(f"[ERROR] Solana RPC: {exc}")

        # 2. DexScreener
        try:
            dex = DexScreenerClient(base_url=settings.dexscreener_api_url)
            pairs = await dex.fetch_token_pairs(ESTABLISHED_SOLANA_MINTS[:2])
            print(f"[OK] DexScreener conectado ({len(pairs)} pares recibidos)")
        except Exception as exc:
            failures += 1
            print(f"[ERROR] DexScreener: {exc}")

        # 3. Jupiter Quote API
        try:
            jup = JupiterQuoteClient(base_url=settings.jupiter_api_url)
            q = await jup.get_quote(WSOL_MINT, USDC_MINT, int(0.1 * LAMPORTS_PER_SOL))
            print(f"[OK] Jupiter conectado (impact={q.price_impact_pct:.3%})")
        except Exception as exc:
            failures += 1
            print(f"[ERROR] Jupiter ({settings.jupiter_api_url}): {exc}")

        # 4. Telegram
        notifier = TelegramNotifier.from_settings(settings)
        if notifier.enabled:
            try:
                await notifier.send_message("✅ Solana Paper Trading: conexión de prueba OK.")
                print("[OK] Telegram conectado (mensaje de prueba enviado)")
            except Exception as exc:
                failures += 1
                print(f"[ERROR] Telegram: {exc}")
        else:
            print("[SKIP] Telegram no configurado en .env")

        # 5. LLM
        with TradingDatabase(settings.duckdb_path) as db:
            db.init_schema()
            llm = build_llm_client(settings, db)
            if llm is None:
                print("[SKIP] LLM desactivado (LLM_PROVIDER=none)")
            else:
                try:
                    resp = await llm.complete_json(
                        role="healthcheck",
                        system_prompt='Responde SOLO JSON: {"status": "ok"}',
                        user_prompt="ping",
                        use_cache=False,
                    )
                    print(
                        f"[OK] LLM ({settings.llm_provider}/{settings.llm_model}) "
                        f"respondió: {resp.content}"
                    )
                except Exception as exc:
                    failures += 1
                    print(f"[ERROR] LLM ({settings.llm_provider}): {exc}")

        return 1 if failures else 0

    return asyncio.run(_run())


def cmd_run_paper(
    settings: Settings,
    interval: int = 60,
    dashboard_port: int | None = 8080,
    dashboard_host: str = "127.0.0.1",
) -> int:
    async def _run() -> None:
        with TradingDatabase(settings.duckdb_path) as db:
            db.init_schema()
            server = None
            if dashboard_port:
                server = create_dashboard_server(db, host=dashboard_host, port=dashboard_port)
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                print(f"Dashboard activo en http://{dashboard_host}:{dashboard_port}")

            dex = DexScreenerClient(base_url=settings.dexscreener_api_url)
            jup = JupiterQuoteClient(base_url=settings.jupiter_api_url)
            llm = build_llm_client(settings, db)
            rugcheck = (
                RugCheckClient(base_url=settings.rugcheck_api_url)
                if settings.rugcheck_enabled
                else None
            )
            engine = TradingEngine(
                settings=settings,
                db=db,
                scout=ScoutAgent(
                    settings=settings,
                    db=db,
                    dexscreener=dex,
                    inspector=OnChainTokenInspector(settings.solana_rpc_url),
                    jupiter=jup,
                    rugcheck=rugcheck,
                ),
                analyst=AnalystAgent(db=db, llm=llm),
                supervisor=SupervisorAgent(db=db, llm=llm) if llm is not None else None,
                pulse=SocialPulseMonitor(db=db, llm=llm) if llm is not None else None,
                ingestor=MarketDataIngestor(db=db, dexscreener=dex),
                strategy=MomentumBreakoutStrategy(),
                risk=RiskManager(settings),
                executor=PaperExecutor(settings=settings, db=db, jupiter=jup),
                notifier=TelegramNotifier.from_settings(settings),
                enable_onchain_tripwires=True,
            )
            try:
                await engine.run_forever(
                    interval_seconds=interval,
                    seed_mints=ESTABLISHED_SOLANA_MINTS,
                )
            finally:
                if server is not None:
                    server.shutdown()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        print("\nMotor detenido por el usuario.")
    return 0


def cmd_dashboard(settings: Settings, host: str = "0.0.0.0", port: int = 8080) -> int:
    with TradingDatabase(settings.duckdb_path) as db:
        db.init_schema()
        server = create_dashboard_server(db, host=host, port=port)
        print(f"Dashboard escuchando en http://{host}:{port}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.shutdown()
    return 0


def _build_strategies(choice: str) -> list:
    mapping = {
        "momentum": [MomentumBreakoutStrategy()],
        "rsi": [MeanReversionStrategy()],
        "vwap": [VwapTrendStrategy()],
        "all": [
            MomentumBreakoutStrategy(),
            MeanReversionStrategy(),
            VwapTrendStrategy(),
        ],
    }
    return mapping[choice]


def cmd_run_multi(
    settings: Settings,
    markets: str = "crypto,stocks",
    strategy_choice: str = "all",
    interval: int = 60,
    capital_usd: float = 10_000.0,
    db_path: str = "data/meowth_multi.duckdb",
    dashboard_port: int | None = 8080,
    dashboard_host: str = "127.0.0.1",
    crypto_provider: str = "binance",
    stocks_provider: str = "yahoo",
) -> int:
    selected = {m.strip().lower() for m in markets.split(",") if m.strip()}
    providers: dict[MarketDataProvider, list[str]] = {}
    if "crypto" in selected:
        if crypto_provider == "ccxt":
            providers[CCXTMarketProvider(settings.ccxt_exchange_id)] = DEFAULT_CRYPTO_SYMBOLS
        else:
            providers[BinanceMarketProvider()] = DEFAULT_CRYPTO_SYMBOLS
    if "stocks" in selected:
        if stocks_provider == "alpaca":
            if not settings.alpaca_enabled:
                print("Error: configura ALPACA_API_KEY y ALPACA_SECRET_KEY en .env")
                return 1
            providers[
                AlpacaEquityProvider(
                    api_key=settings.alpaca_api_key.get_secret_value(),  # type: ignore[union-attr]
                    secret_key=settings.alpaca_secret_key.get_secret_value(),  # type: ignore[union-attr]
                    data_url=settings.alpaca_data_url,
                    trading_url=settings.alpaca_trading_url,
                    paper=settings.alpaca_paper,
                )
            ] = DEFAULT_EQUITY_SYMBOLS
        else:
            providers[YahooEquityProvider()] = DEFAULT_EQUITY_SYMBOLS
    if not providers:
        print("Error: especifica al menos un mercado (--markets crypto,stocks)")
        return 1

    async def _run() -> None:
        with TradingDatabase(db_path) as db:
            db.init_schema()
            server = None
            if dashboard_port:
                server = create_dashboard_server(db, host=dashboard_host, port=dashboard_port)
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                print(
                    f"Dashboard activo en http://{dashboard_host}:{dashboard_port} (DB: {db_path})"
                )

            engine = MultiAssetEngine(
                settings=settings,
                db=db,
                providers=providers,
                strategies=_build_strategies(strategy_choice),
                risk=RiskManager(settings),
                executor=MultiAssetPaperExecutor(db=db, initial_capital_usd=capital_usd),
                notifier=TelegramNotifier.from_settings(settings),
            )
            try:
                await engine.run_forever(interval_seconds=interval)
            finally:
                if server is not None:
                    server.shutdown()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        print("\nMotor multi-activo detenido por el usuario.")
    return 0


def cmd_backtest_symbol(
    symbol: str,
    market: str = "crypto",
    limit: int = 300,
    *,
    split_validation: bool = False,
) -> int:
    async def _run() -> None:
        provider: MarketDataProvider = (
            BinanceMarketProvider() if market == "crypto" else YahooEquityProvider()
        )
        candles = await provider.fetch_candles(symbol, timeframe=Timeframe.M5, limit=limit)
        if not candles:
            print(f"Sin velas para {symbol} en {market}")
            return
        print(f"Descargadas {len(candles)} velas 5m de {symbol.upper()} ({provider.source_name})\n")
        bt = BacktestEngine(
            BacktestConfig(
                initial_capital_sol=10_000.0,
                pool_fee_bps=10.0 if market == "crypto" else 0.0,
                slippage_bps=10.0,
                network_fee_sol=0.0,
            )
        )
        for strat in (MomentumBreakoutStrategy(), MeanReversionStrategy(), VwapTrendStrategy()):
            if split_validation:
                split_res = bt.run_train_val_test_split(strat, symbol.upper(), candles)
                print(format_split_validation_report(split_res, currency="USD"))
            else:
                res = bt.run(strat, symbol.upper(), candles)
                print(format_metrics_summary(res, currency="USD"))
            print("-" * 60)

    asyncio.run(_run())
    return 0


def cmd_gate_check(db_path: str, *, sol_price_usd: float | None = None) -> int:
    import math

    with TradingDatabase(db_path, read_only=True) as db:
        currency = db.get_state("currency", "SOL") or "SOL"
        trades = db.get_recent_trades(limit=5000)
        equity = db.get_equity_curve(limit=5000)
        llm_cost_today = db.get_daily_llm_spend_usd()
        llm_cost_total = db.get_total_llm_spend_usd()
        post_mortems_count = db.count_rows("post_mortems")

    realized = [
        t
        for t in trades
        if t.get("status") in ("CLOSED", "PARTIAL") and t.get("pnl_sol") is not None
    ]
    pnls = [float(t["pnl_sol"]) for t in realized]
    wins = [p for p in pnls if p > 0]
    losses = [abs(p) for p in pnls if p < 0]
    gross_pnl = sum(pnls)
    gross_profit = sum(wins)
    gross_loss = sum(losses)
    pf = (
        (gross_profit / gross_loss)
        if gross_loss > 0
        else (float("inf") if gross_profit > 0 else 0.0)
    )

    ref_sol_usd = sol_price_usd
    if ref_sol_usd is None:
        latest_sol_prices = [
            float(e["sol_price_usd"]) for e in equity if float(e.get("sol_price_usd") or 0.0) > 0
        ]
        ref_sol_usd = latest_sol_prices[-1] if latest_sol_prices else 150.0

    llm_cost_in_unit = (
        llm_cost_total if currency == "USD" else (llm_cost_total / max(ref_sol_usd, 1.0))
    )
    net_pnl_post_api = gross_pnl - llm_cost_in_unit

    max_dd = max((float(e["drawdown_pct"]) for e in equity), default=0.0)
    sorted_pnls = sorted(pnls, reverse=True)
    drop_n = max(1, math.ceil(len(pnls) * 0.05)) if len(pnls) >= 2 else 0
    pnl_no_top5 = sum(sorted_pnls[drop_n:])

    checks = [
        ("Trades realizados >= 100", len(realized) >= 100, f"{len(realized)} / 100"),
        ("Retorno bruto > 0", gross_pnl > 0, f"{gross_pnl:+.4f} {currency}"),
        ("Retorno neto post-API > 0", net_pnl_post_api > 0, f"{net_pnl_post_api:+.4f} {currency}"),
        ("Profit factor > 1.3", pf > 1.3, f"{pf:.2f}"),
        ("Max drawdown < 20%", max_dd < 0.20, f"{max_dd:.1%}"),
        ("Ganancia sin top 5% > 0", pnl_no_top5 > 0, f"{pnl_no_top5:+.4f} {currency}"),
    ]
    print(f"=== GATE B AUDIT ({db_path}) ===")
    for label, ok, val in checks:
        mark = "OK" if ok else "PENDIENTE"
        print(f"[{mark:9}] {label:26} -> {val}")
    print(
        f"Gasto LLM hoy: ${llm_cost_today:.4f} USD | "
        f"Acumulado: ${llm_cost_total:.4f} USD ({llm_cost_in_unit:.4f} {currency}) | "
        f"Post-mortems: {post_mortems_count}"
    )
    ready = all(ok for _, ok, _ in checks)
    print(f"\nResultado Gate B: {'LISTO PARA FASE 4' if ready else 'SEGUIR EN PAPER TRADING'}")
    return 0


def cmd_supervisor_review(settings: Settings) -> int:
    async def _run() -> str:
        with TradingDatabase(settings.duckdb_path) as db:
            db.init_schema()
            llm = build_llm_client(settings, db)
            report = await SupervisorAgent(db=db, llm=llm).generate_review()
            return report.summary

    print(asyncio.run(_run()))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="meowth")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Initialize the local DuckDB schema")
    sub.add_parser("backup-parquet", help="Export all DuckDB tables to Parquet")
    sub.add_parser("check-config", help="Validate and print current configuration")
    scout_p = sub.add_parser("scout-scan", help="Discover and filter Solana candidate tokens")
    scout_p.add_argument("--mints", nargs="*", help="Optional explicit mint addresses to evaluate")
    audit_p = sub.add_parser(
        "audit-token", help="Run full standalone deterministic rug-risk audit for a Solana mint"
    )
    audit_p.add_argument("mint", help="Solana SPL token mint address")
    audit_p.add_argument("--json", action="store_true", help="Output structured JSON report")
    sub.add_parser("ingest-once", help="Poll approved tokens into ticks and 1m/5m candles")
    sub.add_parser("test-connections", help="Verify RPC, DexScreener, Jupiter, Telegram, and LLM")
    run_p = sub.add_parser("run-paper", help="Run the 24/7 paper trading engine")
    run_p.add_argument("--interval", type=int, default=60, help="Loop interval in seconds")
    run_p.add_argument(
        "--dashboard-port",
        type=int,
        default=8080,
        help="Port for embedded Lightweight Charts dashboard (0 to disable)",
    )
    run_p.add_argument("--dashboard-host", default="127.0.0.1")
    multi_p = sub.add_parser(
        "run-multi",
        help="Run 24/7 paper engine across high-liquidity crypto (Binance) and US stocks",
    )
    multi_p.add_argument(
        "--markets", default="crypto,stocks", help="Comma-separated: crypto,stocks"
    )
    multi_p.add_argument(
        "--strategy",
        choices=["all", "momentum", "rsi", "vwap"],
        default="all",
        help="Strategies to run simultaneously (default: all)",
    )
    multi_p.add_argument("--interval", type=int, default=60)
    multi_p.add_argument("--capital-usd", type=float, default=10_000.0)
    multi_p.add_argument("--db", default="data/meowth_multi.duckdb")
    multi_p.add_argument("--dashboard-port", type=int, default=8080)
    multi_p.add_argument("--dashboard-host", default="127.0.0.1")
    multi_p.add_argument("--crypto-provider", choices=["binance", "ccxt"], default="binance")
    multi_p.add_argument("--stocks-provider", choices=["yahoo", "alpaca"], default="yahoo")

    bt_p = sub.add_parser(
        "backtest-symbol", help="Backtest 3 strategies on live Binance/Yahoo bars"
    )
    bt_p.add_argument("symbol", help="Symbol e.g. BTCUSDT, ETHUSDT, NVDA, SPY")
    bt_p.add_argument("--market", choices=["crypto", "stocks"], default="crypto")
    bt_p.add_argument("--limit", type=int, default=300)
    bt_p.add_argument(
        "--split-validation",
        action="store_true",
        help="Run 60/20/20 train/validation/locked-test overfitting audit",
    )

    gate_p = sub.add_parser("gate-check", help="Audit Gate B readiness before live capital")
    gate_p.add_argument("--db", default=None, help="DuckDB path (defaults to DUCKDB_PATH)")
    gate_p.add_argument(
        "--sol-price-usd",
        type=float,
        default=None,
        help="Reference SOL/USD price for converting LLM API spend into SOL",
    )

    dash_p = sub.add_parser("dashboard", help="Serve the Lightweight Charts web dashboard")
    dash_p.add_argument("--host", default="0.0.0.0")
    dash_p.add_argument("--port", type=int, default=8080)
    sub.add_parser("supervisor-review", help="Generate a Supervisor LLM review report")

    args = parser.parse_args(argv)
    settings = Settings()

    if args.command == "init-db":
        return cmd_init_db(settings)
    if args.command == "backup-parquet":
        return cmd_backup_parquet(settings)
    if args.command == "check-config":
        return cmd_check_config(settings)
    if args.command == "scout-scan":
        return cmd_scout_scan(settings, mints=args.mints)
    if args.command == "audit-token":
        return cmd_audit_token(settings, mint=args.mint, as_json=args.json)
    if args.command == "ingest-once":
        return cmd_ingest_once(settings)
    if args.command == "test-connections":
        return cmd_test_connections(settings)
    if args.command == "run-paper":
        port = args.dashboard_port if args.dashboard_port > 0 else None
        return cmd_run_paper(
            settings,
            interval=args.interval,
            dashboard_port=port,
            dashboard_host=args.dashboard_host,
        )
    if args.command == "run-multi":
        port = args.dashboard_port if args.dashboard_port > 0 else None
        return cmd_run_multi(
            settings,
            markets=args.markets,
            strategy_choice=args.strategy,
            interval=args.interval,
            capital_usd=args.capital_usd,
            db_path=args.db,
            dashboard_port=port,
            dashboard_host=args.dashboard_host,
            crypto_provider=args.crypto_provider,
            stocks_provider=args.stocks_provider,
        )
    if args.command == "backtest-symbol":
        return cmd_backtest_symbol(
            args.symbol,
            market=args.market,
            limit=args.limit,
            split_validation=args.split_validation,
        )
    if args.command == "gate-check":
        return cmd_gate_check(
            args.db or str(settings.duckdb_path),
            sol_price_usd=args.sol_price_usd,
        )
    if args.command == "dashboard":
        return cmd_dashboard(settings, host=args.host, port=args.port)
    if args.command == "supervisor-review":
        return cmd_supervisor_review(settings)
    return 1


if __name__ == "__main__":
    sys.exit(main())
