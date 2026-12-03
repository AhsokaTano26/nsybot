"""图表生成到 QQ 上传完成共用现有图片时隙，不持久化图像或消息。"""

import asyncio
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from nonebot.adapters.qq import Bot, Event, MessageSegment

from nsy.qq_utils import file_image, image_transfer_slot, send_group_message

from .chart import render_chart
from .core import Snapshot


@asynccontextmanager
async def _allow_send():
    yield True


async def send_report(
    bot: Bot, group_id: str | None, snapshot: Snapshot, event: Event | None = None,
    *, guard: AbstractAsyncContextManager[bool] | None = None,
) -> bool:
    async with image_transfer_slot():
        async with (guard if guard is not None else _allow_send()) as active:
            if not active:
                return False
            data = await asyncio.to_thread(render_chart, snapshot)
            try:
                # QQ 的同一条富媒体消息支持 content + 图片；适配器先上传再发消息，
                # 因此上传失败时不会留下已发送的正文，也只消耗一条主动消息配额。
                text = snapshot.render().removeprefix("# ").replace("**", "")
                message = MessageSegment.text(text) + file_image(data, "jpy-cny-7days.png")
                if event is not None:
                    await bot.send(event, message)
                else:
                    await send_group_message(bot, group_id, message)
                return True
            finally:
                del data
