"""On-chain Solana SPL token security inspector via JSON-RPC and solders."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx
from solders.pubkey import Pubkey

from meowth.models import PositionSnapshotRecord

# Well-known Solana CEX hot/deposit wallets used to detect dev-to-CEX dumps.
KNOWN_CEX_WALLETS: frozenset[str] = frozenset(
    {
        "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9",  # Binance 2
        "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM",  # Binance 3
        "2ojv9BAiHUrvsm9gxDe7fJSzbNZSJcxZvf8dqmWGHG8S",  # Coinbase 1
        "H8sMJSCQxfKiFTCfDR3DUMLPwcRbM61LGFJ8N4dK3WjS",  # Coinbase 2
        "AC5RDfQFmDS1deWZos921JfqscXdByf8BKHs5ACWjtW2",  # Bybit
        "5VCwKtCXgCJ6kit5FybXjvriW3xELsFDhYrPSqtJNmcD",  # OKX
        "FWznbcNXWQuHTawe9RxvQ2LdCENssh12dsznf4RiouN5",  # Kraken
    }
)


class OnChainInspectionError(RuntimeError):
    """Raised when on-chain token metadata cannot be inspected."""


@dataclass(slots=True)
class TokenSecurityReport:
    mint: str
    decimals: int
    mint_authority_revoked: bool
    freeze_authority_revoked: bool
    top_holder_pct: float | None = None
    top10_holders_pct: float | None = None
    total_supply: float = 0.0
    largest_accounts: dict[str, float] = field(default_factory=dict)


def estimate_bundle_cluster_pct(
    largest_accounts: dict[str, float],
    total_supply: float,
    *,
    tolerance_pct: float = 0.02,
    min_cluster_size: int = 3,
) -> float:
    """Estimate supply held by coordinated sniper bundles with near-identical wallet balances."""
    if total_supply <= 0 or len(largest_accounts) < min_cluster_size:
        return 0.0

    amounts = sorted((amt for amt in largest_accounts.values() if amt > 0), reverse=True)
    if len(amounts) < min_cluster_size:
        return 0.0

    visited = [False] * len(amounts)
    bundled_total = 0.0
    for i, base in enumerate(amounts):
        if visited[i]:
            continue
        cluster_indices = [i]
        for j in range(i + 1, len(amounts)):
            if visited[j]:
                continue
            if abs(amounts[j] - base) / base <= tolerance_pct:
                cluster_indices.append(j)
        if len(cluster_indices) >= min_cluster_size:
            for idx in cluster_indices:
                visited[idx] = True
                bundled_total += amounts[idx]

    return min(1.0, bundled_total / total_supply)


def count_smart_wallet_hits(
    holder_addresses: Iterable[str],
    smart_wallets: Iterable[str],
) -> int:
    """Count how many curated smart wallets appear among current top holders."""
    smart_set = {w.strip() for w in smart_wallets if w.strip()}
    if not smart_set:
        return 0
    return sum(1 for addr in holder_addresses if addr in smart_set)


class OnChainTokenInspector:
    """Checks SPL mint/freeze authorities, holder concentration, and live holder snapshots."""

    def __init__(
        self,
        rpc_url: str,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
        max_retries: int = 3,
        retry_base_delay_seconds: float = 1.5,
    ) -> None:
        self.rpc_url = rpc_url
        self._client = client
        self._owns_client = client is None
        self._timeout = timeout_seconds
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay_seconds

    async def _rpc_call(self, method: str, params: list[object]) -> dict:
        client = self._client or httpx.AsyncClient(timeout=self._timeout)
        last_exc: Exception | None = None
        try:
            for attempt in range(self._max_retries + 1):
                try:
                    resp = await client.post(
                        self.rpc_url,
                        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    )
                    if resp.status_code == 429 and attempt < self._max_retries:
                        if self._owns_client:
                            await asyncio.sleep(self._retry_base_delay * (2**attempt))
                        continue
                    resp.raise_for_status()
                    payload = resp.json()
                    break
                except httpx.HTTPError as exc:
                    last_exc = exc
                    if (
                        isinstance(exc, httpx.HTTPStatusError)
                        and exc.response.status_code == 429
                        and attempt < self._max_retries
                    ):
                        if self._owns_client:
                            await asyncio.sleep(self._retry_base_delay * (2**attempt))
                        continue
                    raise OnChainInspectionError(f"RPC {method} failed: {exc}") from exc
            else:
                raise OnChainInspectionError(f"RPC {method} failed: {last_exc}") from last_exc
        finally:
            if self._owns_client:
                await client.aclose()

        if "error" in payload:
            raise OnChainInspectionError(f"RPC {method} error: {payload['error']}")
        return payload.get("result") or {}

    async def inspect_mint(self, mint: str) -> TokenSecurityReport:
        # Validate base58 Solana pubkey using solders
        try:
            Pubkey.from_string(mint)
        except ValueError as exc:
            raise OnChainInspectionError(f"Invalid Solana mint address: {mint}") from exc

        account_res = await self._rpc_call("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        value = account_res.get("value")
        if not isinstance(value, dict):
            raise OnChainInspectionError(f"Mint account not found on-chain: {mint}")

        info = ((value.get("data") or {}).get("parsed") or {}).get("info")
        if not isinstance(info, dict):
            raise OnChainInspectionError(f"Account is not a parsed SPL mint: {mint}")

        mint_auth = info.get("mintAuthority")
        freeze_auth = info.get("freezeAuthority")
        decimals = int(info.get("decimals", 6))
        total_supply = float(info.get("supply") or 0.0)

        top_holder_pct: float | None = None
        top10_holders_pct: float | None = None
        largest_accounts: dict[str, float] = {}

        if total_supply > 0:
            try:
                largest_res = await self._rpc_call("getTokenLargestAccounts", [mint])
                accounts = largest_res.get("value") or []
            except OnChainInspectionError as exc:
                # Public Solana RPC aggressively rate-limits getTokenLargestAccounts (HTTP 429);
                # degrade gracefully so mint/freeze + RugCheck + Jupiter checks can still proceed.
                if "429" in str(exc):
                    accounts = []
                else:
                    raise
            if isinstance(accounts, list) and accounts:
                amounts: list[float] = []
                for idx, item in enumerate(accounts):
                    if not isinstance(item, dict):
                        continue
                    amt = float(item.get("amount") or 0.0)
                    amounts.append(amt)
                    addr = str(item.get("address") or f"holder_{idx}")
                    largest_accounts[addr] = amt
                if amounts:
                    top_holder_pct = amounts[0] / total_supply
                    top10_holders_pct = sum(amounts[:10]) / total_supply

        return TokenSecurityReport(
            mint=mint,
            decimals=decimals,
            mint_authority_revoked=mint_auth is None,
            freeze_authority_revoked=freeze_auth is None,
            top_holder_pct=top_holder_pct,
            top10_holders_pct=top10_holders_pct,
            total_supply=total_supply,
            largest_accounts=largest_accounts,
        )

    async def get_wallet_token_balance(self, owner_wallet: str, mint: str) -> float:
        """Return total raw token balance held by `owner_wallet` for `mint`."""
        res = await self._rpc_call(
            "getTokenAccountsByOwner",
            [owner_wallet, {"mint": mint}, {"encoding": "jsonParsed"}],
        )
        accounts = res.get("value") or []
        total = 0.0
        for item in accounts:
            if not isinstance(item, dict):
                continue
            token_amt = (
                (((item.get("account") or {}).get("data") or {}).get("parsed") or {})
                .get("info", {})
                .get("tokenAmount", {})
            )
            total += float(token_amt.get("amount") or 0.0)
        return total

    async def check_dev_sent_to_cex(
        self,
        dev_wallet: str,
        *,
        known_cex_wallets: frozenset[str] = KNOWN_CEX_WALLETS,
        signature_limit: int = 5,
    ) -> bool:
        """Inspect recent dev wallet transactions for direct transfers into known CEX wallets."""
        sigs_res = await self._rpc_call(
            "getSignaturesForAddress",
            [dev_wallet, {"limit": signature_limit}],
        )
        items = sigs_res if isinstance(sigs_res, list) else []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            sig = entry.get("signature")
            if not sig:
                continue
            tx = await self._rpc_call(
                "getTransaction",
                [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
            )
            keys = (
                ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
            )
            for key in keys:
                pubkey = key.get("pubkey") if isinstance(key, dict) else str(key)
                if pubkey in known_cex_wallets:
                    return True
        return False

    async def snapshot_holders(
        self,
        mint: str,
        *,
        kind: str = "poll",
        dev_wallet: str | None = None,
        liquidity_usd: float = 0.0,
        check_cex: bool = False,
        now: datetime | None = None,
    ) -> PositionSnapshotRecord:
        """Capture an on-chain snapshot of top-10 holders, dev balance, and pool liquidity."""
        report = await self.inspect_mint(mint)
        top10_items = list(report.largest_accounts.items())[:10]
        top10_balances = dict(top10_items)

        dev_balance = 0.0
        dev_sent_to_cex = False
        if dev_wallet:
            if dev_wallet in report.largest_accounts:
                dev_balance = report.largest_accounts[dev_wallet]
            else:
                try:
                    dev_balance = await self.get_wallet_token_balance(dev_wallet, mint)
                except OnChainInspectionError:
                    dev_balance = 0.0
            if check_cex:
                try:
                    dev_sent_to_cex = await self.check_dev_sent_to_cex(dev_wallet)
                except OnChainInspectionError:
                    dev_sent_to_cex = False

        return PositionSnapshotRecord(
            ts=now or datetime.now(UTC),
            mint=mint,
            kind=kind,
            total_supply=report.total_supply,
            dev_wallet=dev_wallet,
            dev_balance=dev_balance,
            liquidity_usd=liquidity_usd,
            top10_balances=top10_balances,
            dev_sent_to_cex=dev_sent_to_cex,
        )
