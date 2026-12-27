"""Chaquopy entrypoint that bootstraps hot-core (with auto-rollback) and starts media_grab.web."""

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Optional

_LOCK = threading.Lock()
_PORT = 0
_SERVER = None
_CFG_PATH: Optional[Path] = None
_LAST_PROXY = ("", "")


def sync_proxy(http_proxy: str = "", https_proxy: str = "") -> None:
    """Sync Android Wi-Fi HTTP proxy properties into Python env while keeping loopback direct."""
    global _LAST_PROXY
    hp = str(http_proxy or "").strip()
    hsp = str(https_proxy or "").strip()
    os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
    os.environ["no_proxy"] = "127.0.0.1,localhost,::1"

    if hp:
        os.environ["HTTP_PROXY"] = hp
        os.environ["http_proxy"] = hp
    else:
        os.environ.pop("HTTP_PROXY", None)
        os.environ.pop("http_proxy", None)

    if hsp:
        os.environ["HTTPS_PROXY"] = hsp
        os.environ["https_proxy"] = hsp
    else:
        os.environ.pop("HTTPS_PROXY", None)
        os.environ.pop("https_proxy", None)

    cur = (hp, hsp)
    if cur != _LAST_PROXY:
        _LAST_PROXY = cur
        if _SERVER is not None:
            try:
                from media_grab.http_client import close_idle_connections

                close_idle_connections()
            except Exception:
                pass


def advance_image_seq(used_seq: int) -> int:
    """Persistently advance the numeric image counter past a confirmed saved image number."""
    try:
        from media_grab.naming import advance_image_seq_past

        return advance_image_seq_past(int(used_seq), config_dir=_CFG_PATH)
    except Exception:
        return 0


def _read_meta(folder: Path) -> dict:
    try:
        meta_file = folder / "meta.json"
        if meta_file.is_file():
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
    except Exception:
        pass
    return {}


def _prepare_hot_core(cfg_path: Path, apk_code: int, native_shell: int) -> Optional[Path]:
    """Promote validated pending hot-core to active, or discard stale bundles older than APK."""
    hot_root = cfg_path / "hot_core"
    pending = hot_root / "pending"
    active = hot_root / "active"
    prev = hot_root / "prev"

    if pending.is_dir():
        pmeta = _read_meta(pending)
        pcode = int(pmeta.get("core_code") or 0)
        pshell = int(pmeta.get("native_shell_version") or 1)
        if (pending / "media_grab" / "__init__.py").is_file() and pcode > apk_code and pshell <= native_shell:
            try:
                if prev.exists():
                    shutil.rmtree(prev, ignore_errors=True)
                if active.exists():
                    os.replace(active, prev)
                os.replace(pending, active)
            except Exception:
                shutil.rmtree(pending, ignore_errors=True)
        else:
            shutil.rmtree(pending, ignore_errors=True)

    if active.is_dir():
        ameta = _read_meta(active)
        acode = int(ameta.get("core_code") or 0)
        ashell = int(ameta.get("native_shell_version") or 1)
        if (active / "media_grab" / "__init__.py").is_file() and acode > apk_code and ashell <= native_shell:
            return active
        # Newly installed APK is equal or newer than the old hot-core -> clear old hot-core
        shutil.rmtree(active, ignore_errors=True)
    return None


def _purge_media_grab_modules() -> None:
    for mod in list(sys.modules.keys()):
        if mod == "media_grab" or mod.startswith("media_grab."):
            sys.modules.pop(mod, None)


