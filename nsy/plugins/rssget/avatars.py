"""只使用订阅源的账号头像。每个账号独立保留最后一次可用的缩略图。"""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO
import re
from time import monotonic
from urllib.parse import parse_qsl, urlencode

from nonebot.log import logger
from nonebot_plugin_orm import get_session
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from nsy import qq_utils, rss_card
from .availability import utc_now
from .models import RSSAvatarCache, User

# 订阅源不可信。只接受头像专用路径，下载时禁止跟随重定向。
_AVATAR = re.compile(
    r"(?:https?:)?//(?:pbs\.twimg\.com/profile_images/|i[0-2]\.hdslb\.com/bfs/face/)"
    r"[\w@-][\w./@-]*", re.ASCII
)
_REFRESH = timedelta(hours=1)
_RETRY_SECONDS = 120
_MAX_ENTRIES = 24
_MAX_PNG = 64 * 1024


@dataclass
class _Avatar:
    image: Image.Image | None = None
    url: str | None = None
    fetched_at: datetime = datetime.min
    failed_url: str | None = None
    retry_at: float = 0


_avatars: OrderedDict[tuple[str, str], _Avatar] = OrderedDict()


def _trusted_avatar(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    path, _, query = value.strip().split("#", 1)[0].partition("?")
    if ".." in path or not _AVATAR.fullmatch(path):
        return None
    url = "https:" + path[path.index("//"):]
    # 保留 X 图片格式和尺寸参数，丢弃追踪信息、签名参数等其他字段。
    if query and url.startswith("https://pbs.twimg.com/"):
        params = {}
        for key, item in parse_qsl(query):
            if key == "format" and item in {"jpg", "jpeg", "png", "webp", "gif"}:
                params[key] = item
            elif key == "name" and re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", item):
                params[key] = item
        if params:
            url += "?" + urlencode(sorted(params.items()))
    return url if len(url) <= 512 else None


def feed_avatar(data):
    """只读频道级元数据，不从文章、转发或配图猜测头像。"""
    feed = data.get("feed") or {}
    if not isinstance(feed, dict):
        return None
    for field in ("image", "icon", "logo"):
        value = feed.get(field)
        candidates = (value.get("href"), value.get("url")) if isinstance(value, dict) else (value,)
        for candidate in candidates:
            if url := _trusted_avatar(candidate):
                return url
    return None


def forget_avatar(account):
    for key in list(_avatars):
        if key[0] == account:
            del _avatars[key]


async def _restore(key):
    try:
        async with get_session() as session:
            row = await session.scalar(select(RSSAvatarCache).where(
                RSSAvatarCache.account_id == key[0], RSSAvatarCache.platform == key[1],
                func.length(RSSAvatarCache.thumbnail) <= _MAX_PNG,
            ))
        if row is not None:
            image = await asyncio.to_thread(rss_card.prepare_avatar, row.thumbnail)
            return _Avatar(image, row.source_url, row.fetched_at)
    except Exception as exc:
        logger.debug(f"RSS 头像缓存读取失败：{type(exc).__name__}")
        # 临时的读库或解码失败不能作为长期的“没有头像”缓存。
        return _Avatar(retry_at=monotonic() + _RETRY_SECONDS)
    return _Avatar()


def _thumbnail(data):
    avatar = rss_card.prepare_avatar(data)
    with BytesIO() as output:
        avatar.save(output, format="PNG")
        return avatar, output.getvalue()


async def _persist(key, state, png):
    if len(png) > _MAX_PNG:
        return
    try:
        async with get_session() as session, session.begin():
            # 头像下载期间账号可能已被删除，不为失效账号新建缓存。
            owner = await session.get(User, key[0])
            if owner is not None and owner.Plantform == key[1] and _avatars.get(key) is state:
                await session.merge(RSSAvatarCache(
                    account_id=key[0], platform=key[1], source_url=state.url,
                    fetched_at=state.fetched_at, thumbnail=png,
                ))
    except SQLAlchemyError as exc:
        logger.warning(f"RSS 头像保存失败，继续使用内存缩略图：{type(exc).__name__}")


async def load_avatar(value, *, account, platform, observed_at=None):
    """在共用图片时隙内调用。缓存未命中才读库，网络等待期间不占用数据库连接。"""
    if not account or not platform:
        return None
    key = (str(account), str(platform))
    state = _avatars.get(key)
    if state is None or (state.image is None and state.retry_at and monotonic() >= state.retry_at):
        state = await _restore(key)
        _avatars[key] = state
        if len(_avatars) > _MAX_ENTRIES:
            _avatars.popitem(last=False)
    _avatars.move_to_end(key)
    url = _trusted_avatar(value)
    if not url or (url == state.failed_url and monotonic() < state.retry_at):
        return state.image
    if state.image is not None:
        # 旧推送快照不能把手动查询刚更新的头像换回去。
        if url != state.url and observed_at and observed_at < state.fetched_at:
            return state.image
        if url == state.url and utc_now() - state.fetched_at < _REFRESH:
            return state.image
    try:
        data, _ = await asyncio.wait_for(
            qq_utils.download_image(url, max_bytes=512 * 1024, allow_redirects=False), timeout=3,
        )
        avatar, png = await asyncio.to_thread(_thumbnail, data)
    except Exception as exc:
        state.failed_url, state.retry_at = url, monotonic() + _RETRY_SECONDS
        logger.debug(f"RSS 头像更新失败：{type(exc).__name__}")
        return state.image
    if _avatars.get(key) is not state:
        return None  # 等待图片期间账号已删除。
    state.image, state.url, state.fetched_at = avatar, url, utc_now()
    state.failed_url, state.retry_at = None, 0
    await _persist(key, state, png)
    return avatar
