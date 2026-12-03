"""汇率缓存、跨群调度及内存图片的行为验证。"""

import asyncio
import importlib
import io
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import nonebot
from PIL import Image


ROOT = tempfile.TemporaryDirectory(prefix="nsybot-exchange-tests-")
try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(
        driver="~fastapi", command_start={""}, log_level="ERROR",
        localstore_data_dir=Path(ROOT.name) / "data",
        sqlalchemy_database_url="sqlite+aiosqlite:///:memory:",
    )


def load_plugin():
    plugin = nonebot.get_plugin("exchange_rate") or nonebot.load_plugin("nsy.plugins.exchange_rate")
    if plugin is None:
        raise AssertionError("汇率插件应能独立加载")
    return plugin.module


# 2026-12-03 北京时间 12:00。
NOW = datetime(2026, 12, 3, 4, tzinfo=timezone.utc)
OBSERVATIONS = [
    {"date": "2026-11-27", "base": "JPY", "quote": "CNY", "rate": 0.048},
    {"date": "2026-11-30", "base": "JPY", "quote": "CNY", "rate": 0.049},
    {"date": "2026-12-01", "base": "JPY", "quote": "CNY", "rate": 0.050},
    {"date": "2026-12-02", "base": "JPY", "quote": "CNY", "rate": 0.051},
    {"date": "2026-12-03", "base": "JPY", "quote": "CNY", "rate": 0.052},
]


class ExchangeCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = load_plugin()
        self.core = importlib.import_module("nsy.plugins.exchange_rate.core")
        self.store_mod = importlib.import_module("nsy.plugins.exchange_rate.store")
        self.provider_mod = importlib.import_module("nsy.plugins.exchange_rate.provider")
        self.service_mod = importlib.import_module("nsy.plugins.exchange_rate.service")
        self.tmp = tempfile.TemporaryDirectory(prefix="nsybot-rate-cache-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "rates.sqlite3"
        self.store = self.store_mod.ExchangeStore(self.path)
        self.requests = []
        self.response = OBSERVATIONS
        self.status = 200

        async def handler(request):
            self.requests.append(request)
            await asyncio.sleep(0)
            return httpx.Response(self.status, content=json.dumps(self.response))

        self.transport = httpx.MockTransport(handler)
        self.provider = self.provider_mod.FrankfurterProvider("CFETS", transport=self.transport)
        self.service = self.service_mod.RateService(self.store, self.provider)

    async def test_shared_cache_collapses_concurrent_requests_and_survives_restart(self):
        snapshots = await asyncio.gather(*(self.service.get_snapshot(NOW) for _ in range(8)))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(snapshots[0].latest.rate, 0.052)
        self.assertEqual(snapshots[0].latest.date, date(2026, 12, 3))
        request = self.requests[0]
        self.assertEqual(request.url.params["base"], "JPY")
        self.assertEqual(request.url.params["quotes"], "CNY")
        self.assertEqual(request.url.params["providers"], "CFETS")
        self.assertEqual(request.url.params["from"], "2026-11-20")
        restarted = self.service_mod.RateService(self.store_mod.ExchangeStore(self.path), self.provider)
        await restarted.get_snapshot(NOW + timedelta(hours=23))
        self.assertEqual(len(self.requests), 1)
        self.assertIn("5.2000", snapshots[0].render())
        self.assertIn("19.2308", snapshots[0].render())

    async def test_refresh_occurs_at_shanghai_noon_instead_of_midnight(self):
        await self.service.get_snapshot(NOW - timedelta(hours=1))
        await self.service.get_snapshot(NOW - timedelta(seconds=1))
        self.assertEqual(len(self.requests), 1)
        await self.service.get_snapshot(NOW)
        self.assertEqual(len(self.requests), 2)
        await self.service.get_snapshot(NOW + timedelta(hours=12))
        self.assertEqual(len(self.requests), 2)

    async def test_failed_refresh_preserves_cache_and_persists_retry_backoff(self):
        await self.service.get_snapshot(NOW)
        self.status = 503
        later = NOW + timedelta(days=1)
        snapshot = await self.service.get_snapshot(later)
        self.assertEqual(snapshot.latest.rate, 0.052)
        self.assertTrue(snapshot.refresh_failed)
        self.assertIn("缓存", snapshot.render())
        restarted = self.service_mod.RateService(self.store_mod.ExchangeStore(self.path), self.provider)
        await restarted.get_snapshot(later + timedelta(minutes=29))
        self.assertEqual(len(self.requests), 2)
        self.status = 200
        await restarted.get_snapshot(later + timedelta(minutes=30))
        self.assertEqual(len(self.requests), 3)

    async def test_missing_cache_fails_without_request_storms(self):
        self.status = 503
        for current in (NOW, NOW + timedelta(minutes=1)):
            with self.assertRaises(self.core.RateUnavailable):
                await self.service.get_snapshot(current)
        self.assertEqual(len(self.requests), 1)

    async def test_invalid_upstream_values_do_not_poison_cached_records(self):
        await self.service.get_snapshot(NOW)
        for index, invalid in enumerate((0, -1, True, "0.05", float("inf"), float("nan"), 1e308, 1e-320)):
            with self.subTest(invalid=invalid):
                self.response = [{**OBSERVATIONS[-1], "rate": invalid}]
                snapshot = await self.service.get_snapshot(NOW + timedelta(days=index + 1))
                self.assertEqual(snapshot.latest.rate, 0.052)
                self.assertTrue(snapshot.refresh_failed)

    async def test_wrong_currency_future_dates_and_empty_history_are_rejected(self):
        for invalid in (
            [], [{**OBSERVATIONS[-1], "base": "CNY"}],
            [{**OBSERVATIONS[-1], "date": "2026-12-04"}],
            [{**OBSERVATIONS[-1], "date": "20261203"}],
        ):
            with self.subTest(invalid=invalid):
                self.response = invalid
                with self.assertRaises((ValueError, self.core.RateUnavailable)):
                    await self.provider.fetch(date(2026, 11, 20), date(2026, 12, 3))

    async def test_response_body_has_a_strict_size_limit(self):
        self.response = OBSERVATIONS * 1000
        with self.assertRaises((ValueError, self.core.RateUnavailable)):
            await self.provider.fetch(date(2026, 11, 20), date(2026, 12, 3))

    async def test_weekends_and_source_changes_do_not_fabricate_daily_observations(self):
        snapshot = await self.service.get_snapshot(NOW)
        self.assertEqual([rate.date.isoformat() for rate in snapshot.history], [
            "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03",
        ])
        other = self.service_mod.RateService(
            self.store, self.provider_mod.FrankfurterProvider("ECB", transport=self.transport),
        )
        await other.get_snapshot(NOW)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[-1].url.params["providers"], "ECB")


