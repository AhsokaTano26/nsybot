"""用真实插件、临时 SQLite 和内存 QQ 消息验证两条 RSS 发送路径。"""
import asyncio
from contextlib import nullcontext
from io import BytesIO
from unittest.mock import AsyncMock, patch

import feedparser
import httpx
from nonebot.adapters.qq import Bot, GroupMessageCreateEvent, Message
from nonebot.adapters.qq.exception import ActionFailed
from nonebot.drivers import Response
from PIL import Image

from nsy import rss_card as card
from test_rss_delivery import RSSDeliveryCase, RSS_FEED


class RSSCardDeliveryTests(RSSDeliveryCase):
    async def enable_translation(self):
        async with self.sessions.begin() as session:
            (await session.get(self.models.Plantform, "test")).need_trans = "1"

    def assert_article(self, messages, images=(), pages=1, *, link=False):
        self.assertEqual([m.type for m in messages],
                         ["file_image"] * pages + (["markdown"] if link else []) + ["file_image"] * len(images))
        for page in messages[:pages]:
            with Image.open(BytesIO(page.data["content"])) as image:
                self.assertEqual(image.format, "PNG")
                self.assertLessEqual(image.height, card.MAX_HEIGHT)
        if link:
            self.assertEqual(messages[pages].data["markdown"].content, "[查看原文](https://example.com/post-1)")
        self.assertEqual([m.data["content"] for m in messages[pages + int(link):]], list(images))

    def require_fonts(self):
        try:
            card.fonts()
        except card.CardUnavailable as exc:
            self.skipTest(str(exc))

    @staticmethod
    def manual_event(group="group-a"):
        return GroupMessageCreateEvent.model_validate({
            "id": "message", "timestamp": "2026-10-25T12:00:00+00:00",
            "content": "rss account", "group_id": group, "group_openid": group,
            "author": {"id": "member", "member_openid": "member", "bot": False, "member_role": "member"},
        })

    async def manual_rss(self, group="group-a"):
        event = self.manual_event(group)
        replies = []

        async def reply(message):
            self.assertEqual(self.engine.pool.checkedout(), 0)
            replies.append(message)

        with patch.object(self.rss.rss_cmd, "send", reply), patch.object(
            self.rss, "download_image", AsyncMock(return_value=(b"manual_photo", "original.jpg")),
        ):
            await self.rss.handle_rss_cmd(event, Message("account"))
        return replies

    async def test_original_link_defaults_off_and_toggles_for_cached_queries_in_one_group(self):
        self.require_fonts()
        await self.seed(("group-a", "group-b"), push_limit=None)
        self.feed.entries[0]["summary"] += "".join(
            f'<img src="https://example.com/{n}.jpg">' for n in range(4)
        )
        self.assertIn("查看原文：关", await self.configure_group(""))
        self.assert_article(await self.manual_rss(), [b"manual_photo"] * 4)
        self.assertFalse(self.bot.sent, "一页正文和四张配图应全部在被动回复额度内")
        self.assertIn("查看原文：开", await self.configure_group("查看原文 开"))
        self.assertIn("查看原文：开", await self.configure_group("正文 仅原文"))
        self.assertIn("开关请填写", await self.configure_group("查看原文 随便"))
        self.assert_article(await self.manual_rss("group-b"), [b"manual_photo"] * 4)
        self.assertFalse(self.bot.sent)
        self.assert_article(await self.manual_rss(), [b"manual_photo"] * 3, link=True)
        self.assertEqual([(g, m.data["content"]) for g, m in self.bot.sent], [("group-a", b"manual_photo")])
        self.bot.sent.clear()
        self.assertIn("查看原文：关", await self.configure_group("查看原文 关"))
        self.assertIn("正文：**仅原文**", await self.configure_group(""))
        self.assert_article(await self.manual_rss(), [b"manual_photo"] * 4)
        self.assertFalse(self.bot.sent)

    async def test_original_link_is_opt_in_for_both_text_fallback_paths(self):
        await self.seed(("group-a", "group-b"))
        await self.configure_group("查看原文 开", "group-b")
        with patch.object(card, "layout_body", side_effect=card.CardUnavailable("missing font")):
            await self.run_scheduled()
            for group, link in (("group-a", False), ("group-b", True)):
                automatic = [m for g, m in self.bot.sent if g == group]
                for messages in (automatic, await self.manual_rss(group)):
                    self.assertEqual([m.type for m in messages], ["markdown"])
                    text = messages[0].data["markdown"].content
                    self.assertIn("第一篇正文", text)
                    self.assertEqual("查看原文" in text, link)
                    self.assertEqual("https://example.com/post-1" in text, link)
            await self.configure_group("查看原文 开", "group-a")
            await self.run_scheduled()
            self.assertEqual(len(self.bot.sent), 2, "变更链接偏好不重发已经送达的文章")

    async def test_four_images_switch_to_active_on_sixth_send_using_same_qq_bot(self):
        self.require_fonts()
        await self.seed()
        await self.configure_group("查看原文 开")
        self.feed.entries[0]["summary"] += "".join(
            f'<img src="https://example.com/{n}.jpg">' for n in (1, 1, 2, 3, 4)
        )
        calls = []

        class CommandBot:
            self_id = "receiving-bot"
            send = Bot.send  # 使用真实适配器生成被动回复的 msg_id 和 msg_seq。

            async def send_to_group(self, **kwargs):
                calls.append(kwargs)

        photos = [bytes([n]) for n in (1, 2, 3, 4)]
        for query in ("first", "cached"):
            with self.subTest(query=query):
                calls.clear()
                event = self.manual_event()
                with self.rss.rss_cmd().ensure_context(CommandBot(), event), patch.object(
                    self.rss, "download_image", AsyncMock(side_effect=[(p, "photo.jpg") for p in photos]),
                ):
                    await self.rss.handle_rss_cmd(event, Message("account"))
                self.assert_article([call["message"] for call in calls], photos, link=True)
                self.assertEqual([call["group_openid"] for call in calls], ["group-a"] * 6)
                self.assertEqual([call.get("msg_id") for call in calls], [event.id] * 5 + [None])
                self.assertEqual([call.get("msg_seq") for call in calls], [1, 2, 3, 4, 5, None])
                self.assertNotIn("msg_id", calls[-1])
                self.assertFalse(self.bot.sent, "续发必须使用收到命令的机器人")

    async def test_manual_refused_active_message_stops_without_retry_or_extra_reply(self):
        self.require_fonts()
        await self.seed()
        self.feed.entries[0]["summary"] += "".join(
            f'<img src="https://example.com/{n}.jpg">' for n in range(6)
        )
        for body in (b'{"err_code":40034105}', b'{"code":40034146}'):
            with self.subTest(body=body), patch.object(
                self.bot, "send_to_group", AsyncMock(side_effect=ActionFailed(Response(400, content=body))),
            ) as active:
                replies = await self.manual_rss()
                self.assertEqual(len(replies), 5)
                active.assert_awaited_once()
                self.assertEqual(active.await_args.kwargs["group_openid"], "group-a")

    async def test_manual_markdown_fallback_obeys_same_limit_and_preserves_every_character(self):
        from test_rss_messages import article_sections

        text = "原文不可见"
        translation = "译文。\n" * 4600
        replies = []

        async def reply(message):
            replies.append(message)

        with patch.object(self.rss.rss_cmd, "send", reply), patch.object(
            card, "layout_body", side_effect=card.CardUnavailable("missing font"),
        ):
            await self.rss._send_rss_article(
                "group-a", {"text": text, "link": "https://example.org", "show_original_link": True}, translation,
            )
        self.assertEqual(len(replies), 5)
        self.assertGreater(len(self.bot.sent), 0)
        self.assertTrue(all(group == "group-a" for group, _ in self.bot.sent))
        delivered = replies + [message for _, message in self.bot.sent]
        self.assertTrue(all(m.type == "markdown" for m in delivered))
        self.assertEqual(sum("[查看原文]" in m.data["markdown"].content for m in delivered), 1)
        sections = article_sections([m.data["markdown"].content for m in delivered])
        self.assertEqual(sections, {"original": "", "translation": translation})

    async def test_blocked_scheduled_link_or_photo_does_not_replay_the_body(self):
        self.require_fonts()
        await self.seed()
        await self.configure_group("查看原文 开")
        self.feed.entries[0]["summary"] += "".join(
            f'<img src="https://example.com/{n}.jpg">' for n in (1, 2)
        )
        calls = []
        successful_send = self.bot.send_to_group

        async def send(**kwargs):
            calls.append(kwargs["message"].type)
            if len(calls) == 2:
                raise ActionFailed(Response(400, content=b'{"err_code":40034146}'))
            return await successful_send(**kwargs)

        with patch.object(self.bot, "send_to_group", send):
            await self.run_scheduled()
            await self.run_scheduled()
        self.assertEqual(calls, ["file_image", "markdown"])
        self.assertEqual(len(await self.details()), 1)
        calls.clear()
        with patch.object(self.bot, "send_to_group", send):
            await self.functions.rss_get.handle_markdown_send(
                "group-a", {"text": "另一篇无链接的文章", "images": ["photo1", "photo2"]},
            )
        self.assertEqual(calls, ["file_image", "file_image"])

    async def test_manual_failed_photo_does_not_leak_url_or_interrupt_remaining_photos(self):
        self.require_fonts()
        content = dict(text="正文", link="https://example.com/post-1", show_original_link=True,
                       images=["first", "second"])
        for failed_warning in (False, True):
            replies = []

            async def reply(message):
                if failed_warning and len(replies) == 2 and message.type == "markdown":
                    raise RuntimeError("warning rejected")
                replies.append(message)

            with self.subTest(failed_warning=failed_warning), patch.object(
                self.rss, "download_image", AsyncMock(side_effect=[
                    httpx.HTTPError("https://example.com/?secret=not-for-the-group"), (b"second", "photo.jpg"),
                ]),
            ), patch.object(self.rss.rss_cmd, "send", reply):
                await self.rss._send_rss_article("group-a", content, None)
                self.assertEqual(replies[-1].data["content"], b"second")
                self.assertEqual(len(replies), 3 if failed_warning else 4)
                if not failed_warning:
                    self.assertNotIn("secret", replies[2].data["markdown"].content)

    async def test_group_command_persists_modes_and_keeps_legacy_switch(self):
        self.assertIn("仅译文", await self.configure_group(""))
        for text, mode in [
            ("正文 仅原文", card.ORIGINAL), ("正文 仅译文", card.TRANSLATED),
            ("正文 原文加译文", card.BOTH), ("翻译 关", card.ORIGINAL), ("翻译 开", card.BOTH),
            ("正文 仅译文", card.TRANSLATED),
        ]:
            response = await self.configure_group(text)
            self.assertIn("正文：**" + mode + "**", response)
            async with self.sessions() as session:
                group = await session.get(self.models.Groupconfig, "group-a")
                self.assertEqual(self.functions._parse_group_config(group)["article_mode"], mode)
                self.assertEqual(group.if_need_translate, mode != card.ORIGINAL)
        self.assertIn("仅原文", await self.configure_group("正文 随便", "group-b"))
        async with self.sessions() as session:
            self.assertIsNone(await session.get(self.models.Groupconfig, "group-b"))

    async def test_scheduled_default_original_and_bilingual_share_translation_but_not_output(self):
        self.require_fonts()
        await self.seed(("default", "original", "both"), push_limit=None)
        await self.enable_translation()
        await self.configure_group("正文 仅原文", "original")
        await self.configure_group("正文 原文加译文", "both")
        await self.configure_group("查看原文 开", "both")
        self.feed.entries[0]["summary"] += '<img src="https://example.com/1.jpg">' * 2 + '<img src="https://example.com/2.jpg">'
        from nsy.plugins.rssget.format_json import PLATFORMS
        translate = AsyncMock(return_value="翻译结果")
        with patch.object(PLATFORMS[0], "main", translate):
            await self.run_scheduled()
            await self.run_scheduled()
        translate.assert_awaited_once()
        self.assertEqual(len(await self.details()), 3)
        for group, mode in [("default", card.TRANSLATED), ("original", card.ORIGINAL), ("both", card.BOTH)]:
            messages = [message for g, message in self.bot.sent if g == group]
            self.assert_article(messages, (b"image", b"image"), link=group == "both")
            pages = card.layout_body(card.select_body("第一篇正文", "翻译结果", mode))
            expected = card.render_page(dict(username="测试", account="account", platform="test",
                                             time="2026-10-13 20:00"), pages, 0)
            self.assertEqual(messages[0].data["content"], expected, group)

    async def test_manual_group_settings_apply_immediately_and_cached_translation_is_not_leaked(self):
        self.require_fonts()
        await self.seed(push_limit=None)
        await self.enable_translation()
        self.feed.entries[0]["summary"] += '<img src="https://example.com/1.jpg">'
        translate = AsyncMock(return_value="中文内容\nC++ 与 1+2")
        from nsy.plugins.rssget.format_json import PLATFORMS
        with patch.object(PLATFORMS[0], "main", translate):
            for mode in [card.TRANSLATED, card.ORIGINAL, card.BOTH]:
                if mode != card.TRANSLATED:
                    await self.configure_group("正文 " + mode)
                replies = await self.manual_rss()
                self.assert_article(replies, (b"manual_photo",))
                pages = card.layout_body(card.select_body("第一篇正文", "中文内容\nC++ 与 1+2", mode))
                expected = card.render_page(dict(username="测试", account="account", platform="test",
                                                 time="2026-10-13 20:00"), pages, 0)
                self.assertTrue(replies[0].data["content"] == expected, mode)
        translate.assert_awaited_once()
        self.assertFalse(await self.details())

    async def test_manual_and_automatic_respect_configured_translation_service(self):
        from nsy.plugins.rssget import format_json, translation

        await self.seed()
        await self.enable_translation()
        configured = AsyncMock(return_value="配置的译文")
        other = AsyncMock(return_value="不应使用的译文")
        with (
            patch.object(format_json, "TRANS_PLATFORM", 3),
            patch.object(format_json.PLATFORMS[3], "main", configured),
            patch.object(translation.DeepSeek, "main", other),
        ):
            await self.manual_rss()
            self.feed = feedparser.parse(RSS_FEED.replace("post-1", "post-2").replace("第一篇正文", "第二篇正文"))
            await self.run_scheduled()
        self.assertEqual([call.args[0] for call in configured.await_args_list], ["第一篇正文", "第二篇正文"])
        other.assert_not_awaited()

    async def test_repair_keeps_translation_only_for_matching_original_text(self):
        from nsy.plugins.rssget.update_text import write_content, get_text

        article = dict(id="cache-id", text="初版", username="示例", images=[])
        await write_content(dict(article, trans_text="初版译文"))
        await write_content(dict(article, images=["new.jpg"]))
        self.assertEqual((await get_text("cache-id"))["trans_text"], "初版译文")
        await write_content(dict(article, text="修订版"))
        self.assertIsNone((await get_text("cache-id"))["trans_text"])

    async def test_late_translation_never_overwrites_newer_cached_post_and_photos(self):
        from nsy.plugins.rssget import translation
        from sqlalchemy import select

        await self.seed()
        await self.enable_translation()

        async def delayed(_):
            async with self.sessions.begin() as db:
                record = await db.scalar(select(self.models.Content))
                record.text = "新版本"
                record.link = "https://example.org/updated"
                record.trans_text = "新译文"
                record.images = "['new.jpg']"
                record.image_num = "1"
            return "旧译文"

        with patch.object(translation.DeepSeek, "main", AsyncMock(side_effect=delayed)):
            await self.manual_rss()
        async with self.sessions() as db:
            row = await db.scalar(select(self.models.Content))
            self.assertEqual((row.text, row.trans_text, row.link, row.images),
                             ("新版本", "新译文", "https://example.org/updated", "['new.jpg']"))

    async def test_incomplete_translation_is_never_published_as_complete(self):
        from types import SimpleNamespace
        from nsy.plugins.rssget import translation
        from nsy.plugins.rssget.format_json import Format

        incomplete = SimpleNamespace(finish_reason="length", message=SimpleNamespace(content="被截断"))
        client = AsyncMock()
        client.__aenter__.return_value.chat.completions.create.return_value = SimpleNamespace(choices=[incomplete])
        with patch.object(translation, "AsyncOpenAI", return_value=client):
            self.assertIsNone(await Format.translate_text("完整的长文", translation.DeepSeek()))

    async def test_translation_preserves_all_returned_paragraphs(self):
        from nsy.plugins.rssget import translation

        chunks = [{"dst": "第一段"}, {"dst": "第二段"}]
        client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"result": {"trans_result": chunks}})))
        with (
            patch.object(translation.BaiDu, "get_access_token", AsyncMock(return_value="fixture")),
            patch.object(translation.httpx, "AsyncClient", return_value=client),
        ):
            self.assertEqual(await translation.BaiDu().main("one\ntwo"), "第一段\n第二段")

    async def test_original_only_skips_translation_on_both_paths(self):
        await self.seed()
        await self.enable_translation()
        await self.configure_group("正文 仅原文")
        from nsy.plugins.rssget.format_json import PLATFORMS
        with patch.object(PLATFORMS[0], "main", AsyncMock()) as translate:
            await self.run_scheduled()
            await self.manual_rss()
        translate.assert_not_awaited()
        self.assertEqual(len(await self.details()), 1)

    async def test_translation_preserves_literal_plus_and_legacy_breaks(self):
        from nsy.plugins.rssget.format_json import Format

        for source, result, expected in (
            ("sample", "译文+第二行", "译文\n第二行"),
            ("sample", "C++ 和 1+2", "C++ 和 1+2"),
            ("甲+乙", "甲+乙", "甲+乙"),
            ("sample", "第一行\n甲+乙", "第一行\n甲+乙"),
        ):
            translator = AsyncMock()
            translator.main.return_value = result
            self.assertEqual(await Format.translate_text(source, translator), expected)

    async def test_multipage_link_once_before_photos_and_no_replay(self):
        self.require_fonts()
        from nsy import qq_utils

        await self.seed()
        await self.configure_group("查看原文 开")
        body = "今天很开心，明天再见！" * 90
        self.feed.entries[0]["summary"] = body + '<img src="https://example.com/1.jpg">'
        observations = []

        async def observe():
            observations.append((self.engine.pool.checkedout(), qq_utils._image_capacity.locked()))

        self.bot.before_send = observe
        await self.run_scheduled()
        await self.run_scheduled()
        pages = len(card.layout_body(card.Body(body, "")))
        self.assertGreater(pages, 1)
        self.assert_article([message for _, message in self.bot.sent], (b"image",), pages, link=True)
        self.assertEqual(observations, [(0, True)] * pages + [(0, False), (0, True)])
        self.assertEqual(len(await self.details()), 1)

    async def test_only_original_group_does_not_wait_for_translation_in_another_group(self):
        self.require_fonts()
        from nsy.plugins.rssget.format_json import PLATFORMS

        await self.seed(("both", "original"))
        await self.enable_translation()
        await self.configure_group("正文 双语", "both")
        await self.configure_group("正文 仅原文", "original")
        first_send = asyncio.Event()
        self.bot.before_send = AsyncMock(side_effect=first_send.set)
        started = []

        async def delayed_translate(_):
            await asyncio.wait_for(first_send.wait(), 2)
            started.append(self.bot.sent[0][0])
            return "中文"

        with patch.object(PLATFORMS[0], "main", delayed_translate):
            await self.run_scheduled()
        self.assertEqual(started, ["original"])
        for group in ("both", "original"):
            self.assert_article([m for g, m in self.bot.sent if g == group])

    async def test_missing_fonts_and_upload_failure_only_send_selected_text(self):
        for title, renderer in [("no-font", card.CardUnavailable("no-font")), ("upload", None)]:
            with self.subTest(title):
                self.bot.sent.clear()
                self.bot.failed_types.add("file_image")
                with patch.object(card, "layout_body", side_effect=renderer) if renderer else nullcontext():
                    await self.functions.rss_get().send_text(
                        "group-a", dict(text="原文保密", trans_text="正文中文", link="https://example.com/post-1"),
                        1, False, False,
                    )
                self.assertEqual(len(self.bot.sent), 1)
                text = self.bot.sent[0][1].data["markdown"].content
                self.assertIn("正文中文", text)
                self.assertNotIn("查看原文", text)
                self.assertNotIn("https://example.com/post-1", text)
                self.assertNotIn("原文保密", text)
                self.assertNotIn("无正文", text)

    async def test_second_card_failure_preserves_remaining_text_and_sends_photos(self):
        self.require_fonts()
        from test_rss_messages import article_sections
        first = "第一段不能重发。" + "这是一篇较长的文章。" * 85
        second = "这里是翻译。" * 60
        pages = card.layout_body(card.Body(first, second))
        remaining = card.remaining_body(pages, 1)
        successes = []
        card_calls = 0

        async def deliver(bot, group, message):
            nonlocal card_calls
            if message.type == "file_image" and message.data["content"] != b"image":
                card_calls += 1
                if card_calls == 2:
                    raise RuntimeError("simulated QQ failure")
            successes.append(message)

        with patch.object(self.functions, "send_group_message", deliver):
            await self.functions.rss_get.handle_markdown_send(
                "group-a", {"text": first, "link": "https://example.org/page", "images": ["photo"]},
                second, mode=card.BOTH, show_original_link=True,
            )
        self.assertEqual(card_calls, 2)
        self.assertEqual(successes[0].type, "file_image")
        self.assertEqual(successes[-1].data["content"], b"image")
        fallback = [message.data["markdown"].content for message in successes[1:-1]]
        self.assertEqual(article_sections(fallback),
                         {"original": remaining.original, "translation": remaining.translation})
        self.assertNotIn("第一段不能重发", "".join(fallback))
        self.assertEqual("".join(fallback).count("[查看原文]"), 1)

    async def test_link_failure_does_not_suppress_pictures_or_replay_cards(self):
        self.require_fonts()
        await self.seed()
        await self.configure_group("查看原文 开")
        self.bot.failed_types.add("markdown")
        self.feed.entries[0]["summary"] += '<img src="https://example.com/1.jpg">'
        await self.run_scheduled()
        await self.run_scheduled()
        self.assertEqual(len(self.bot.sent), 2)
        self.assertEqual(self.bot.sent[1][1].data["content"], b"image")
        self.assertEqual(len(await self.details()), 1)

    async def test_no_link_or_unknown_platform_does_not_create_false_metadata(self):
        self.require_fonts()
        await self.functions.rss_get.handle_markdown_send(
            "group-a", dict(text="文章正文", username="名字", images=["a", "b"]), show_original_link=True,
        )
        self.assertEqual([m.type for _, m in self.bot.sent], ["file_image"] * 3)

    async def test_translation_unavailable_and_platform_disabled_are_original_only(self):
        self.require_fonts()
        await self.seed()
        from nsy.plugins.rssget.format_json import PLATFORMS
        failed = AsyncMock(return_value="翻译失败")
        with patch.object(PLATFORMS[0], "main", failed):
            await self.enable_translation()
            await self.run_scheduled()
            self.assertEqual(failed.await_count, 1)
            async with self.sessions.begin() as session:
                (await session.get(self.models.Plantform, "test")).need_trans = "0"
            manual = await self.manual_rss()
            self.assertEqual(failed.await_count, 1)
        self.assert_article(manual)
        expected = card.render_page(
            dict(username="测试", account="account", platform="test", time="2026-10-13 20:00"),
            card.layout_body(card.Body("第一篇正文", "")), 0,
        )
        self.assertTrue(manual[0].data["content"] == self.bot.sent[0][1].data["content"] == expected)

    async def test_avatar_comes_from_feed_not_post_and_is_cached_outside_content(self):
        self.require_fonts()
        from nsy.plugins.rssget import avatars
        from nsy import qq_utils
        from sqlalchemy import select

        await self.seed()
        href = "https://pbs.twimg.com/profile_images/321/portrait.jpg"
        self.feed = feedparser.parse(RSS_FEED.replace("<item>", f"<image><url>{href}</url></image><item>"))
        self.feed.entries[0]["summary"] += '<img src="https://example.com/original.jpg">'
        with Image.new("RGB", (128, 96), "#EEAA22") as avatar, BytesIO() as color:
            avatar.save(color, "PNG")
            download = AsyncMock(return_value=(color.getvalue(), "profile.png"))
        with patch.dict(avatars._avatars, clear=True), patch.object(qq_utils, "download_image", download):
            await self.run_scheduled()
            manual = await self.manual_rss()
        self.assert_article(manual, (b"manual_photo",))
        download.assert_awaited_once_with(href, max_bytes=512 * 1024, allow_redirects=False)
        self.assertTrue(manual[0].data["content"] == self.bot.sent[0][1].data["content"])
        with Image.open(BytesIO(manual[0].data["content"])) as image:
            self.assertEqual(image.getpixel((card.PAD + 55, 89)), (238, 170, 34))
        async with self.sessions() as session:
            cache = await session.get(self.models.RSSFeedCache, "account")
            self.assertEqual(cache.avatar_url, href)
            record = await session.scalar(select(self.models.Content))
            self.assertNotIn(href, record.images)
            self.assertEqual(record.image_num, "1")

    async def test_manual_and_scheduled_use_last_good_avatar_across_restart_and_outage(self):
        self.require_fonts()
        from nsy import qq_utils
        from nsy.plugins.rssget import avatars

        await self.seed()
        first = "https://pbs.twimg.com/profile_images/321/first.jpg"
        second = "https://pbs.twimg.com/profile_images/321/next.jpg"

        def photo(color):
            with Image.new("RGB", (120, 120), color) as avatar, BytesIO() as data:
                avatar.save(data, "PNG")
                return data.getvalue(), "photo.png"

        def pixel(message):
            with Image.open(BytesIO(message.data["content"])) as image:
                return image.getpixel((card.PAD + 55, 89))

        async def fetch(url, **kwargs):
            self.assertEqual(self.engine.pool.checkedout(), 0, "等待头像时必须释放数据库连接")
            self.assertTrue(qq_utils._image_capacity.locked())
            if url == first:
                return photo("#13795B")
            raise httpx.ReadTimeout("temporary")

        download = AsyncMock(side_effect=fetch)
        with patch.dict(avatars._avatars, clear=True), patch.object(qq_utils, "download_image", download):
            self.feed.feed["image"] = {"href": first}
            initial = await self.manual_rss()
            self.assertEqual(pixel(initial[0]), (19, 121, 91))
            avatars._avatars.clear()
            self.feed.feed.pop("image")
            await self.run_scheduled()
            self.assertTrue(initial[0].data["content"] == self.bot.sent[0][1].data["content"])
            self.feed.feed["image"] = {"href": second}
            self.assertEqual(pixel((await self.manual_rss())[0]), (19, 121, 91))
            self.assertEqual(pixel((await self.manual_rss())[0]), (19, 121, 91))
            self.assertEqual(download.await_count, 2, "同一失败地址短时间内不能反复下载")
            avatars._avatars.clear()
            download.side_effect = None
            download.return_value = photo("#FF9933")
            self.assertEqual(pixel((await self.manual_rss())[0]), (255, 153, 51))
            avatars._avatars.clear()
            self.feed.feed.pop("image")
            self.assertEqual(pixel((await self.manual_rss())[0]), (255, 153, 51))
            self.assertEqual(download.await_count, 3)
            self.assertEqual(len(await self.details()), 1)
            async with self.sessions() as session:
                from sqlalchemy import func, select
                self.assertEqual(await session.scalar(select(func.count()).select_from(self.models.ImageSync)), 0)

    async def test_unknown_avatar_urls_skipped_and_broken_image_hides_avatar(self):
        from nsy.plugins.rssget import avatars
        from nsy import qq_utils

        for url in ("https://example.org/profile_images/user.png", "http://localhost/avatar.jpg",
                    "https://pbs.twimg.com/media/attachment.png", "https://pbs.twimg.com@foo.com/a",
                    "https://pbs.twimg.com/profile_images/../other.png", "data:image/png,untrusted"):
            self.assertIsNone(avatars.feed_avatar({"feed": {"icon": url}}))
        avatar = "https://i2.hdslb.com/bfs/face/photo.jpg"
        self.assertEqual(avatars.feed_avatar({"feed": {"image": {"href": avatar}}}), avatar)
        with patch.dict(avatars._avatars, clear=True), patch.object(
            qq_utils, "download_image", AsyncMock(return_value=(b"bad image", "broken.png")),
        ) as download:
            self.assertIsNone(await avatars.load_avatar(avatar, account="account", platform="test"))
            self.assertIsNone(await avatars.load_avatar(avatar, account="account", platform="test"))
            self.assertEqual(download.await_count, 1)