def _boot_media_grab(cfg_path: Path, gallery_saver, native_muxer, web_sniffer):
    from media_grab import android as mg_android
    from media_grab.naming import advance_image_seq_past
    from media_grab.web import start_embedded_server

    if gallery_saver is not None:
        def _export_file(path: Path) -> None:
            gallery_saver.saveFileToGallery(str(path))
            try:
                used_seq = int(gallery_saver.getLastSavedImageSeq())
                if used_seq > 0:
                    advance_image_seq_past(used_seq, config_dir=cfg_path)
            except Exception:
                pass

        mg_android.set_gallery_exporter(_export_file, display_dir="DCIM/MediaGrab")
        mg_android.set_image_seq_floor_provider(lambda: int(gallery_saver.getMaxExistingImageSeq()))

    if native_muxer is not None:
        mg_android.set_native_muxer(
            mux_av=lambda vp, ap, op: bool(native_muxer.muxVideoAndAudio(vp, ap, op)),
            remux_mp4=lambda ip, op: bool(native_muxer.remuxToMp4(ip, op)),
            aes128_decrypt=lambda d, k, iv: bytes(native_muxer.aes128CbcDecrypt(d, k, iv)),
        )

    if web_sniffer is not None:
        def _sniff(url: str, timeout_sec: int = 10):
            raw = str(web_sniffer.sniffUrlJson(str(url), int(timeout_sec)) or "")
            if not raw:
                return None
            return json.loads(raw)

        mg_android.set_web_sniffer(_sniff)

    return start_embedded_server(config_dir=cfg_path, host="127.0.0.1", port=0)


def start_server(
    config_dir: str,
    staging_dir: str,
    gallery_saver=None,
    native_muxer=None,
    web_sniffer=None,
    app_version_code: int = 0,
    app_version_name: str = "",
    native_shell_version: int = 1,
) -> int:
    """Start media_grab.web on a loopback port (idempotent) with hot-core auto-rollback."""
    global _PORT, _SERVER, _CFG_PATH
    with _LOCK:
        if _PORT > 0 and _SERVER is not None:
            return _PORT

        try:
            import certifi  # type: ignore[import-not-found]

            ca = certifi.where()
            if ca and os.path.isfile(ca):
                os.environ["SSL_CERT_FILE"] = ca
        except Exception:
            pass

        cfg_path = Path(config_dir)
        stg_path = Path(staging_dir)
        cfg_path.mkdir(parents=True, exist_ok=True)
        stg_path.mkdir(parents=True, exist_ok=True)
        _CFG_PATH = cfg_path

        os.environ["MEDIA_GRAB_CONFIG_DIR"] = str(cfg_path)
        os.environ["MEDIA_GRAB_OUTPUT_DIR"] = str(stg_path)
        if int(app_version_code or 0) > 0:
            os.environ["MEDIA_GRAB_APK_CODE"] = str(int(app_version_code))
        if app_version_name:
            os.environ["MEDIA_GRAB_APK_VERSION"] = str(app_version_name)
        if int(native_shell_version or 0) > 0:
            os.environ["MEDIA_GRAB_NATIVE_SHELL"] = str(int(native_shell_version))

        active_hot = _prepare_hot_core(cfg_path, int(app_version_code or 0), int(native_shell_version or 1))
        if active_hot is not None:
            _purge_media_grab_modules()
            hot_str = str(active_hot)
            if hot_str in sys.path:
                sys.path.remove(hot_str)
            sys.path.insert(0, hot_str)
            try:
                srv, port, _state = _boot_media_grab(cfg_path, gallery_saver, native_muxer, web_sniffer)
                _SERVER = srv
                _PORT = int(port)
                return _PORT
            except Exception:
                # Auto-rollback: remove broken hot-core and fall back cleanly to built-in APK core
                try:
                    sys.path.remove(hot_str)
                except ValueError:
                    pass
                _purge_media_grab_modules()
                try:
                    broken = active_hot.with_name(f"broken_{int(time.time())}")
                    os.replace(active_hot, broken)
                except Exception:
                    shutil.rmtree(active_hot, ignore_errors=True)

        _purge_media_grab_modules()
        srv, port, _state = _boot_media_grab(cfg_path, gallery_saver, native_muxer, web_sniffer)
        _SERVER = srv
        _PORT = int(port)
        return _PORT
