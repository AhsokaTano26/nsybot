"""自动推送和手动查询共用正文卡片、原文链接与文字回退。"""
import asyncio

from nonebot.adapters.qq.exception import ActionFailed, RateLimitException
from nonebot.log import logger

from nsy import qq_utils, rss_card
from .avatars import load_avatar


def delivery_rejection(exc: Exception) -> str | None:
    """只返回可记录的拒绝原因。QQ 已明确拒发或限流时，本篇不再换格式重试。"""
    if isinstance(exc, RateLimitException):
        return "QQ 限流"
    if isinstance(exc, ActionFailed) and isinstance(exc.body, dict):
        # QQ 业务码有新旧两种字段，禁止把原始响应写入日志或群消息。
        code = str(exc.body.get("err_code") or exc.body.get("code"))
        if code in {"40034101", "40034105", "40034128", "40034146", "40054013"}:
            return f"QQ 拒绝发送（{code}）"
    return None


async def send_body(content, translation, mode, send, source=None, *, show_original_link: bool = False) -> bool:
    """群锁由调用方持有。正文失败抛错，发完后返回是否允许继续发送配图。"""
    body = rss_card.select_body(content.get("text"), translation, mode)
    # 多个群共享同一篇文章，只在投递时选择是否附带入口。
    original_url = content.get("link") if show_original_link else None
    pages, avatar, sent = None, None, 0
    try:
        while pages is None or sent < len(pages):
            async with qq_utils.image_transfer_slot():
                if pages is None:
                    pages = await asyncio.to_thread(rss_card.layout_body, body)
                    avatar = await load_avatar(
                        content.get("avatar_url"), account=content.get("account"),
                        platform=content.get("platform"), observed_at=content.get("avatar_observed_at"),
                    )
                data = await asyncio.to_thread(rss_card.render_page, content, pages, sent, avatar)
                try:
                    await send(qq_utils.file_image(data, f"rss-card-{sent + 1}.png"))
                finally:
                    del data
                sent += 1
    except Exception as exc:
        if delivery_rejection(exc):
            raise
        logger.warning(f"RSS 第 {sent + 1} 张正文卡片未送达，剩余内容改发文字：{type(exc).__name__}")
        remaining = rss_card.remaining_body(pages, sent) if pages else body
        # 文字回退只在开启时给首屏加链接，不重复发送已送达的正文页。
        for message in qq_utils.article_messages(
            dict(content, text=remaining.original, link=original_url), remaining.translation, source,
            translated_only=not remaining.original,
        ):
            await send(message)
        return True

    link = qq_utils.article_link(original_url)
    if link:
        for attempt in range(2):
            try:
                await send(qq_utils.markdown(link))
                return True
            except Exception as exc:
                if reason := delivery_rejection(exc):
                    logger.warning(f"RSS 正文已送达，停止发送原文链接和配图：{reason}")
                    return False
                # 正文已经成功，链接失败不能触发整篇重发，配图仍应继续。
                if attempt:
                    logger.warning(f"RSS 原文链接重试后仍发送失败：{type(exc).__name__}")
    return True
