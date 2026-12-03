"""日元走势：清晰的倒数汇率、自然日坐标与内存抗锯齿 PNG。"""

import math
from datetime import timedelta
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from .core import Snapshot

WIDTH, HEIGHT = 1100, 680
SCALE = 2
INK = "#1d2b3e"
MUTED = "#68798c"
BLUE = "#2e64ad"
GRID = "#e7edf3"


def _axis(values: list[float]) -> tuple[float, float, list[float], int]:
    low, high = (min(values), max(values)) if values else (0.0, 1.0)
    span = max(high - low, abs(high) * 0.004, 0.05)
    middle = (low + high) / 2
    low, high = middle - span * 0.7, middle + span * 0.7
    raw = (high - low) / 5
    power = 10 ** math.floor(math.log10(raw))
    step = next(factor * power for factor in (1, 2, 5, 10) if factor * power >= raw)
    bottom = math.floor(low / step) * step
    top = math.ceil(high / step) * step
    count = round((top - bottom) / step)
    ticks = [bottom + index * step for index in range(count + 1)]
    decimals = max(2, -math.floor(math.log10(step)))
    return bottom, top, ticks, decimals


def render_chart(snapshot: Snapshot) -> bytes:
    image = Image.new("RGB", (WIDTH * SCALE, HEIGHT * SCALE), "white")
    output = None
    try:
        draw = ImageDraw.Draw(image)
        fonts = {}

        def xy(x, y):
            return x * SCALE, y * SCALE

        def text(x, y, value, size=18, color=MUTED, anchor="la"):
            if size not in fonts:
                # Pillow 内嵌字体从内存加载，不依赖部署字体或写字体缓存。
                fonts[size] = ImageFont.load_default(size=size * SCALE)
            draw.text(xy(x, y), value, font=fonts[size], fill=color, anchor=anchor)

        def line(points, color=GRID, width=1):
            draw.line([xy(x, y) for x, y in points], fill=color, width=width * SCALE)

        def dashed(x1, x2, y, color=GRID):
            while x1 < x2:
                line([(x1, y), (min(x1 + 5, x2), y)], color)
                x1 += 11

        end = snapshot.now.date()
        start = end - timedelta(days=6)
        rows = snapshot.history
        values = [1 / row.rate for row in rows]
        latest = 1 / snapshot.latest.rate
        text(48, 34, "CNY / JPY", 23, INK)
        text(48, 80, f"{latest:.4f}", 57, INK)
        text(48, 155, "JPY per 1 CNY", 20)
        text(WIDTH - 48, 38, f"{start:%Y.%m.%d} - {end:%m.%d}", 18, anchor="ra")
        text(WIDTH - 48, 72, "7-DAY REFERENCE RATE", 14, anchor="ra")
        if len(values) >= 2:
            delta = (values[-1] / values[0] - 1) * 100
            text(WIDTH - 48, 113, f"{delta:+.2f}%", 29,
                 BLUE if delta >= 0 else "#a15850", anchor="ra")
            text(WIDTH - 48, 155, "Change in JPY per CNY", 15, anchor="ra")
        else:
            text(WIDTH - 48, 135, "Not enough observations", 17, anchor="ra")
        line([(48, 207), (WIDTH - 48, 207)])

        left, right, top, bottom = 105, WIDTH - 177, 255, 531
        low, high, ticks, decimals = _axis(values)
        for value in ticks:
            y = bottom - (value - low) / (high - low) * (bottom - top)
            line([(left, y), (right, y)])
            if values:
                text(left - 18, y, f"{value:.{decimals}f}", 20, anchor="rm")
        for index in range(7):
            x = left + (right - left) * index / 6
            day = start + timedelta(days=index)
            text(x, bottom + 25, day.strftime("%m.%d"), 20, anchor="mt")

        points = [(left + (right - left) * (row.date - start).days / 6,
                   bottom - (value - low) / (high - low) * (bottom - top))
                  for row, value in zip(rows, values)]
        if len(points) >= 2:
            dashed(left, right, points[0][1], "#c7d1dd")
            line(points, BLUE, 3)
        for index, (x, y) in enumerate(points):
            radius = 6 if index == len(points) - 1 else 4
            draw.ellipse((xy(x - radius, y - radius), xy(x + radius, y + radius)),
                         fill=BLUE, outline="white", width=2 * SCALE)
        if points:
            x, y = points[-1]
            dashed(x + 9, right + 12, y, "#9caec5")
            box = (right + 18, y - 19, WIDTH - 40, y + 19)
            draw.rounded_rectangle((xy(box[0], box[1]), xy(box[2], box[3])), radius=6 * SCALE,
                                   fill="#edf3fb")
            text((box[0] + box[2]) / 2, y, f"{values[-1]:.4f}", 19, BLUE, anchor="mm")
        else:
            text((left + right) / 2, (top + bottom) / 2,
                 "No observations published in this window", 20, anchor="mm")

        line([(48, 591), (WIDTH - 48, 591)])
        text(48, 617, f"Frankfurter / {snapshot.provider}  |  Daily reference", 16)
        text(WIDTH - 48, 617, f"Latest observation: {snapshot.latest.date:%Y-%m-%d}",
             16, anchor="ra")
        text(48, 648, "Published dates only; missing dates are not filled. All dates use Beijing time.", 14)
        output = image.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
        with BytesIO() as buffer:
            output.save(buffer, format="PNG")
            return buffer.getvalue()
    finally:
        image.close()
        if output is not None:
            output.close()
