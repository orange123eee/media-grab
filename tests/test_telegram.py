"""Offline unit tests for Telegram public post extractor."""

import unittest

from media_grab.config import Config
from media_grab.extractors import ExtractionError, extract
from media_grab.extractors.telegram import (
    _RESULT_CACHE,
    extract_telegram,
    parse_telegram_html,
    parse_telegram_url,
)
from media_grab.http_client import HttpError, HttpResponse
from media_grab.utils import detect_platform, extract_url
from media_grab.web import INDEX_HTML_BYTES


class _FakeTgClient:
    def __init__(self, routes: dict):
        self.routes = routes
        self.calls = []

    def get(self, url, headers=None, mobile=False, follow_redirects=True, timeout=None):
        self.calls.append(url)
        val = self.routes.get(url)
        if val is None:
            raise HttpError(f"Unmocked URL: {url}")
        if isinstance(val, Exception):
            raise val
        return HttpResponse(200, url, {"content-type": "text/html; charset=utf-8"}, val.encode("utf-8"))


class TelegramExtractorTests(unittest.TestCase):
    def setUp(self):
        _RESULT_CACHE.clear()

    def test_detect_platform_and_extract_url(self):
        self.assertEqual(detect_platform("https://t.me/durov/123"), "telegram")
        self.assertEqual(detect_platform("https://t.me/s/durov/123"), "telegram")
        self.assertEqual(detect_platform("https://telegram.me/durov/123"), "telegram")
        self.assertEqual(detect_platform("https://telegram.dog/durov/123"), "telegram")
        self.assertEqual(detect_platform("https://t.co/abc123"), "x")
        self.assertIsNone(detect_platform("https://telegram.org/blog"))

        share = "看这个频道视频 https://t.me/demo_chan/456?single 其他说明"
        self.assertEqual(extract_url(share), "https://t.me/demo_chan/456?single")

    def test_parse_telegram_url_variants_and_errors(self):
        u1 = parse_telegram_url("https://t.me/durov/123?single")
        self.assertEqual(u1["username"], "durov")
        self.assertEqual(u1["post_id"], "123")
        self.assertTrue(u1["single"])

        u2 = parse_telegram_url("https://t.me/s/news_cn/789")
        self.assertEqual(u2["username"], "news_cn")
        self.assertEqual(u2["post_id"], "789")
        self.assertFalse(u2["single"])

        u3 = parse_telegram_url("https://telegram.me/forum_chan/12/999")
        self.assertEqual(u3["username"], "forum_chan")
        self.assertEqual(u3["topic_id"], "12")
        self.assertEqual(u3["post_id"], "999")

        with self.assertRaises(ExtractionError) as c_priv:
            parse_telegram_url("https://t.me/c/123456789/42")
        self.assertIn("私密", str(c_priv.exception))

        with self.assertRaises(ExtractionError) as c_inv:
            parse_telegram_url("https://t.me/+AbCdEfGhIj")
        self.assertIn("邀请链接", str(c_inv.exception))

        with self.assertRaises(ExtractionError) as c_home:
            parse_telegram_url("https://t.me/durov")
        self.assertIn("消息链接", str(c_home.exception))

        with self.assertRaises(ExtractionError):
            parse_telegram_url("https://t.me/addstickers/MyPack")

    def test_parse_single_video_ignores_reply_and_avatar(self):
        html = """
        <div class="tgme_widget_message js-widget_message" data-post="durov/101">
          <div class="tgme_widget_message_user">
            <a class="tgme_widget_message_user_photo"><img src="https://cdn4.telesco.pe/file/avatar.jpg"></a>
          </div>
          <div class="tgme_widget_message_bubble">
            <div class="tgme_widget_message_author"><a class="tgme_widget_message_owner_name"><span>Pavel Durov</span></a></div>
            <a class="tgme_widget_message_reply" href="https://t.me/durov/100">
              <div class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/reply_thumb.jpg')"></div>
            </a>
            <a class="tgme_widget_message_video_player" href="https://t.me/durov/101">
              <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn4.telesco.pe/file/vthumb.jpg')"></i>
              <video src="https://cdn4.telesco.pe/file/clip101.mp4?token=abc"></video>
            </a>
            <div class="tgme_widget_message_text">Hello <b>Telegram</b><br>Video Demo</div>
            <div class="tgme_widget_message_footer">100K views</div>
          </div>
        </div>
        """
        res, diag = parse_telegram_html(html, "durov", "101")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertFalse(diag["too_big"])
        self.assertEqual(res.platform, "telegram")
        self.assertEqual(res.author, "Pavel Durov")
        self.assertEqual(res.title, "Hello Telegram Video Demo")
        self.assertEqual(len(res.assets), 1)
        self.assertEqual(res.assets[0].kind, "video")
        self.assertEqual(res.assets[0].urls, ["https://cdn4.telesco.pe/file/clip101.mp4?token=abc"])
        self.assertEqual(res.assets[0].thumb_urls, ["https://cdn4.telesco.pe/file/vthumb.jpg"])
        self.assertEqual(res.assets[0].headers, {"Referer": "https://t.me/"})

    def test_parse_grouped_album_order_and_single_filter(self):
        html = """
        <div class="tgme_widget_message" data-post="chan/200">
          <div class="tgme_widget_message_bubble">
            <div class="tgme_widget_message_author"><a class="tgme_widget_message_owner_name">Gallery Chan</a></div>
            <div class="tgme_widget_message_grouped_wrap">
              <a class="tgme_widget_message_photo_wrap" href="https://t.me/chan/200?single" style="background-image:url('https://cdn1.telesco.pe/file/p1.jpg')"></a>
              <a class="tgme_widget_message_video_player" href="https://t.me/chan/201?single">
                <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn1.telesco.pe/file/v2_th.jpg')"></i>
                <video><source src="https://cdn1.telesco.pe/file/v2.mp4" type="video/mp4"></video>
              </a>
              <a class="tgme_widget_message_photo_wrap" href="https://t.me/chan/202?single" style="background-image:url('https://cdn1.telesco.pe/file/p3.png')"></a>
            </div>
            <div class="tgme_widget_message_text">Mixed album</div>
          </div>
        </div>
        """
        res_all, _ = parse_telegram_html(html, "chan", "200", single_mode=False)
        assert res_all is not None
        self.assertEqual([a.kind for a in res_all.assets], ["image", "video", "image"])
        self.assertEqual(
            [a.urls[0] for a in res_all.assets],
            [
                "https://cdn1.telesco.pe/file/p1.jpg",
                "https://cdn1.telesco.pe/file/v2.mp4",
                "https://cdn1.telesco.pe/file/p3.png",
            ],
        )
        self.assertEqual(res_all.assets[2].default_ext, ".png")

        res_single, _ = parse_telegram_html(html, "chan", "201", single_mode=True)
        assert res_single is not None
        self.assertEqual(len(res_single.assets), 1)
        self.assertEqual(res_single.assets[0].kind, "video")
        self.assertEqual(res_single.assets[0].urls[0], "https://cdn1.telesco.pe/file/v2.mp4")

    def test_extract_channel_fallback_isolates_exact_post(self):
        channel_html = """
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message" data-post="news/9">
            <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.telesco.pe/file/wrong.jpg')"></a>
          </div>
        </div>
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message" data-post="news/10">
            <div class="tgme_widget_message_author"><a class="tgme_widget_message_owner_name">News Channel</a></div>
            <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.telesco.pe/file/right10.jpg')"></a>
            <div class="tgme_widget_message_text">Target post 10</div>
          </div>
        </div>
        """
        client = _FakeTgClient(
            {
                "https://t.me/news/10?embed=1&mode=tme": "<html><body>empty embed</body></html>",
                "https://t.me/s/news/10": channel_html,
            }
        )
        res = extract("https://t.me/news/10", client, Config())
        self.assertEqual(res.platform, "telegram")
        self.assertEqual(res.title, "Target post 10")
        self.assertEqual(res.assets[0].urls, ["https://cdn.telesco.pe/file/right10.jpg"])

    def test_too_big_video_deleted_post_og_fallback_and_proxy_hint(self):
        too_big_html = """
        <div class="tgme_widget_message" data-post="chan/55">
          <a class="tgme_widget_message_video_player">
            <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn.telesco.pe/file/big_th.jpg')"></i>
            <div class="message_media_not_supported_label">Media is too big</div>
          </a>
        </div>
        """
        c_big = _FakeTgClient(
            {
                "https://t.me/chan/55?embed=1&mode=tme": too_big_html,
                "https://t.me/s/chan/55": too_big_html,
            }
        )
        with self.assertRaises(ExtractionError) as ctx_big:
            extract_telegram("https://t.me/chan/55", c_big, Config())
        self.assertIn("体积较大", str(ctx_big.exception))

        deleted_html = '<div class="tgme_widget_message_error">Post not found</div>'
        c_del = _FakeTgClient(
            {
                "https://t.me/chan/56?embed=1&mode=tme": deleted_html,
                "https://t.me/s/chan/56": deleted_html,
            }
        )
        with self.assertRaises(ExtractionError) as ctx_del:
            extract_telegram("https://t.me/chan/56", c_del, Config())
        self.assertIn("未找到", str(ctx_del.exception))

        c_og = _FakeTgClient(
            {
                "https://t.me/chan/57?embed=1&mode=tme": "<html></html>",
                "https://t.me/s/chan/57": "<html></html>",
                "https://t.me/chan/57": (
                    '<meta property="og:title" content="Chan Title">'
                    '<meta property="og:description" content="OG Photo Post">'
                    '<meta property="og:image" content="https://cdn4.telesco.pe/file/og57.jpg">'
                ),
            }
        )
        res_og = extract_telegram("https://t.me/chan/57", c_og, Config())
        self.assertEqual(res_og.assets[0].urls, ["https://cdn4.telesco.pe/file/og57.jpg"])
        self.assertEqual(res_og.title, "OG Photo Post")

        c_timeout = _FakeTgClient(
            {
                "https://t.me/chan/58?embed=1&mode=tme": HttpError("timed out"),
                "https://t.me/s/chan/58": HttpError("timed out"),
                "https://t.me/chan/58": HttpError("timed out"),
            }
        )
        with self.assertRaises(ExtractionError) as ctx_to:
            extract_telegram("https://t.me/chan/58", c_timeout, Config())
        self.assertIn("代理", str(ctx_to.exception))

    def test_web_ui_tokens_present(self):
        html = INDEX_HTML_BYTES.decode("utf-8")
        for token in ("pc-tg", ".badge.tg", "act-tg", "telegram.me", "telegram.dog", "t.me"):
            self.assertIn(token, html)

    def test_parallel_race_protected_notice_and_config_cache(self):
        import tempfile
        import time
        from pathlib import Path
        from unittest.mock import patch
        from media_grab.config import load_config
        from media_grab.http_client import HttpClient

        # 1. Protected/no-forwards message gives clear Chinese explanation
        prot_html = (
            '<div class="tgme_widget_message" data-post="chan/77">'
            '<div class="message_media_not_supported_label">Saving content is not allowed</div>'
            '</div>'
        )
        c_prot = _FakeTgClient(
            {
                "https://t.me/chan/77?embed=1&mode=tme": prot_html,
                "https://t.me/s/chan/77": prot_html,
            }
        )
        with self.assertRaises(ExtractionError) as ctx_p:
            extract_telegram("https://t.me/chan/77", c_prot, Config())
        self.assertIn("禁止保存", str(ctx_p.exception))

        # 2. Parallel race on real HttpClient returns fast winning leg immediately without waiting on slow leg
        cfg = Config(timeout=25)
        real_client = HttpClient(cfg)
        fast_html = (
            '<div class="tgme_widget_message" data-post="race/88">'
            '<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.telesco.pe/file/fast.jpg\')"></a>'
            '</div>'
        )

        def fake_get(url, **kwargs):
            if "?embed=1" in url:
                time.sleep(0.35)
                raise HttpError("slow embed")
            return HttpResponse(200, url, {"content-type": "text/html"}, fast_html.encode("utf-8"))

        t0 = time.monotonic()
        with patch.object(real_client, "get", side_effect=fake_get):
            r_fast = extract_telegram("https://t.me/race/88", real_client, cfg)
        elapsed = time.monotonic() - t0
        self.assertEqual(r_fast.assets[0].urls, ["https://cdn.telesco.pe/file/fast.jpg"])
        self.assertLess(elapsed, 0.25)

        # 3. load_config caches parsed Config and invalidates cleanly when config.json changes
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            c1 = load_config(cdir)
            c2 = load_config(cdir)
            self.assertIs(c1, c2)
            # Modify config.json -> must invalidate cache and return updated value
            cfg_file = cdir / "config.json"
            raw = cfg_file.read_text(encoding="utf-8").replace('"bilibili_cookie": ""', '"bilibili_cookie": "SESSDATA=new"')
            cfg_file.write_text(raw, encoding="utf-8")
            c3 = load_config(cdir)
            self.assertIsNot(c3, c2)
            self.assertEqual(c3.bilibili_cookie, "SESSDATA=new")


if __name__ == "__main__":
    unittest.main(verbosity=2)
