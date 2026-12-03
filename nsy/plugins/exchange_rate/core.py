"""汇率方向、自然日窗口与北京时间调度的纯数据约定。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def shanghai_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(SHANGHAI)
    if now.tzinfo is None:
        raise ValueError("汇率调度时间必须包含时区")
    return now.astimezone(SHANGHAI)


def next_noon(now: datetime) -> datetime:
    now = shanghai_now(now)
    noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
    return noon if now < noon else noon + timedelta(days=1)


class RateUnavailable(ValueError):
    """没有可用汇率，或接口返回的数据不符合约定。"""


@dataclass(frozen=True)
class Rate:
    date: date
    # 缓存始终是 1 JPY 对应的 CNY；正文与图表各自明确展示方向。
    rate: float


@dataclass(frozen=True)
class Subscription:
    bot_id: str
    group_id: str
    generation: str
    next_due: datetime


@dataclass(frozen=True)
class Snapshot:
    provider: str
    observations: tuple[Rate, ...]
    fetched_at: datetime
    now: datetime
    refresh_failed: bool = False

    @property
    def latest(self) -> Rate:
        return self.observations[-1]

    @property
    def history(self) -> tuple[Rate, ...]:
        end = self.now.date()
        return tuple(row for row in self.observations if end - timedelta(days=6) <= row.date <= end)

    def render(self) -> str:
        rate = self.latest
        source = f"来源：Frankfurter / {self.provider}"
        if self.refresh_failed:
            source += "；更新失败，使用本地缓存"
        lines = [
            "💱 日元 / 人民币汇率",
            f"100 JPY = {rate.rate * 100:.4f} CNY",
            f"1 CNY = {1 / rate.rate:.4f} JPY",
            f"数据日期：{rate.date.isoformat()}（{source}）",
        ]
        if len(self.history) >= 2:
            first, last = self.history[0], self.history[-1]
            delta = (last.rate / first.rate - 1) * 100
            lines.append(f"近 7 个自然日内可用记录变动：{delta:+.2f}%（100 JPY 对应 CNY）")
        else:
            lines.append("近 7 个自然日可用记录不足两条，暂不计算变动。")
        # 显式硬换行，避免 Markdown 将引用框中的五行合并成一段。
        return "  \n".join(f"> {line}" for line in lines)
