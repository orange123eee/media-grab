"""Unit tests for dual-track updater, HLS/DASH muxing, WebView sniffer, and diagnostics APIs."""

import hashlib
import importlib.util
import io
import json
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from media_grab import android as mg_android
from media_grab.config import Config
from media_grab.extractors import ExtractResult, MediaAsset
from media_grab.extractors.bilibili import extract_bilibili, parse_bilibili_playurl
from media_grab.extractors.generic import extract_generic
from media_grab.hls import download_dash_to_mp4, download_hls_to_mp4, is_hls_url, parse_m3u8
from media_grab.http_client import HttpError, HttpResponse
from media_grab.updater import classify_update, install_core_bundle_bytes, rollback_hot_core
from media_grab.web import INDEX_HTML_BYTES, ReusableThreadingHTTPServer, WebAppState, make_handler


def _make_zip_bytes(entries: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


class DualTrackUpdaterTests(unittest.TestCase):
    def test_classify_update_core_vs_apk_vs_none(self):
        local = {"core_code": 108, "apk_code": 108, "native_shell_version": 2, "can_hot_update": True}

        # Same native shell, higher core_code -> tiny core hot-update
        r_core = classify_update(
            local,
            {
                "core_code": 109,
                "core_version": "1.0.9",
                "core_url": "https://github.com/orange123eee/media-grab/releases/download/latest/core-bundle.zip",
                "apk_code": 109,
                "apk_version": "1.0.9",
                "apk_url": "https://github.com/orange123eee/media-grab/releases/download/latest/MediaGrab-arm64-v8a.apk",
                "native_shell_version": 2,
            },
        )
        self.assertTrue(r_core["has_update"])
        self.assertEqual(r_core["update_kind"], "core")

        # Higher native shell -> native APK update
        r_apk = classify_update(
            local,
            {
                "core_code": 110,
                "core_version": "1.0.10",
                "core_url": "https://github.com/orange123eee/media-grab/releases/download/latest/core-bundle.zip",
                "apk_code": 110,
                "apk_version": "1.0.10",
                "apk_url": "https://github.com/orange123eee/media-grab/releases/download/latest/MediaGrab-arm64-v8a.apk",
                "native_shell_version": 3,
            },
        )
        self.assertTrue(r_apk["has_update"])
        self.assertEqual(r_apk["update_kind"], "apk")

        # Already up-to-date -> none
        r_none = classify_update(local, {"core_code": 108, "apk_code": 108, "native_shell_version": 2})
        self.assertFalse(r_none["has_update"])
        self.assertEqual(r_none["update_kind"], "none")

    def test_install_core_bundle_security_and_promotion(self):
        good_zip = _make_zip_bytes(
            {
                "media_grab/__init__.py": '__version__ = "1.0.9"\n',
                "media_grab/web.py": "def ping():\n    return 'ok'\n",
                "media_grab/static/index.html": "<html>ok</html>",
            }
        )
        good_sha = hashlib.sha256(good_zip).hexdigest()

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td)
            # 1. Wrong SHA-256 rejected
            with self.assertRaises(ValueError):
                install_core_bundle_bytes(good_zip, expected_sha256="0" * 64, core_code=109, config_dir=cfg)

            # 2. Zip-Slip path traversal rejected
            slip_zip = _make_zip_bytes(
                {
                    "media_grab/__init__.py": "",
                    "media_grab/web.py": "",
                    "media_grab/static/index.html": "",
                    "../evil.py": "boom",
                }
            )
            with self.assertRaises(ValueError):
                install_core_bundle_bytes(slip_zip, core_code=109, config_dir=cfg)

            # 3. Broken Python syntax rejected
            bad_py = _make_zip_bytes(
                {
                    "media_grab/__init__.py": "def broken(:\n",
                    "media_grab/web.py": "",
                    "media_grab/static/index.html": "",
                }
            )
            with self.assertRaises(SyntaxError):
                install_core_bundle_bytes(bad_py, core_code=109, config_dir=cfg)

            # 4. Valid bundle installs into hot_core/pending
            res = install_core_bundle_bytes(
                good_zip,
                expected_sha256=good_sha,
                core_version="1.0.9",
                core_code=109,
                native_shell_version=2,
                config_dir=cfg,
            )
            self.assertTrue(res["ok"])
            self.assertTrue((cfg / "hot_core" / "pending" / "meta.json").is_file())

            # 5. android_bridge promotes pending -> active, and drops older hot-core when APK upgrades
            bridge_path = Path(__file__).resolve().parent.parent / "android" / "app" / "src" / "main" / "python" / "android_bridge.py"
            spec = importlib.util.spec_from_file_location("android_bridge_test", bridge_path)
            assert spec is not None and spec.loader is not None
            bridge_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bridge_mod)

            active = bridge_mod._prepare_hot_core(cfg, apk_code=108, native_shell=2)
            self.assertIsNotNone(active)
            assert active is not None
            self.assertTrue((active / "media_grab" / "__init__.py").is_file())
            self.assertFalse((cfg / "hot_core" / "pending").exists())

            # When APK upgrades to 110 (>= 109), stale hot-core is discarded automatically
            active_after_apk = bridge_mod._prepare_hot_core(cfg, apk_code=110, native_shell=2)
            self.assertIsNone(active_after_apk)
            self.assertFalse((cfg / "hot_core" / "active").exists())

            # 6. sync_proxy before start_server must NOT import media_grab prematurely
            import sys
            bridge_mod._SERVER = None
            bridge_mod._LAST_PROXY = ("", "")
            saved_mods = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "media_grab" or k.startswith("media_grab.")}
            try:
                bridge_mod.sync_proxy("http://127.0.0.1:7897", "http://127.0.0.1:7897")
                self.assertNotIn("media_grab", sys.modules)
            finally:
                sys.modules.update(saved_mods)

            # 7. rollback_hot_core clears pending & active cleanly
            install_core_bundle_bytes(
                good_zip,
                expected_sha256=good_sha,
                core_version="1.0.9",
                core_code=109,
                native_shell_version=2,
                config_dir=cfg,
            )
            rb = rollback_hot_core(config_dir=cfg)
            self.assertTrue(rb["ok"])
            self.assertIn("pending", rb["removed"])
            self.assertFalse((cfg / "hot_core" / "pending").exists())


