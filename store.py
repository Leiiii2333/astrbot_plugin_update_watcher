"""Async SQLite storage for subscriptions, dedup items, and delivery circuit breakers."""

from __future__ import annotations

import time
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite


@dataclass(slots=True)
class Subscription:
    id: int
    umo: str
    source_key: str
    source_type: str
    url: str
    name: str
    css_selector: str
    summary_enabled: bool
    enabled: bool
    baseline_seeded: bool
    last_checked_at: float | None
    last_error: str
    created_at: float
    updated_at: float


@dataclass(slots=True)
class SourceFetchState:
    source_key: str
    etag: str = ""
    last_modified: str = ""
    last_content_hash: str = ""
    last_checked_at: float | None = None
    last_status: int | None = None
    last_error: str = ""


@dataclass(slots=True)
class DeliveryState:
    target_key: str
    consecutive_failures: int = 0
    backoff_until: float = 0.0
    tripped: bool = False
    warning_sent: bool = False
    last_error: str = ""
    last_failure_at: float | None = None
    last_success_at: float | None = None


@dataclass(slots=True)
class FailureOutcome:
    consecutive_failures: int
    backoff_until: float
    tripped: bool
    should_send_warning: bool


def normalize_source_key(
    source_type: str,
    url: str = "",
    css_selector: str = "",
) -> str:
    """Build a stable canonical source key for deduplication and caching."""
    stype = (source_type or "").strip().lower()
    if stype == "ftc_gm":
        return "ftc_gm"
    if stype in ("ftc_rules", "frc_rules"):
        return stype
    norm_url = (url or "").strip().rstrip("/")
    if stype == "webpage" and css_selector.strip():
        return f"webpage:{norm_url}#sel:{css_selector.strip()}"
    return f"{stype}:{norm_url}"


