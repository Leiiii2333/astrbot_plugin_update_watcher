"""Async SQLite storage for subscriptions, dedup items, quiet queue, and delivery breakers."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

import aiosqlite

from .fetchers import parse_github_repo

TABLE_SUBSCRIPTIONS = "subscriptions"
TABLE_SOURCE_FETCH_STATE = "source_fetch_state"
TABLE_SEEN_ITEMS = "seen_items"
TABLE_SUB_DELIVERED = "sub_delivered"
TABLE_DELIVERY_STATE = "delivery_state"
TABLE_SOURCE_SNAPSHOTS = "source_snapshots"
TABLE_QUIET_QUEUE = "quiet_queue"
REQUIRED_TABLES: frozenset[str] = frozenset({
    TABLE_SUBSCRIPTIONS,
    TABLE_SEEN_ITEMS,
    TABLE_SUB_DELIVERED,
    TABLE_DELIVERY_STATE,
    TABLE_QUIET_QUEUE,
})


class QuietQueueRow(TypedDict):
    id: int
    sub_id: int
    source_key: str
    item_id: str
    payload: dict[str, Any]
    queued_at: float


class DeliveryStateRow(TypedDict):
    target_key: str
    consecutive_failures: int
    backoff_until: float
    tripped: int
    warning_sent: int
    last_error: str
    last_failure_at: float | None
    last_success_at: float | None
    updated_at: float


class DeliveryHistoryRow(TypedDict):
    delivered_at: float
    sub_id: int
    item_id: str
    umo: str
    sub_name: str
    source_type: str
    source_key: str
    title: str | None
    url: str | None
    version: str | None
    published_at: str | None


class SeenItemRow(TypedDict):
    source_key: str
    item_id: str
    title: str
    url: str
    version: str
    published_at: str
    content_hash: str
    excerpt: str
    seen_at: float
    ai_summary: str
    ai_summary_at: float | None
    ai_summary_used_ai: bool

SUPPORTED_SOURCE_TYPES: tuple[str, ...] = (
    "ftc_rules",
    "frc_rules",
    "rss",
    "webpage",
    "github_releases",
    "json_feed",
)


def normalize_keywords(raw: Any) -> list[str]:
    """Normalize a list or comma/newline-delimited string into deduplicated keywords."""
    if raw is None:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    tokens = [str(item) for item in parsed]
                else:
                    tokens = re.split(r"[\r\n,，;；]+", stripped)
            except ValueError:
                tokens = re.split(r"[\r\n,，;；]+", stripped)
        else:
            tokens = re.split(r"[\r\n,，;；]+", stripped)
    elif isinstance(raw, (list, tuple, set)):
        tokens = [str(item) for item in raw]
    else:
        tokens = [str(raw)]
    cleaned: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        kw = token.strip()
        if not kw:
            continue
        low = kw.lower()
        if low in seen:
            continue
        seen.add(low)
        cleaned.append(kw[:80])
    return cleaned[:50]


def normalize_poll_interval(raw: Any) -> int | None:
    """Normalize optional per-subscription poll interval in minutes (None = inherit global)."""
    if raw in (None, "", 0, "0"):
        return None
    if isinstance(raw, bool):
        raise ValueError("独立轮询间隔必须是整数分钟。")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("独立轮询间隔必须是整数分钟。") from exc
    if val < 5 or val > 1440:
        raise ValueError("独立轮询间隔必须在 5 至 1440 分钟之间。")
    return val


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
    include_keywords: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    poll_interval_minutes: int | None = None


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
    if stype in ("ftc_rules", "frc_rules"):
        return stype
    if stype == "github_releases":
        try:
            owner, repo = parse_github_repo(url)
            return f"github_releases:{owner.lower()}/{repo.lower()}"
        except ValueError:
            pass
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
        """Open SQLite DB, enable WAL/FKs, ensure schema exists, and run migrations."""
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
                include_keywords TEXT NOT NULL DEFAULT '[]',
                exclude_keywords TEXT NOT NULL DEFAULT '[]',
                poll_interval_minutes INTEGER,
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
                ai_summary TEXT NOT NULL DEFAULT '',
                ai_summary_at REAL,
                ai_summary_used_ai INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (source_key, item_id)
            );

            CREATE INDEX IF NOT EXISTS idx_seen_items_seen_at
                ON seen_items(seen_at);

            CREATE INDEX IF NOT EXISTS idx_seen_items_source_seen
                ON seen_items(source_key, seen_at DESC);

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

            CREATE TABLE IF NOT EXISTS quiet_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sub_id INTEGER NOT NULL,
                source_key TEXT NOT NULL,
                item_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                queued_at REAL NOT NULL,
                UNIQUE(sub_id, item_id),
                FOREIGN KEY (sub_id) REFERENCES subscriptions(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_quiet_queue_sub_id
                ON quiet_queue(sub_id);
            """
        )
        # Backward-compatible migration for pre-v3.0.0 SQLite databases.
        cur = await conn.execute("PRAGMA table_info(subscriptions)")
        existing_cols = {str(r["name"]) for r in await cur.fetchall()}
        if "include_keywords" not in existing_cols:
            await conn.execute("ALTER TABLE subscriptions ADD COLUMN include_keywords TEXT NOT NULL DEFAULT '[]'")
        if "exclude_keywords" not in existing_cols:
            await conn.execute("ALTER TABLE subscriptions ADD COLUMN exclude_keywords TEXT NOT NULL DEFAULT '[]'")
        if "poll_interval_minutes" not in existing_cols:
            await conn.execute("ALTER TABLE subscriptions ADD COLUMN poll_interval_minutes INTEGER")

        cur_seen = await conn.execute("PRAGMA table_info(seen_items)")
        seen_cols = {str(r["name"]) for r in await cur_seen.fetchall()}
        if "ai_summary" not in seen_cols:
            await conn.execute("ALTER TABLE seen_items ADD COLUMN ai_summary TEXT NOT NULL DEFAULT ''")
        if "ai_summary_at" not in seen_cols:
            await conn.execute("ALTER TABLE seen_items ADD COLUMN ai_summary_at REAL")
        if "ai_summary_used_ai" not in seen_cols:
            await conn.execute("ALTER TABLE seen_items ADD COLUMN ai_summary_used_ai INTEGER NOT NULL DEFAULT 0")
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
        keys = set(row.keys())
        inc = normalize_keywords(row["include_keywords"]) if "include_keywords" in keys else []
        exc = normalize_keywords(row["exclude_keywords"]) if "exclude_keywords" in keys else []
        raw_interval = row["poll_interval_minutes"] if "poll_interval_minutes" in keys else None
        interval = int(raw_interval) if raw_interval not in (None, "") else None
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
            include_keywords=inc,
            exclude_keywords=exc,
            poll_interval_minutes=interval,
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
        include_keywords: Any = None,
        exclude_keywords: Any = None,
        poll_interval_minutes: Any = None,
    ) -> tuple[Subscription, bool]:
        """Insert or update a subscription. Returns ``(subscription, created)``."""
        conn = self._require_conn()
        now = time.time()
        stype = source_type.strip().lower()
        clean_url = url.strip()
        clean_sel = css_selector.strip()
        source_key = normalize_source_key(stype, clean_url, clean_sel)
        clean_name = name.strip() or source_key
        inc_json = json.dumps(normalize_keywords(include_keywords), ensure_ascii=False)
        exc_json = json.dumps(normalize_keywords(exclude_keywords), ensure_ascii=False)
        interval = normalize_poll_interval(poll_interval_minutes)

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
                        summary_enabled = ?, enabled = ?, include_keywords = ?,
                        exclude_keywords = ?, poll_interval_minutes = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        stype,
                        clean_url,
                        clean_name,
                        clean_sel,
                        int(bool(summary_enabled)),
                        int(bool(enabled)),
                        inc_json,
                        exc_json,
                        interval,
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
                summary_enabled, enabled, baseline_seeded,
                include_keywords, exclude_keywords, poll_interval_minutes,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                inc_json,
                exc_json,
                interval,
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
        include_keywords: Any = None,
        exclude_keywords: Any = None,
        poll_interval_minutes: Any = None,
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
        inc_json = json.dumps(
            normalize_keywords(existing.include_keywords if include_keywords is None else include_keywords),
            ensure_ascii=False,
        )
        exc_json = json.dumps(
            normalize_keywords(existing.exclude_keywords if exclude_keywords is None else exclude_keywords),
            ensure_ascii=False,
        )
        interval = (
            existing.poll_interval_minutes
            if poll_interval_minutes is None
            else normalize_poll_interval(poll_interval_minutes)
        )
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
                    baseline_seeded = ?, summary_enabled = ?, enabled = ?,
                    include_keywords = ?, exclude_keywords = ?, poll_interval_minutes = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    source_key, stype, clean_url, clean_name, clean_sel,
                    int(bool(baseline_seeded)), int(bool(summary_enabled)), int(bool(enabled)),
                    inc_json, exc_json, interval, now, int(sub_id),
                ),
            )
            await conn.commit()
        except Exception:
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

    # ---- Quiet-hours queue ----

    async def enqueue_quiet_item(
        self,
        sub_id: int,
        source_key: str,
        item_id: str,
        payload: dict[str, Any],
    ) -> bool:
        """Queue one item for post-quiet-hours digest delivery (idempotent)."""
        conn = self._require_conn()
        cur = await conn.execute(
            """
            INSERT OR IGNORE INTO quiet_queue (sub_id, source_key, item_id, payload_json, queued_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (int(sub_id), source_key, item_id, json.dumps(payload, ensure_ascii=False), time.time()),
        )
        await conn.commit()
        return (cur.rowcount or 0) > 0

    async def is_quiet_queued(self, sub_id: int, item_id: str) -> bool:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT 1 FROM quiet_queue WHERE sub_id = ? AND item_id = ?",
            (int(sub_id), item_id),
        )
        return (await cur.fetchone()) is not None

    async def list_quiet_queue(self, sub_id: int | None = None) -> list[QuietQueueRow]:
        conn = self._require_conn()
        if sub_id is None:
            cur = await conn.execute("SELECT * FROM quiet_queue ORDER BY queued_at ASC, id ASC")
        else:
            cur = await conn.execute(
                "SELECT * FROM quiet_queue WHERE sub_id = ? ORDER BY queued_at ASC, id ASC",
                (int(sub_id),),
            )
        rows = await cur.fetchall()
        result: list[QuietQueueRow] = []
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"] or "{}"))
            except ValueError:
                payload = {}
            result.append(QuietQueueRow(
                id=int(row["id"]),
                sub_id=int(row["sub_id"]),
                source_key=str(row["source_key"]),
                item_id=str(row["item_id"]),
                payload=payload if isinstance(payload, dict) else {},
                queued_at=float(row["queued_at"]),
            ))
        return result

    async def delete_quiet_items(self, sub_id: int, item_ids: list[str]) -> int:
        if not item_ids:
            return 0
        conn = self._require_conn()
        placeholders = ",".join("?" for _ in item_ids)
        cur = await conn.execute(
            f"DELETE FROM quiet_queue WHERE sub_id = ? AND item_id IN ({placeholders})",
            [int(sub_id), *item_ids],
        )
        await conn.commit()
        return cur.rowcount or 0

    async def count_quiet_queue(self) -> int:
        conn = self._require_conn()
        cur = await conn.execute("SELECT COUNT(*) AS cnt FROM quiet_queue")
        row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    # ---- History & delivery state ----

    async def list_delivery_states(self) -> list[DeliveryStateRow]:
        """Return all per-target circuit breaker rows for the management console."""
        conn = self._require_conn()
        cur = await conn.execute("SELECT * FROM delivery_state ORDER BY updated_at DESC")
        rows = await cur.fetchall()
        return [
            DeliveryStateRow(
                target_key=str(r["target_key"]),
                consecutive_failures=int(r["consecutive_failures"]),
                backoff_until=float(r["backoff_until"]),
                tripped=int(r["tripped"]),
                warning_sent=int(r["warning_sent"]),
                last_error=str(r["last_error"] or ""),
                last_failure_at=float(r["last_failure_at"]) if r["last_failure_at"] is not None else None,
                last_success_at=float(r["last_success_at"]) if r["last_success_at"] is not None else None,
                updated_at=float(r["updated_at"]),
            )
            for r in rows
        ]

    async def list_delivery_history(self, limit: int = 50) -> list[DeliveryHistoryRow]:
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
        return [
            DeliveryHistoryRow(
                delivered_at=float(r["delivered_at"]),
                sub_id=int(r["sub_id"]),
                item_id=str(r["item_id"]),
                umo=str(r["umo"]),
                sub_name=str(r["sub_name"]),
                source_type=str(r["source_type"]),
                source_key=str(r["source_key"]),
                title=str(r["title"]) if r["title"] is not None else None,
                url=str(r["url"]) if r["url"] is not None else None,
                version=str(r["version"]) if r["version"] is not None else None,
                published_at=str(r["published_at"]) if r["published_at"] is not None else None,
            )
            for r in rows
        ]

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

    async def update_sub_checked(self, sub_id: int, error: str = "", *, now: float | None = None) -> None:
        """Record latest poll timestamp and optional error for a subscription."""
        conn = self._require_conn()
        ts = time.time() if now is None else float(now)
        await conn.execute(
            """
            UPDATE subscriptions
            SET last_checked_at = ?, last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (ts, error[:500], ts, sub_id),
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
        ai_summary: str = "",
        ai_summary_used_ai: bool = False,
    ) -> bool:
        """Record an item in ``seen_items``. Returns ``True`` if newly inserted."""
        conn = self._require_conn()
        now = time.time()
        clean_summary = (ai_summary or "").strip()[:8000]
        summary_at = now if clean_summary else None
        cur = await conn.execute(
            """
            INSERT OR IGNORE INTO seen_items (
                source_key, item_id, title, url, version, published_at,
                content_hash, excerpt, seen_at, ai_summary, ai_summary_at, ai_summary_used_ai
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source_key,
                item_id,
                title[:300],
                url[:1000],
                version[:100],
                published_at[:100],
                content_hash[:128],
                excerpt[:3000],
                now,
                clean_summary,
                summary_at,
                int(bool(ai_summary_used_ai and clean_summary)),
            ),
        )
        inserted = (cur.rowcount or 0) > 0
        if not inserted and clean_summary:
            await conn.execute(
                """
                UPDATE seen_items
                SET ai_summary = ?, ai_summary_at = ?, ai_summary_used_ai = ?
                WHERE source_key = ? AND item_id = ?
                """,
                (clean_summary, now, int(bool(ai_summary_used_ai)), source_key, item_id),
            )
        await conn.commit()
        return inserted

    @staticmethod
    def _row_to_seen_item(row: aiosqlite.Row) -> SeenItemRow:
        keys = set(row.keys())
        return {
            "source_key": str(row["source_key"]),
            "item_id": str(row["item_id"]),
            "title": str(row["title"] or ""),
            "url": str(row["url"] or ""),
            "version": str(row["version"] or ""),
            "published_at": str(row["published_at"] or ""),
            "content_hash": str(row["content_hash"] or ""),
            "excerpt": str(row["excerpt"] or ""),
            "seen_at": float(row["seen_at"] or 0.0),
            "ai_summary": str(row["ai_summary"] or "") if "ai_summary" in keys else "",
            "ai_summary_at": float(row["ai_summary_at"]) if ("ai_summary_at" in keys and row["ai_summary_at"] is not None) else None,
            "ai_summary_used_ai": bool(row["ai_summary_used_ai"]) if "ai_summary_used_ai" in keys else False,
        }

    async def save_item_ai_summary(
        self,
        source_key: str,
        item_id: str,
        ai_summary: str,
        *,
        used_ai: bool = True,
    ) -> bool:
        """Persist or refresh cached AI summary for a single seen item."""
        conn = self._require_conn()
        clean = (ai_summary or "").strip()[:8000]
        cur = await conn.execute(
            """
            UPDATE seen_items
            SET ai_summary = ?, ai_summary_at = ?, ai_summary_used_ai = ?
            WHERE source_key = ? AND item_id = ?
            """,
            (clean, time.time() if clean else None, int(bool(used_ai and clean)), source_key, item_id),
        )
        await conn.commit()
        return (cur.rowcount or 0) > 0

    async def get_seen_item(self, source_key: str, item_id: str) -> SeenItemRow | None:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT * FROM seen_items WHERE source_key = ? AND item_id = ?",
            (source_key, item_id),
        )
        row = await cur.fetchone()
        return self._row_to_seen_item(row) if row is not None else None

    async def list_seen_items(
        self,
        source_key: str,
        *,
        query: str = "",
        limit: int = 50,
        item_ids: list[str] | None = None,
    ) -> list[SeenItemRow]:
        """List historical items for one source, newest first, optionally filtered by keyword or item IDs."""
        conn = self._require_conn()
        cap = max(1, min(int(limit), 200))
        clauses = ["source_key = ?"]
        params: list[Any] = [source_key]
        if item_ids:
            clean_ids = [str(i).strip() for i in item_ids if str(i).strip()][:50]
            if not clean_ids:
                return []
            placeholders = ", ".join("?" for _ in clean_ids)
            clauses.append(f"item_id IN ({placeholders})")
            params.extend(clean_ids)
        q = (query or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append("(title LIKE ? OR version LIKE ? OR excerpt LIKE ? OR ai_summary LIKE ?)")
            params.extend([like, like, like, like])
        where_sql = " AND ".join(clauses)
        params.append(cap)
        cur = await conn.execute(
            f"""
            SELECT * FROM seen_items
            WHERE {where_sql}
            ORDER BY CASE WHEN published_at != '' THEN published_at ELSE '' END DESC, seen_at DESC
            LIMIT ?
            """,
            params,
        )
        rows = await cur.fetchall()
        return [self._row_to_seen_item(r) for r in rows]

    async def is_item_seen_by_hash(self, source_key: str, content_hash: str) -> bool:
        if not content_hash:
            return False
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT 1 FROM seen_items WHERE source_key = ? AND content_hash = ? LIMIT 1",
            (source_key, content_hash),
        )
        return (await cur.fetchone()) is not None

    async def is_delivered_to_sub(self, sub_id: int, item_id: str) -> bool:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT 1 FROM sub_delivered WHERE sub_id = ? AND item_id = ?",
            (sub_id, item_id),
        )
        return (await cur.fetchone()) is not None

    async def mark_delivered(self, sub_id: int, item_id: str) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT OR IGNORE INTO sub_delivered (sub_id, item_id, delivered_at)
            VALUES (?, ?, ?)
            """,
            (sub_id, item_id, time.time()),
        )
        await conn.commit()

    async def prune_old_items(self, retention_days: int = 90) -> tuple[int, int]:
        """Remove dedup rows older than ``retention_days``."""
        conn = self._require_conn()
        cutoff = time.time() - max(1, int(retention_days)) * 86400
        c1 = await conn.execute("DELETE FROM seen_items WHERE seen_at < ?", (cutoff,))
        c2 = await conn.execute("DELETE FROM sub_delivered WHERE delivered_at < ?", (cutoff,))
        await conn.commit()
        return (c1.rowcount or 0), (c2.rowcount or 0)

    async def get_delivery_state(self, target_key: str) -> DeliveryState:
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
            backoff_until=float(row["backoff_until"]),
            tripped=bool(row["tripped"]),
            warning_sent=bool(row["warning_sent"]),
            last_error=str(row["last_error"] or ""),
            last_failure_at=row["last_failure_at"],
            last_success_at=row["last_success_at"],
        )

    async def can_deliver(self, target_key: str, now: float | None = None) -> tuple[bool, str]:
        """Return ``(allowed, reason)`` checking circuit breaker and backoff."""
        ts = time.time() if now is None else now
        state = await self.get_delivery_state(target_key)
        if state.tripped:
            return False, f"熔断中（连续失败 {state.consecutive_failures} 次）"
        if state.backoff_until > ts:
            wait_min = max(1, int((state.backoff_until - ts) / 60) + 1)
            return False, f"退避冷却中（约 {wait_min} 分钟后重试）"
        return True, ""

    async def record_delivery_success(self, target_key: str, now: float | None = None) -> None:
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
        now: float | None = None,
    ) -> FailureOutcome:
        """Increment failure count, apply exponential backoff, and trip circuit breaker."""
        conn = self._require_conn()
        ts = time.time() if now is None else now
        state = await self.get_delivery_state(target_key)
        failures = state.consecutive_failures + 1
        threshold = max(1, int(max_failures))
        tripped = failures >= threshold
        backoff_seconds = min(21600, 300 * (2 ** max(0, failures - 1)))
        backoff_until = ts + backoff_seconds if not tripped else 0.0
        should_warn = tripped and not state.warning_sent
        warning_sent = state.warning_sent or should_warn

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
                error[:500],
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

    # ---- Local Storage Overview & Safe Tiered Cleanup ----

    def _db_disk_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    async def get_storage_overview(self) -> dict[str, Any]:
        """Return read-only SQLite size, table counts, and per-source storage stats."""
        conn = self._require_conn()
        counts: dict[str, int] = {}
        for tbl in (
            TABLE_SUBSCRIPTIONS,
            TABLE_SEEN_ITEMS,
            TABLE_SOURCE_SNAPSHOTS,
            TABLE_SOURCE_FETCH_STATE,
            TABLE_SUB_DELIVERED,
            TABLE_QUIET_QUEUE,
            TABLE_DELIVERY_STATE,
        ):
            cur = await conn.execute(f"SELECT COUNT(*) FROM {tbl}")
            row = await cur.fetchone()
            counts[tbl] = int(row[0]) if row is not None else 0

        cur_ai = await conn.execute("SELECT COUNT(*) FROM seen_items WHERE ai_summary != ''")
        row_ai = await cur_ai.fetchone()
        counts["seen_items_with_ai"] = int(row_ai[0]) if row_ai is not None else 0

        sub_meta: dict[str, dict[str, Any]] = {}
        cur_subs = await conn.execute("SELECT id, source_key, source_type, name, enabled FROM subscriptions ORDER BY id")
        for r in await cur_subs.fetchall():
            sk = str(r["source_key"])
            entry = sub_meta.setdefault(
                sk,
                {"source_key": sk, "source_type": str(r["source_type"]), "name": str(r["name"] or sk), "sub_count": 0, "enabled_count": 0},
            )
            entry["sub_count"] += 1
            if r["enabled"]:
                entry["enabled_count"] += 1

        seen_stats: dict[str, dict[str, Any]] = {}
        cur_seen = await conn.execute(
            """
            SELECT source_key,
                   COUNT(*) AS seen_count,
                   SUM(CASE WHEN ai_summary != '' THEN 1 ELSE 0 END) AS ai_count,
                   MAX(seen_at) AS latest_seen_at
            FROM seen_items
            GROUP BY source_key
            """
        )
        for r in await cur_seen.fetchall():
            sk = str(r["source_key"])
            seen_stats[sk] = {
                "seen_count": int(r["seen_count"] or 0),
                "ai_cache_count": int(r["ai_count"] or 0),
                "latest_seen_at": float(r["latest_seen_at"]) if r["latest_seen_at"] is not None else None,
            }

        snap_keys: set[str] = set()
        cur_snap = await conn.execute("SELECT source_key FROM source_snapshots")
        for r in await cur_snap.fetchall():
            snap_keys.add(str(r["source_key"]))

        state_keys: set[str] = set()
        cur_st = await conn.execute("SELECT source_key FROM source_fetch_state")
        for r in await cur_st.fetchall():
            state_keys.add(str(r["source_key"]))

        all_keys = sorted(set(sub_meta.keys()) | set(seen_stats.keys()) | snap_keys | state_keys)
        per_source: list[dict[str, Any]] = []
        orphan_count = 0
        for sk in all_keys:
            meta = sub_meta.get(sk)
            is_orphan = meta is None
            if is_orphan:
                orphan_count += 1
            st_row = seen_stats.get(sk, {})
            per_source.append({
                "source_key": sk,
                "source_type": meta["source_type"] if meta else (sk.split(":", 1)[0] if ":" in sk else "unknown"),
                "name": meta["name"] if meta else sk,
                "sub_count": meta["sub_count"] if meta else 0,
                "enabled_count": meta["enabled_count"] if meta else 0,
                "is_orphan": is_orphan,
                "seen_count": int(st_row.get("seen_count", 0)),
                "ai_cache_count": int(st_row.get("ai_cache_count", 0)),
                "latest_seen_at": st_row.get("latest_seen_at"),
                "has_snapshot": sk in snap_keys,
                "has_fetch_state": sk in state_keys,
            })

        return {
            "db_filename": self.db_path.name,
            "db_bytes": self._db_disk_bytes(),
            "counts": counts,
            "orphan_source_count": orphan_count,
            "per_source": per_source,
        }

    async def clear_ai_summaries(self, source_key: str | None = None) -> int:
        """Clear cached AI summaries in ``seen_items`` without removing item history."""
        conn = self._require_conn()
        if source_key:
            cur = await conn.execute(
                "UPDATE seen_items SET ai_summary = '', ai_summary_at = NULL, ai_summary_used_ai = 0 WHERE source_key = ? AND ai_summary != ''",
                (source_key,),
            )
        else:
            cur = await conn.execute(
                "UPDATE seen_items SET ai_summary = '', ai_summary_at = NULL, ai_summary_used_ai = 0 WHERE ai_summary != ''"
            )
        await conn.commit()
        return cur.rowcount or 0

    async def prune_seen_items_by_days(
        self,
        retention_days: int,
        *,
        source_key: str | None = None,
    ) -> tuple[int, int]:
        """Prune ``seen_items`` (and matching ``sub_delivered``) older than ``retention_days``."""
        conn = self._require_conn()
        days = max(1, int(retention_days))
        cutoff = time.time() - days * 86400
        if source_key:
            c1 = await conn.execute(
                "DELETE FROM seen_items WHERE source_key = ? AND seen_at < ?",
                (source_key, cutoff),
            )
            c2 = await conn.execute(
                """
                DELETE FROM sub_delivered
                WHERE delivered_at < ?
                  AND sub_id IN (SELECT id FROM subscriptions WHERE source_key = ?)
                """,
                (cutoff, source_key),
            )
        else:
            c1 = await conn.execute("DELETE FROM seen_items WHERE seen_at < ?", (cutoff,))
            c2 = await conn.execute("DELETE FROM sub_delivered WHERE delivered_at < ?", (cutoff,))
        await conn.commit()
        return (c1.rowcount or 0), (c2.rowcount or 0)

    async def trim_source_seen_items(self, source_key: str, keep_latest: int) -> int:
        """Keep only the newest ``keep_latest`` rows in ``seen_items`` for ``source_key``."""
        conn = self._require_conn()
        keep = max(0, int(keep_latest))
        cur = await conn.execute(
            """
            SELECT item_id FROM seen_items
            WHERE source_key = ?
            ORDER BY CASE WHEN published_at != '' THEN published_at ELSE '' END DESC, seen_at DESC
            """,
            (source_key,),
        )
        all_ids = [str(r["item_id"]) for r in await cur.fetchall()]
        to_delete = all_ids[keep:]
        if not to_delete:
            return 0
        placeholders = ", ".join("?" for _ in to_delete)
        c1 = await conn.execute(
            f"DELETE FROM seen_items WHERE source_key = ? AND item_id IN ({placeholders})",
            [source_key, *to_delete],
        )
        await conn.commit()
        return c1.rowcount or 0

    async def clean_orphan_sources(self) -> dict[str, int]:
        """Remove cached ``seen_items``, ``source_snapshots``, and ``source_fetch_state`` for deleted subscriptions."""
        conn = self._require_conn()
        c_seen = await conn.execute(
            "DELETE FROM seen_items WHERE source_key NOT IN (SELECT DISTINCT source_key FROM subscriptions)"
        )
        c_snap = await conn.execute(
            "DELETE FROM source_snapshots WHERE source_key NOT IN (SELECT DISTINCT source_key FROM subscriptions)"
        )
        c_state = await conn.execute(
            "DELETE FROM source_fetch_state WHERE source_key NOT IN (SELECT DISTINCT source_key FROM subscriptions)"
        )
        await conn.commit()
        return {
            "seen_items": c_seen.rowcount or 0,
            "source_snapshots": c_snap.rowcount or 0,
            "source_fetch_state": c_state.rowcount or 0,
        }

    async def reset_source_baseline(self, source_key: str) -> dict[str, int]:
        """Reset fetch headers, snapshot, delivered cursors, and ``baseline_seeded`` for one source.

        Next poll will silently rebuild baseline (never flooding active chats).
        """
        conn = self._require_conn()
        c_state = await conn.execute("DELETE FROM source_fetch_state WHERE source_key = ?", (source_key,))
        c_snap = await conn.execute("DELETE FROM source_snapshots WHERE source_key = ?", (source_key,))
        c_deliv = await conn.execute(
            "DELETE FROM sub_delivered WHERE sub_id IN (SELECT id FROM subscriptions WHERE source_key = ?)",
            (source_key,),
        )
        c_quiet = await conn.execute("DELETE FROM quiet_queue WHERE source_key = ?", (source_key,))
        c_subs = await conn.execute(
            "UPDATE subscriptions SET baseline_seeded = 0, last_error = '', updated_at = ? WHERE source_key = ?",
            (time.time(), source_key),
        )
        await conn.commit()
        return {
            "subscriptions_reset": c_subs.rowcount or 0,
            "sub_delivered_cleared": c_deliv.rowcount or 0,
            "quiet_queue_cleared": c_quiet.rowcount or 0,
            "fetch_state_cleared": c_state.rowcount or 0,
            "snapshots_cleared": c_snap.rowcount or 0,
        }

    async def clear_quiet_queue(self, sub_id: int | None = None) -> int:
        """Delete queued quiet-hours items (for one subscription or all)."""
        conn = self._require_conn()
        if sub_id is None:
            cur = await conn.execute("DELETE FROM quiet_queue")
        else:
            cur = await conn.execute("DELETE FROM quiet_queue WHERE sub_id = ?", (int(sub_id),))
        await conn.commit()
        return cur.rowcount or 0

    async def vacuum(self) -> tuple[int, int]:
        """Run WAL checkpoint and VACUUM to reclaim unused SQLite space."""
        conn = self._require_conn()
        before = self._db_disk_bytes()
        await conn.commit()
        async with aiosqlite.connect(str(self.db_path), isolation_level=None) as maint:
            async with maint.execute("PRAGMA wal_checkpoint(TRUNCATE);") as cur:
                await cur.fetchall()
            async with maint.execute("VACUUM;") as cur:
                await cur.fetchall()
            async with maint.execute("PRAGMA wal_checkpoint(TRUNCATE);") as cur:
                await cur.fetchall()
        after = self._db_disk_bytes()
        return before, after
