"""Offline unit tests for Bilibili and generic webpage extractors."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from media_grab.cli import save_cookie_to_config
from media_grab.config import Config, load_config
from media_grab.extractors import ExtractionError, extract
from media_grab.extractors import bilibili as bili_mod
from media_grab.extractors.bilibili import (
    _compute_mixin_key,
    _sign_wbi_params,
    extract_bilibili,
    parse_bilibili_playurl,
)
from media_grab.extractors.generic import extract_generic, parse_generic_html
from media_grab.http_client import HttpClient, HttpError, HttpResponse, MediaStream
from media_grab.utils import detect_platform, extract_url, guess_ext_from_bytes
from media_grab.web import INDEX_HTML_BYTES, _save_web_config


class _FakeClient:
    """Minimal deterministic HTTP fake supporting GET routes and direct media probes."""

    def __init__(self, routes: Dict[str, Any], media_probe: Optional[Dict[str, tuple]] = None):
        self.routes = routes
        self.media_probe = media_probe or {}
        self.calls: List[tuple] = []

    def get(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        mobile: bool = False,
        follow_redirects: bool = True,
        timeout: Optional[int] = None,
    ) -> HttpResponse:
        self.calls.append((url, mobile, follow_redirects))
        # Match exact (url, mobile) first, then exact url, then prefix match
        entry = None
        if (url, mobile) in self.routes:
            entry = self.routes[(url, mobile)]
        elif url in self.routes:
            entry = self.routes[url]
        else:
            for k, v in self.routes.items():
                if isinstance(k, tuple):
                    if k[1] == mobile and url.startswith(k[0]):
                        entry = v
                        break
                elif isinstance(k, str) and url.startswith(k):
                    entry = v
                    break
        if entry is None:
            raise HttpError(f"Unmocked URL: {url}")
        if isinstance(entry, Exception):
            raise entry
        if callable(entry):
            return entry(url, headers or {}, mobile, follow_redirects)
        return entry

    def open_media_candidates(
        self,
        urls: List[str],
        default_ext: str = ".bin",
        expected_prefix: str = "",
        headers: Optional[Dict[str, str]] = None,
        mobile: bool = False,
        range_header: str = "",
    ) -> MediaStream:
        for u in urls:
            if u in self.media_probe:
                ct, ext = self.media_probe[u]
                return MediaStream(
                    resp=None,
                    first_chunk=b"",
                    ext=ext,
                    content_type=ct,
                    status=206,
                    content_length="1024",
                    content_range="bytes 0-63/1024",
                    accept_ranges="bytes",
                    winning_url=u,
                )
        raise HttpError("Direct probe miss")


def _resp(body: str, url: str = "https://example.com/", status: int = 200, headers: Optional[Dict[str, str]] = None) -> HttpResponse:
    hdrs = {"content-type": "text/html; charset=utf-8"}
    if headers:
        hdrs.update({k.lower(): v for k, v in headers.items()})
    return HttpResponse(url=url, status=status, headers=hdrs, body=body.encode("utf-8"))


class TestBilibiliExtractor(unittest.TestCase):
    def setUp(self):
        # Clear WBI cache before each test for deterministic isolation
        bili_mod._WBI_CACHE["key"] = ""
        bili_mod._WBI_CACHE["expires_at"] = 0.0

    def test_detect_platform_and_extract_url_bilibili(self):
        self.assertEqual(detect_platform("https://www.bilibili.com/video/BV1GJ411x7h7"), "bilibili")
        self.assertEqual(detect_platform("https://m.bilibili.com/video/av170001"), "bilibili")
        self.assertEqual(detect_platform("https://b23.tv/abc1234"), "bilibili")
        self.assertEqual(detect_platform("https://bili2233.cn/xyz"), "bilibili")
        self.assertIsNone(detect_platform("https://unknown-video-site.example/watch/1"))

        share = "【超清测试视频-哔哩哔哩】 https://b23.tv/Demo123 另有 https://example.com/ad"
        self.assertEqual(extract_url(share), "https://b23.tv/Demo123")

    def test_wbi_signing_deterministic(self):
        img = "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png"
        sub = "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"
        mk = _compute_mixin_key(img, sub)
        self.assertEqual(len(mk), 32)
        self.assertEqual(mk, "ea1db124af3c7062474693fa704f4ff8")

        qs = _sign_wbi_params({"bvid": "BV1GJ411x7h7", "cid": 123, "note": "a!b'c(d)*"}, mk, wts=1700000000)
        self.assertIn("note=abcd", qs)
        expected_base = "bvid=BV1GJ411x7h7&cid=123&note=abcd&wts=1700000000"
        expected_rid = hashlib.md5((expected_base + mk).encode("utf-8")).hexdigest()
        self.assertEqual(qs, f"{expected_base}&w_rid={expected_rid}")

    def test_parse_bilibili_playurl_single_and_multipage_and_dash_error(self):
        view = {
            "bvid": "BV1Test123456",
            "title": "主标题",
            "owner": {"name": "UP主"},
            "pic": "http://i0.hdslb.com/bfs/archive/cover.jpg",
            "pages": [
                {"cid": 101, "part": "第一集"},
                {"cid": 102, "part": "第二集"},
            ],
        }
        play = {
            "durl": [
                {
                    "url": "http://upos-sz-mirrorcos.bilivideo.com/v/p2.mp4?token=1",
                    "backup_url": ["http://upos-hz-mirrorakam.akamaized.net/v/p2_bak.mp4"],
                }
            ]
        }
        res = parse_bilibili_playurl(view, play, page_num=2)
        self.assertEqual(res.platform, "bilibili")
        self.assertEqual(res.item_id, "BV1Test123456")
        self.assertEqual(res.title, "主标题 P2 第二集")
        self.assertEqual(res.author, "UP主")
        self.assertEqual(len(res.assets), 1)
        self.assertEqual(res.assets[0].urls[0], "https://upos-sz-mirrorcos.bilivideo.com/v/p2.mp4?token=1")
        self.assertEqual(res.assets[0].urls[1], "https://upos-hz-mirrorakam.akamaized.net/v/p2_bak.mp4")
        self.assertEqual(res.assets[0].thumb_urls, ["https://i0.hdslb.com/bfs/archive/cover.jpg"])
        self.assertIn("bilibili.com", res.assets[0].headers["Referer"])

        with self.assertRaises(ExtractionError) as ctx:
            parse_bilibili_playurl(view, {"dash": {"video": []}})
        self.assertIn("DASH", str(ctx.exception))

    def test_extract_bilibili_shortlink_wbi_flow(self):
        nav_json = json.dumps(
            {
                "code": 0,
                "data": {
                    "wbi_img": {
                        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                    }
                },
            }
        )
        view_json = json.dumps(
            {
                "code": 0,
                "data": {
                    "bvid": "BV1GJ411x7h7",
                    "aid": 80433022,
                    "cid": 137649199,
                    "title": "短链测试视频",
                    "pic": "http://i0.hdslb.com/bfs/archive/pic.jpg",
                    "owner": {"name": "测试君"},
                    "pages": [{"cid": 137649199, "part": "P1"}, {"cid": 222333, "part": "高清分P"}],
                },
            }
        )
        play_json = json.dumps(
            {
                "code": 0,
                "data": {
                    "quality": 64,
                    "durl": [{"url": "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/p2.mp4"}],
                },
            }
        )

        client = _FakeClient(
            {
                "https://b23.tv/ShortBV": _resp(
                    "",
                    url="https://b23.tv/ShortBV",
                    status=302,
                    headers={"location": "https://www.bilibili.com/video/BV1GJ411x7h7?p=2"},
                ),
                "https://api.bilibili.com/x/web-interface/view?bvid=BV1GJ411x7h7": _resp(
                    view_json, headers={"content-type": "application/json"}
                ),
                "https://api.bilibili.com/x/web-interface/nav": _resp(
                    nav_json, headers={"content-type": "application/json"}
                ),
                "https://api.bilibili.com/x/player/wbi/playurl?": _resp(
                    play_json, headers={"content-type": "application/json"}
                ),
            }
        )

        res = extract("https://b23.tv/ShortBV", client, Config())
        self.assertEqual(res.platform, "bilibili")
        self.assertEqual(res.title, "短链测试视频 P2 高清分P")
        self.assertEqual(res.assets[0].urls[0], "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/p2.mp4")
        # Verify WBI playurl requested cid=222333 (page 2)
        wbi_calls = [u for u, _, _ in client.calls if "/x/player/wbi/playurl?" in u]
        self.assertEqual(len(wbi_calls), 1)
        self.assertIn("cid=222333", wbi_calls[0])
        self.assertIn("w_rid=", wbi_calls[0])

    def test_extract_bilibili_fallback_legacy_and_html_playinfo(self):
        view_json = json.dumps(
            {
                "code": 0,
                "data": {
                    "bvid": "BV1Fallbk01a",
                    "aid": 12345,
                    "cid": 555666,
                    "title": "回退测试",
                    "owner": {"name": "作者"},
                    "pages": [{"cid": 555666, "part": "P1"}],
                },
            }
        )
        play_html = (
            '<html><script>window.__playinfo__={"code":0,"data":{"durl":[{"url":"https://cdn.bilivideo.com/ssr.mp4"}]}};</script></html>'
        )
        client = _FakeClient(
            {
                "https://api.bilibili.com/x/web-interface/view?bvid=BV1Fallbk01a": _resp(
                    view_json, headers={"content-type": "application/json"}
                ),
                "https://api.bilibili.com/x/web-interface/nav": _resp(
                    '{"code":-400}', headers={"content-type": "application/json"}
                ),
                "https://api.bilibili.com/x/player/playurl?": _resp(
                    '{"code":-403,"message":"blocked"}', headers={"content-type": "application/json"}
                ),
                "https://www.bilibili.com/video/BV1Fallbk01a/": _resp(play_html),
            }
        )
        res = extract_bilibili("https://www.bilibili.com/video/BV1Fallbk01a", client, Config())
        self.assertEqual(res.assets[0].urls, ["https://cdn.bilivideo.com/ssr.mp4"])

    def test_extract_bilibili_bangumi_and_opus_generic_fallback(self):
        season_json = json.dumps(
            {
                "code": 0,
                "result": {
                    "title": "测试番剧",
                    "cover": "http://i0.hdslb.com/bfs/bangumi/s.jpg",
                    "episodes": [
                        {"id": 9001, "cid": 777001, "long_title": "第一话 启程", "cover": "http://i0.hdslb.com/bfs/bangumi/e1.jpg"}
                    ],
                },
            }
        )
        pgc_play = json.dumps(
            {
                "code": 0,
                "result": {"durl": [{"url": "https://cdn.bilivideo.com/pgc/ep9001.mp4"}]},
            }
        )
        client = _FakeClient(
            {
                "https://api.bilibili.com/pgc/view/web/season?ep_id=9001": _resp(
                    season_json, headers={"content-type": "application/json"}
                ),
                "https://api.bilibili.com/pgc/player/web/playurl?": _resp(
                    pgc_play, headers={"content-type": "application/json"}
                ),
                "https://www.bilibili.com/opus/88888": _resp(
                    '<html><head><meta property="og:title" content="B站动态图文"><meta property="og:image" content="https://i0.hdslb.com/bfs/opus/1.jpg"></head></html>',
                    url="https://www.bilibili.com/opus/88888",
                ),
            }
        )
        bres = extract_bilibili("https://www.bilibili.com/bangumi/play/ep9001", client, Config())
        self.assertEqual(bres.platform, "bilibili")
        self.assertEqual(bres.item_id, "ep9001")
        self.assertIn("第一话", bres.title)
        self.assertEqual(bres.assets[0].urls, ["https://cdn.bilivideo.com/pgc/ep9001.mp4"])

        ores = extract_bilibili("https://www.bilibili.com/opus/88888", client, Config())
        self.assertEqual(ores.platform, "generic")
        self.assertEqual(ores.title, "B站动态图文")
        self.assertEqual(ores.assets[0].kind, "image")


class TestGenericExtractor(unittest.TestCase):
    def test_guess_ext_from_bytes_webm_and_m4v(self):
        self.assertEqual(guess_ext_from_bytes(b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81", ""), ".webm")
        self.assertEqual(guess_ext_from_bytes(b"unknown", "video/webm; codecs=vp9"), ".webm")
        self.assertEqual(guess_ext_from_bytes(b"unknown", "video/x-m4v"), ".mp4")

    def test_direct_media_fast_path_and_content_type_video(self):
        client = _FakeClient(
            {
                "https://cdn.example.org/stream/get?id=42": _resp(
                    "binary",
                    url="https://cdn.example.org/stream/get?id=42",
                    headers={"content-type": "video/mp4"},
                ),
            },
            media_probe={"https://cdn.example.org/files/movie.webm": ("video/webm", ".webm")},
        )
        res1 = extract("https://cdn.example.org/files/movie.webm", client, Config())
        self.assertEqual(res1.platform, "generic")
        self.assertEqual(res1.assets[0].kind, "video")
        self.assertEqual(res1.assets[0].default_ext, ".webm")
        # Fast path should not have issued a full HTML GET
        self.assertEqual(client.calls, [])

        res2 = extract("https://cdn.example.org/stream/get?id=42", client, Config())
        self.assertEqual(res2.platform, "generic")
        self.assertEqual(res2.assets[0].kind, "video")
        self.assertEqual(res2.assets[0].default_ext, ".mp4")

    def test_parse_html5_video_ranking_and_poster(self):
        html = """
        <html>
          <head><title>演示页面</title></head>
          <body>
            <video poster="/img/poster.jpg">
              <source src="/v/clip_480p.mp4" label="480p" type="video/mp4">
              <source src="/v/clip_preview_1080p.mp4" label="preview" type="video/mp4">
              <source src="/v/clip_1080p.webm" size="1080" type="video/webm">
              <source src="/v/clip_1080p.mp4" size="1080" type="video/mp4">
            </video>
          </body>
        </html>
        """
        res, _, saw_hls = parse_generic_html(html, "https://video.example.org/watch/1")
        self.assertIsNotNone(res)
        self.assertFalse(saw_hls)
        assert res is not None
        self.assertEqual(res.title, "演示页面")
        self.assertEqual(res.assets[0].urls[0], "https://video.example.org/v/clip_1080p.mp4")
        self.assertEqual(res.assets[0].urls[1], "https://video.example.org/v/clip_1080p.webm")
        self.assertEqual(res.assets[0].urls[-1], "https://video.example.org/v/clip_preview_1080p.mp4")
        self.assertEqual(res.assets[0].thumb_urls, ["https://video.example.org/img/poster.jpg"])

    def test_parse_og_jsonld_and_inline_escaped_js(self):
        html_ld = """
        <html><head>
          <meta property="og:title" content="JSON-LD 视频">
          <script type="application/ld+json">
            {"@context":"https://schema.org","@type":"VideoObject","name":"备用名","author":{"name":"创作者"},"contentUrl":"https://cdn.example.org/ld_720p.mp4","thumbnailUrl":"https://cdn.example.org/th.jpg"}
          </script>
        </head></html>
        """
        res_ld, _, _ = parse_generic_html(html_ld, "https://site.example.org/p/1")
        assert res_ld is not None
        self.assertEqual(res_ld.title, "JSON-LD 视频")
        self.assertEqual(res_ld.author, "创作者")
        self.assertEqual(res_ld.assets[0].urls, ["https://cdn.example.org/ld_720p.mp4"])

        # Single-quoted JS with adjacent URLs & escaped slashes/ampersands
        html_js = (
            "<script>var a='https://img.example.org/a.jpg', "
            "v='https:\\/\\/cdn.example.org\\/media\\/demo.mp4?k=1\\u0026sig=xyz', "
            "b='https://img.example.org/b.png';</script>"
        )
        res_js, _, _ = parse_generic_html(html_js, "https://site.example.org/p/2")
        assert res_js is not None
        self.assertEqual(res_js.assets[0].urls, ["https://cdn.example.org/media/demo.mp4?k=1&sig=xyz"])

    def test_iframe_follow_and_mobile_ua_fallback(self):
        outer = (
            '<html><head><meta property="og:title" content="外层文章标题"></head>'
            '<body><iframe src="https://player.example.org/embed/9"></iframe></body></html>'
        )
        inner = '<html><body><video src="https://cdn.example.org/embed_1080.mp4"></video></body></html>'
        client = _FakeClient(
            {
                "https://blog.example.org/post/9": _resp(outer, url="https://blog.example.org/post/9"),
                "https://player.example.org/embed/9": _resp(inner, url="https://player.example.org/embed/9"),
            }
        )
        res = extract_generic("https://blog.example.org/post/9", client, Config())
        self.assertEqual(res.title, "外层文章标题")
        self.assertEqual(res.assets[0].urls, ["https://cdn.example.org/embed_1080.mp4"])

        # Mobile UA fallback
        mclient = _FakeClient(
            {
                ("https://h5.example.org/v/1", False): _resp("<html><body>Desktop requires app</body></html>", url="https://h5.example.org/v/1"),
                ("https://h5.example.org/v/1", True): _resp('<html><body><video src="https://cdn.example.org/m_video.mp4"></video></body></html>', url="https://h5.example.org/v/1"),
            }
        )
        mres = extract_generic("https://h5.example.org/v/1", mclient, Config())
        self.assertEqual(mres.assets[0].kind, "video")
        self.assertEqual(mres.assets[0].urls, ["https://cdn.example.org/m_video.mp4"])

    def test_image_gallery_filtering_and_hls_only_error(self):
        html_imgs = """
        <html><head><title>图集页</title></head><body>
          <img class="site-logo" src="https://cdn.example.org/logo.png">
          <img width="32" height="32" src="https://cdn.example.org/small.png">
          <img src="https://cdn.example.org/vector.svg">
          <img data-original="https://cdn.example.org/photo1.jpg" src="https://cdn.example.org/placeholder.jpg">
          <img srcset="https://cdn.example.org/photo2_s.jpg 400w, https://cdn.example.org/photo2_l.jpg 1200w">
        </body></html>
        """
        res, _, _ = parse_generic_html(html_imgs, "https://gallery.example.org/1")
        assert res is not None
        self.assertEqual([a.urls[0] for a in res.assets], [
            "https://cdn.example.org/photo1.jpg",
            "https://cdn.example.org/photo2_l.jpg",
        ])

        hls_client = _FakeClient(
            {
                "https://hls.example.org/watch/1": _resp(
                    '<script>var src="https://cdn.example.org/live/index.m3u8?t=1";</script>',
                    url="https://hls.example.org/watch/1",
                )
            }
        )
        with self.assertRaises(ExtractionError) as ctx:
            extract_generic("https://hls.example.org/watch/1", hls_client, Config())
        self.assertIn("X浏览器", str(ctx.exception))
        self.assertIn(".m3u8", str(ctx.exception))

    def test_loopback_ssrf_blocked_direct_and_redirect(self):
        client = _FakeClient(
            {
                "https://evil.example.org/redir": _resp("secret", url="http://127.0.0.1:8765/api/config"),
            }
        )
        for bad in (
            "http://127.0.0.1:8765/api/config",
            "http://localhost:8765/",
            "http://[::1]:8765/",
            "https://evil.example.org/redir",
        ):
            with self.assertRaises(ExtractionError) as ctx:
                extract_generic(bad, client, Config())
            self.assertIn("回环", str(ctx.exception))


class TestBilibiliAndGenericConfigIntegration(unittest.TestCase):
    def test_cookie_config_netscape_and_web_ui_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td)
            save_cookie_to_config("bilibili", "SESSDATA=abc123; bili_jct=xyz", config_dir=cfg_dir)
            cfg = load_config(cfg_dir)
            self.assertEqual(cfg.bilibili_cookie, "SESSDATA=abc123; bili_jct=xyz")
            client = HttpClient(cfg)
            self.assertEqual(client.cookie_for_url("https://api.bilibili.com/x/player/wbi/playurl"), "SESSDATA=abc123; bili_jct=xyz")
            self.assertEqual(client.cookie_for_url("https://b23.tv/abc"), "SESSDATA=abc123; bili_jct=xyz")

            cfg2 = _save_web_config({"bilibili_cookie": "SESSDATA=updated"}, config_dir=cfg_dir)
            self.assertEqual(cfg2.bilibili_cookie, "SESSDATA=updated")

            # Netscape bilibili_cookies.txt loading
            (cfg_dir / "bilibili_cookies.txt").write_text(
                "# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tfromfile\n",
                encoding="utf-8",
            )
            cfg3 = load_config(cfg_dir)
            self.assertIn("bilibili.com", cfg3.cookies_by_domain)

        html = INDEX_HTML_BYTES.decode("utf-8")
        for token in ("pc-bili", "pc-web", ".badge.bili", ".badge.web", "biliCk", "biliSt", "bilibili_cookie"):
            self.assertIn(token, html)


if __name__ == "__main__":
    unittest.main()
