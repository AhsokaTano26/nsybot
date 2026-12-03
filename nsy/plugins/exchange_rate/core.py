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
    # 始终是 1 JPY 对应的 CNY，展示时按 100 JPY 换算。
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
        lines = [
            "# 💱 日元 / 人民币汇率",
            f"**100 JPY = {rate.rate * 100:.4f} CNY**",
            f"1 CNY = {1 / rate.rate:.4f} JPY",
            f"数据日期：{rate.date.isoformat()}（日频参考汇率，非实时成交价）",
            f"来源：Frankfurter / {self.provider}",
            f"缓存更新：{self.fetched_at:%Y-%m-%d %H:%M}（北京时间）",
        ]
        if len(self.history) >= 2:
            first, last = self.history[0], self.history[-1]
            delta = (last.rate / first.rate - 1) * 100
            lines.append(f"近 7 个自然日内可用记录变动：{delta:+.2f}%（100 JPY 对应 CNY）")
        else:
            lines.append("近 7 个自然日可用记录不足两条，暂不计算变动。")
        lines.append("图表仅标记实际发布记录，周末、节假日或未发布日期不补造汇率。")
        if self.refresh_failed:
            lines.append("⚠️ 本次接口更新失败，使用本地缓存；30 分钟内不重复请求。")
        elif rate.date < self.now.date():
            lines.append("当前展示最新可用数据，请留意上述数据日期。")
        return "\n\n".join(lines)