class HlsAndDashMuxTests(unittest.TestCase):
    def tearDown(self):
        mg_android.set_native_muxer(None, None, None)
        mg_android.set_web_sniffer(None)

    def test_parse_m3u8_master_media_and_drm_guard(self):
        self.assertTrue(is_hls_url("https://cdn.example/live/master.m3u8?sig=1"))
        self.assertFalse(is_hls_url("https://cdn.example/video.mp4"))

        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n"
            "low/index.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=3200000,RESOLUTION=1920x1080\n"
            "hd/index.m3u8\n"
        )
        pm = parse_m3u8(master, "https://v.example/stream/master.m3u8")
        self.assertEqual(pm["kind"], "master")
        self.assertEqual(pm["variants"][0]["url"], "https://v.example/stream/hd/index.m3u8")

        media = (
            "#EXTM3U\n"
            "#EXT-X-MEDIA-SEQUENCE:5\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n'
            "#EXTINF:4.0,\n"
            "seg0.ts\n"
            "#EXTINF:4.0,\n"
            "seg1.ts\n"
            "#EXT-X-ENDLIST\n"
        )
        pd = parse_m3u8(media, "https://v.example/stream/hd/index.m3u8")
        self.assertEqual(pd["kind"], "media")
        self.assertEqual(len(pd["segments"]), 2)
        self.assertEqual(pd["segments"][0]["seq"], 5)
        self.assertEqual(pd["segments"][0]["key"]["uri"], "https://v.example/stream/hd/key.bin")

    def test_download_hls_with_aes128_and_native_remux_preserves_order(self):
        master_m3u8 = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\n"
            "hd.m3u8\n"
        )
        media_m3u8 = (
            "#EXTM3U\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="k.key",IV=0x00000000000000000000000000000001\n'
            "#EXTINF:2.0,\n"
            "s1.ts\n"
            "#EXTINF:2.0,\n"
            "s2.ts\n"
        )
        routes = {
            "https://hls.example/master.m3u8": master_m3u8.encode("utf-8"),
            "https://hls.example/hd.m3u8": media_m3u8.encode("utf-8"),
            "https://hls.example/k.key": b"0123456789abcdef",
            "https://hls.example/s1.ts": b"ENC_SEG_ONE",
            "https://hls.example/s2.ts": b"ENC_SEG_TWO",
        }

        class _FakeClient:
            def get(self, url, **kwargs):
                return HttpResponse(200, url, {}, routes[url])

        remux_seen = []

        def fake_dec(data, key, iv):
            self.assertEqual(len(key), 16)
            self.assertEqual(len(iv), 16)
            return data.replace(b"ENC_", b"DEC_")

        def fake_remux(in_path, out_path):
            raw = Path(in_path).read_bytes()
            remux_seen.append(raw)
            Path(out_path).write_bytes(b"\x00\x00\x00\x18ftypisom" + raw + (b"\x00" * 1024))
            return True

        mg_android.set_native_muxer(remux_mp4=fake_remux, aes128_decrypt=fake_dec)
        with tempfile.TemporaryDirectory() as td:
            out = download_hls_to_mp4(
                "https://hls.example/master.m3u8",
                _FakeClient(),
                Path(td),
                "clip_hls",
            )
            self.assertEqual(out.name, "clip_hls.mp4")
            self.assertTrue(out.is_file())
            self.assertEqual(remux_seen, [b"DEC_SEG_ONEDEC_SEG_TWO"])

    def test_bilibili_4k_dash_prefers_avc_over_av1_and_muxes_cleanly(self):
        view = {
            "bvid": "BV1Dash4K0001",
            "title": "4K 演示",
            "owner": {"name": "画质君"},
            "pic": "https://i0.hdslb.com/bfs/archive/c.jpg",
            "duration": 120,
            "pages": [{"cid": 999, "part": "P1", "duration": 120}],
        }
        play_dash = {
            "quality": 120,
            "dash": {
                "duration": 120,
                "video": [
                    {"id": 120, "codecid": 13, "codecs": "av01.0.08M.08", "bandwidth": 8000000, "baseUrl": "https://cdn.bilivideo.com/av1_4k.m4s"},
                    {"id": 120, "codecid": 7, "codecs": "avc1.640033", "bandwidth": 7500000, "baseUrl": "https://cdn.bilivideo.com/avc_4k.m4s"},
                    {"id": 80, "codecid": 7, "codecs": "avc1.640028", "bandwidth": 2500000, "baseUrl": "https://cdn.bilivideo.com/avc_1080.m4s"},
                ],
                "audio": [
                    {"id": 30280, "codecs": "mp4a.40.2", "bandwidth": 192000, "baseUrl": "https://cdn.bilivideo.com/audio_192.m4s"},
                ],
            },
        }

        def fake_mux(vp, ap, op):
            v_bytes = Path(vp).read_bytes()
            a_bytes = Path(ap).read_bytes()
            Path(op).write_bytes(b"\x00\x00\x00\x18ftypisom" + v_bytes + a_bytes + (b"\x00" * 1024))
            return True

        mg_android.set_native_muxer(mux_av=fake_mux)
        res = parse_bilibili_playurl(view, play_dash, has_cookie=True)
        self.assertEqual(res.meta.get("quality"), "4K 超清")
        self.assertEqual(res.meta.get("stream_type"), "dash")
        self.assertEqual(res.assets[0].stream_type, "dash")
        self.assertEqual(res.assets[0].urls[0], "https://cdn.bilivideo.com/avc_4k.m4s")
        self.assertEqual(res.assets[0].audio_urls[0], "https://cdn.bilivideo.com/audio_192.m4s")

        class _FakeDlClient:
            def download_candidates(self, urls, dest_dir, stem, default_ext, **kwargs):
                p = Path(dest_dir) / f"{stem}{default_ext}"
                p.write_bytes(b"VIDEO_DATA" if "avc_4k" in urls[0] else b"AUDIO_DATA")
                return p

        with tempfile.TemporaryDirectory() as td:
            out_mp4 = download_dash_to_mp4(
                res.assets[0].urls,
                res.assets[0].audio_urls,
                _FakeDlClient(),
                Path(td),
                "bili_4k",
            )
            self.assertEqual(out_mp4.name, "bili_4k.mp4")
            blob = out_mp4.read_bytes()
            self.assertIn(b"VIDEO_DATA", blob)
            self.assertIn(b"AUDIO_DATA", blob)

    def test_generic_webview_sniffer_fallback_captures_dynamic_video_and_blocks_loopback(self):
        class _EmptyHtmlClient:
            def get(self, url, **kwargs):
                return HttpResponse(200, url, {"content-type": "text/html"}, b"<html><body><div id='app'>Loading...</div></body></html>")

        mg_android.set_web_sniffer(
            lambda url, t: {
                "title": "动态渲染视频页",
                "videos": [
                    {"url": "http://127.0.0.1:8765/secret.mp4", "headers": {}},
                    {"url": "https://cdn.dynamic.example/real_1080p.mp4?tok=ok", "headers": {"Referer": url, "Cookie": "sid=1"}},
                ],
                "posters": ["https://cdn.dynamic.example/poster.jpg"],
                "images": [],
            }
        )
        res = extract_generic("https://spa.dynamic.example/watch/9", _EmptyHtmlClient(), Config())
        self.assertEqual(res.title, "动态渲染视频页")
        self.assertTrue(res.meta.get("sniffed"))
        self.assertEqual(res.assets[0].urls, ["https://cdn.dynamic.example/real_1080p.mp4?tok=ok"])
        self.assertEqual(res.assets[0].headers.get("Cookie"), "sid=1")


