"""QuantStats HTML tearsheet generation and Gate A/B summary reports."""

from __future__ import annotations

from pathlib import Path

from meowth.backtest.engine import BacktestResult, SplitValidationReport


def format_metrics_summary(result: BacktestResult, *, currency: str = "SOL") -> str:
    m = result.metrics
    gate_label = "APROBADO" if m.passes_gate_a else "NO APROBADO"
    pf_str = f"{m.profit_factor:.2f}" if m.profit_factor != float("inf") else "inf"
    return (
        f"Estrategia: {m.strategy_name}\n"
        f"Trades: {m.total_trades} | Win rate: {m.win_rate:.1%}\n"
        f"Retorno neto: {m.net_return_pct:+.2%} | Profit factor: {pf_str}\n"
        f"Max drawdown: {m.max_drawdown_pct:.2%} | Sharpe anualizado: {m.sharpe_annualized:.2f}\n"
        f"Ganancia sin top 5% trades: {m.profit_without_top_5_pct:+.4f} {currency}\n"
        f"Fees totales: {m.total_fees_sol:.4f} {currency} | "
        f"Equity final: {m.final_equity_sol:.4f} {currency}\n"
        f"Gate A (backtest neto positivo con costos): {gate_label}"
    )


def format_split_validation_report(
    report: SplitValidationReport,
    *,
    currency: str = "SOL",
) -> str:
    lines = [
        f"=== SPLIT 60/20/20 AUDIT — {report.strategy_name} ({currency}) ===",
        (
            f"Train: {report.train.metrics.net_return_pct:+.2%} "
            f"({report.train.metrics.total_trades} trades) | "
            f"Val: {report.validation.metrics.net_return_pct:+.2%} "
            f"({report.validation.metrics.total_trades} trades) | "
            f"Locked Test: {report.locked_test.metrics.net_return_pct:+.2%} "
            f"({report.locked_test.metrics.total_trades} trades)"
        ),
    ]
    for chk in report.checks:
        mark = "OK" if chk.passed else "FAIL"
        lines.append(f"  [{mark:4}] {chk.name:24} -> {chk.detail}")
    val_label = "APROBADO" if report.passes_validation_gate else "BLOQUEADO"
    test_label = "APROBADO" if report.passes_locked_test else "NO APROBADO"
    lines.append(f"Gate Validación: {val_label} | Locked Test OOS: {test_label}")
    return "\n".join(lines)


def generate_quantstats_tearsheet(
    result: BacktestResult,
    output_html: str | Path,
    *,
    title: str | None = None,
) -> Path:
    """Generate a QuantStats HTML tearsheet from a BacktestResult equity curve."""
    try:
        import pandas as pd
        import quantstats as qs
    except ImportError as exc:
        raise RuntimeError(
            "QuantStats y pandas son opcionales. Instala con: uv sync --extra backtest"
        ) from exc

    if len(result.equity_curve) < 2:
        raise ValueError("Se necesitan al menos 2 puntos en la curva de equity para el tearsheet")

    index = pd.DatetimeIndex([ts for ts, _ in result.equity_curve])
    series = pd.Series([eq for _, eq in result.equity_curve], index=index, dtype="float64")
    # Resample to daily returns if multi-day, otherwise use bar returns directly
    daily = series.resample("1D").last().dropna()
    returns = daily.pct_change().dropna() if len(daily) >= 3 else series.pct_change().dropna()

    out_path = Path(output_html)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    qs.reports.html(
        returns,
        output=str(out_path),
        title=title or f"Backtest — {result.metrics.strategy_name}",
    )
    return out_path
