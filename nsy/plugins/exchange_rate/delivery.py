"""图表生成到 QQ 上传完成共用现有图片时隙，不持久化图像或消息。"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from nonebot.adapters.qq import Bot, Event

from nsy.qq_utils import file_image, image_transfer_slot, markdown, send_group_message

from .chart import render_chart
from .core import Snapshot


@asynccontextmanager
async def _allow_send():
    yield True


async def send_report(
    bot: Bot, group_id: str | None, snapshot: Snapshot, event: Event | None = None,
    *, guard: AbstractAsyncContextManager[bool] | None = None,
    skip_text: bool = False, on_text_sent: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    async with image_transfer_slot():
        async with (guard if guard is not None else _allow_send()) as active:
            if not active:
                return False
            data = await asyncio.to_thread(render_chart, snapshot)
            try:
                # Markdown 与本地图片须分别发送；图像失败时按原观测续发，
                # 不重复正文，也不把 file_image 混入会丢弃它的 Markdown 消息。
                if not skip_text:
                    if event is not None:
                        await bot.send(event, markdown(snapshot.render()))
                    else:
                        await send_group_message(bot, group_id, markdown(snapshot.render()))
                    if on_text_sent is not None:
                        await on_text_sent()
                message = file_image(data, "jpy-cny-7days.png")
                if event is not None:
                    await bot.send(event, message)
                else:
                    await send_group_message(bot, group_id, message)
                return True
            finally:
                del data
