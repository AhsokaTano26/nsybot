"""QQ 正文头像的来源、时效、账号隔离和持久化。"""

from datetime import timedelta
from io import BytesIO
from unittest.mock import AsyncMock, patch

from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from nsy import qq_utils
from test_rss_delivery import RSSDeliveryCase


FIRST = "https://pbs.twimg.com/profile_images/321/first.jpg"
SECOND = "https://pbs.twimg.com/profile_images/321/new.jpg"


def photo(color):
    with Image.new("RGB", (130, 120), color) as source, BytesIO() as data:
        source.save(data, "PNG")
        return data.getvalue(), "photo.png"


class AvatarTests(RSSDeliveryCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        from nsy.plugins.rssget import avatars

        self.cache = avatars
        self.download = AsyncMock(return_value=photo("orange"))
        patcher = patch.object(qq_utils, "download_image", self.download)
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.seed()

    async def load(self, url=None, account="account", platform="test", **extra):
        async with qq_utils.image_transfer_slot():
            return await self.cache.load_avatar(url, account=account, platform=platform, **extra)

    def test_channel_metadata_drops_untrusted_urls_and_unknown_parameters(self):
        candidate = FIRST + "?name=large&format=png&tracking=ignored#unused"
        for feed in ({"image": {"href": candidate}}, {"logo": candidate}, {"icon": candidate},
                     {"image": {"href": "https://example.org/post", "url": candidate}}):
            self.assertEqual(self.cache.feed_avatar({"feed": feed}), FIRST + "?format=png&name=large")
        bili = "//i0.hdslb.com/bfs/face/portrait.jpg@200w_200h.webp"
        self.assertEqual(self.cache.feed_avatar({"feed": {"image": bili + "?v=2"}}), "https:" + bili)
        self.assertEqual(self.cache.feed_avatar({"feed": {"logo": FIRST.replace("https:", "http:")}}), FIRST)
        for value in ("https://pbs.twimg.com/media/abc", FIRST.replace("/321/", "/../"),
                      FIRST.replace("/321/", "/%2e%2e/"), FIRST.replace(".com/", ".com.other/"),
                      "https://i0.hdslb.com/bfs/archive/other.png", {}, None):
            self.assertIsNone(self.cache.feed_avatar({"feed": {"image": value}, "entries": [{"image": FIRST}]}))

    async def test_account_platform_and_memory_eviction_do_not_mix_avatars(self):
        original = await self.load(FIRST)
        self.assertIsNone(await self.load(account="another"))
        self.assertIsNone(await self.load(platform="another"))
        self.assertIsNone(await self.load(account=""))
        for index in range(30):
            self.assertIsNone(await self.load(account=str(index)))
        self.assertEqual(len(self.cache._avatars), 24)
        self.assertNotIn(("account", "test"), self.cache._avatars)
        self.assertEqual((await self.load()).tobytes(), original.tobytes())
        self.download.assert_awaited_once()

    async def test_same_url_refresh_failure_and_recovery_keep_only_last_good_image(self):
        now = self.cache.utc_now()
        with patch.object(self.cache, "utc_now", return_value=now) as clock, \
                patch.object(self.cache, "monotonic", return_value=1) as timer:
            first = await self.load(FIRST)
            clock.return_value = now + timedelta(minutes=59)
            self.assertIs(first, await self.load(FIRST))
            self.download.assert_awaited_once()
            clock.return_value = now + timedelta(hours=1)
            self.download.return_value = b"not a photo", "bad.jpg"
            self.assertIs(first, await self.load(FIRST))
            self.assertIs(first, await self.load(FIRST))
            self.assertEqual(self.download.await_count, 2)
            self.download.return_value = photo("blue")
            timer.return_value = 121
            self.assertEqual((await self.load(FIRST)).getpixel((55, 55)), (0, 0, 255, 255))
        self.cache._avatars.clear()
        self.assertEqual((await self.load()).getpixel((55, 55)), (0, 0, 255, 255))
        self.assertEqual(self.download.await_count, 3)

    async def test_older_scheduled_snapshot_cannot_replace_a_new_manual_photo(self):
        old_time = self.cache.utc_now() - timedelta(minutes=10)
        await self.load(SECOND)
        self.cache._avatars.clear()
        result = await self.load(FIRST, observed_at=old_time)
        self.assertEqual(result.getpixel((55, 55)), (255, 165, 0, 255))
        self.download.assert_awaited_once()

    async def test_cache_storage_failure_keeps_the_current_avatar_in_memory(self):
        with patch.object(self.cache, "get_session", side_effect=SQLAlchemyError("fixture")):
            avatar = await self.load(FIRST)
            self.assertIsNotNone(avatar)
            self.assertIs(avatar, await self.load())

    async def test_failed_cache_read_does_not_hide_a_valid_avatar_permanently(self):
        await self.load(FIRST)
        self.cache._avatars.clear()
        with patch.object(self.cache, "monotonic", return_value=0) as timer:
            with patch.object(self.cache, "get_session", side_effect=SQLAlchemyError("temporary")):
                self.assertIsNone(await self.load())
            timer.return_value = 121
            self.assertIsNotNone(await self.load())
            self.download.assert_awaited_once()

    async def test_removal_while_downloading_never_repopulates_a_deleted_account(self):
        async def slow_download(*args, **kwargs):
            async with self.sessions() as session:
                await self.rss.UserManager.delete_id(session, "account")
            return photo("blue")

        self.download.side_effect = slow_download
        self.assertIsNone(await self.load(FIRST))
        self.assertNotIn(("account", "test"), self.cache._avatars)
        async with self.sessions() as session:
            self.assertIsNone(await session.scalar(select(self.models.RSSAvatarCache)))

    async def test_corrupted_thumbnail_is_ignored_and_replaced(self):
        await self.load(FIRST)
        self.cache._avatars.clear()
        async with self.sessions.begin() as session:
            row = await session.scalar(select(self.models.RSSAvatarCache))
            row.thumbnail = b"invalid"
        self.assertIsNone(await self.load())
        self.assertIsNotNone(await self.load(FIRST))
        self.assertEqual(self.download.await_count, 2)

    async def test_unsubscribing_a_group_preserves_cache_but_deleting_account_purges_it(self):
        self.feed.feed["image"] = {"href": FIRST}
        await self.rss.R.collect_rss("account")
        await self.load(FIRST)
        async with self.sessions() as session:
            self.assertTrue(await self.rss.SubscribeManager.delete_id(session, "account-group-a"))
        self.cache._avatars.clear()
        self.assertIsNotNone(await self.load())
        async with self.sessions() as session:
            self.assertTrue(await self.rss.UserManager.delete_id(session, "account"))
            self.assertIsNone(await session.scalar(select(self.models.RSSAvatarCache)))
            self.assertIsNone((await session.get(self.models.RSSFeedCache, "account")).avatar_url)
        self.assertIsNone(await self.load())
