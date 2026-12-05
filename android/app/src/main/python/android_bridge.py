"""Chaquopy entrypoint that starts the embedded media_grab web server inside Android."""

import os
import threading
from pathlib import Path

_LOCK = threading.Lock()
_PORT = 0
_SERVER = None


def start_server(config_dir: str, staging_dir: str, gallery_saver=None) -> int:
    """Start media_grab.web on a loopback port (idempotent) and return the bound port."""
    global _PORT, _SERVER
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

        os.environ["MEDIA_GRAB_CONFIG_DIR"] = str(cfg_path)
        os.environ["MEDIA_GRAB_OUTPUT_DIR"] = str(stg_path)

        from media_grab import android as mg_android
        from media_grab.web import start_embedded_server

        if gallery_saver is not None:
            mg_android.set_gallery_exporter(
                lambda p: gallery_saver.saveFileToGallery(str(p)),
                display_dir="DCIM/MediaGrab",
            )

        srv, port, _state = start_embedded_server(config_dir=cfg_path, host="127.0.0.1", port=0)
        _SERVER = srv
        _PORT = int(port)
        return _PORT
