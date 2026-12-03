"""独立 SQLite：只保存观测数值、刷新状态和群计划，不保存图片。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import aiosqlite

from .core import SHANGHAI, Rate, Snapshot, Subscription, next_noon


class ExchangeStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._ready = False
        self._init_lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            async with aiosqlite.connect(self.path, timeout=10) as db:
                await db.executescript("""
                    CREATE TABLE IF NOT EXISTS exchange_rate (
                        provider TEXT NOT NULL,
                        date TEXT NOT NULL,
                        rate REAL NOT NULL CHECK (rate > 0),
                        fetched_at REAL NOT NULL,
                        PRIMARY KEY (provider, date)
                    );
                    CREATE TABLE IF NOT EXISTS exchange_fetch_state (
                        provider TEXT PRIMARY KEY,
                        fetched_at REAL,
                        next_refresh REAL NOT NULL DEFAULT 0,
                        retry_after REAL NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS exchange_subscription (
                        bot_id TEXT NOT NULL,
                        group_id TEXT NOT NULL,
                        generation TEXT NOT NULL,
                        next_due REAL NOT NULL,
                        PRIMARY KEY (bot_id, group_id)
                    );
                    CREATE INDEX IF NOT EXISTS ix_exchange_subscription_due
                        ON exchange_subscription (next_due);
                    CREATE TABLE IF NOT EXISTS exchange_report_progress (
                        bot_id TEXT NOT NULL,
                        group_id TEXT NOT NULL,
                        generation TEXT NOT NULL,
                        snapshot_json TEXT NOT NULL,
                        PRIMARY KEY (bot_id, group_id, generation)
                    );
                """)
            self._ready = True

    @asynccontextmanager
    async def connect(self):
        await self.initialize()
        async with aiosqlite.connect(self.path, timeout=10) as db:
            db.row_factory = aiosqlite.Row
            yield db

    async def read_cache(self, provider: str, now: datetime) -> tuple[Snapshot | None, float, float]:
        async with self.connect() as db:
            async with db.execute("SELECT * FROM exchange_fetch_state WHERE provider = ?", (provider,)) as cursor:
                state = await cursor.fetchone()
            # 窗口外只额外保留最新一条，长假时仍能说明最后可用的汇率。
            async with db.execute("""
                SELECT date, rate FROM exchange_rate
                WHERE provider = ? AND date <= ? AND (
                    date >= ? OR date = (
                        SELECT MAX(date) FROM exchange_rate WHERE provider = ? AND date <= ?
                    )
                ) ORDER BY date
            """, (provider, now.date().isoformat(), (now.date() - timedelta(days=6)).isoformat(),
                  provider, now.date().isoformat())) as cursor:
                rows = await cursor.fetchall()
        next_refresh = state["next_refresh"] if state else 0
        retry_after = state["retry_after"] if state else 0
        if not rows or not state or state["fetched_at"] is None:
            return None, next_refresh, retry_after
        snapshot = Snapshot(
            provider, tuple(Rate(date.fromisoformat(row["date"]), row["rate"]) for row in rows),
            datetime.fromtimestamp(state["fetched_at"], SHANGHAI), now, retry_after > 0,
        )
        return snapshot, next_refresh, retry_after

    async def save_rates(self, provider: str, rates: list[Rate], now: datetime, start: date, end: date) -> None:
        async with self.connect() as db:
            # 完整区间响应也可能撤回旧观测，成功验证后在同一事务中替换。
            await db.execute(
                "DELETE FROM exchange_rate WHERE provider=? AND date BETWEEN ? AND ?",
                (provider, start.isoformat(), end.isoformat()),
            )
            await db.executemany("""
                INSERT INTO exchange_rate (provider, date, rate, fetched_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(provider, date) DO UPDATE SET rate=excluded.rate, fetched_at=excluded.fetched_at
            """, [(provider, row.date.isoformat(), row.rate, now.timestamp()) for row in rates])
            await db.execute("""
                INSERT INTO exchange_fetch_state (provider, fetched_at, next_refresh, retry_after)
                VALUES (?, ?, ?, 0) ON CONFLICT(provider) DO UPDATE SET
                    fetched_at=excluded.fetched_at, next_refresh=excluded.next_refresh, retry_after=0
            """, (provider, now.timestamp(), next_noon(now).timestamp()))
            await db.commit()

    async def record_failure(self, provider: str, now: datetime) -> None:
        async with self.connect() as db:
            await db.execute("""
                INSERT INTO exchange_fetch_state (provider, retry_after) VALUES (?, ?)
                ON CONFLICT(provider) DO UPDATE SET retry_after=excluded.retry_after
            """, (provider, (now + timedelta(minutes=30)).timestamp()))
            await db.commit()

    @staticmethod
    def _subscription(row) -> Subscription:
        return Subscription(row["bot_id"], row["group_id"], row["generation"],
                            datetime.fromtimestamp(row["next_due"], SHANGHAI))

    async def get_subscription(self, bot_id: str, group_id: str) -> Subscription | None:
        async with self.connect() as db:
            async with db.execute(
                "SELECT * FROM exchange_subscription WHERE bot_id=? AND group_id=?", (bot_id, group_id),
            ) as cursor:
                row = await cursor.fetchone()
        return self._subscription(row) if row else None

    async def enable(self, bot_id: str, group_id: str, now: datetime) -> tuple[Subscription, bool]:
        async with self.connect() as db:
            cursor = await db.execute("""
                INSERT INTO exchange_subscription (bot_id, group_id, generation, next_due)
                VALUES (?, ?, ?, ?) ON CONFLICT(bot_id, group_id) DO NOTHING
            """, (bot_id, group_id, uuid4().hex, (now + timedelta(minutes=5)).timestamp()))
            changed = cursor.rowcount > 0
            await db.commit()
        subscription = await self.get_subscription(bot_id, group_id)
        assert subscription is not None
        return subscription, changed

    async def disable(self, bot_id: str, group_id: str) -> bool:
        async with self.connect() as db:
            cursor = await db.execute(
                "DELETE FROM exchange_subscription WHERE bot_id=? AND group_id=?", (bot_id, group_id),
            )
            changed = cursor.rowcount > 0
            await db.execute(
                "DELETE FROM exchange_report_progress WHERE bot_id=? AND group_id=?", (bot_id, group_id),
            )
            await db.commit()
            return changed

    async def due_subscriptions(self, now: datetime) -> list[Subscription]:
        async with self.connect() as db:
            async with db.execute(
                "SELECT * FROM exchange_subscription WHERE next_due <= ? ORDER BY next_due, bot_id, group_id",
                (now.timestamp(),),
            ) as cursor:
                return [self._subscription(row) for row in await cursor.fetchall()]

    async def next_wakeup(self, now: datetime) -> datetime | None:
        async with self.connect() as db:
            # 每个过期计划降为一分钟后检查，但不能遮蔽其他群更早的未来计划。
            async with db.execute("""
                SELECT MIN(CASE WHEN next_due <= ? THEN ? ELSE next_due END)
                FROM exchange_subscription
            """, (now.timestamp(), (now + timedelta(minutes=1)).timestamp())) as cursor:
                row = await cursor.fetchone()
        return datetime.fromtimestamp(row[0], SHANGHAI) if row[0] is not None else None

    async def advance(self, subscription: Subscription, due: datetime, *, completed: bool = False) -> None:
        async with self.connect() as db:
            await db.execute("""
                UPDATE exchange_subscription SET next_due=?
                WHERE bot_id=? AND group_id=? AND generation=?
            """, (due.timestamp(), subscription.bot_id, subscription.group_id, subscription.generation))
            if completed:
                await db.execute(
                    "DELETE FROM exchange_report_progress WHERE bot_id=? AND group_id=? AND generation=?",
                    (subscription.bot_id, subscription.group_id, subscription.generation),
                )
            await db.commit()

    async def record_text_sent(self, subscription: Subscription, snapshot: Snapshot) -> None:
        """只记录数字观测与正文已送达状态；不保存 PNG 或 QQ 上传数据。"""
        payload = json.dumps({
            "provider": snapshot.provider,
            "observations": [[row.date.isoformat(), row.rate] for row in snapshot.observations],
            "fetched_at": snapshot.fetched_at.isoformat(),
            "now": snapshot.now.isoformat(),
            "refresh_failed": snapshot.refresh_failed,
        })
        async with self.connect() as db:
            await db.execute("""
                INSERT INTO exchange_report_progress (bot_id, group_id, generation, snapshot_json)
                VALUES (?, ?, ?, ?) ON CONFLICT(bot_id, group_id, generation)
                DO UPDATE SET snapshot_json=excluded.snapshot_json
            """, (subscription.bot_id, subscription.group_id, subscription.generation, payload))
            await db.commit()

    async def pending_snapshot(self, subscription: Subscription) -> Snapshot | None:
        async with self.connect() as db:
            async with db.execute(
                "SELECT snapshot_json FROM exchange_report_progress WHERE bot_id=? AND group_id=? AND generation=?",
                (subscription.bot_id, subscription.group_id, subscription.generation),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        payload = json.loads(row[0])
        return Snapshot(
            payload["provider"],
            tuple(Rate(date.fromisoformat(day), value) for day, value in payload["observations"]),
            datetime.fromisoformat(payload["fetched_at"]), datetime.fromisoformat(payload["now"]),
            payload["refresh_failed"],
        )

    async def clear_pending_report(self, subscription: Subscription) -> None:
        async with self.connect() as db:
            await db.execute(
                "DELETE FROM exchange_report_progress WHERE bot_id=? AND group_id=? AND generation=?",
                (subscription.bot_id, subscription.group_id, subscription.generation),
            )
            await db.commit()
