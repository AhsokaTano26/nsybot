"""正文内容选择、实际 PNG 输出及可逆分页。"""
from io import BytesIO
import unittest

from PIL import Image, ImageChops

from nsy import rss_card as card


class ArticleModeTests(unittest.TestCase):
    def test_default_and_three_modes(self):
        self.assertEqual(card.select_body("原文", "翻译"), card.Body("", "翻译"))
        self.assertEqual(card.select_body("原文", "翻译", card.ORIGINAL), card.Body("原文", ""))
        self.assertEqual(card.select_body("原文", "翻译", card.BOTH), card.Body("原文", "翻译"))
        for unavailable in (None, "", "  ", "（暂无翻译）", "翻译失败"):
            self.assertEqual(card.select_body("原文", unavailable), card.Body("原文", ""))
        self.assertEqual(card.select_body("原文", "原文", card.BOTH), card.Body("原文", ""))
        self.assertEqual(card.select_body(None, None), card.Body("（无正文）", ""))
        self.assertEqual(card.select_body(" \t\n ", None), card.Body("（无正文）", ""))


class CardLayoutTests(unittest.TestCase):
    def setUp(self):
        try:
            card.fonts()
        except card.CardUnavailable as exc:
            self.skipTest(str(exc))

    def test_no_avatar_collapses_both_header_lines_to_body_margin(self):
        pages = card.layout_body(card.Body("测试正文", ""))
        meta = dict(username="青空", account="sample", platform="X")
        with Image.open(BytesIO(card.render_page(meta, pages, 0))) as rendered:
            # 两行文字都从正文左边距排起，不能留下占位圆或原头像的宽度。
            lines = []
            for top, bottom in ((24, 88), (89, 153), (card.HEADER, card.HEADER + card.LINE)):
                region = rendered.crop((0, top, 430, bottom))
                ink = ImageChops.difference(region, Image.new("RGB", region.size, "white"))
                bounds = ink.getbbox()
                self.assertIsNotNone(bounds)
                lines.append(bounds[0])
                colors = region.getcolors(maxcolors=region.width * region.height)
                self.assertNotIn((225, 241, 252), [color for _, color in colors])
            self.assertLessEqual(max(lines) - min(lines), 6)
            self.assertTrue(all(card.PAD <= x < card.PAD + 8 for x in lines))

    def test_real_avatar_has_round_crop_and_no_fake_initial(self):
        pages = card.layout_body(card.Body("正文", ""))
        source = Image.new("RGB", (260, 110), "#FFAA11")
        source.paste("#338833", (75, 0, 185, 110))
        with BytesIO() as data:
            source.save(data, "PNG")
            avatar = card.prepare_avatar(data.getvalue())
        self.assertEqual(avatar.size, (card.AVATAR, card.AVATAR))
        with Image.open(BytesIO(card.render_page({"username": "测试"}, pages, 0, avatar))) as rendered:
            self.assertEqual(rendered.getpixel((card.PAD + 55, 89)), (51, 136, 51))
            self.assertEqual(rendered.getpixel((card.PAD, 34)), (255, 255, 255))
            self.assertEqual(rendered.getpixel((card.PAD + 55, 44)), (51, 136, 51))

    def test_empty_avatar_is_not_a_successful_thumbnail(self):
        with Image.new("RGBA", (48, 48), (0, 0, 0, 0)) as transparent, BytesIO() as data:
            transparent.save(data, "PNG")
            with self.assertRaises(card.CardUnavailable):
                card.prepare_avatar(data.getvalue())

    def test_short_post_renders_three_different_in_memory_pngs_without_attachments(self):
        meta = dict(username="青空ひより", account="hiyori", platform="X",
                    time="2026-12-28 11:03", images=["unused.jpg"])
        rendered = []
        for mode in (card.ORIGINAL, card.TRANSLATED, card.BOTH):
            body = card.select_body("おいしいみかん🍊\n#ひより", "好吃的蜜柑🍊\n#ひより", mode)
            pages = card.layout_body(body)
            self.assertEqual(len(pages), 1)
            png = card.render_page(meta, pages, 0)
            self.assertEqual(png, card.render_page(dict(meta, images=[]), pages, 0))
            with Image.open(BytesIO(png)) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.width, card.WIDTH)
                self.assertLessEqual(image.height, card.MAX_HEIGHT)
                self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))
                rendered.append((image.height, png))
        self.assertEqual(len({png for _, png in rendered}), 3)
        self.assertGreater(rendered[-1][0], max(h for h, _ in rendered[:-1]))

    def test_pagination_preserves_both_languages_paragraphs_and_clusters(self):
        body = card.Body("こんにちは、世界！\r\n\n" + "👍🏽ABC e\u0301🌊" * 87,
                         "清晨的海浪。" * 130 + "\n\n" + "abc" * 120 + "最后一行")
        pages = card.layout_body(body)
        self.assertGreater(len(pages), 1)
        self.assertEqual(card.remaining_body(pages, 0), body)
        for index, page in enumerate(pages):
            with Image.open(BytesIO(card.render_page({"username": "名前" * 80}, pages, index))) as image:
                self.assertLessEqual(image.height, card.MAX_HEIGHT)
            for row in page:
                self.assertLessEqual(row.width, card.TEXT_WIDTH)
                self.assertFalse(row.text.startswith(("\u0301", "🏽", "\u200d")))
        self.assertTrue(card.remaining_body(pages, 1).translation.endswith("最后一行"))

    def test_repeated_blank_lines_only_add_one_visual_gap_without_losing_source_text(self):
        for gap in ("\n" * 145, " \r\n" * 100, "\t\n" * 83):
            with self.subTest(gap_length=len(gap)):
                body = card.Body("开头\n" + gap + "末段", "译文开头\n" + gap + "译文末段")
                pages = card.layout_body(body)
                self.assertEqual(len(pages), 1)
                self.assertEqual(len(pages[0]), 6)
                self.assertEqual(card.remaining_body(pages, 0), body)

    def test_whitespace_around_a_full_page_never_creates_an_empty_card(self):
        for text in ("一行\n" * 30 + "\n" * 100, "\r\n" * 90 + "开头\n" + "长文" * 460):
            body = card.Body(text, "")
            pages = card.layout_body(body)
            self.assertTrue(all(any(row.text.strip() for row in page) for page in pages))
            self.assertEqual(card.remaining_body(pages, 0), body)

    def test_budget_rejects_pathologically_long_text_without_silently_truncating(self):
        with self.assertRaises(card.CardUnavailable):
            card.layout_body(card.Body("全文" * 50000, ""))

    def test_keeps_short_mentions_and_tags_together_near_right_margin(self):
        for token in ("@haru_note", "#海边散步"):
            body = card.Body("春" * 21 + " " + token + " 在这里。", "")
            pages = card.layout_body(body)
            self.assertEqual(card.remaining_body(pages, 0), body)
            self.assertTrue(any(token in row.text for row in pages[0]))

    def test_short_paragraph_moves_to_next_card_in_one_piece(self):
        first = "一行。\n" * 27 + "\n"
        last = "这是最后一段，尽量留在同一页。" * 7
        body = card.Body("", first + last)
        pages = card.layout_body(body)
        self.assertEqual(len(pages), 2)
        self.assertEqual(card.remaining_body(pages, 1), card.Body("", last))
        self.assertEqual(card.remaining_body(pages, 0), body)
