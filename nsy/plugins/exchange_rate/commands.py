"""独立前缀，群内所有成员可控制本群，不依赖 RSS 订阅。"""

from datetime import datetime

from .core import Snapshot
from .service import ReportService

HELP = """# 💱 日元汇率助手

`汇率 查询`（或直接 `汇率`）— 获取一次汇率与近 7 个自然日图表，不改变订阅。
`汇率 开启` — 仅开启本群，5 分钟后首报，随后每天北京时间 12:00 推送。
`汇率 关闭` — 仅关闭本群，并取消等待中的首报和重试。
`汇率 状态` — 查看本群开关和下次计划时间。
`汇率 帮助` — 查看说明；也可使用前缀 `日元汇率`。

群内所有成员可控制本群；重复开启不会推迟首报。
各群共享 SQLite 汇率缓存，通常每个中午刷新窗口仅请求一次。
显示接口实际数据日期；周末、节假日可能没有新记录。图表仅在内存中生成。
"""


async def execute_command(
    reports: ReportService, text: str, bot_id: str, group_id: str | None,
    now: datetime | None = None, *, reminder_enabled: bool = True,
) -> str | Snapshot:
    command = text.strip()
    if command in ("帮助", "help"):
        return HELP
    if command in ("", "查询"):
        return await reports.rates.get_snapshot(now)
    if command not in ("开启", "关闭", "状态"):
        raise ValueError("未知汇率命令。发送「汇率 帮助」查看用法。")
    if group_id is None:
        raise ValueError("请在目标 QQ 群内使用本群汇率设置命令。")
    if command == "开启":
        if not reminder_enabled:
            raise ValueError("汇率定时推送已被全局配置停用，仍可使用「汇率 查询」。")
        subscription, changed = await reports.enable(bot_id, group_id, now)
        prefix = "本群已开启汇率推送，5 分钟后首报。" if changed else "本群已开启，保留原有推送计划。"
        return f"{prefix}\n\n下次计划：{subscription.next_due:%Y-%m-%d %H:%M:%S}（北京时间）。\n首报后每天中午 12:00 推送。"
    if command == "关闭":
        await reports.disable(bot_id, group_id)
        return "本群已关闭汇率推送，已取消待执行计划；仍可使用「汇率 查询」。"
    subscription = await reports.store.get_subscription(bot_id, group_id)
    status = (
        f"本群汇率推送：开启。\n下次计划：{subscription.next_due:%Y-%m-%d %H:%M:%S}（北京时间）。"
        if subscription else "本群汇率推送：关闭。"
    )
    if not reminder_enabled:
        status += "\n全局定时推送已停用，当前不会自动发送。"
    return status