class WatcherStore:
    """Async SQLite persistence layer for `astrbot_plugin_update_watcher`."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def initialize(self) -> None:
        """Open SQLite DB, enable WAL/FKs, and ensure schema exists."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self.db_path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA foreign_keys=ON;")
        await conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                umo TEXT NOT NULL,
                source_key TEXT NOT NULL,
                source_type TEXT NOT NULL,
                url TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                css_selector TEXT NOT NULL DEFAULT '',
                summary_enabled INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                baseline_seeded INTEGER NOT NULL DEFAULT 0,
                last_checked_at REAL,
                last_error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(umo, source_key)
            );

            CREATE TABLE IF NOT EXISTS source_fetch_state (
                source_key TEXT PRIMARY KEY,
                etag TEXT NOT NULL DEFAULT '',
                last_modified TEXT NOT NULL DEFAULT '',
                last_content_hash TEXT NOT NULL DEFAULT '',
                last_checked_at REAL,
                last_status INTEGER,
                last_error TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS seen_items (
                source_key TEXT NOT NULL,
                item_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                version TEXT NOT NULL DEFAULT '',
                published_at TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL DEFAULT '',
                excerpt TEXT NOT NULL DEFAULT '',
                seen_at REAL NOT NULL,
                PRIMARY KEY (source_key, item_id)
            );

            CREATE INDEX IF NOT EXISTS idx_seen_items_seen_at
                ON seen_items(seen_at);

            CREATE TABLE IF NOT EXISTS sub_delivered (
                sub_id INTEGER NOT NULL,
                item_id TEXT NOT NULL,
                delivered_at REAL NOT NULL,
                PRIMARY KEY (sub_id, item_id),
                FOREIGN KEY (sub_id) REFERENCES subscriptions(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_sub_delivered_at
                ON sub_delivered(delivered_at);

            CREATE TABLE IF NOT EXISTS delivery_state (
                target_key TEXT PRIMARY KEY,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                backoff_until REAL NOT NULL DEFAULT 0,
                tripped INTEGER NOT NULL DEFAULT 0,
                warning_sent INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                last_failure_at REAL,
                last_success_at REAL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS source_snapshots (
                source_key TEXT PRIMARY KEY,
                items_json TEXT NOT NULL DEFAULT '[]',
                updated_at REAL NOT NULL
            );
            """
        )
        await conn.commit()
        self._conn = conn

    async def close(self) -> None:
        """Close the underlying SQLite connection."""
        conn = self._conn
        self._conn = None
        if conn is not None:
            await conn.close()

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("WatcherStore is not initialized")
        return self._conn

    @staticmethod
    def _row_to_sub(row: aiosqlite.Row) -> Subscription:
        return Subscription(
            id=int(row["id"]),
            umo=str(row["umo"]),
            source_key=str(row["source_key"]),
            source_type=str(row["source_type"]),
            url=str(row["url"]),
            name=str(row["name"]),
            css_selector=str(row["css_selector"]),
            summary_enabled=bool(row["summary_enabled"]),
            enabled=bool(row["enabled"]),
            baseline_seeded=bool(row["baseline_seeded"]),
            last_checked_at=row["last_checked_at"],
            last_error=str(row["last_error"] or ""),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    async def upsert_subscription(
        self,
        *,
        umo: str,
        source_type: str,
        url: str,
        name: str = "",
        css_selector: str = "",
        summary_enabled: bool = True,
        enabled: bool = True,
        preserve_existing: bool = False,
    ) -> tuple[Subscription, bool]:
        """Insert or update a subscription. Returns ``(subscription, created)``."""
        conn = self._require_conn()
        now = time.time()
        stype = source_type.strip().lower()
        clean_url = url.strip()
        clean_sel = css_selector.strip()
        source_key = normalize_source_key(stype, clean_url, clean_sel)
        clean_name = name.strip() or source_key

        cur = await conn.execute(
            "SELECT * FROM subscriptions WHERE umo = ? AND source_key = ?",
            (umo, source_key),
        )
        existing = await cur.fetchone()
        if existing is not None:
            if not preserve_existing:
                await conn.execute(
                    """
                    UPDATE subscriptions
                    SET source_type = ?, url = ?, name = ?, css_selector = ?,
                        summary_enabled = ?, enabled = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        stype,
                        clean_url,
                        clean_name,
                        clean_sel,
                        int(bool(summary_enabled)),
                        int(bool(enabled)),
                        now,
                        int(existing["id"]),
                    ),
                )
                await conn.commit()
            cur = await conn.execute(
                "SELECT * FROM subscriptions WHERE id = ?",
                (int(existing["id"]),),
            )
            row = await cur.fetchone()
            assert row is not None
            return self._row_to_sub(row), False

        cur = await conn.execute(
            """
            INSERT INTO subscriptions (
                umo, source_key, source_type, url, name, css_selector,
                summary_enabled, enabled, baseline_seeded, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                umo,
                source_key,
                stype,
                clean_url,
                clean_name,
                clean_sel,
                int(bool(summary_enabled)),
                int(bool(enabled)),
                1 if stype in ("ftc_rules", "frc_rules") else 0,
                now,
                now,
            ),
        )
        await conn.commit()
        sub_id = cur.lastrowid
        cur = await conn.execute(
            "SELECT * FROM subscriptions WHERE id = ?",
            (sub_id,),
        )
        row = await cur.fetchone()
        assert row is not None
        return self._row_to_sub(row), True

    async def list_subscriptions(
        self,
        *,
        umo: str | None = None,
        enabled_only: bool = False,
    ) -> list[Subscription]:
        """List subscriptions, optionally filtered by UMO and enabled flag."""
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[Any] = []
        if umo is not None:
            clauses.append("umo = ?")
            params.append(umo)
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = await conn.execute(
            f"SELECT * FROM subscriptions {where} ORDER BY id ASC",
            params,
        )
        rows = await cur.fetchall()
        return [self._row_to_sub(r) for r in rows]

    async def delete_subscription(self, umo: str, identifier: str) -> Subscription | None:
        """Delete a subscription matching numeric id, source_key, or name for a UMO."""
        conn = self._require_conn()
        ident = (identifier or "").strip()
        if not ident:
            return None
        subs = await self.list_subscriptions(umo=umo)
        target: Subscription | None = None
        if ident.isdigit():
            idx = int(ident)
            for s in subs:
                if s.id == idx:
                    target = s
                    break
        if target is None:
            low = ident.lower()
            for s in subs:
                if s.source_key.lower() == low or s.name.lower() == low:
                    target = s
                    break
        if target is None:
            low = ident.lower()
            for s in subs:
                if low in s.name.lower() or low in s.source_key.lower():
                    target = s
                    break
        if target is None:
            return None
        await conn.execute("DELETE FROM subscriptions WHERE id = ?", (target.id,))
        await conn.commit()
        return target

    async def get_subscription(self, sub_id: int) -> Subscription | None:
        """Return one subscription by id."""
        conn = self._require_conn()
        cur = await conn.execute("SELECT * FROM subscriptions WHERE id = ?", (int(sub_id),))
        row = await cur.fetchone()
        return self._row_to_sub(row) if row is not None else None

    async def update_subscription_by_id(
        self,
        sub_id: int,
        *,
        source_type: str,
        url: str,
        name: str = "",
        css_selector: str = "",
        summary_enabled: bool = True,
        enabled: bool = True,
    ) -> Subscription | None:
        """Update an existing subscription, keeping its id/umo and delivery progress."""
        conn = self._require_conn()
        existing = await self.get_subscription(sub_id)
        if existing is None:
            return None
        now = time.time()
        stype = source_type.strip().lower()
        clean_url = url.strip()
        clean_sel = css_selector.strip()
        source_key = normalize_source_key(stype, clean_url, clean_sel)
        clean_name = name.strip() or source_key
        baseline_seeded = (
            True
            if stype in ("ftc_rules", "frc_rules")
            else (existing.baseline_seeded if source_key == existing.source_key else False)
        )
        try:
            await conn.execute(
                """
                UPDATE subscriptions
                SET source_key = ?, source_type = ?, url = ?, name = ?, css_selector = ?,
                    baseline_seeded = ?, summary_enabled = ?, enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    source_key, stype, clean_url, clean_name, clean_sel,
                    int(bool(baseline_seeded)), int(bool(summary_enabled)), int(bool(enabled)), now, int(sub_id),
                ),
            )
            await conn.commit()
        except Exception:
            # UNIQUE(umo, source_key) conflict: leave existing row untouched.
            await conn.rollback()
            raise
        return await self.get_subscription(sub_id)

    async def delete_subscription_by_id(self, sub_id: int) -> Subscription | None:
        """Delete a subscription by id (used by the management console)."""
        conn = self._require_conn()
        target = await self.get_subscription(sub_id)
        if target is None:
            return None
        await conn.execute("DELETE FROM subscriptions WHERE id = ?", (target.id,))
        await conn.commit()
        return target

    async def set_summary_enabled_by_id(self, sub_id: int, enabled: bool) -> bool:
        conn = self._require_conn()
        cur = await conn.execute(
            "UPDATE subscriptions SET summary_enabled = ?, updated_at = ? WHERE id = ?",
            (int(bool(enabled)), time.time(), int(sub_id)),
        )
        await conn.commit()
        return (cur.rowcount or 0) > 0

    async def set_enabled_by_id(self, sub_id: int, enabled: bool) -> bool:
        conn = self._require_conn()
        cur = await conn.execute(
            "UPDATE subscriptions SET enabled = ?, updated_at = ? WHERE id = ?",
            (int(bool(enabled)), time.time(), int(sub_id)),
        )
        await conn.commit()
        return (cur.rowcount or 0) > 0

    async def save_source_snapshot(self, source_key: str, items: list[dict[str, Any]]) -> None:
        """Persist the latest normalized item list so a later 304 can still deliver pending items."""
        conn = self._require_conn()
        payload = json.dumps(items, ensure_ascii=False)
        await conn.execute(
            """
            INSERT INTO source_snapshots (source_key, items_json, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET items_json = excluded.items_json, updated_at = excluded.updated_at
            """,
            (source_key, payload, time.time()),
        )
        await conn.commit()

    async def get_source_snapshot(self, source_key: str) -> list[dict[str, Any]]:
        """Return the latest normalized items saved for a source (empty when unknown)."""
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT items_json FROM source_snapshots WHERE source_key = ?", (source_key,)
        )
        row = await cur.fetchone()
        if row is None:
            return []
        try:
            data = json.loads(str(row["items_json"] or "[]"))
        except (TypeError, ValueError):
            return []
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def list_delivery_states(self) -> list[dict[str, Any]]:
        """Return all per-target circuit breaker rows for the management console."""
        conn = self._require_conn()
        cur = await conn.execute("SELECT * FROM delivery_state ORDER BY updated_at DESC")
        return [dict(row) for row in await cur.fetchall()]

    async def list_delivery_history(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent delivered items joined with subscription/item metadata."""
        conn = self._require_conn()
        rows = await (await conn.execute(
            """
            SELECT d.delivered_at AS delivered_at, d.sub_id AS sub_id, d.item_id AS item_id,
                   s.umo AS umo, s.name AS sub_name, s.source_type AS source_type,
                   s.source_key AS source_key, i.title AS title, i.url AS url,
                   i.version AS version, i.published_at AS published_at
            FROM sub_delivered d
            JOIN subscriptions s ON s.id = d.sub_id
            LEFT JOIN seen_items i ON i.source_key = s.source_key AND i.item_id = d.item_id
            ORDER BY d.delivered_at DESC LIMIT ?
            """,
            (max(1, min(int(limit), 200)),),
        )).fetchall()
        return [dict(row) for row in rows]

    async def set_summary_enabled(self, umo: str, enabled: bool) -> int:
        """Set ``summary_enabled`` for all subscriptions in a UMO. Returns updated count."""
        conn = self._require_conn()
        now = time.time()
        cur = await conn.execute(
            "UPDATE subscriptions SET summary_enabled = ?, updated_at = ? WHERE umo = ?",
            (int(bool(enabled)), now, umo),
        )
        await conn.commit()
        return cur.rowcount or 0

    async def mark_baseline_seeded(self, sub_id: int) -> None:
        """Mark a subscription as having completed its silent initial baseline."""
        conn = self._require_conn()
        now = time.time()
        await conn.execute(
            """
            UPDATE subscriptions
            SET baseline_seeded = 1, last_checked_at = ?, last_error = '', updated_at = ?
            WHERE id = ?
            """,
            (now, now, sub_id),
        )
        await conn.commit()

    async def update_sub_checked(self, sub_id: int, error: str = "") -> None:
        """Record latest poll timestamp and optional error for a subscription."""
        conn = self._require_conn()
        now = time.time()
        await conn.execute(
            """
            UPDATE subscriptions
            SET last_checked_at = ?, last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, error[:500], now, sub_id),
        )
        await conn.commit()

    async def get_source_state(self, source_key: str) -> SourceFetchState:
        """Read cached conditional fetch headers/hash for a source."""
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT * FROM source_fetch_state WHERE source_key = ?",
            (source_key,),
        )
        row = await cur.fetchone()
        if row is None:
            return SourceFetchState(source_key=source_key)
        return SourceFetchState(
            source_key=str(row["source_key"]),
            etag=str(row["etag"] or ""),
            last_modified=str(row["last_modified"] or ""),
            last_content_hash=str(row["last_content_hash"] or ""),
            last_checked_at=row["last_checked_at"],
            last_status=row["last_status"],
            last_error=str(row["last_error"] or ""),
        )

    async def save_source_state(self, state: SourceFetchState) -> None:
        """Upsert cached conditional fetch state for a source."""
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO source_fetch_state (
                source_key, etag, last_modified, last_content_hash,
                last_checked_at, last_status, last_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                etag = excluded.etag,
                last_modified = excluded.last_modified,
                last_content_hash = excluded.last_content_hash,
                last_checked_at = excluded.last_checked_at,
                last_status = excluded.last_status,
                last_error = excluded.last_error
            """,
            (
                state.source_key,
                state.etag,
                state.last_modified,
                state.last_content_hash,
                state.last_checked_at,
                state.last_status,
                state.last_error[:500],
            ),
        )
        await conn.commit()

    async def record_seen_item(
        self,
        *,
        source_key: str,
        item_id: str,
        title: str,
        url: str,
        version: str = "",
        published_at: str = "",
        content_hash: str = "",
        excerpt: str = "",
    ) -> bool:
        """Insert item into ``seen_items`` if absent. Returns ``True`` if newly inserted."""
        conn = self._require_conn()
        now = time.time()
        cur = await conn.execute(
            """
            INSERT OR IGNORE INTO seen_items (
                source_key, item_id, title, url, version,
                published_at, content_hash, excerpt, seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source_key,
                item_id,
                title[:300],
                url[:1000],
                version[:100],
                published_at[:100],
                content_hash[:128],
                excerpt[:2000],
                now,
            ),
        )
        await conn.commit()
        return (cur.rowcount or 0) > 0

    async def is_item_seen_by_hash(self, source_key: str, content_hash: str) -> bool:
        """Check whether an identical content hash was already recorded for a source."""
        if not content_hash:
            return False
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT 1 FROM seen_items WHERE source_key = ? AND content_hash = ? LIMIT 1",
            (source_key, content_hash),
        )
        return (await cur.fetchone()) is not None

    async def is_delivered_to_sub(self, sub_id: int, item_id: str) -> bool:
        """Check whether ``item_id`` was already seeded or delivered to ``sub_id``."""
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT 1 FROM sub_delivered WHERE sub_id = ? AND item_id = ? LIMIT 1",
            (sub_id, item_id),
        )
        return (await cur.fetchone()) is not None

    async def mark_delivered(self, sub_id: int, item_id: str) -> None:
        """Record that ``item_id`` has been delivered (or baseline-seeded) to ``sub_id``."""
        conn = self._require_conn()
        now = time.time()
        await conn.execute(
            """
            INSERT OR IGNORE INTO sub_delivered (sub_id, item_id, delivered_at)
            VALUES (?, ?, ?)
            """,
            (sub_id, item_id, now),
        )
        await conn.commit()

    async def prune_old_items(self, retention_days: int = 90) -> tuple[int, int]:
        """Delete ``seen_items`` and ``sub_delivered`` entries older than TTL days."""
        conn = self._require_conn()
        days = max(1, int(retention_days))
        cutoff = time.time() - days * 86400
        c1 = await conn.execute("DELETE FROM seen_items WHERE seen_at < ?", (cutoff,))
        c2 = await conn.execute(
            "DELETE FROM sub_delivered WHERE delivered_at < ?",
            (cutoff,),
        )
        await conn.commit()
        return (c1.rowcount or 0, c2.rowcount or 0)

    async def get_delivery_state(self, target_key: str) -> DeliveryState:
        """Return delivery circuit breaker state for a target UMO."""
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT * FROM delivery_state WHERE target_key = ?",
            (target_key,),
        )
        row = await cur.fetchone()
        if row is None:
            return DeliveryState(target_key=target_key)
        return DeliveryState(
            target_key=str(row["target_key"]),
            consecutive_failures=int(row["consecutive_failures"]),
            backoff_until=float(row["backoff_until"] or 0.0),
            tripped=bool(row["tripped"]),
            warning_sent=bool(row["warning_sent"]),
            last_error=str(row["last_error"] or ""),
            last_failure_at=row["last_failure_at"],
            last_success_at=row["last_success_at"],
        )

    async def can_deliver(self, target_key: str, now: float | None = None) -> tuple[bool, str]:
        """Check whether delivery to ``target_key`` is currently permitted."""
        ts = time.time() if now is None else now
        state = await self.get_delivery_state(target_key)
        if state.tripped:
            return False, f"已熔断（连续失败 {state.consecutive_failures} 次）"
        if state.backoff_until > ts:
            remaining = int(state.backoff_until - ts)
            return False, f"退避冷却中（剩余 {remaining}s）"
        return True, ""

    async def record_delivery_success(self, target_key: str, now: float | None = None) -> None:
        """Clear failure counters and backoff after a successful send."""
        conn = self._require_conn()
        ts = time.time() if now is None else now
        await conn.execute(
            """
            INSERT INTO delivery_state (
                target_key, consecutive_failures, backoff_until, tripped,
                warning_sent, last_error, last_success_at, updated_at
            ) VALUES (?, 0, 0, 0, 0, '', ?, ?)
            ON CONFLICT(target_key) DO UPDATE SET
                consecutive_failures = 0,
                backoff_until = 0,
                tripped = 0,
                warning_sent = 0,
                last_error = '',
                last_success_at = excluded.last_success_at,
                updated_at = excluded.updated_at
            """,
            (target_key, ts, ts),
        )
        await conn.commit()

    async def record_delivery_failure(
        self,
        target_key: str,
        error: str,
        *,
        max_failures: int = 5,
        base_backoff_seconds: int = 300,
        max_backoff_seconds: int = 21600,
        now: float | None = None,
    ) -> FailureOutcome:
        """Increment failure count, apply exponential backoff, and trip circuit breaker."""
        conn = self._require_conn()
        ts = time.time() if now is None else now
        state = await self.get_delivery_state(target_key)
        failures = state.consecutive_failures + 1
        delay = min(base_backoff_seconds * (2 ** (failures - 1)), max_backoff_seconds)
        backoff_until = ts + delay
        tripped = failures >= max(1, int(max_failures))
        should_warn = tripped and not state.warning_sent
        warning_sent = True if (tripped and (state.warning_sent or should_warn)) else state.warning_sent

        await conn.execute(
            """
            INSERT INTO delivery_state (
                target_key, consecutive_failures, backoff_until, tripped,
                warning_sent, last_error, last_failure_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(target_key) DO UPDATE SET
                consecutive_failures = excluded.consecutive_failures,
                backoff_until = excluded.backoff_until,
                tripped = excluded.tripped,
                warning_sent = excluded.warning_sent,
                last_error = excluded.last_error,
                last_failure_at = excluded.last_failure_at,
                updated_at = excluded.updated_at
            """,
            (
                target_key,
                failures,
                backoff_until,
                int(tripped),
                int(warning_sent),
                str(error)[:500],
                ts,
                ts,
            ),
        )
        await conn.commit()
        return FailureOutcome(
            consecutive_failures=failures,
            backoff_until=backoff_until,
            tripped=tripped,
            should_send_warning=should_warn,
        )

    async def reset_delivery_state(self, target_key: str | None = None) -> int:
        """Reset circuit breaker & backoff for one target or all targets."""
        conn = self._require_conn()
        if target_key is None:
            cur = await conn.execute("DELETE FROM delivery_state")
        else:
            cur = await conn.execute(
                "DELETE FROM delivery_state WHERE target_key = ?",
                (target_key,),
            )
        await conn.commit()
        return cur.rowcount or 0
