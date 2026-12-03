"""Pillow 只向 BytesIO 写 PNG，不创建临时文件、字体缓存或绘图目录。"""

from datetime import timedelta
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from .core import Snapshot


def render_chart(snapshot: Snapshot) -> bytes:
    width, height = 1000, 560
    image = Image.new("RGB", (width, height), "#f7f9fc")
    try:
        draw = ImageDraw.Draw(image)
        title_font = ImageFont.load_default(size=27)
        font = ImageFont.load_default(size=17)
        small = ImageFont.load_default(size=15)
        draw.text((40, 26), "JPY / CNY  -  Last 7 calendar days", font=title_font, fill="#14263d")
        draw.text((40, 69), "CNY per 100 JPY", font=font, fill="#4b6078")
        end = snapshot.now.date()
        start = end - timedelta(days=6)
        left, right, top, bottom = 100, 944, 142, 432
        rows = snapshot.history
        values = [row.rate * 100 for row in rows]
        low, high = (min(values), max(values)) if values else (0.0, 1.0)
        margin = max((high - low) * 0.22, abs(low) * 0.002, 0.0001)
        low, high = low - margin, high + margin
        for index in range(5):
            y = top + (bottom - top) * index / 4
            value = high - (high - low) * index / 4
            draw.line((left, y, right, y), fill="#dce4ee", width=1)
            draw.text((left - 12, y), f"{value:.4f}", font=small, fill="#4b6078", anchor="rm")
        for index in range(7):
            x = left + (right - left) * index / 6
            day = start + timedelta(days=index)
            draw.text((x, bottom + 21), day.strftime("%m-%d"), font=small, fill="#4b6078", anchor="mt")
        points = [(left + (right - left) * (row.date - start).days / 6,
                   bottom - (row.rate * 100 - low) / (high - low) * (bottom - top)) for row in rows]
        if len(points) >= 2:
            draw.line(points, fill="#156db8", width=4)
        for row, (x, y) in zip(rows, points):
            draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill="#156db8", outline="white", width=1)
            draw.text((x, y - 13), f"{row.rate * 100:.4f}", font=small, fill="#14263d", anchor="mb")
        if not rows:
            draw.text(((left + right) / 2, (top + bottom) / 2), "No published observations in this window",
                      font=font, fill="#4b6078", anchor="mm")
        draw.text((40, 493), f"{start.isoformat()} to {end.isoformat()}  |  Frankfurter / {snapshot.provider}",
                  font=small, fill="#4b6078")
        draw.text((40, 520), "Dots = published observations; missing dates are not filled. Timezone: Asia/Shanghai.",
                  font=small, fill="#4b6078")
        with BytesIO() as buffer:
            image.save(buffer, format="PNG")
            return buffer.getvalue()
    finally:
        image.close()
