"""Single-writer DuckDB repository and Parquet backup utilities."""

from __future__ import annotations

import json
import threading
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb

from meowth.models import (
    AdaptationRecord,
    Candle,
    EquitySnapshot,
    LLMCallRecord,
    PositionSnapshotRecord,
    PostMortemRecord,
    Rejection,
    Signal,
    Tick,
    TokenCandidate,
    TradeRecord,
)

SCHEMA_PATH = Path(__file__).parent / "schema.sql"
TABLES_TO_BACKUP = (
    "tokens",
    "ticks",
    "candles",
    "signals",
    "rejections",
    "trades",
    "llm_calls",
    "equity_curve",
    "system_state",
    "post_mortems",
    "position_snapshots",
    "adaptations",
)


class TradingDatabase:
    """Thread-safe single-writer wrapper around a local DuckDB database."""

    def __init__(self, db_path: str | Path, read_only: bool = False) -> None:
        self.db_path = Path(db_path)
        self.read_only = read_only
        self._lock = threading.RLock()
        if not read_only and str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = duckdb.connect(str(db_path), read_only=read_only)

    def init_schema(self) -> None:
        if self.read_only:
            raise RuntimeError("Cannot initialize schema on a read-only connection")
        sql = SCHEMA_PATH.read_text(encoding="utf-8")
        with self._lock:
            self._conn.execute(sql)
            # Safe migrations for databases created before newer columns existed
            self._conn.execute(
                "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS decimals INTEGER DEFAULT 6"
            )
            self._conn.execute(
                "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS top10_holders_pct DOUBLE"
            )
            self._conn.execute(
                "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS rugcheck_score INTEGER"
            )
            self._conn.execute(
                "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS bundle_pct DOUBLE"
            )
            self._conn.execute(
                "ALTER TABLE tokens ADD COLUMN IF NOT EXISTS smart_wallet_hits INTEGER DEFAULT 0"
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> TradingDatabase:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # --- Tokens ---

    def upsert_token(self, token: TokenCandidate) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tokens (
                    mint, symbol, name, decimals, pool_address, dex, created_at,
                    liquidity_usd, mint_authority_revoked, freeze_authority_revoked,
                    top_holder_pct, top10_holders_pct, dev_wallet, rugcheck_score,
                    bundle_pct, smart_wallet_hits, status, first_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (mint) DO UPDATE SET
                    symbol = excluded.symbol,
                    name = excluded.name,
                    decimals = excluded.decimals,
                    pool_address = excluded.pool_address,
                    dex = excluded.dex,
                    created_at = COALESCE(tokens.created_at, excluded.created_at),
                    liquidity_usd = excluded.liquidity_usd,
                    mint_authority_revoked = excluded.mint_authority_revoked,
                    freeze_authority_revoked = excluded.freeze_authority_revoked,
                    top_holder_pct = excluded.top_holder_pct,
                    top10_holders_pct = COALESCE(
                        excluded.top10_holders_pct, tokens.top10_holders_pct
                    ),
                    dev_wallet = COALESCE(excluded.dev_wallet, tokens.dev_wallet),
                    rugcheck_score = COALESCE(excluded.rugcheck_score, tokens.rugcheck_score),
                    bundle_pct = COALESCE(excluded.bundle_pct, tokens.bundle_pct),
                    smart_wallet_hits = excluded.smart_wallet_hits,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                [
                    token.mint,
                    token.symbol,
                    token.name,
                    token.decimals,
                    token.pool_address,
                    token.dex,
                    token.created_at,
                    token.liquidity_usd,
                    token.mint_authority_revoked,
                    token.freeze_authority_revoked,
                    token.top_holder_pct,
                    token.top10_holders_pct,
                    token.dev_wallet,
                    token.rugcheck_score,
                    token.bundle_pct,
                    token.smart_wallet_hits,
                    token.status,
                    token.first_seen_at,
                    token.updated_at,
                ],
            )

    def get_approved_mints(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT mint FROM tokens WHERE status = 'approved' ORDER BY updated_at DESC"
            ).fetchall()
            return [str(r[0]) for r in rows]

    @staticmethod
    def _as_utc(val: object) -> datetime | None:
        if val is None:
            return None
        if isinstance(val, datetime):
            return val if val.tzinfo is not None else val.replace(tzinfo=UTC)
        return datetime.fromisoformat(str(val))

    def _row_to_token(self, r: tuple) -> TokenCandidate:
        return TokenCandidate(
            mint=r[0],
            symbol=r[1],
            name=r[2] or "",
            decimals=int(r[3]),
            pool_address=r[4] or "",
            dex=r[5] or "",
            created_at=self._as_utc(r[6]),
            liquidity_usd=float(r[7] or 0.0),
            mint_authority_revoked=bool(r[8]),
            freeze_authority_revoked=bool(r[9]),
            top_holder_pct=float(r[10]) if r[10] is not None else None,
            top10_holders_pct=float(r[11]) if r[11] is not None else None,
            dev_wallet=r[12],
            rugcheck_score=int(r[13]) if r[13] is not None else None,
            bundle_pct=float(r[14]) if r[14] is not None else None,
            smart_wallet_hits=int(r[15] or 0),
            status=r[16],
            first_seen_at=self._as_utc(r[17]) or datetime.now(UTC),
            updated_at=self._as_utc(r[18]) or datetime.now(UTC),
        )

    def get_token(self, mint: str) -> TokenCandidate | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT mint, symbol, name, COALESCE(decimals, 6), pool_address, dex,
                       CAST(created_at AS TIMESTAMP),
                       liquidity_usd, mint_authority_revoked, freeze_authority_revoked,
                       top_holder_pct, top10_holders_pct, dev_wallet, rugcheck_score,
                       bundle_pct, COALESCE(smart_wallet_hits, 0), status,
                       CAST(first_seen_at AS TIMESTAMP),
                       CAST(updated_at AS TIMESTAMP)
                FROM tokens
                WHERE mint = ?
                """,
                [mint],
            ).fetchone()
        return self._row_to_token(row) if row is not None else None

    def get_approved_tokens(self) -> list[TokenCandidate]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT mint, symbol, name, COALESCE(decimals, 6), pool_address, dex,
                       CAST(created_at AS TIMESTAMP),
                       liquidity_usd, mint_authority_revoked, freeze_authority_revoked,
                       top_holder_pct, top10_holders_pct, dev_wallet, rugcheck_score,
                       bundle_pct, COALESCE(smart_wallet_hits, 0), status,
                       CAST(first_seen_at AS TIMESTAMP),
                       CAST(updated_at AS TIMESTAMP)
                FROM tokens
                WHERE status = 'approved'
                ORDER BY updated_at DESC
                """
            ).fetchall()
        return [self._row_to_token(r) for r in rows]

    def get_recent_candles(
        self,
        mint: str,
        timeframe: str = "5m",
        limit: int = 200,
    ) -> list[Candle]:
        from meowth.models import Timeframe

        tf = Timeframe(timeframe)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT mint, timeframe, CAST(open_time AS TIMESTAMP),
                       open, high, low, close, volume_usd, liquidity_usd
                FROM candles
                WHERE mint = ? AND timeframe = ?
                ORDER BY open_time DESC
                LIMIT ?
                """,
                [mint, tf.value, limit],
            ).fetchall()
        candles = [
            Candle(
                mint=r[0],
                timeframe=tf,
                open_time=self._as_utc(r[2]) or datetime.now(UTC),
                open=float(r[3]),
                high=float(r[4]),
                low=float(r[5]),
                close=float(r[6]),
                volume_usd=float(r[7] or 0.0),
                liquidity_usd=float(r[8] or 0.0),
            )
            for r in reversed(rows)
        ]
        return candles

    def get_recent_trades(self, limit: int = 50) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT trade_id, mode, mint, side, status, strategy_name, reason,
                       qty_tokens, amount_sol, quoted_price_sol, filled_price_sol,
                       slippage_bps, fees_sol, pnl_sol, pnl_pct,
                       CAST(opened_at AS TIMESTAMP), exit_reason
                FROM trades
                ORDER BY opened_at DESC
                LIMIT ?
                """,
                [limit],
            ).fetchall()
        cols = (
            "trade_id",
            "mode",
            "mint",
            "side",
            "status",
            "strategy_name",
            "reason",
            "qty_tokens",
            "amount_sol",
            "quoted_price_sol",
            "filled_price_sol",
            "slippage_bps",
            "fees_sol",
            "pnl_sol",
            "pnl_pct",
            "opened_at",
            "exit_reason",
        )
        out: list[dict[str, object]] = []
        for r in rows:
            item: dict[str, object] = {}
            for k, v in zip(cols, r, strict=True):
                item[k] = self._as_utc(v).isoformat() if isinstance(v, datetime) else v
            out.append(item)
        return out

    def get_recent_rejections(self, limit: int = 50) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT rejection_id, CAST(ts AS TIMESTAMP), mint, stage, reason
                FROM rejections
                ORDER BY ts DESC
                LIMIT ?
                """,
                [limit],
            ).fetchall()
        return [
            {
                "rejection_id": r[0],
                "ts": (self._as_utc(r[1]) or datetime.now(UTC)).isoformat(),
                "mint": r[2],
                "stage": r[3],
                "reason": r[4],
            }
            for r in rows
        ]

    def get_equity_curve(self, limit: int = 500) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT CAST(ts AS TIMESTAMP), mode, cash_sol, positions_value_sol,
                       total_equity_sol, sol_price_usd, drawdown_pct, open_positions
                FROM equity_curve
                ORDER BY ts DESC
                LIMIT ?
                """,
                [limit],
            ).fetchall()
        return [
            {
                "ts": (self._as_utc(r[0]) or datetime.now(UTC)).isoformat(),
                "mode": r[1],
                "cash_sol": float(r[2]),
                "positions_value_sol": float(r[3]),
                "total_equity_sol": float(r[4]),
                "sol_price_usd": float(r[5]),
                "drawdown_pct": float(r[6]),
                "open_positions": int(r[7]),
            }
            for r in reversed(rows)
        ]

    # --- Ticks & Candles ---

    def insert_tick(self, tick: Tick) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ticks (
                    mint, ts, price_sol, price_usd, volume_usd, liquidity_usd, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    tick.mint,
                    tick.ts,
                    tick.price_sol,
                    tick.price_usd,
                    tick.volume_usd,
                    tick.liquidity_usd,
                    tick.source,
                ],
            )

    def upsert_candle(self, candle: Candle) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO candles (
                    mint, timeframe, open_time, open, high, low, close, volume_usd, liquidity_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (mint, timeframe, open_time) DO UPDATE SET
                    high = GREATEST(candles.high, excluded.high),
                    low = LEAST(candles.low, excluded.low),
                    close = excluded.close,
                    volume_usd = excluded.volume_usd,
                    liquidity_usd = excluded.liquidity_usd
                """,
                [
                    candle.mint,
                    candle.timeframe.value,
                    candle.open_time,
                    candle.open,
                    candle.high,
                    candle.low,
                    candle.close,
                    candle.volume_usd,
                    candle.liquidity_usd,
                ],
            )

    # --- Signals, Rejections, Trades ---

    def insert_signal(self, signal: Signal) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO signals (
                    signal_id, ts, mint, strategy_name, side, confidence, reason, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    signal.signal_id,
                    signal.ts,
                    signal.mint,
                    signal.strategy_name,
                    signal.side.value,
                    signal.confidence,
                    signal.reason,
                    json.dumps(signal.metadata),
                ],
            )

    def insert_rejection(self, rejection: Rejection) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO rejections (rejection_id, ts, mint, stage, reason, details_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    rejection.rejection_id,
                    rejection.ts,
                    rejection.mint,
                    rejection.stage.value,
                    rejection.reason,
                    json.dumps(rejection.details),
                ],
            )

    def upsert_trade(self, trade: TradeRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO trades (
                    trade_id, mode, signal_id, mint, side, status, strategy_name, reason,
                    qty_tokens, amount_sol, quoted_price_sol, filled_price_sol,
                    slippage_bps, price_impact_pct, fees_sol, pnl_sol, pnl_pct,
                    opened_at, closed_at, exit_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (trade_id) DO UPDATE SET
                    status = excluded.status,
                    qty_tokens = excluded.qty_tokens,
                    filled_price_sol = excluded.filled_price_sol,
                    slippage_bps = excluded.slippage_bps,
                    fees_sol = excluded.fees_sol,
                    pnl_sol = excluded.pnl_sol,
                    pnl_pct = excluded.pnl_pct,
                    closed_at = excluded.closed_at,
                    exit_reason = excluded.exit_reason
                """,
                [
                    trade.trade_id,
                    trade.mode.value,
                    trade.signal_id,
                    trade.mint,
                    trade.side.value,
                    trade.status.value,
                    trade.strategy_name,
                    trade.reason,
                    trade.qty_tokens,
                    trade.amount_sol,
                    trade.quoted_price_sol,
                    trade.filled_price_sol,
                    trade.slippage_bps,
                    trade.price_impact_pct,
                    trade.fees_sol,
                    trade.pnl_sol,
                    trade.pnl_pct,
                    trade.opened_at,
                    trade.closed_at,
                    trade.exit_reason,
                ],
            )

    # --- LLM Calls & Budget Queries ---

    def insert_llm_call(self, record: LLMCallRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO llm_calls (
                    call_id, ts, role, provider, model, mint, prompt_hash,
                    input_tokens, output_tokens, cost_usd, latency_ms, response_json, cached
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    record.call_id,
                    record.ts,
                    record.role,
                    record.provider,
                    record.model,
                    record.mint,
                    record.prompt_hash,
                    record.input_tokens,
                    record.output_tokens,
                    record.cost_usd,
                    record.latency_ms,
                    record.response_json,
                    record.cached,
                ],
            )

    def get_daily_llm_spend_usd(self, day: date | None = None) -> float:
        target_day = day or datetime.now(UTC).date()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COALESCE(SUM(cost_usd), 0.0)
                FROM llm_calls
                WHERE CAST(ts AT TIME ZONE 'UTC' AS DATE) = ?
                """,
                [target_day],
            ).fetchone()
            return float(row[0]) if row else 0.0

    def get_total_llm_spend_usd(self) -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM llm_calls"
            ).fetchone()
            return float(row[0]) if row else 0.0

    # --- Post-Mortems & Position Snapshots ---

    def insert_post_mortem(self, record: PostMortemRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO post_mortems (
                    post_mortem_id, ts, trade_id, mint, strategy_name,
                    pnl_sol, pnl_pct, exit_reason, category, lesson, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    record.post_mortem_id,
                    record.ts,
                    record.trade_id,
                    record.mint,
                    record.strategy_name,
                    record.pnl_sol,
                    record.pnl_pct,
                    record.exit_reason,
                    record.category,
                    record.lesson,
                    json.dumps(record.metadata),
                ],
            )

    def get_recent_post_mortems(self, limit: int = 25) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT post_mortem_id, CAST(ts AS TIMESTAMP), trade_id, mint,
                       strategy_name, pnl_sol, pnl_pct, exit_reason, category,
                       lesson, metadata_json
                FROM post_mortems
                ORDER BY ts DESC
                LIMIT ?
                """,
                [limit],
            ).fetchall()
        return [
            {
                "post_mortem_id": r[0],
                "ts": (self._as_utc(r[1]) or datetime.now(UTC)).isoformat(),
                "trade_id": r[2],
                "mint": r[3],
                "strategy_name": r[4],
                "pnl_sol": float(r[5] or 0.0),
                "pnl_pct": float(r[6] or 0.0),
                "exit_reason": r[7],
                "category": r[8],
                "lesson": r[9],
                "metadata": json.loads(r[10] or "{}"),
            }
            for r in rows
        ]

    def insert_position_snapshot(self, record: PositionSnapshotRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO position_snapshots (
                    snapshot_id, ts, mint, kind, total_supply, dev_wallet,
                    dev_balance, liquidity_usd, top10_balances_json, dev_sent_to_cex
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    record.snapshot_id,
                    record.ts,
                    record.mint,
                    record.kind,
                    record.total_supply,
                    record.dev_wallet,
                    record.dev_balance,
                    record.liquidity_usd,
                    json.dumps(record.top10_balances),
                    record.dev_sent_to_cex,
                ],
            )

    def get_latest_position_snapshot(
        self,
        mint: str,
        *,
        kind: str | None = None,
    ) -> PositionSnapshotRecord | None:
        with self._lock:
            if kind is not None:
                row = self._conn.execute(
                    """
                    SELECT snapshot_id, CAST(ts AS TIMESTAMP), mint, kind, total_supply,
                           dev_wallet, dev_balance, liquidity_usd, top10_balances_json,
                           dev_sent_to_cex
                    FROM position_snapshots
                    WHERE mint = ? AND kind = ?
                    ORDER BY ts DESC
                    LIMIT 1
                    """,
                    [mint, kind],
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT snapshot_id, CAST(ts AS TIMESTAMP), mint, kind, total_supply,
                           dev_wallet, dev_balance, liquidity_usd, top10_balances_json,
                           dev_sent_to_cex
                    FROM position_snapshots
                    WHERE mint = ?
                    ORDER BY ts DESC
                    LIMIT 1
                    """,
                    [mint],
                ).fetchone()
        if row is None:
            return None
        return PositionSnapshotRecord(
            snapshot_id=str(row[0]),
            ts=self._as_utc(row[1]) or datetime.now(UTC),
            mint=str(row[2]),
            kind=str(row[3]),
            total_supply=float(row[4] or 0.0),
            dev_wallet=row[5],
            dev_balance=float(row[6] or 0.0),
            liquidity_usd=float(row[7] or 0.0),
            top10_balances=json.loads(row[8] or "{}"),
            dev_sent_to_cex=bool(row[9]),
        )

    # --- Self-Improvement Adaptations ---

    def insert_adaptation(self, record: AdaptationRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO adaptations (
                    adaptation_id, ts, trigger, target, param, old_value, new_value, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    record.adaptation_id,
                    record.ts,
                    record.trigger,
                    record.target,
                    record.param,
                    record.old_value,
                    record.new_value,
                    record.reason,
                ],
            )

    def get_recent_adaptations(self, limit: int = 50) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT adaptation_id, CAST(ts AS TIMESTAMP), trigger, target,
                       param, old_value, new_value, reason
                FROM adaptations
                ORDER BY ts DESC
                LIMIT ?
                """,
                [limit],
            ).fetchall()
        return [
            {
                "adaptation_id": r[0],
                "ts": (self._as_utc(r[1]) or datetime.now(UTC)).isoformat(),
                "trigger": r[2],
                "target": r[3],
                "param": r[4],
                "old_value": r[5],
                "new_value": r[6],
                "reason": r[7],
            }
            for r in rows
        ]

    def get_cached_llm_response(self, role: str, prompt_hash: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT response_json
                FROM llm_calls
                WHERE role = ? AND prompt_hash = ?
                ORDER BY ts DESC
                LIMIT 1
                """,
                [role, prompt_hash],
            ).fetchone()
            return str(row[0]) if row else None

    # --- Equity & System State ---

    def insert_equity_snapshot(self, snap: EquitySnapshot) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO equity_curve (
                    ts, mode, cash_sol, positions_value_sol, total_equity_sol,
                    sol_price_usd, drawdown_pct, open_positions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    snap.ts,
                    snap.mode.value,
                    snap.cash_sol,
                    snap.positions_value_sol,
                    snap.total_equity_sol,
                    snap.sol_price_usd,
                    snap.drawdown_pct,
                    snap.open_positions,
                ],
            )

    def set_state(self, key: str, value: str) -> None:
        now = datetime.now(UTC)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO system_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT (key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                [key, value, now],
            )

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM system_state WHERE key = ?",
                [key],
            ).fetchone()
            return str(row[0]) if row else default

    # --- Queries & Parquet Backup ---

    def list_tables(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute("SHOW TABLES").fetchall()
            return sorted(str(r[0]) for r in rows)

    def count_rows(self, table: str) -> int:
        if table not in TABLES_TO_BACKUP:
            raise ValueError(f"Unknown table: {table}")
        with self._lock:
            row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            return int(row[0]) if row else 0

    def export_parquet_backup(self, output_dir: str | Path, tag: str | None = None) -> Path:
        """Export every table to Parquet files in a dated snapshot folder."""
        snapshot_tag = tag or datetime.now(UTC).strftime("%Y-%m-%d")
        target_dir = Path(output_dir) / snapshot_tag
        target_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            for table in TABLES_TO_BACKUP:
                dest = (target_dir / f"{table}.parquet").as_posix()
                self._conn.execute(f"COPY {table} TO '{dest}' (FORMAT PARQUET)")
        return target_dir
