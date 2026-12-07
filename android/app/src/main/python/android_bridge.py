"""Chaquopy entrypoint that starts the embedded media_grab web server inside Android."""

import os
import threading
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


def start_server(config_dir: str, staging_dir: str, gallery_saver=None) -> int:
    """Start media_grab.web on a loopback port (idempotent) and return the bound port."""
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

        srv, port, _state = start_embedded_server(config_dir=cfg_path, host="127.0.0.1", port=0)
        _SERVER = srv
        _PORT = int(port)
        return _PORT
