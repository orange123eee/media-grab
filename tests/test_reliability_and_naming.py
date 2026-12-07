"""Regression tests for X/Douyin reliability hardening and persistent numeric image naming."""

import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from media_grab import android as mg_android
from media_grab.config import Config
from media_grab.extractors import ExtractResult, ExtractionError, MediaAsset
from media_grab.extractors import douyin
from media_grab.extractors.douyin import _TTWID_CACHE, extract_douyin
from media_grab.extractors.x import extract_x, parse_fxtwitter_tweet
from media_grab.http_client import HttpClient, HttpError, HttpResponse
from media_grab.naming import (
    advance_image_seq_past,
    allocate_image_stems,
    get_next_image_seq,
    parse_numeric_image_stem,
    set_next_image_seq,
)
from media_grab.web import INDEX_HTML_BYTES, JobStore, ReusableThreadingHTTPServer, WebAppState, _save_job_to_output, make_handler


class HttpClientRetryTests(unittest.TestCase):
    def test_get_retries_once_on_transient_urlerror_and_502(self):
        class _Resp:
            status = 200
            headers = {"Content-Type": "application/json"}

            def geturl(self):
                return "https://api.example/ok"

            def read(self, n=-1):
                return b'{"ok":true}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = {"n": 0}

        class _FlakyNetOpener:
            def open(self, req, timeout=10):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise urllib.error.URLError("transient reset")
                return _Resp()

        client = HttpClient(Config())
        with (
            patch("media_grab.http_client.urllib.request.build_opener", return_value=_FlakyNetOpener()),
            patch("media_grab.http_client.time.sleep"),
        ):
            r = client.get("https://api.example/ok")
        self.assertEqual(r.status, 200)
        self.assertEqual(calls["n"], 2)

        calls["n"] = 0

        class _Flaky502Opener:
            def open(self, req, timeout=10):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b""))
                return _Resp()

        with (
            patch("media_grab.http_client.urllib.request.build_opener", return_value=_Flaky502Opener()),
            patch("media_grab.http_client.time.sleep"),
        ):
            r2 = client.get("https://api.example/ok")
        self.assertEqual(r2.status, 200)
        self.assertEqual(calls["n"], 2)

        # 404 is not transient and must NOT retry
        calls["n"] = 0

        class _NotFoundOpener:
            def open(self, req, timeout=10):
                calls["n"] += 1
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

        with patch("media_grab.http_client.urllib.request.build_opener", return_value=_NotFoundOpener()):
            with self.assertRaises(HttpError):
                client.get("https://api.example/missing")
        self.assertEqual(calls["n"], 1)


class XReliabilityTests(unittest.TestCase):
    def test_syndication_stripped_media_still_falls_through_to_fixupx(self):
        seen_urls = []

        class _FakeXClient:
            def get(self, url, headers=None, mobile=False, follow_redirects=True, timeout=None):
                seen_urls.append(url)
                if "cdn.syndication.twimg.com" in url:
                    # Syndication returns tweet metadata without media (common on sensitive tweets)
                    body = json.dumps({"id_str": "1234567890", "text": "sensitive post", "user": {"name": "alice"}})
                    return HttpResponse(200, url, {"content-type": "application/json"}, body.encode("utf-8"))
                if "api.fxtwitter.com" in url or "api.vxtwitter.com" in url:
                    raise HttpError("transient 502")
                if "api.fixupx.com" in url:
                    body = json.dumps(
                        {
                            "code": 200,
                            "tweet": {
                                "id": "1234567890",
                                "text": "sensitive post",
                                "author": {"name": "alice"},
                                "media": {
                                    "photos": [{"url": "https://pbs.twimg.com/media/AbcDef.jpg"}],
                                },
                            },
                        }
                    )
                    return HttpResponse(200, url, {"content-type": "application/json"}, body.encode("utf-8"))
                raise HttpError(f"unexpected {url}")

        res = extract_x("https://x.com/alice/status/1234567890", _FakeXClient(), Config())
        self.assertEqual(res.platform, "x")
        self.assertEqual(len(res.assets), 1)
        self.assertEqual(res.assets[0].kind, "image")
        self.assertTrue(any("api.fixupx.com" in u for u in seen_urls))

    def test_fxtwitter_empty_media_dict_falls_through_to_quote_and_none_bitrate_safe(self):
        payload = {
            "tweet": {
                "id": "999",
                "text": "reposting this",
                "author": {"name": "bob"},
                "media": {},
                "quote": {
                    "text": "original clip",
                    "media": {
                        "videos": [
                            {
                                "url": "https://video.twimg.com/ext_tw_video/1/pu/vid/720x1280/a.mp4",
                                "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/1/img.jpg",
                                "variants": [
                                    {"content_type": "video/mp4", "bitrate": None, "url": "https://video.twimg.com/a_low.mp4"},
                                    {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://video.twimg.com/a_hi.mp4"},
                                ],
                            }
                        ]
                    },
                },
            }
        }
        res = parse_fxtwitter_tweet(payload, "999")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res.assets[0].kind, "video")
        self.assertEqual(res.assets[0].urls[0], "https://video.twimg.com/a_hi.mp4")


class DouyinReliabilityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_cfg = os.environ.get("MEDIA_GRAB_CONFIG_DIR")
        os.environ["MEDIA_GRAB_CONFIG_DIR"] = self._tmp.name
        _TTWID_CACHE["value"] = ""
        _TTWID_CACHE["expires_at"] = 0.0

    def tearDown(self):
        if self._old_cfg is None:
            os.environ.pop("MEDIA_GRAB_CONFIG_DIR", None)
        else:
            os.environ["MEDIA_GRAB_CONFIG_DIR"] = self._old_cfg
        self._tmp.cleanup()

    def _full_html(self, aweme_id: str, title: str = "恢复成功") -> bytes:
        payload = {
            "loaderData": {
                "video_(id)/page": {
                    "videoInfoRes": {
                        "item_list": [
                            {
                                "aweme_id": aweme_id,
                                "desc": title,
                                "author": {"nickname": "作者"},
                                "video": {
                                    "play_addr": {
                                        "url_list": [f"https://aweme.snssdk.com/aweme/v1/play/?video_id=v_{aweme_id}"]
                                    }
                                },
                            }
                        ]
                    }
                }
            }
        }
        return f"<script>window._ROUTER_DATA = {json.dumps(payload, ensure_ascii=False)}</script>".encode("utf-8")

    def _shell_html(self, filter_reason: str = "") -> bytes:
        info = {}
        if filter_reason:
            info["filter_list"] = [{"filter_reason": filter_reason}]
        payload = {"loaderData": {"video_(id)/page": {"videoInfoRes": info}}}
        return f"<script>window._ROUTER_DATA = {json.dumps(payload)}</script>".encode("utf-8")

    def test_primary_http_error_falls_through_to_fallback(self):
        aid = "7711223344556677889"
        cfg = Config()
        client = HttpClient(cfg)
        calls = []

        def fake_get(url, headers=None, mobile=False, follow_redirects=True, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                raise HttpError("connection reset on first hop")
            if "/aweme/v1/feed/" in url:
                body = json.dumps(
                    {
                        "aweme_list": [
                            {
                                "aweme_id": aid,
                                "desc": "容错恢复",
                                "author": {"nickname": "u"},
                                "video": {"play_addr": {"url_list": ["https://cdn.example/v.mp4"]}},
                            }
                        ]
                    }
                )
                return HttpResponse(200, url, {}, body.encode("utf-8"))
            return HttpResponse(200, url, {}, self._shell_html())

        with (
            patch.object(client, "get", side_effect=fake_get),
            patch.object(douyin, "_register_ttwid", return_value=""),
        ):
            res = extract_douyin(f"https://www.douyin.com/video/{aid}", client, cfg)
        self.assertEqual(res.title, "容错恢复")
        self.assertGreaterEqual(len(calls), 2)

    def test_expired_user_cookie_ttwid_retries_anonymously(self):
        aid = "7722334455667788990"
        cfg = Config(douyin_cookie="ttwid=expired_user_tok; sessionid=old")
        client = HttpClient(cfg)
        seen_cookies = []

        def fake_get(url, headers=None, mobile=False, follow_redirects=True, **kwargs):
            ck = (headers or {}).get("Cookie", "")
            seen_cookies.append((url, ck))
            if ck == "ttwid=fresh_anon_tok":
                return HttpResponse(200, url, {}, self._full_html(aid, "匿名刷新成功"))
            return HttpResponse(200, f"https://www.iesdouyin.com/share/video/{aid}/", {}, self._shell_html())

        with (
            patch.object(client, "get", side_effect=fake_get),
            patch.object(douyin, "_register_ttwid", return_value="fresh_anon_tok"),
        ):
            res = extract_douyin(f"https://www.douyin.com/video/{aid}", client, cfg)
        self.assertEqual(res.title, "匿名刷新成功")
        self.assertTrue(any(ck == "ttwid=fresh_anon_tok" for _, ck in seen_cookies))

    def test_note_share_fallback_and_filter_reason_messages(self):
        aid = "7733445566778899001"
        cfg = Config()
        client = HttpClient(cfg)
        seen = []

        def fake_get(url, headers=None, mobile=False, follow_redirects=True, **kwargs):
            seen.append(url)
            if "/share/note/" in url:
                return HttpResponse(200, url, {}, self._full_html(aid, "图集笔记命中"))
            return HttpResponse(200, f"https://www.iesdouyin.com/share/video/{aid}/", {}, self._shell_html())

        with (
            patch.object(client, "get", side_effect=fake_get),
            patch.object(douyin, "_register_ttwid", return_value="tok1"),
        ):
            res = extract_douyin(f"https://www.douyin.com/video/{aid}", client, cfg)
        self.assertEqual(res.title, "图集笔记命中")
        self.assertTrue(any("/share/note/" in u for u in seen))

        # Private work returns actionable filter_reason message
        def fake_private(url, headers=None, mobile=False, follow_redirects=True, **kwargs):
            if "/aweme/v1/feed/" in url or "/iteminfo/" in url:
                return HttpResponse(200, url, {}, b"{}")
            return HttpResponse(200, f"https://www.iesdouyin.com/share/video/{aid}/", {}, self._shell_html("status_self_see"))

        with (
            patch.object(client, "get", side_effect=fake_private),
            patch.object(douyin, "_register_ttwid", return_value=""),
        ):
            with self.assertRaises(ExtractionError) as ctx:
                extract_douyin(f"https://www.douyin.com/video/{aid}", client, cfg)
        self.assertIn("私密", str(ctx.exception))


class PersistentNumericImageNamingTests(unittest.TestCase):
    def tearDown(self):
        mg_android.set_image_seq_floor_provider(None)
        mg_android.set_gallery_exporter(None)

    def test_persistence_across_restarts_collision_avoidance_and_timestamp_ignore(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            out_dir = Path(td) / "DCIM"
            out_dir.mkdir(parents=True)

            # Timestamps and dates (>= 1_000_000) must NOT inflate the numeric counter
            (out_dir / "1733541234567.jpg").write_bytes(b"ts")
            (out_dir / "20261207.png").write_bytes(b"date")
            self.assertEqual(parse_numeric_image_stem("1733541234567.jpg"), 0)
            self.assertEqual(parse_numeric_image_stem("07.jpg"), 7)

            # Fresh allocation starts at 01, 02, 03
            self.assertEqual(allocate_image_stems(3, config_dir=cfg_dir, output_dir=out_dir), ["01", "02", "03"])
            # Persisted across restarts -> next starts at 04
            self.assertEqual(get_next_image_seq(config_dir=cfg_dir, output_dir=out_dir), 4)
            self.assertEqual(allocate_image_stems(2, config_dir=cfg_dir, output_dir=out_dir), ["04", "05"])

            # Existing numeric image on disk (e.g. 09.png) pushes next above it -> 10, 11
            (out_dir / "09.png").write_bytes(b"existing")
            self.assertEqual(allocate_image_stems(2, config_dir=cfg_dir, output_dir=out_dir), ["10", "11"])

            # External Android MediaStore floor provider (e.g. 98) pushes next -> 99, 100, 101
            mg_android.set_image_seq_floor_provider(lambda: 98)
            self.assertEqual(allocate_image_stems(3, config_dir=cfg_dir, output_dir=out_dir), ["99", "100", "101"])
            mg_android.set_image_seq_floor_provider(None)

            # advance_image_seq_past & manual set_next_image_seq
            self.assertEqual(advance_image_seq_past(120, config_dir=cfg_dir), 121)
            self.assertEqual(allocate_image_stems(1, config_dir=cfg_dir), ["121"])
            self.assertEqual(set_next_image_seq(500, config_dir=cfg_dir), 500)
            self.assertEqual(get_next_image_seq(config_dir=cfg_dir), 500)

    def test_parallel_batch_save_preserves_visual_order_and_gallery_export_order(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            out_dir = Path(td) / "out"
            cfg = Config(output_dir=out_dir, max_workers=4)

            res = ExtractResult(
                platform="xiaohongshu",
                item_id="ord1",
                title="顺序验证",
                author="u",
                assets=[
                    MediaAsset(kind="image", urls=["https://img.example/slow1.jpg"], default_ext=".jpg"),
                    MediaAsset(kind="live_video", urls=["https://vid.example/live1.mp4"], default_ext=".mp4"),
                    MediaAsset(kind="image", urls=["https://img.example/fast2.jpg"], default_ext=".jpg"),
                    MediaAsset(kind="image", urls=["https://img.example/fast3.jpg"], default_ext=".jpg"),
                ],
            )
            store = JobStore()
            job = store.put_result(res)

            class _OrderedFakeClient:
                def download_candidates(self, urls, dest_dir, stem, default_ext, **kwargs):
                    # Deliberately make image #1 slowest so worker completion order is reversed
                    if "slow1" in urls[0]:
                        time.sleep(0.08)
                    elif "fast2" in urls[0]:
                        time.sleep(0.03)
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    p = dest_dir / f"{stem}{default_ext}"
                    p.write_bytes(urls[0].encode("utf-8"))
                    return p

            exported_order = []
            mg_android.set_gallery_exporter(
                lambda p: exported_order.append((p.name, p.read_bytes().decode("utf-8"))),
                display_dir="DCIM/MediaGrab",
            )
            saved, errs = _save_job_to_output(job, store, _OrderedFakeClient(), cfg, config_dir=cfg_dir)
            self.assertEqual(errs, [])
            self.assertEqual(len(saved), 4)
            # Export order and filenames strictly match visual order (01, 01_live, 02, 03)
            self.assertEqual(
                exported_order,
                [
                    ("01.jpg", "https://img.example/slow1.jpg"),
                    ("01_live.mp4", "https://vid.example/live1.mp4"),
                    ("02.jpg", "https://img.example/fast2.jpg"),
                    ("03.jpg", "https://img.example/fast3.jpg"),
                ],
            )

            # Simulate App restart: brand-new JobStore & next batch continues at 04, 05!
            mg_android.set_gallery_exporter(None)
            store2 = JobStore()
            job2 = store2.put_result(
                ExtractResult(
                    platform="x",
                    item_id="ord2",
                    title="重启续接",
                    author="u",
                    assets=[
                        MediaAsset(kind="image", urls=["https://img.example/next4.jpg"], default_ext=".jpg"),
                        MediaAsset(kind="video", urls=["https://vid.example/clip.mp4"], default_ext=".mp4"),
                    ],
                )
            )
            saved2, errs2 = _save_job_to_output(job2, store2, _OrderedFakeClient(), cfg, config_dir=cfg_dir)
            self.assertEqual(errs2, [])
            self.assertEqual(saved2[0].name, "04.jpg")
            # Standalone video keeps descriptive name
            self.assertTrue(saved2[1].name.startswith("x_") and saved2[1].name.endswith(".mp4"))

    def test_web_config_api_next_image_seq_and_ui_tokens(self):
        import urllib.request

        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td)
            state = WebAppState(config_dir=cfg_dir)
            srv = ReusableThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=5) as r:
                    c1 = json.loads(r.read().decode("utf-8"))
                self.assertEqual(c1["next_image_seq"], 1)

                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/config",
                    data=json.dumps({"next_image_seq": 42}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r2:
                    self.assertTrue(json.loads(r2.read().decode("utf-8"))["ok"])

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=5) as r3:
                    c2 = json.loads(r3.read().decode("utf-8"))
                self.assertEqual(c2["next_image_seq"], 42)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

        html = INDEX_HTML_BYTES.decode("utf-8")
        for token in ("errRetryBtn", "errCopyBtn", "nextSeqInp", "nextSeqSt", "next_image_seq"):
            self.assertIn(token, html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