class DiagnosticsAndCacheApiTests(unittest.TestCase):
    def test_cache_clear_update_check_and_ui_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            out_dir = Path(td) / "out"
            cfg_dir.mkdir()
            out_dir.mkdir()
            (cfg_dir / "config.json").write_text(json.dumps({"output_dir": str(out_dir)}), encoding="utf-8")
            # Hidden .part file should be cleaned; user's real 01.jpg must NEVER be touched
            part = out_dir / ".stale.part"
            part.write_bytes(b"X" * 4096)
            user_img = out_dir / "01.jpg"
            user_img.write_bytes(b"KEEP")

            state = WebAppState(config_dir=cfg_dir)
            srv = ReusableThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/cache/clear", data=b"{}", method="POST")
                with urllib.request.urlopen(req, timeout=5) as r:
                    data = json.loads(r.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertGreaterEqual(data["freed_bytes"], 4096)
                self.assertFalse(part.exists())
                self.assertTrue(user_img.is_file())

                with patch(
                    "media_grab.web.check_for_updates",
                    return_value={"ok": True, "has_update": True, "update_kind": "core", "local": {}, "remote": {"core_version": "1.0.9"}},
                ):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/update/check?force=1", timeout=5) as r2:
                        u = json.loads(r2.read().decode("utf-8"))
                self.assertTrue(u["has_update"])
                self.assertEqual(u["update_kind"], "core")

                rb_req = urllib.request.Request(f"http://127.0.0.1:{port}/api/update/rollback", data=b"{}", method="POST")
                with urllib.request.urlopen(rb_req, timeout=5) as r3:
                    rb_data = json.loads(r3.read().decode("utf-8"))
                self.assertTrue(rb_data["ok"])
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

        # X timeout/SSL error returns actionable proxy hint
        from media_grab.extractors import ExtractionError
        from media_grab.extractors.x import extract_x

        class _TimeoutClient:
            def get(self, url, **kwargs):
                raise HttpError("timed out")

        with self.assertRaises(ExtractionError) as xctx:
            extract_x("https://x.com/alice/status/1234567890", _TimeoutClient(), Config())
        self.assertIn("代理", str(xctx.exception))

        html = INDEX_HTML_BYTES.decode("utf-8")
        for token in (
            "updBanner",
            "updActBtn",
            "batchCard",
            "batchSaveAllBtn",
            "batchRetryFailedBtn",
            "histTabs",
            "hist-saved",
            "chkUpdBtn",
            "diagBtn",
            "clrCacheBtn",
            "rollbackHotBtn",
            "openCookieLogin",
            "__onNativeCookieCaptured",
            "openGalHintBtn",
            "setKeepAwake",
            "diag-hint",
            "__onNativeApkUpdateProgress",
            "__onNativeApkUpdateDone",
        ):
            self.assertIn(token, html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
