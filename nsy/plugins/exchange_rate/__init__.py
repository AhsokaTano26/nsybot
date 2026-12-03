"""独立的日元 / 人民币汇率插件，自动恢复 SQLite 中的群推送计划。"""

import asyncio
import sqlite3
from datetime import datetime

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from nonebot import get_bot, get_bots, get_driver, get_plugin_config, on_command, on_type, require
from nonebot.adapters.qq import Bot, Event, GroupDelRobotEvent, GroupMessageCreateEvent, Message
from nonebot.log import logger
from nonebot.params import CommandArg
from nonebot.plugin import PluginMetadata

from nsy.qq_utils import error, info, markdown

from .commands import HELP, execute_command
from .config import Config
from .core import Snapshot, Subscription, shanghai_now
from .delivery import send_report
from .provider import FrankfurterProvider
from .service import RateService, ReportService
from .store import ExchangeStore

__plugin_meta__ = PluginMetadata(
    name="日元汇率", description="每日 JPY-CNY 汇率与近 7 日图表",
    usage=HELP, type="application", config=Config,
)

config = get_plugin_config(Config)
scheduler = require("nonebot_plugin_apscheduler").scheduler
store = ExchangeStore(config.exchange_rate_db_path)
reports = ReportService(store, RateService(store, FrankfurterProvider(config.exchange_rate_provider)))
_schedule_lock = asyncio.Lock()


async def schedule_next_report(service: ReportService | None = None, now: datetime | None = None) -> None:
    if not config.exchange_rate_reminder_enabled:
        return
    async with _schedule_lock:
        now = shanghai_now(now)
        due = await (service or reports).store.next_wakeup(now)
        if due is None:
            if scheduler.get_job("exchange_rate:next"):
                scheduler.remove_job("exchange_rate:next")
            return
        existing = scheduler.get_job("exchange_rate:next")
        # 高频查询、重连或并行的设置命令不能把已经安排的检查向后顺延。
        if existing and existing.trigger.run_date <= due:
            return
        scheduler.add_job(
            run_exchange_reports, DateTrigger(run_date=due), id="exchange_rate:next",
            replace_existing=True, misfire_grace_time=None, max_instances=1,
        )


async def run_exchange_reports() -> None:
    if not config.exchange_rate_reminder_enabled:
        return

    async def sender(subscription: Subscription, snapshot: Snapshot):
        return await send_report(
            get_bot(subscription.bot_id), subscription.group_id, snapshot,
            guard=reports.delivery_guard(subscription),
            skip_text=await reports.store.pending_snapshot(subscription) is not None,
            on_text_sent=lambda: reports.store.record_text_sent(subscription, snapshot),
        )

    try:
        sent, failed = await reports.run_due(sender, bot_ids=set(get_bots()))
        if sent or failed:
            logger.info(f"汇率推送完成：成功 {sent} 群，失败 {failed} 群")
    except sqlite3.Error:
        logger.exception("汇率推送数据库操作失败")
    finally:
        await schedule_next_report()


if config.exchange_rate_reminder_enabled:
    scheduler.add_job(
        run_exchange_reports, CronTrigger(hour=12, minute=0, timezone="Asia/Shanghai"),
        id="exchange_rate:noon", replace_existing=True, misfire_grace_time=None,
        coalesce=True, max_instances=1,
    )


@get_driver().on_startup
async def restore_exchange_reports() -> None:
    await store.initialize()
    await schedule_next_report()


@get_driver().on_bot_connect
async def resume_exchange_reports(bot: Bot) -> None:
    await run_exchange_reports()


exchange_cmd = on_command("汇率", aliases={"日元汇率"}, priority=10, block=True)


@exchange_cmd.handle()
async def handle_exchange(bot: Bot, event: Event, args: Message = CommandArg()) -> None:
    group_id = str(event.group_openid) if isinstance(event, GroupMessageCreateEvent) else None
    try:
        result = await execute_command(
            reports, args.extract_plain_text(), str(bot.self_id), group_id,
            reminder_enabled=config.exchange_rate_reminder_enabled,
        )
        if args.extract_plain_text().strip() in ("开启", "关闭"):
            await schedule_next_report()
        if isinstance(result, Snapshot):
            try:
                await send_report(bot, group_id, result, event)
            except Exception as exc:
                logger.warning(f"单次汇率报告发送失败：{type(exc).__name__}")
                await exchange_cmd.finish(error("汇率报告发送失败，请稍后重试。", "💱 日元汇率"))
    except ValueError as exc:
        await exchange_cmd.finish(error(str(exc), "💱 日元汇率"))
    except sqlite3.Error:
        logger.exception("汇率命令数据库操作失败")
        await exchange_cmd.finish(error("汇率数据操作失败，请稍后重试。", "💱 日元汇率"))
    if isinstance(result, Snapshot):
        await exchange_cmd.finish()
    await exchange_cmd.finish(markdown(result) if result.startswith("# ") else info(result, "💱 日元汇率"))


group_removed = on_type(GroupDelRobotEvent, priority=20, block=False)


@group_removed.handle()
async def handle_group_removed(bot: Bot, event: GroupDelRobotEvent) -> None:
    await reports.disable(str(bot.self_id), str(event.group_openid))
    await schedule_next_report()
