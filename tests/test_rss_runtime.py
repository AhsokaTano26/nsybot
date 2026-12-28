"""运行配置、北京时间与翻译请求的真实边界测试。"""

import json
import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import AsyncMock, patch

import httpx
from openai import AsyncOpenAI

from rss_test_support import load_rss_plugin


@asynccontextmanager
async def rsshub_pool(respond, backups=("https://b.invalid", "https://c.invalid")):
    """保留真实请求、解析和冷却逻辑，只替换外部 HTTP 服务。"""
    from nsy.plugins.rssget import functions

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(
            functions.config, "rsshub_host", "https://a.invalid",
        ), patch.object(functions.config, "rsshub_host_back", list(backups)):
            yield functions.rss_get()


def empty_feed():
    return httpx.Response(200, text='<rss version="2.0"><channel><title>有效空窗口</title></channel></rss>')


class RSSRuntimeTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.TemporaryDirectory(prefix="nsybot-runtime-test-")
        cls.rss = load_rss_plugin(cls.root.name)

    @classmethod
    def tearDownClass(cls):
        cls.root.cleanup()

    async def asyncSetUp(self):
        from nsy.plugins.rssget import functions

        patcher = patch.object(functions.NetworkManager, "_rss_backoffs", {}, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_twitter_rotates_by_platform_or_route_without_counting_other_platforms(self):
        hosts = []

        def respond(request):
            hosts.append(request.url.host)
            return empty_feed()

        async with rsshub_pool(respond) as collector:
            for platform, route in [
                ("X", "/custom/"), ("bilibili", "/bilibili/user/"),
                ("Twitter", "/custom/"), ("custom", "/twitter/user/"),
                ("bilibili", "/bilibili/user/"), ("x", "/custom/"),
            ]:
                await collector._fetch_user_feed("same-account", route, platform)
        self.assertEqual(hosts, ["a.invalid", "a.invalid", "b.invalid", "c.invalid", "a.invalid", "a.invalid"])

    async def test_twitter_ignores_blank_and_duplicate_hosts_but_keeps_base_paths(self):
        urls = []

        def respond(request):
            urls.append(str(request.url))
            return empty_feed()

        backups = ["", " https://a.invalid/ ", "https://b.invalid/rss/", "https://b.invalid/rss"]
        async with rsshub_pool(respond, backups) as collector:
            for user in ("u1", "u2", "u3"):
                await collector._fetch_user_feed(user, "/twitter/user/", "twitter")
        self.assertEqual(urls, [
            "https://a.invalid/twitter/user/u1", "https://b.invalid/rss/twitter/user/u2",
            "https://a.invalid/twitter/user/u3",
        ])

    async def test_twitter_cooling_host_does_not_double_the_next_hosts_load(self):
        from nsy.plugins.rssget import functions

        hosts = []
        now = datetime(2026, 12, 28)

        def respond(request):
            hosts.append(request.url.host)
            if len(hosts) == 1:
                return httpx.Response(429, headers={"Retry-After": "3600"})
            return empty_feed()

        async with rsshub_pool(respond) as collector:
            with patch.object(functions, "utc_now", side_effect=lambda: now):
                for i in range(6):
                    await collector._fetch_user_feed(str(i), "/twitter/user/", "twitter")
                self.assertEqual(hosts, ["a.invalid"] + ["b.invalid", "c.invalid"] * 3)
                now += timedelta(hours=1)
                for i in range(3):
                    await collector._fetch_user_feed(str(i), "/twitter/user/", "twitter")
        self.assertEqual(hosts[-3:], ["a.invalid", "b.invalid", "c.invalid"])

    async def test_concurrent_twitter_queries_reserve_hosts_before_io_and_share_failover(self):
        first_started, release_first = asyncio.Event(), asyncio.Event()
        requests = []

        async def respond(request):
            requests.append((request.url.host, request.url.path))
            if len(requests) == 1:
                first_started.set()
                await release_first.wait()
                return httpx.Response(503, headers={"Retry-After": "120"})
            return empty_feed()

        async with rsshub_pool(respond) as collector:
            first = asyncio.create_task(collector._fetch_user_feed("first", "/twitter/user/", "twitter"))
            try:
                await asyncio.wait_for(first_started.wait(), 2)
                await asyncio.wait_for(collector._fetch_user_feed("second", "/twitter/user/", "twitter"), 2)
            finally:
                release_first.set()
                await first
        self.assertEqual(requests, [
            ("a.invalid", "/twitter/user/first"), ("b.invalid", "/twitter/user/second"),
            ("c.invalid", "/twitter/user/first"),
        ])

    async def test_twitter_rejected_source_fails_over_once_and_is_skipped_across_x_routes(self):
        from nsy.plugins.rssget import functions

        for status, message in ((401, "Unauthorized"), (403, "Forbidden"),
                                (502, "Invalid or expired token."), (429, "Too Many Requests"),
                                (400, "Could not authenticate you."), (500, "Request failed with status code 401"),
                                (200, "<html><body>Session expired</body></html>")):
            hosts = []

            def respond(request):
                hosts.append(request.url.host)
                if request.url.host == "a.invalid" and "/bilibili/" not in request.url.path:
                    return httpx.Response(status, text=message)
                return empty_feed()

            with self.subTest(status=status), patch.object(functions.NetworkManager, "_rss_backoffs", {}), patch.object(
                functions.asyncio, "sleep", AsyncMock(),
            ):
                async with rsshub_pool(respond) as collector:
                    for i in range(4):
                        await collector._fetch_user_feed(str(i), "/twitter/user/" if not i else "/custom/", "X")
                    await collector._fetch_user_feed("other", "/bilibili/user/", "bilibili")
                self.assertEqual(hosts, ["a.invalid", "b.invalid", "c.invalid", "b.invalid", "c.invalid", "a.invalid"])

    async def test_x_feed_content_is_not_treated_as_a_login_error(self):
        def respond(request):
            return httpx.Response(200, text='<rss version="2.0"><channel><title>Session expired</title>'
                                  '<item><title>401 Unauthorized</title></item></channel></rss>')

        async with rsshub_pool(respond, []) as collector:
            feed = await collector._fetch_user_feed("ok", "/twitter/user/", "X")
            self.assertEqual(len(feed["entries"]), 1)
            self.assertIsNone(collector.hubs.nodes[0].retry_at)

    async def test_private_twitter_target_does_not_quarantine_its_source(self):
        from nsy.plugins.rssget import functions

        queries = []

        def respond(request):
            queries.append((request.url.host, request.url.path))
            if request.url.path.endswith("/private"):
                return httpx.Response(403, text="This user's tweets are protected")
            return empty_feed()

        async with rsshub_pool(respond, ["https://b.invalid"]) as collector:
            with patch.object(functions.asyncio, "sleep", AsyncMock()), self.assertRaises(self.rss.FeedUnavailable) as exc:
                await collector._fetch_user_feed("private", "/twitter/user/", "Twitter")
            self.assertFalse(exc.exception.global_failure)
            await collector._fetch_user_feed("public", "/twitter/user/", "Twitter")
        self.assertEqual(queries[-1], ("a.invalid", "/twitter/user/public"))

    async def test_twitter_service_errors_trip_after_retry_budget_then_only_one_probe_can_run(self):
        from nsy.plugins.rssget import functions

        now = datetime(2026, 12, 28)
        probing, release = asyncio.Event(), asyncio.Event()
        hosts = []

        async def respond(request):
            hosts.append(request.url.host)
            if request.url.host == "a.invalid":
                if now.hour == 0:
                    return httpx.Response(503, text="unavailable")
                probing.set()
                await release.wait()
            return empty_feed()

        async with rsshub_pool(respond, ["https://b.invalid"]) as collector:
            with (
                patch.object(functions, "utc_now", side_effect=lambda: now),
                patch.object(functions.asyncio, "sleep", AsyncMock()),
            ):
                for i in range(5):
                    await collector._fetch_user_feed(str(i), "/twitter/user/", "twitter")
                self.assertEqual(hosts.count("a.invalid"), 12, "三次完整失败后应暂停，不能一直重试故障源")
                self.assertEqual(hosts.count("b.invalid"), 5)
                now += timedelta(hours=1)
                first = asyncio.create_task(collector._fetch_user_feed("probe", "/twitter/user/", "twitter"))
                try:
                    await asyncio.wait_for(probing.wait(), 2)
                    for i in range(3):
                        await asyncio.wait_for(collector._fetch_user_feed(str(i), "/twitter/user/", "twitter"), 2)
                    self.assertEqual(hosts[-4:], ["a.invalid"] + ["b.invalid"] * 3)
                finally:
                    release.set()
                    await first
                for i in range(4):
                    await collector._fetch_user_feed(str(i), "/twitter/user/", "twitter")
                self.assertEqual(hosts[-4:].count("a.invalid"), 2)

    async def test_x_retry_stops_if_another_query_isolates_the_same_hub(self):
        from nsy.plugins.rssget import functions

        attempts = []

        def respond(request):
            attempts.append((request.url.host, request.url.path))
            if request.url.host == "b.invalid":
                return empty_feed()
            return httpx.Response(401 if request.url.path.endswith("/deny") else 503)

        async with rsshub_pool(respond, ["https://b.invalid"]) as collector:
            async def while_retrying(delay):
                if len(attempts) == 1:
                    await collector._fetch_user_feed("next", "/twitter/user/", "X")
                    await collector._fetch_user_feed("deny", "/other/", "X")

            with patch.object(functions.asyncio, "sleep", while_retrying):
                await collector._fetch_user_feed("slow", "/twitter/user/", "X")
        self.assertEqual(attempts, [
            ("a.invalid", "/twitter/user/slow"), ("b.invalid", "/twitter/user/next"),
            ("a.invalid", "/other/deny"), ("b.invalid", "/other/deny"), ("b.invalid", "/twitter/user/slow"),
        ])

    async def test_x_cancelled_probe_releases_the_only_slot(self):
        from nsy.plugins.rssget import functions

        now = datetime(2026, 12, 28)
        started = asyncio.Event()

        async def respond(request):
            if request.url.path.endswith("/fail"):
                return httpx.Response(401)
            if request.url.path.endswith("/probe"):
                started.set()
                await asyncio.Event().wait()
            return empty_feed()

        async with rsshub_pool(respond, []) as collector:
            with patch.object(functions, "utc_now", side_effect=lambda: now):
                with self.assertRaises(self.rss.FeedUnavailable):
                    await collector._fetch_user_feed("fail", "/twitter/user/", "X")
                now += timedelta(hours=1)
                probe = asyncio.create_task(collector._fetch_user_feed("probe", "/twitter/user/", "X"))
                await asyncio.wait_for(started.wait(), 2)
                probe.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await probe
                result = await collector._fetch_user_feed("retry", "/twitter/user/", "X")
                self.assertTrue(result.get("version"))
                self.assertEqual(collector.hubs.nodes[0].active, 0)

    async def test_late_success_cannot_revive_a_newly_rejected_twitter_source(self):
        from nsy.plugins.rssget import functions

        started, release = asyncio.Event(), asyncio.Event()
        hosts = []

        async def respond(request):
            hosts.append(request.url.host)
            if request.url.path.endswith("/slow"):
                started.set()
                await release.wait()
            elif request.url.host == "a.invalid":
                return httpx.Response(401)
            return empty_feed()

        async with rsshub_pool(respond, ["https://b.invalid"]) as collector:
            with patch.object(functions.asyncio, "sleep", AsyncMock()):
                slow = asyncio.create_task(collector._fetch_user_feed("slow", "/twitter/user/", "X"))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    await collector._fetch_user_feed("normal", "/twitter/user/", "X")
                    await collector._fetch_user_feed("rejected", "/twitter/user/", "X")
                finally:
                    release.set()
                    await slow
                for i in range(3):
                    await collector._fetch_user_feed(str(i), "/twitter/user/", "X")
        self.assertEqual(hosts.count("a.invalid"), 2)

    async def test_primary_retries_three_times_before_trying_backup(self):
        from nsy.plugins.rssget import functions

        timeline, elapsed = [], 0
        valid = '<rss version="2.0"><channel><title>有效空窗口</title></channel></rss>'

        async def wait(delay):
            nonlocal elapsed
            elapsed += delay

        def respond(request):
            timeline.append((request.url.host, elapsed))
            return httpx.Response(503, text="unavailable") if request.url.host == "primary.invalid" else httpx.Response(200, text=valid)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(
                functions.config, "rsshub_host", "https://primary.invalid",
            ), patch.object(functions.config, "rsshub_host_back", ["https://backup.invalid"]), patch.object(
                functions.asyncio, "sleep", wait,
            ):
                data = await functions.rss_get()._fetch_user_feed("account", "/twitter/user/", "Twitter")
        self.assertTrue(data.get("version"))
        self.assertEqual(timeline, [("primary.invalid", 0), ("primary.invalid", 2),
            ("primary.invalid", 6), ("primary.invalid", 14), ("backup.invalid", 14)])

    async def test_primary_transient_failure_recovers_without_backup(self):
        from nsy.plugins.rssget import functions

        hosts, waits = [], []

        async def wait(delay):
            waits.append(delay)

        def respond(request):
            hosts.append(request.url.host)
            return httpx.Response(503) if len(hosts) == 1 else httpx.Response(200,
                text='<rss version="2.0"><channel><title>恢复</title></channel></rss>')

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(
                functions.config, "rsshub_host", "https://primary.invalid",
            ), patch.object(functions.config, "rsshub_host_back", ["https://backup.invalid"]), patch.object(
                functions.asyncio, "sleep", wait,
            ):
                await functions.rss_get()._fetch_user_feed("account", "/twitter/user/", "Twitter")
        self.assertEqual(hosts, ["primary.invalid", "primary.invalid"])
        self.assertEqual(waits, [2])

    async def test_network_error_and_invalid_feed_are_retried(self):
        from nsy.plugins.rssget import functions

        requests, waits = [], []

        async def wait(delay):
            waits.append(delay)

        def respond(request):
            requests.append(request)
            if len(requests) == 1:
                raise httpx.ConnectError("temporary", request=request)
            return httpx.Response(200, text="not an RSS feed" if len(requests) == 2 else
                '<rss version="2.0"><channel><title>恢复</title></channel></rss>')

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(functions.asyncio, "sleep", wait):
                data = await functions.fetch_feed("https://primary.invalid/twitter/user/account")
        self.assertTrue(data.get("version"))
        self.assertEqual(len(requests), 3)
        self.assertEqual(waits, [2, 4])

    async def test_long_retry_after_cools_primary_without_delaying_backup(self):
        from nsy.plugins.rssget import functions

        hosts, waits = [], []

        async def wait(delay):
            waits.append(delay)

        def respond(request):
            hosts.append(request.url.host)
            return httpx.Response(429, headers={"Retry-After": "3600"}) if request.url.host == "primary.invalid" else httpx.Response(200,
                text='<rss version="2.0"><channel><title>备用正常</title></channel></rss>')

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(
                functions.config, "rsshub_host", "https://primary.invalid",
            ), patch.object(functions.config, "rsshub_host_back", ["https://backup.invalid"]), patch.object(
                functions.asyncio, "sleep", wait,
            ):
                collector = functions.rss_get()
                await collector._fetch_user_feed("account", "/twitter/user/", "Twitter")
                await collector._fetch_user_feed("other", "/twitter/user/", "Twitter")
        self.assertEqual(hosts, ["primary.invalid", "backup.invalid", "backup.invalid"])
        self.assertEqual(waits, [])

    async def test_twitter_rate_limit_does_not_cool_other_platform_on_same_rsshub(self):
        from nsy.plugins.rssget import functions

        paths = []

        def respond(request):
            paths.append(request.url.path)
            if "/twitter/" in request.url.path:
                return httpx.Response(503, text="Twitter API rate limit exceeded", headers={"Retry-After": "3600"})
            return httpx.Response(200, text='<rss version="2.0"><channel><title>B站正常</title></channel></rss>')

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(functions.NetworkManager, "get_client", return_value=client):
                await functions.fetch_feed("https://shared.invalid/rsshub/twitter/user/account")
                await functions.fetch_feed("https://shared.invalid/rsshub/twitter/user/other")
                bili = await functions.fetch_feed("https://shared.invalid/rsshub/bilibili/user/account")
        self.assertEqual(paths, ["/rsshub/twitter/user/account", "/rsshub/bilibili/user/account"])
        self.assertTrue(bili.get("version"))

    async def test_query_routes_on_same_host_keep_x_and_other_platform_cooldowns_separate(self):
        from nsy.plugins.rssget import functions

        for first, second in (("X", "news"), ("news", "X")):
            with self.subTest(first=first), patch.object(functions.NetworkManager, "_rss_backoffs", {}):
                visits = []

                def respond(request):
                    visits.append((request.url.host, request.url.path))
                    if request.url.host == "a.invalid" and request.url.path == f"/{first}":
                        return httpx.Response(503, headers={"Retry-After": "3600"})
                    return empty_feed()

                async with rsshub_pool(respond, ["https://b.invalid"]) as collector:
                    await collector._fetch_user_feed("one", f"/{first}?uid=", first)
                    await collector._fetch_user_feed("two", f"/{second}?uid=", second)
                self.assertEqual(visits, [
                    ("a.invalid", f"/{first}"), ("b.invalid", f"/{first}"), ("a.invalid", f"/{second}"),
                ])

    async def test_explicit_429_honors_retry_after_even_with_mixed_error_text(self):
        hosts = []

        def respond(request):
            hosts.append(request.url.host)
            if request.url.host == "a.invalid":
                return httpx.Response(429, text="Too many requests. User not found.",
                                      headers={"Retry-After": "3600"})
            return empty_feed()

        async with rsshub_pool(respond, ["https://b.invalid"]) as collector:
            await collector._fetch_user_feed("first", "/twitter/user/", "X")
            await collector._fetch_user_feed("second", "/custom/", "X")
        self.assertEqual(hosts, ["a.invalid", "b.invalid", "b.invalid"])

    async def test_retry_respects_cooldown_learned_while_waiting(self):
        from nsy.plugins.rssget import functions

        paths = []

        def respond(request):
            paths.append(request.url.path)
            if request.url.path.endswith("other"):
                return httpx.Response(429, headers={"Retry-After": "3600"})
            return httpx.Response(503)

        async def concurrent_rate_limit(delay):
            await functions.fetch_feed("https://shared.invalid/twitter/user/other")

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(
                functions.asyncio, "sleep", concurrent_rate_limit,
            ):
                result = await functions.fetch_feed("https://shared.invalid/twitter/user/account")
        self.assertEqual(paths, ["/twitter/user/account", "/twitter/user/other"])
        self.assertTrue(result["rate_limited"])

    async def test_concurrent_shorter_response_does_not_shorten_existing_cooldown(self):
        from nsy.plugins.rssget import functions

        clock = datetime(2026, 11, 19, 0, 0)
        both_started, release_shorter = asyncio.Event(), asyncio.Event()
        paths = []

        async def respond(request):
            paths.append(request.url.path)
            if request.url.path.endswith("long"):
                await both_started.wait()
                return httpx.Response(429, headers={"Retry-After": "3600"})
            both_started.set()
            await release_shorter.wait()
            return httpx.Response(429, headers={"Retry-After": "600"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(
                functions, "utc_now", return_value=clock,
            ):
                long = asyncio.create_task(functions.fetch_feed("https://shared.invalid/twitter/user/long"))
                short = asyncio.create_task(functions.fetch_feed("https://shared.invalid/twitter/user/short"))
                try:
                    await asyncio.wait_for(long, 2)
                finally:
                    release_shorter.set()
                    await asyncio.gather(short)
            with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(
                functions, "utc_now", return_value=clock + timedelta(minutes=15),
            ):
                result = await functions.fetch_feed("https://shared.invalid/twitter/user/next")
        self.assertEqual(len(paths), 2, "较短的迟到响应不能让实例提前恢复请求")
        self.assertEqual(short.result()["retry_after"], 3600, "汇总状态也必须收到保留的最长冷却")
        self.assertEqual(result["retry_after"], 2700)

    async def test_deepseek_uses_configured_model_and_closes_http_client(self):
        from nsy.plugins.rssget import translation
        from nsy.plugins.rssget.config import Config

        requests = []

        async def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 0,
                "model": "configured-model", "choices": [{
                    "index": 0, "message": {"role": "assistant", "content": "测试译文"},
                    "finish_reason": "stop",
                }],
            })

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(client.aclose)

        def create_client(**kwargs):
            return AsyncOpenAI(http_client=client, **kwargs)

        with patch.object(translation, "get_config", return_value=Config(api_key="test-key", model_name="configured-model")), patch.object(
            translation, "AsyncOpenAI", create_client,
        ):
            result = await translation.DeepSeek().main("original text")
        self.assertEqual(result, "测试译文")
        self.assertEqual(requests[0]["model"], "configured-model")
        self.assertTrue(client.is_closed)

    async def test_rest_window_is_shanghai_time_even_with_utc_input(self):
        for hour, minute, expected in ((18, 0, True), (23, 30, True), (0, 1, False), (12, 0, False)):
            with self.subTest(hour=hour):
                now = datetime(2026, 10, 13, hour, minute, tzinfo=timezone.utc)
                self.assertEqual(self.rss.is_current_time_in_period("02:00", "08:00", now), expected)

    async def test_rss_http_rate_limit_keeps_retry_after_and_wrapped_upstream_reason(self):
        from nsy.plugins.rssget import functions

        for status, body in ((429, "Too Many Requests"), (503, "Twitter API rate limit exceeded")):
            with self.subTest(status=status):
                async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
                    httpx.Response(status, text=body, headers={"Retry-After": "3600"})
                )) as client:
                    with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(
                        functions.NetworkManager, "_rss_backoffs", {},
                    ):
                        result = await functions.fetch_feed("https://rss.invalid/twitter/user/account")
                self.assertTrue(result.get("rate_limited"))
                self.assertEqual(result.get("retry_after"), 3600)
                self.assertEqual(result.get("status_code"), status)

    async def test_refresh_interval_rejects_zero_and_negative_values(self):
        from nsy.plugins.rssget.config import Config

        for value in (0, -1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Config(refresh_time=value)
            with self.subTest(push_interval=value), self.assertRaises(ValueError):
                Config(rss_push_interval=value)
            with self.subTest(twitter_cooldown=value), self.assertRaises(ValueError):
                Config(rss_twitter_cooldown=value)
            with self.subTest(twitter_threshold=value), self.assertRaises(ValueError):
                Config(rss_twitter_failure_threshold=value)
            with self.subTest(hub_threshold=value), self.assertRaises(ValueError):
                Config(rss_twitter_hub_failure_threshold=value)
            for field in ("rss_ingest_retry_interval", "rss_ingest_retry_batch", "rss_fetch_retry_base"):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    Config(**{field: value})
        with self.assertRaises(ValueError):
            Config(rss_twitter_hub_failure_threshold=21)

    async def test_retry_after_http_date_and_invalid_header(self):
        from nsy.plugins.rssget import functions

        later = datetime.now(timezone.utc) + timedelta(minutes=30)
        for header, expected_min in ((format_datetime(later, usegmt=True), 1790), ("bad header", 0)):
            with self.subTest(header=header):
                async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
                    httpx.Response(429, headers={"Retry-After": header})
                )) as client:
                    with patch.object(functions.NetworkManager, "get_client", return_value=client), patch.object(
                        functions.NetworkManager, "_rss_backoffs", {},
                    ), patch.object(functions.asyncio, "sleep", AsyncMock()):
                        result = await functions.fetch_feed("https://rss.invalid/twitter/user/account")
                self.assertGreaterEqual(result["retry_after"], expected_min)
                self.assertLessEqual(result["retry_after"], 1800)


if __name__ == "__main__":
    unittest.main()
