"""X 采集实例的轮询、临时隔离和恢复探测。时间统一使用无时区的 UTC。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import math
from zoneinfo import ZoneInfo

from nonebot.log import logger
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from .availability import SourceHealthManager
from .models import TwitterHubNotice, TwitterHubState


def _local_time(when: datetime) -> str:
    return when.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")


def rsshub_hosts(config) -> tuple[str, ...]:
    configured = [config.rsshub_host, *(config.rsshub_host_back or [])]
    bases = (host.strip().rstrip("/") for host in configured)
    return tuple(dict.fromkeys(base for base in bases if base))


def target_error(data: dict) -> bool:
    """目标不可见、已删除和单条响应超限均不足以判断实例失效。"""
    # 明确的限流状态码优先于错误页中可能混杂的账号提示。
    if data.get("status_code") == 429:
        return False
    if data.get("target_error") or data.get("resource_limited"):
        return True
    if data.get("auth_failed") or data.get("rate_limited"):
        return False
    return data.get("status_code") in (400, 404, 410)


def rejection(data: dict) -> str | None:
    if data.get("rate_limited") or data.get("status_code") == 429:
        return "上游限流"
    if not target_error(data) and (data.get("auth_failed") or data.get("status_code") in (401, 403)):
        return "鉴权或访问被拒"
    return None


@dataclass
class Hub:
    slot: int
    base: str = field(repr=False)
    disabled: bool = False
    failures: int = 0
    retry_at: datetime | None = None
    reason: str = ""
    generation: int = 0
    active: int = 0
    requests: int = 0
    successes: int = 0

    @property
    def key(self) -> str:
        return sha256(self.base.encode()).hexdigest()

    def state(self) -> dict:
        return dict(disabled=self.disabled, failures=self.failures, retry_at=self.retry_at, reason=self.reason)

    def eligible(self, now: datetime) -> bool:
        # 冷却结束后仅允许一个真实查询试用，避免多个请求一起冲向尚未恢复的节点。
        return not self.disabled and (self.retry_at is None or (now >= self.retry_at and self.active == 0))

    def describe(self, now: datetime) -> str:
        if self.disabled:
            status = "已停用"
        elif self.retry_at and self.retry_at > now:
            status = f"已隔离，最早 {_local_time(self.retry_at)} 探测"
        elif self.retry_at:
            status = "探测中" if self.active else "等待探测"
        elif self.failures:
            status = "仍参与轮询"
        else:
            status = "正常" if self.successes else "待验证"
        if self.failures:
            status += f"，连续失败 {self.failures} 次，{self.reason}"
        return (f"实例 {self.slot} · {status}\n"
                f"分配 {self.requests} · 成功 {self.successes} · 进行中 {self.active}")

    def observe(self, generation: int, data: dict, valid: bool, now: datetime, config) -> None:
        self.successes += int(valid)
        if generation != self.generation:
            # 旧请求的迟到成功不能解除新故障，迟到的更长 Retry-After 仍需遵守。
            if self.retry_at and data.get("retry_after", 0) > 0:
                self.retry_at = max(self.retry_at, now + timedelta(seconds=data["retry_after"]))
            return
        if valid:
            if self.retry_at:
                self.generation += 1
            self.failures, self.retry_at, self.reason = 0, None, ""
            return
        if target_error(data):
            return

        self.failures += 1
        refused = rejection(data)
        wait = data.get("retry_after", 0)
        status = data.get("status_code")
        self.reason = refused or "网络、服务或响应异常"
        if isinstance(status, int) and status >= 400:
            self.reason += f"（HTTP {status}）"
        if not (refused or wait > 30 or self.retry_at or self.failures >= config.rss_twitter_hub_failure_threshold):
            return
        self.generation += 1
        self.retry_at = now + timedelta(seconds=max(config.rss_twitter_cooldown, wait))


@dataclass
class HubChanges:
    """一次查询内先更新内存，等接管结果明确后再同时提交实例状态和报告。"""

    changed: list[Hub] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    isolated: bool = False
    winner: int | None = None

    def observe(self, node: Hub, generation: int, data: dict, valid: bool, now: datetime, config):
        before = node.state()
        node.observe(generation, data, valid, now, config)
        if valid:
            self.winner = node.slot
        if before == node.state():
            return
        self.changed.append(node)
        if not config.target_group_openid:
            return
        if not before["retry_at"] and node.retry_at:
            self.isolated = True
            self.notices.append(f"⚠️ 实例 {node.slot} 已隔离，{node.reason}。最早 {_local_time(node.retry_at)} 探测。")
        elif before["retry_at"] and not node.retry_at:
            self.notices.append(f"✅ 实例 {node.slot} 已恢复，探测取得有效 RSS。")


class HubPool:
    def __init__(self, hosts: tuple[str, ...], sessions=None):
        self.hosts = hosts
        self.nodes = [Hub(i, base) for i, base in enumerate(hosts, 1)]
        self.cursor = 0
        self._sessions = sessions
        self._loaded = sessions is None
        self._lock = asyncio.Lock()
        self._dirty: dict[str, dict] = {}
        self._reports: list[str] = []

    async def prepare(self):
        """只在首次使用时读取快照。实例重新排序后仍按地址摘要匹配。"""
        if self._loaded:
            return
        async with self._lock:
            if self._loaded:
                return
            by_key = {node.key: node for node in self.nodes}
            async with self._sessions() as session:
                rows = await session.scalars(select(TwitterHubState).where(TwitterHubState.hub_key.in_(list(by_key))))
                for row in rows:
                    node = by_key[row.hub_key]
                    node.disabled, node.failures = row.disabled, row.failures
                    node.retry_at, node.reason = row.retry_at, row.reason
            self._loaded = True

    async def set_enabled(self, slot: int, enabled: bool, now: datetime) -> None:
        """只改变 X 调度资格，不重置隔离时间。先保存，再对新请求生效。"""
        await self.prepare()
        async with self._lock:
            if not 1 <= slot <= len(self.nodes):
                raise ValueError("实例编号超出范围。")
            node = self.nodes[slot - 1]
            disabled = not enabled
            if node.disabled == disabled:
                return
            other_ready = any(other is not node and other.eligible(now) for other in self.nodes)
            if disabled and not other_ready:
                raise ValueError("请至少保留一个可调度的 X 采集实例。")
            if self._sessions is not None:
                async with self._sessions() as session, session.begin():
                    await session.merge(TwitterHubState(hub_key=node.key, **dict(node.state(), disabled=disabled)))
                    if enabled and not other_ready:
                        await SourceHealthManager.allow_earlier_probe(session, max(now, node.retry_at or now))
            node.disabled = disabled
            if node.key in self._dirty:
                self._dirty[node.key] = node.state()

    def summary(self, now: datetime, paused_until: datetime | None = None) -> str:
        ready = sum(node.eligible(now) for node in self.nodes)
        lines = [f"可调度 {ready}/{len(self.nodes)} · 等量轮询 · 北京时间"]
        if paused_until and paused_until > now:
            lines.append(f"整轮 X 采集暂停至 {_local_time(paused_until)}，到期后随下一轮检查。")
        lines.extend(node.describe(now) for node in self.nodes)
        return "\n\n".join(lines)

    def candidates(self, clock):
        # 选源和占位之间没有 await。手动与定时请求可以交错，切源时不重复使用同一实例。
        seen = set()
        while len(seen) < len(self.nodes):
            node = self.nodes[self.cursor]
            self.cursor = (self.cursor + 1) % len(self.nodes)
            if node.slot in seen:
                continue
            seen.add(node.slot)
            if node.eligible(clock()):
                yield node

    def blocked_for(self, now: datetime, cooldown: int) -> int:
        enabled = [node for node in self.nodes if not node.disabled]
        if not enabled:
            return cooldown
        if any(node.retry_at is None for node in enabled):
            return 0
        return max(0, math.ceil((min(node.retry_at for node in enabled) - now).total_seconds()))

    async def finish(self, changes: HubChanges, now: datetime):
        """记录本次切换的最终结果。采集不能等待 QQ 或持有跨网络请求的事务。"""
        if self._sessions is None:
            return
        for node in changes.changed:
            self._dirty[node.key] = node.state()
        if changes.notices:
            ready = sum(node.eligible(now) for node in self.nodes)
            lines = [f"{_local_time(now)} 北京时间 · 可调度 {ready}/{len(self.nodes)}", *changes.notices]
            if not ready:
                lines.append("无可用实例，暂停 X 采集。")
            elif changes.winner is None:
                lines.append("本次未取得有效 RSS。")
            elif changes.isolated:
                lines.append(f"实例 {changes.winner} 已接管本次请求。")
            self._reports.append("\n".join(lines))
        await self.flush()

    async def flush(self):
        """状态变化和待发报告一起落库。写入失败保留内存副本，下一轮或报告任务重试。"""
        if not self._dirty and not self._reports:
            return
        async with self._lock:
            dirty, reports = self._dirty.copy(), self._reports.copy()
            try:
                async with self._sessions() as session, session.begin():
                    for key, values in dirty.items():
                        await session.merge(TwitterHubState(hub_key=key, **values))
                    session.add_all(TwitterHubNotice(body=body) for body in reports)
            except SQLAlchemyError as exc:
                logger.warning(f"X 实例状态写入失败，保留重试：{type(exc).__name__}")
                return
            for key, values in dirty.items():
                if self._dirty.get(key) is values:
                    del self._dirty[key]
            del self._reports[:len(reports)]
