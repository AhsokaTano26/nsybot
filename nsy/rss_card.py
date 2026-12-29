"""RSS 正文卡片，按字形宽度排版，一次只绘制一页。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
from io import BytesIO
from pathlib import Path

import regex
from PIL import Image, ImageDraw, ImageFont, ImageOps

ORIGINAL, TRANSLATED, BOTH = "仅原文", "仅译文", "原文加译文"
WIDTH, MAX_HEIGHT = 1120, 2200
PAD = 40
TEXT_WIDTH = WIDTH - 2 * PAD
HEADER, FOOTER, LINE = 178, 106, 63
MAX_PAGES = 12
INK, MUTED, BLUE, HAIRLINE = "#101419", "#606974", "#197CC2", "#E6EBF0"
_CLUSTER = regex.compile(r"\X")
_EMOJI = regex.compile(r"\p{Emoji_Presentation}|\p{Extended_Pictographic}\ufe0f|[\d#*]\ufe0f?\u20e3")
_LINK = regex.compile(r"https?://[^\s<>]+|[#＃@＠][\p{L}\p{N}\p{M}_]+")
_OPEN = "（『「《〈【“‘(["
_CLOSE = "、。！？，：；）』」》〉】”’…,.!?;:)]"


class CardUnavailable(ValueError):
    """缺字体或超过卡片预算时由投递层保留完整正文。"""


@dataclass(frozen=True)
class Body:
    original: str
    translation: str


def has_translation(value) -> bool:
    return isinstance(value, str) and value.strip() not in ("", "（暂无翻译）", "翻译失败")


def select_body(original, translation, mode=TRANSLATED) -> Body:
    if not original or not original.strip():
        original = "（无正文）"
    if mode == ORIGINAL or not has_translation(translation) or translation.strip() == original.strip():
        return Body(original, "")
    return Body(original if mode == BOTH else "", translation)


@lru_cache(maxsize=1)
def fonts():
    # Noto Sans CJK 的第 3 个字面为简体中文。macOS 的冬青黑体 GB 同时覆盖中日文。
    families = [
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
         "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 2, 2),
        ("/System/Library/Fonts/Hiragino Sans GB.ttc",
         "/System/Library/Fonts/Hiragino Sans GB.ttc", 0, 2),
        ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/msyhbd.ttc", 0, 0),
    ]
    for regular, bold, normal_index, bold_index in families:
        if not Path(regular).is_file():
            continue
        try:
            return {role: ImageFont.truetype(bold if heavy else regular, size,
                                             index=bold_index if heavy else normal_index,
                                             layout_engine=ImageFont.Layout.BASIC)
                    for role, size, heavy in (
                        ("text", 44, False), ("name", 41, True), ("handle", 34, False),
                        ("meta", 31, False),
                    )}
        except OSError:
            continue
    raise CardUnavailable("缺少中文及日文字体")


@lru_cache(maxsize=1)
def _emoji_font():
    # 两款彩色位图字体只能按其原生像素大小加载。
    for filename, size in (("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf", 109),
                           ("/System/Library/Fonts/Apple Color Emoji.ttc", 160)):
        try:
            return ImageFont.truetype(filename, size)
        except OSError:
            continue
    raise CardUnavailable("缺少彩色表情字体")


@dataclass(frozen=True, slots=True)
class Row:
    text: str
    translated: bool
    width: float
    runs: tuple


@lru_cache(maxsize=2048)
def _measure(cluster: str, role: str):
    font = fonts()[role]
    if _EMOJI.search(cluster):
        _emoji_font()
        return font.size + 5, True
    return font.getlength(cluster), False


def _row(items, translated, newline=""):
    runs = []
    for cluster, width, kind in items:
        if kind != "emoji" and runs and runs[-1][0] == kind:
            key, text, length = runs[-1]
            runs[-1] = (key, text + cluster, length + width)
        else:
            runs.append((kind, cluster, width))
    return Row("".join(c for c, _, _ in items) + newline, translated,
               sum(width for _, width, _ in items), tuple(runs))


def _split_at(line, new_char):
    # 不让闭标点单独落在新行，也尽量不拆开短的西文单词。
    end = len(line)
    if new_char in _CLOSE:
        while end > 1 and line[end - 1][0] in _CLOSE:
            end -= 1
        end -= 1
    elif new_char.isascii() and new_char.isalnum():
        for pos in range(len(line) - 1, max(0, len(line) - 14), -1):
            char = line[pos][0]
            if not char.isascii() or not char.isalnum():
                end = pos + 1
                break
    while end > 1 and line[end - 1][0] in _OPEN:
        end -= 1
    return max(1, end)


def _wrap(text, translated):
    links = iter(_LINK.finditer(text))
    link = next(links, None)
    line, used = [], 0
    for match in _CLUSTER.finditer(text):
        cluster = match[0]
        if cluster in ("\n", "\r", "\r\n"):
            yield _row(line, translated, cluster)
            line, used = [], 0
            continue
        if len(cluster) > 32 or len(line) > 256:
            raise CardUnavailable("单行字形过于复杂")
        while link and match.start() >= link.end():
            link = next(links, None)
        if line and link and link.start() == match.start() and len(link[0]) <= 64:
            # 能完整容纳的 @账号、话题和短网址优先整体换行。
            token_width = sum(_measure(c, "text")[0] for c in _CLUSTER.findall(link[0]))
            if token_width <= TEXT_WIDTH < used + token_width:
                yield _row(line, translated)
                line, used = [], 0
        width, emoji = _measure(cluster, "text")
        kind = "emoji" if emoji else ("link" if link and match.start() >= link.start() else "text")
        while line and used + width > TEXT_WIDTH:
            end = _split_at(line, cluster)
            yield _row(line[:end], translated)
            line = line[end:]
            used = sum(item[1] for item in line)
        if width > TEXT_WIDTH:
            raise CardUnavailable("单个字形超宽")
        line.append((cluster, width, kind))
        used += width
    if line:
        yield _row(line, translated)


def _paragraph_rows(text, translated):
    """连续空行只占一个段间距，保留原始字符供文字回退。"""
    previous = None
    blanks = []
    for row in _wrap(text, translated):
        if not row.text.strip():
            blanks.append(row.text)
            continue
        if previous is not None:
            yield previous
            if blanks:
                yield Row("".join(blanks), translated, 0, ())
        elif blanks:
            row = replace(row, text="".join(blanks) + row.text)
        blanks.clear()
        previous = row
    if previous is not None:
        if blanks:
            previous = replace(previous, text=previous.text + "".join(blanks))
        yield previous
    elif blanks:
        yield Row("".join(blanks), translated, 0, ())


def _gap(previous, row):
    if row.translated and not (previous and previous.translated):
        return 93 if previous else 55
    return 0


def _height(row):
    return LINE if row.runs else LINE // 2


def _page_break(page, incoming):
    # 最后几行能从段首或译文开头移到下页时，优先保留完整段落。
    for cut in range(len(page), max(0, len(page) - 8), -1):
        before = page[cut - 1]
        after = incoming if cut == len(page) else page[cut]
        if after.runs and (before.translated != after.translated or before.text.endswith(("\n", "\r"))):
            return cut
    return len(page)


def _page_height(page):
    return HEADER + FOOTER + sum(
        _gap(page[i - 1] if i else None, row) + _height(row) for i, row in enumerate(page)
    )


def layout_body(body: Body) -> list[list[Row]]:
    if len(body.original) + len(body.translation) > 32000:
        raise CardUnavailable("正文超出卡片预算")
    pages = [[]]
    used = HEADER + FOOTER
    for translated, text in ((False, body.original), (True, body.translation)):
        for row in _paragraph_rows(text, translated):
            page = pages[-1]
            extra = _gap(page[-1] if page else None, row) + _height(row)
            if used + extra > MAX_HEIGHT:
                if len(pages) == MAX_PAGES:
                    raise CardUnavailable("正文超出卡片页数预算")
                cut = _page_break(page, row)
                pages.append(page[cut:])
                del page[cut:]
                page = pages[-1]
                used = _page_height(page)
                extra = _gap(page[-1] if page else None, row) + _height(row)
            pages[-1].append(row)
            used += extra
    return pages


def remaining_body(pages, start):
    """逐行还原剩余正文，只保留原有换行，不插入自动折行符。"""
    rows = [row for page in pages[start:] for row in page]
    return Body("".join(row.text for row in rows if not row.translated),
                "".join(row.text for row in rows if row.translated))


def _label(value, role, available):
    """元数据才允许省略，正文始终完整分页。"""
    text = " ".join(str(value or "").split())
    line = []
    used = 0
    for cluster in _CLUSTER.findall(text[:512]):
        width, emoji = _measure(cluster, role)
        if used + width > available:
            dots, _ = _measure("…", role)
            while line and used + dots > available:
                used -= line.pop()[1]
            line.append(("…", dots, "text"))
            break
        line.append((cluster, width, "emoji" if emoji else "text"))
        used += width
    return _row(line, False)


@lru_cache(maxsize=128)
def _emoji(cluster, size):
    font = _emoji_font()
    left, top, right, bottom = font.getbbox(cluster)
    if right <= left or bottom <= top or right - left > 1024:
        raise CardUnavailable("彩色表情字体不支持此字符")
    with Image.new("RGBA", (right - left, bottom - top)) as glyph:
        ImageDraw.Draw(glyph).text((-left, -top), cluster, font=font, embedded_color=True)
        return glyph.resize((size, size), Image.Resampling.LANCZOS)


def _draw(image, row, role, x, center, color=INK):
    draw = ImageDraw.Draw(image)
    font = fonts()[role]
    _, top, _, bottom = font.getbbox("国Aa")
    baseline = round(center - (top + bottom) / 2)
    for kind, text, width in row.runs:
        if kind == "emoji":
            glyph = _emoji(text, font.size + 3)
            image.paste(glyph, (round(x), center - glyph.height // 2), glyph)
        else:
            draw.text((round(x), baseline), text, font=font, fill=BLUE if kind == "link" else color)
        x += width


AVATAR = 110


def prepare_avatar(data: bytes) -> Image.Image:
    """只解码受限的小尺寸头像，丢弃原始文件和附带的元数据。"""
    with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF")) as source:
        if source.width * source.height > 2_000_000:
            raise CardUnavailable("头像尺寸过大")
        source.thumbnail((2 * AVATAR, 2 * AVATAR))
        ImageOps.exif_transpose(source, in_place=True)
        avatar = ImageOps.fit(source.convert("RGBA"), (AVATAR, AVATAR), Image.Resampling.LANCZOS)
        if not avatar.getbbox():
            raise CardUnavailable("头像完全透明")
        avatar.info.clear()
        return avatar


def _avatar(image, avatar):
    with Image.new("RGB", (AVATAR, AVATAR), "white") as tile:
        tile.paste(avatar, (0, 0), avatar)
        with Image.new("L", (AVATAR * 3, AVATAR * 3)) as mask:
            ImageDraw.Draw(mask).ellipse((0, 0, mask.width - 1, mask.height - 1), fill=255)
            image.paste(tile, (PAD, 34), mask.resize(tile.size, Image.Resampling.LANCZOS))


def _header(image, content, avatar):
    name = str(content.get("username") or content.get("account") or "未知用户").strip()
    x = PAD
    if avatar is not None:
        _avatar(image, avatar)
        x += AVATAR + 26
    platform = _label(content.get("platform") or "RSS", "meta", 210)
    _draw(image, platform, "meta", WIDTH - PAD - platform.width, 62, MUTED)
    account = str(content.get("account") or "").lstrip("@")
    author = _label(name, "name", WIDTH - PAD - x - platform.width - 35)
    _draw(image, author, "name", x, 62 if account else 89)
    if account:
        _draw(image, _label("@" + account, "handle", WIDTH - PAD - x), "handle", x, 115, MUTED)


def _translation_label(image, center):
    # 简单的地球线条图标，不依赖字体中的特殊符号。
    draw = ImageDraw.Draw(image)
    x, y = PAD + 16, center
    draw.ellipse((x - 15, y - 15, x + 15, y + 15), outline=MUTED, width=2)
    draw.ellipse((x - 7, y - 15, x + 7, y + 15), outline=MUTED, width=2)
    draw.line((x - 14, y, x + 14, y), fill=MUTED, width=2)
    _draw(image, _label("中文译文", "meta", 260), "meta", x + 31, center, MUTED)


def _footer(image, value, index, count):
    y = image.height - FOOTER
    ImageDraw.Draw(image).line((PAD, y + 22, WIDTH - PAD, y + 22), fill=HAIRLINE, width=2)
    stamp = str(value or "未知时间")
    try:
        stamp = datetime.strptime(stamp, "%Y-%m-%d %H:%M").strftime("%H:%M  ·  %Y/%m/%d")
    except ValueError:
        pass
    _draw(image, _label(stamp, "meta", TEXT_WIDTH - 200), "meta", PAD, y + 64, MUTED)
    if count > 1:
        counter = _label(f"{index + 1} / {count}", "meta", 195)
        _draw(image, counter, "meta", WIDTH - PAD - counter.width, y + 64, MUTED)


def render_page(content: dict, pages: list[list[Row]], index: int,
                avatar: Image.Image | None = None) -> bytes:
    """在内存生成单张正文图。文章配图由原有投递流程独立发送。"""
    page = pages[index]
    height = _page_height(page)
    with Image.new("RGB", (WIDTH, height), "white") as image, BytesIO() as output:
        _header(image, content, avatar)
        y = HEADER
        for i, row in enumerate(page):
            gap = _gap(page[i - 1] if i else None, row)
            if gap:
                if y > HEADER:
                    ImageDraw.Draw(image).line((PAD, y + 18, WIDTH - PAD, y + 18), fill=HAIRLINE, width=2)
                y += gap
                _translation_label(image, y - 33)
            _draw(image, row, "text", PAD, y + LINE // 2)
            y += _height(row)
        _footer(image, content.get("time"), index, len(pages))
        image.save(output, format="PNG", compress_level=3)
        return output.getvalue()
