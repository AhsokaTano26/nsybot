"""群共享刷新入口，缓存命中与网络失败均由 SQLite 状态判定。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from weakref import WeakValueDictionary

import httpx
from nonebot.log import logger

from .core import RateUnavailable, Snapshot, Subscription, next_noon, shanghai_now
from .provider import FrankfurterProvider
from .store import ExchangeStore


class RateService:
    def __init__(self, store: ExchangeStore, provider: FrankfurterProvider):
        self.store = store
        self.provider = provider
        self._refresh_lock = asyncio.Lock()

    async def get_snapshot(self, now: datetime | None = None) -> Snapshot:
        now = shanghai_now(now)
        async with self._refresh_lock:
            snapshot, next_refresh, retry_after = await self.store.read_cache(self.provider.name, now)
            if (snapshot is not None and now.timestamp() < next_refresh) or now.timestamp() < retry_after:
                if snapshot is not None:
                    return snapshot
                raise RateUnavailable("汇率接口暂不可用且没有本地缓存，请稍后重试（失败后退避 30 分钟）。")
            try:
                start = now.date() - timedelta(days=13)
                rates = await self.provider.fetch(start, now.date())
            except (httpx.HTTPError, RateUnavailable) as exc:
                await self.store.record_failure(self.provider.name, now)
                logger.warning(f"汇率刷新失败，保留缓存并退避 30 分钟：{type(exc).__name__}")
                snapshot, _, _ = await self.store.read_cache(self.provider.name, now)
                if snapshot is None:
                    raise RateUnavailable("汇率接口暂不可用且没有本地缓存，请稍后重试。") from exc
                return snapshot
            await self.store.save_rates(self.provider.name, rates, now, start, now.date())
            snapshot, _, _ = await self.store.read_cache(self.provider.name, now)
            assert snapshot is not None
            return snapshot


class ReportService:
    """同群开关与发送串行化；全局调度锁防止 cron/date job 重复投递。"""

    def __init__(self, store: ExchangeStore, rates: RateService):
        self.store = store
        self.rates = rates
        self._dispatch_lock = asyncio.Lock()
        self._group_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    def _group_lock(self, bot_id: str, group_id: str) -> asyncio.Lock:
        key = (bot_id, group_id)
        lock = self._group_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._group_locks[key] = lock
        return lock

    async def enable(
        self, bot_id: str, group_id: str, now: datetime | None = None,
    ) -> tuple[Subscription, bool]:
        async with self._group_lock(bot_id, group_id):
            return await self.store.enable(bot_id, group_id, shanghai_now(now))

    async def disable(self, bot_id: str, group_id: str) -> bool:
        async with self._group_lock(bot_id, group_id):
            return await self.store.disable(bot_id, group_id)

    @asynccontextmanager
    async def delivery_guard(self, subscription: Subscription):
        """取得图片时隙后、开始发送前才锁群，等待期间允许用户关闭。"""
        async with self._group_lock(subscription.bot_id, subscription.group_id):
            current = await self.store.get_subscription(subscription.bot_id, subscription.group_id)
            yield current == subscription

    async def run_due(
        self,
        sender: Callable[[Subscription, Snapshot], Awaitable[object]],
        now: datetime | None = None,
        *, bot_ids: set[str] | None = None,
    ) -> tuple[int, int]:
        fixed_now = now
        async with self._dispatch_lock:
            now = shanghai_now(now)
            sent = failed = 0
            snapshot = None
            for subscription in await self.store.due_subscriptions(now):
                if bot_ids is not None and subscription.bot_id not in bot_ids:
                    continue
                current = await self.store.get_subscription(subscription.bot_id, subscription.group_id)
                if current != subscription:
                    continue
                try:
                    report_snapshot = await self.store.pending_snapshot(subscription)
                    expired = report_snapshot is not None and now >= next_noon(report_snapshot.now)
                    if report_snapshot is None or expired:
                        if snapshot is None:
                            snapshot = await self.rates.get_snapshot(now)
                        report_snapshot = snapshot
                        # 新中午用新日报替代旧的待发图，图片长期故障也不能阻塞每日正文。
                        if expired:
                            await self.store.clear_pending_report(subscription)
                    delivered = await sender(subscription, report_snapshot)
                except Exception as exc:
                    failed += 1
                    retry_now = shanghai_now(fixed_now)
                    retry_due = min(retry_now + timedelta(minutes=5), next_noon(retry_now))
                    await self.store.advance(subscription, retry_due)
                    logger.warning(f"汇率推送失败，群 {subscription.group_id}，{retry_due:%H:%M:%S} 重试：{type(exc).__name__}")
                else:
                    if delivered is False:
                        continue
                    await self.store.advance(
                        subscription, next_noon(report_snapshot.now), completed=True,
                    )
                    sent += 1
            return sent, failed