class ExchangeScheduleTests(unittest.IsolatedAsyncioTestCase):
    """使用真实 SQLite 和 HTTP 夹具验证计划。"""

    async def asyncSetUp(self):
        await ExchangeCacheTests.asyncSetUp(self)
        self.reports = self.service_mod.ReportService(self.store, self.service)
        self.sent = []

    async def sender(self, subscription, snapshot):
        self.sent.append((subscription.bot_id, subscription.group_id, snapshot.latest.rate))

    async def test_initial_delay_repeated_enable_and_daily_noon(self):
        enabled_at = NOW - timedelta(minutes=6)
        initial, changed = await self.reports.enable("bot", "a", enabled_at)
        self.assertTrue(changed)
        self.assertEqual(initial.next_due, NOW - timedelta(minutes=1))
        repeated, changed = await self.reports.enable("bot", "a", NOW - timedelta(minutes=2))
        self.assertFalse(changed)
        self.assertEqual(repeated.next_due, initial.next_due)
        self.assertEqual(await self.reports.run_due(self.sender, NOW - timedelta(minutes=1, seconds=1)), (0, 0))
        self.assertEqual(await self.reports.run_due(self.sender, NOW - timedelta(minutes=1)), (1, 0))
        self.assertEqual((await self.store.get_subscription("bot", "a")).next_due, NOW)
        self.assertEqual(await self.reports.run_due(self.sender, NOW), (1, 0))
        self.assertEqual(await self.reports.run_due(self.sender, NOW), (0, 0))
        self.assertEqual((await self.store.get_subscription("bot", "a")).next_due, NOW + timedelta(days=1))

    async def test_noon_does_not_send_before_initial_five_minutes(self):
        await self.reports.enable("bot", "a", NOW - timedelta(minutes=1))
        self.assertEqual(await self.reports.run_due(self.sender, NOW), (0, 0))
        self.assertEqual(await self.reports.run_due(self.sender, NOW + timedelta(minutes=4)), (1, 0))
        self.assertEqual((await self.store.get_subscription("bot", "a")).next_due, NOW + timedelta(days=1))

    async def test_exact_noon_overlap_is_sent_once_under_concurrent_dispatch(self):
        await self.reports.enable("bot", "a", NOW - timedelta(minutes=5))
        results = await asyncio.gather(*(self.reports.run_due(self.sender, NOW) for _ in range(2)))
        self.assertEqual(results, [(1, 0), (0, 0)])
        self.assertEqual(len(self.sent), 1)

    async def test_group_disable_restart_and_reenable_are_isolated(self):
        await self.reports.enable("bot", "a", NOW)
        await self.reports.enable("bot", "b", NOW)
        await self.reports.enable("other-bot", "a", NOW)
        self.assertTrue(await self.reports.disable("bot", "a"))
        restarted = self.service_mod.ReportService(self.store_mod.ExchangeStore(self.path), self.service)
        self.assertEqual(await restarted.run_due(self.sender, NOW + timedelta(minutes=5)), (2, 0))
        self.assertEqual({(bot, group) for bot, group, _ in self.sent}, {("bot", "b"), ("other-bot", "a")})
        self.assertFalse(await restarted.disable("bot", "a"))
        fresh, _ = await restarted.enable("bot", "a", NOW + timedelta(minutes=6))
        self.assertEqual(fresh.next_due, NOW + timedelta(minutes=11))

    async def test_one_failed_group_does_not_block_others_and_is_retried(self):
        for group in ("a", "b"):
            await self.reports.enable("bot", group, NOW - timedelta(minutes=5))

        async def sender(subscription, snapshot):
            if subscription.group_id == "a":
                raise RuntimeError("QQ unavailable")
            await self.sender(subscription, snapshot)

        self.assertEqual(await self.reports.run_due(sender, NOW), (1, 1))
        self.assertEqual((await self.store.get_subscription("bot", "a")).next_due, NOW + timedelta(minutes=5))
        self.assertEqual(await self.reports.run_due(self.sender, NOW + timedelta(minutes=5)), (1, 0))
        self.assertEqual([row[1] for row in self.sent], ["b", "a"])
        self.assertEqual(len(self.requests), 1)

    async def test_offline_bot_does_not_fetch_or_lose_pending_report(self):
        await self.reports.enable("bot", "a", NOW - timedelta(minutes=5))
        self.assertEqual(await self.reports.run_due(self.sender, NOW, bot_ids=set()), (0, 0))
        self.assertEqual(self.requests, [])
        self.assertEqual((await self.store.get_subscription("bot", "a")).next_due, NOW)
        self.assertEqual(await self.reports.run_due(self.sender, NOW, bot_ids={"bot"}), (1, 0))

    async def test_disable_during_other_group_send_cancels_queued_target(self):
        for group in ("a", "b"):
            await self.reports.enable("bot", group, NOW - timedelta(minutes=5))

        async def sender(subscription, snapshot):
            await self.sender(subscription, snapshot)
            if subscription.group_id == "a":
                await self.reports.disable("bot", "b")

        self.assertEqual(await self.reports.run_due(sender, NOW), (1, 0))
        self.assertEqual([row[1] for row in self.sent], ["a"])

    async def test_single_query_does_not_subscribe_or_reset_delivery(self):
        commands = importlib.import_module("nsy.plugins.exchange_rate.commands")
        await commands.execute_command(self.reports, "查询", "bot", "a", NOW)
        self.assertIsNone(await self.store.get_subscription("bot", "a"))
        await commands.execute_command(self.reports, "开启", "bot", "a", NOW)
        await commands.execute_command(self.reports, "查询", "bot", "a", NOW + timedelta(minutes=1))
        self.assertEqual((await self.store.get_subscription("bot", "a")).next_due, NOW + timedelta(minutes=5))
        self.assertIn("开启", await commands.execute_command(self.reports, "状态", "bot", "a", NOW))
        await commands.execute_command(self.reports, "关闭", "bot", "a", NOW)
        self.assertIn("关闭", await commands.execute_command(self.reports, "状态", "bot", "a", NOW))

    async def test_group_controls_reject_private_messages_and_extra_arguments(self):
        commands = importlib.import_module("nsy.plugins.exchange_rate.commands")
        for command, group in (("开启", None), ("关闭", None), ("状态", None), ("开启 extra", "a"), ("bad", "a")):
            with self.subTest(command=command), self.assertRaises(ValueError):
                await commands.execute_command(self.reports, command, "bot", group, NOW)

    async def test_cron_uses_shanghai_noon_and_recovery_uses_persisted_deadline(self):
        trigger = self.plugin.scheduler.get_job("exchange_rate:noon").trigger
        self.assertEqual(trigger.get_next_fire_time(None, NOW - timedelta(seconds=1)), NOW)
        await self.reports.enable("bot", "a", NOW)
        await self.plugin.schedule_next_report(self.reports, NOW)
        job = self.plugin.scheduler.get_job("exchange_rate:next")
        self.assertEqual(job.trigger.run_date, NOW + timedelta(minutes=5))
        await self.reports.disable("bot", "a")
        await self.plugin.schedule_next_report(self.reports, NOW)
        self.assertIsNone(self.plugin.scheduler.get_job("exchange_rate:next"))


class MemoryChartTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await ExchangeCacheTests.asyncSetUp(self)

    async def test_chart_is_valid_png_and_never_opens_or_creates_a_file(self):
        chart = importlib.import_module("nsy.plugins.exchange_rate.chart")
        snapshot = await self.service.get_snapshot(NOW)
        with patch("builtins.open", side_effect=AssertionError("图表不得落盘")), \
                patch("os.open", side_effect=AssertionError("图表不得创建文件")), \
                patch("tempfile.NamedTemporaryFile", side_effect=AssertionError("不得使用临时图表文件")):
            data = chart.render_chart(snapshot)
        self.assertIsInstance(data, bytes)
        self.assertLess(len(data), 300_000)
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.size, (1100, 680))
            image.load()

    async def test_empty_single_and_flat_windows_still_render_in_memory(self):
        chart = importlib.import_module("nsy.plugins.exchange_rate.chart")
        for observations in (
            (self.core.Rate(date(2026, 11, 20), 0.05),),
            (self.core.Rate(date(2026, 12, 3), 0.05),),
            (self.core.Rate(date(2026, 12, 2), 0.05), self.core.Rate(date(2026, 12, 3), 0.05)),
        ):
            snapshot = self.core.Snapshot("CFETS", observations, NOW, NOW)
            with Image.open(io.BytesIO(chart.render_chart(snapshot))) as image:
                image.load()
                self.assertEqual(image.size, (1100, 680))

    async def test_qq_delivery_uses_bytes_and_existing_active_message_limiter(self):
        delivery = importlib.import_module("nsy.plugins.exchange_rate.delivery")
        from nsy.qq_utils import ActiveMessageLimiter

        snapshot = await self.service.get_snapshot(NOW)
        messages = []

        class Bot:
            self_id = "rates-test"

            async def send_to_group(self, *, group_openid, message):
                self.assert_group = group_openid
                messages.append(message)

        with patch("nsy.qq_utils.active_message_limiter", ActiveMessageLimiter(0, 0)):
            await delivery.send_report(Bot(), "a", snapshot)
        self.assertEqual([message.type for message in messages], ["markdown", "file_image"])
        self.assertIn("5.2000", messages[0].data["markdown"].content)
        self.assertTrue(all(line.startswith("> ") for line in messages[0].data["markdown"].content.splitlines()))
        attachment = messages[1]
        self.assertIsInstance(attachment.data["content"], bytes)
        with Image.open(io.BytesIO(attachment.data["content"])) as image:
            image.verify()


class ExchangeReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await ExchangeCacheTests.asyncSetUp(self)
        self.reports = self.service_mod.ReportService(self.store, self.service)
        if self.plugin.scheduler.get_job("exchange_rate:next"):
            self.plugin.scheduler.remove_job("exchange_rate:next")
        self.addCleanup(self.clear_wakeup)

    def clear_wakeup(self):
        if self.plugin.scheduler.get_job("exchange_rate:next"):
            self.plugin.scheduler.remove_job("exchange_rate:next")

    async def test_offline_overdue_plan_does_not_hide_online_initial_deadline(self):
        await self.reports.enable("offline", "old", NOW - timedelta(minutes=10))
        await self.reports.enable("online", "new", NOW)
        await self.plugin.schedule_next_report(self.reports, NOW + timedelta(minutes=4, seconds=50))
        self.assertEqual(self.plugin.scheduler.get_job("exchange_rate:next").trigger.run_date,
                         NOW + timedelta(minutes=5))

    async def test_repeated_schedule_checks_do_not_postpone_an_existing_wakeup(self):
        await self.reports.enable("offline", "old", NOW - timedelta(minutes=10))
        await self.plugin.schedule_next_report(self.reports, NOW)
        original = self.plugin.scheduler.get_job("exchange_rate:next").trigger.run_date
        await self.plugin.schedule_next_report(self.reports, NOW + timedelta(seconds=30))
        self.assertEqual(self.plugin.scheduler.get_job("exchange_rate:next").trigger.run_date, original)

    async def test_deep_json_failure_returns_cache_and_uses_persisted_backoff(self):
        await self.service.get_snapshot(NOW)
        malformed_requests = []

        def handler(request):
            malformed_requests.append(request)
            return httpx.Response(200, content="[" * 20000 + "0" + "]" * 20000)

        self.provider.transport = httpx.MockTransport(handler)
        current = NOW + timedelta(days=1)
        snapshot = await self.service.get_snapshot(current)
        self.assertEqual(snapshot.latest.rate, 0.052)
        self.assertTrue(snapshot.refresh_failed)
        await self.service.get_snapshot(current + timedelta(minutes=1))
        self.assertEqual(len(malformed_requests), 1)

    async def test_successful_full_window_replaces_retracted_observations(self):
        await self.service.get_snapshot(NOW)
        self.response = OBSERVATIONS[:-1]
        snapshot = await self.service.get_snapshot(NOW + timedelta(days=1))
        self.assertEqual(snapshot.latest.date, date(2026, 12, 2))
        self.assertFalse(snapshot.refresh_failed)

    async def test_disable_while_waiting_for_image_slot_prevents_delivery(self):
        from nsy.qq_utils import image_transfer_slot
        from nsy.plugins.exchange_rate.delivery import send_report

        subscription, _ = await self.reports.enable("bot", "a", NOW - timedelta(minutes=5))
        snapshot = await self.service.get_snapshot(NOW)
        messages = []

        class Bot:
            self_id = "guard-test"

            async def send_to_group(self, **kwargs):
                messages.append(kwargs)

        async with image_transfer_slot():
            sending = asyncio.create_task(send_report(
                Bot(), "a", snapshot, guard=self.reports.delivery_guard(subscription),
            ))
            await asyncio.sleep(0)
            await asyncio.wait_for(self.reports.disable("bot", "a"), timeout=0.2)
        self.assertFalse(await sending)
        self.assertEqual(messages, [])


class QQMarkdownDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await ExchangeCacheTests.asyncSetUp(self)

    async def test_adapter_sends_markdown_separately_and_skips_it_on_image_retry(self):
        from types import SimpleNamespace
        from nonebot.adapters.qq import Bot as QQBot
        from nsy.plugins.exchange_rate.delivery import send_report
        from nsy.qq_utils import ActiveMessageLimiter

        snapshot = await self.service.get_snapshot(NOW)
        posts = []
        uploads = []

        class Bot:
            self_id = "atomic-test"
            _prepare_message = staticmethod(QQBot._prepare_message)
            _extract_send_message = staticmethod(QQBot._extract_send_message)
            _extract_qq_media = staticmethod(QQBot._extract_qq_media)
            fail_upload = True

            async def post_group_files(self, **kwargs):
                uploads.append(kwargs)
                if self.fail_upload:
                    raise RuntimeError("image upload failed")
                return SimpleNamespace(file_info="uploaded-image")

            async def post_group_messages(self, **kwargs):
                posts.append(kwargs)

            async def send_to_group(self, **kwargs):
                return await QQBot.send_to_group(self, **kwargs)

        bot = Bot()
        reports = self.service_mod.ReportService(self.store, self.service)
        subscription, _ = await reports.enable("bot", "a", NOW)

        async def deliver():
            return await send_report(
                bot, "a", snapshot,
                skip_text=await self.store.pending_snapshot(subscription) is not None,
                on_text_sent=lambda: self.store.record_text_sent(subscription, snapshot),
            )

        with patch("nsy.qq_utils.active_message_limiter", ActiveMessageLimiter(0, 0)):
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    await deliver()
            self.assertEqual(len(posts), 1, "图片失败重试不得重复已送达的 Markdown")
            self.assertEqual(posts[0]["msg_type"], 2)
            self.assertIn("5.2000", posts[0]["markdown"].content)
            self.assertIsNone(posts[0]["media"], "Markdown 中不能混入会被忽略的图片")
            bot.fail_upload = False
            await deliver()
        self.assertEqual([post["msg_type"] for post in posts], [2, 7])
        self.assertEqual(posts[1]["media"].file_info, "uploaded-image")
        self.assertIsInstance(uploads[0]["file_data"], bytes)

    async def test_manual_image_failure_provides_a_reply_instead_of_escaping_handler(self):
        from nonebot.adapters.qq import GroupMessageCreateEvent, Message
        from nonebot.exception import FinishedException

        event = GroupMessageCreateEvent.model_validate({
            "id": "query", "timestamp": "2026-12-03T04:00:00Z", "content": "汇率 查询",
            "group_id": "a", "group_openid": "a",
            "author": {"id": "member", "member_openid": "member", "bot": False, "member_role": "member"},
        })
        replies = []

        class Bot:
            self_id = "manual-test"

            async def send(self, event, message):
                raise RuntimeError("image upload failed")

        async def finish(message=None):
            if message is not None:
                replies.append(message)
            raise FinishedException

        await self.service.get_snapshot(NOW)
        reports = self.service_mod.ReportService(self.store, self.service)
        # HTTP 与 SQLite 继续使用真实实现，固定时间只用于选中已准备的缓存窗口。
        with patch.object(self.plugin, "reports", reports), \
                patch.object(self.service_mod, "shanghai_now", lambda current=None: self.core.shanghai_now(current or NOW)), \
                patch.object(self.plugin.exchange_cmd, "finish", finish):
            with self.assertRaises(FinishedException):
                await self.plugin.handle_exchange(Bot(), event, Message("查询"))
        self.assertEqual(len(replies), 1)
        self.assertIn("发送失败", replies[0].data["markdown"].content)


class ExchangePresentationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await ExchangeCacheTests.asyncSetUp(self)

    async def test_report_is_the_requested_five_lines_in_one_markdown_quote(self):
        snapshot = self.core.Snapshot("CFETS", (
            self.core.Rate(date(2026, 11, 27), 0.042013),
            self.core.Rate(date(2026, 12, 3), 0.041668),
        ), NOW, self.core.shanghai_now(NOW))
        self.assertEqual(snapshot.render(), "  \n".join([
            "> 💱 日元 / 人民币汇率",
            "> 100 JPY = 4.1668 CNY",
            "> 1 CNY = 23.9992 JPY",
            "> 数据日期：2026-12-03（来源：Frankfurter / CFETS）",
            "> 近 7 个自然日内可用记录变动：-0.82%（100 JPY 对应 CNY）",
        ]))

    async def test_chart_displays_jpy_per_cny_instead_of_cny_per_100_jpy(self):
        from PIL import ImageDraw
        from nsy.plugins.exchange_rate.chart import render_chart

        snapshot = await self.service.get_snapshot(NOW)
        labels = []
        original = ImageDraw.ImageDraw.text

        def record(draw, xy, text, *args, **kwargs):
            labels.append(text)
            return original(draw, xy, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", record):
            data = render_chart(snapshot)
        self.assertIn("JPY per 1 CNY", labels)
        self.assertIn("19.2308", labels)
        self.assertIn("-7.69%", labels)
        self.assertNotIn("5.2000", labels)
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.size, (1100, 680))

    async def test_scheduled_markdown_is_not_resent_when_chart_retry_survives_restart(self):
        from nsy.plugins.exchange_rate.delivery import send_report
        from nsy.qq_utils import ActiveMessageLimiter

        reports = self.service_mod.ReportService(self.store, self.service)
        await reports.enable("bot", "a", NOW - timedelta(minutes=5))
        sent = []

        class Bot:
            self_id = "bot"
            image_fails = True

            async def send_to_group(self, *, group_openid, message):
                if message.type == "file_image" and self.image_fails:
                    raise RuntimeError("QQ image upload failed")
                sent.append(message)

        bot = Bot()

        def sender_for(service):
            async def sender(subscription, snapshot):
                return await send_report(
                    bot, subscription.group_id, snapshot,
                    guard=service.delivery_guard(subscription),
                    skip_text=await service.store.pending_snapshot(subscription) is not None,
                    on_text_sent=lambda: service.store.record_text_sent(subscription, snapshot),
                )
            return sender

        with patch("nsy.qq_utils.active_message_limiter", ActiveMessageLimiter(0, 0)):
            self.assertEqual(await reports.run_due(sender_for(reports), NOW), (0, 1))
            self.assertEqual([segment.type for segment in sent], ["markdown"])
            # 新对象模拟重启；同一日报窗口只续发原正文所对应的图表。
            restarted_store = self.store_mod.ExchangeStore(self.path)
            restarted_rates = self.service_mod.RateService(restarted_store, self.provider)
            restarted = self.service_mod.ReportService(restarted_store, restarted_rates)
            bot.image_fails = False
            self.response = [{**OBSERVATIONS[-1], "date": "2026-12-04", "rate": 0.06}]
            snapshots = []
            actual_sender = sender_for(restarted)

            async def resumed_sender(subscription, snapshot):
                snapshots.append(snapshot)
                return await actual_sender(subscription, snapshot)

            self.assertEqual(await restarted.run_due(resumed_sender, NOW + timedelta(minutes=5)), (1, 0))
        self.assertEqual([segment.type for segment in sent], ["markdown", "file_image"])
        self.assertIn("5.2000", sent[0].data["markdown"].content)
        self.assertEqual(snapshots[0].latest.rate, 0.052)
        self.assertEqual(snapshots[0].now.date(), date(2026, 12, 3))
        self.assertEqual(len(self.requests), 1, "续发不得重新请求汇率接口")
        subscription = await restarted.store.get_subscription("bot", "a")
        self.assertIsNone(await restarted.store.pending_snapshot(subscription))

    async def test_quoted_markdown_preserves_all_five_visible_lines(self):
        import markdown

        snapshot = await self.service.get_snapshot(NOW)
        html = markdown.markdown(snapshot.render())
        self.assertIn("<blockquote>", html)
        self.assertEqual(html.count("<br />"), 4)

    async def test_old_database_upgrade_preserves_subscriptions_and_disable_clears_partial_report(self):
        import aiosqlite

        legacy_path = Path(self.tmp.name) / "legacy.sqlite3"
        async with aiosqlite.connect(legacy_path) as db:
            await db.execute("""
                CREATE TABLE exchange_subscription (
                    bot_id TEXT NOT NULL, group_id TEXT NOT NULL,
                    generation TEXT NOT NULL, next_due REAL NOT NULL,
                    PRIMARY KEY (bot_id, group_id)
                )
            """)
            await db.execute("INSERT INTO exchange_subscription VALUES (?, ?, ?, ?)",
                             ("bot", "a", "legacy-generation", NOW.timestamp()))
            await db.commit()
        upgraded = self.store_mod.ExchangeStore(legacy_path)
        subscription = await upgraded.get_subscription("bot", "a")
        self.assertEqual(subscription.generation, "legacy-generation")
        self.assertEqual(subscription.next_due, NOW)
        snapshot = await self.service.get_snapshot(NOW)
        await upgraded.record_text_sent(subscription, snapshot)
        self.assertEqual((await upgraded.pending_snapshot(subscription)).render(), snapshot.render())
        await upgraded.disable("bot", "a")
        self.assertIsNone(await upgraded.pending_snapshot(subscription))
        self.assertIsNone(await upgraded.get_subscription("bot", "a"))


class MarkdownRetryBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await ExchangeCacheTests.asyncSetUp(self)
        self.reports = self.service_mod.ReportService(self.store, self.service)
        from nsy.qq_utils import ActiveMessageLimiter
        limiter = patch("nsy.qq_utils.active_message_limiter", ActiveMessageLimiter(0, 0))
        limiter.start()
        self.addCleanup(limiter.stop)
        self.messages = []
        self.image_fails = True

    async def sender(self, subscription, snapshot):
        from nsy.plugins.exchange_rate.delivery import send_report
        owner = self

        class Bot:
            self_id = "bot"

            async def send_to_group(self, *, group_openid, message):
                if message.type == "file_image" and owner.image_fails:
                    raise RuntimeError("QQ image upload failed")
                owner.messages.append(message)

        return await send_report(
            Bot(), subscription.group_id, snapshot,
            guard=self.reports.delivery_guard(subscription),
            skip_text=await self.store.pending_snapshot(subscription) is not None,
            on_text_sent=lambda: self.store.record_text_sent(subscription, snapshot),
        )

    async def test_cached_warning_remains_inside_the_five_line_quote(self):
        from dataclasses import replace

        snapshot = replace(await self.service.get_snapshot(NOW), refresh_failed=True)
        lines = snapshot.render().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertIn("缓存", lines[3])
        self.assertTrue(all(line.startswith("> ") for line in lines))

    async def test_image_retry_before_noon_does_not_postpone_the_daily_report(self):
        await self.reports.enable("bot", "a", NOW - timedelta(minutes=6))
        self.assertEqual(await self.reports.run_due(self.sender, NOW - timedelta(minutes=1)), (0, 1))
        self.assertEqual((await self.store.get_subscription("bot", "a")).next_due, NOW)

    async def test_new_noon_replaces_failed_old_chart_without_blocking_the_new_daily_text(self):
        await self.reports.enable("bot", "a", NOW - timedelta(minutes=5))
        self.assertEqual(await self.reports.run_due(self.sender, NOW), (0, 1))
        self.response = [{**OBSERVATIONS[-1], "date": "2026-12-04", "rate": 0.06}]
        next_day = NOW + timedelta(days=1)
        self.assertEqual(await self.reports.run_due(self.sender, next_day), (0, 1))
        self.assertEqual([message.type for message in self.messages], ["markdown", "markdown"])
        self.assertIn("5.2000", self.messages[0].data["markdown"].content)
        self.assertIn("6.0000", self.messages[1].data["markdown"].content)
        self.assertIn("2026-12-04", self.messages[1].data["markdown"].content)
        self.image_fails = False
        self.assertEqual(await self.reports.run_due(self.sender, next_day + timedelta(minutes=5)), (1, 0))
        self.assertEqual([message.type for message in self.messages], ["markdown", "markdown", "file_image"])
        self.assertEqual((await self.store.get_subscription("bot", "a")).next_due, NOW + timedelta(days=2))
        self.assertEqual(len(self.requests), 2)
