"""Termux Android integration helpers (gracefully no-op outside Termux)."""

import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Tuple

_GALLERY_EXPORTER: Optional[Callable[[Path], None]] = None
_GALLERY_DISPLAY_DIR: str = ""
_IMAGE_SEQ_FLOOR_PROVIDER: Optional[Callable[[], int]] = None


def set_gallery_exporter(exporter: Optional[Callable[[Path], None]], display_dir: str = "DCIM/MediaGrab") -> None:
    """Register an Android native MediaStore exporter (used inside the standalone APK)."""
    global _GALLERY_EXPORTER, _GALLERY_DISPLAY_DIR
    _GALLERY_EXPORTER = exporter
    _GALLERY_DISPLAY_DIR = display_dir if exporter is not None else ""


def set_image_seq_floor_provider(provider: Optional[Callable[[], int]]) -> None:
    """Register a platform callback returning the highest existing numeric image seq on device."""
    global _IMAGE_SEQ_FLOOR_PROVIDER
    _IMAGE_SEQ_FLOOR_PROVIDER = provider


def get_max_existing_image_seq() -> int:
    """Query the registered platform provider (e.g. Android MediaStore) for existing numeric images."""
    provider = _IMAGE_SEQ_FLOOR_PROVIDER
    if provider is None:
        return 0
    try:
        val = int(provider() or 0)
        return val if val > 0 else 0
    except Exception:
        return 0


def get_gallery_display_dir() -> str:
    return _GALLERY_DISPLAY_DIR


def export_saved_files(paths: Iterable[Path]) -> List[str]:
    """Export staged files to Android MediaStore (APK) or trigger Termux media scan."""
    file_list = [p for p in paths if p and p.exists()]
    if not file_list:
        return []
    exporter = _GALLERY_EXPORTER
    if exporter is None:
        scan_media(file_list, wait=False)
        return []
    errors: List[str] = []
    for p in file_list:
        try:
            exporter(p)
        except Exception as exc:
            errors.append(f"{p.name}: {exc}")
        finally:
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
    return errors


def has_cmd(name: str) -> bool:
    return shutil.which(name) is not None


def get_clipboard() -> str:
    """Read Android clipboard via Termux:API."""
    if not has_cmd("termux-clipboard-get"):
        return ""
    try:
        res = subprocess.run(
            ["termux-clipboard-get"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        return (res.stdout or "").strip()
    except Exception:
        return ""


def scan_media(paths: Iterable[Path], wait: bool = True) -> None:
    """Trigger Android media store scan so saved files appear immediately in Gallery."""
    if not has_cmd("termux-media-scan"):
        return
    file_args = [str(p) for p in paths if p and p.exists()]
    if not file_args:
        return

    def _run() -> None:
        try:
            subprocess.run(["termux-media-scan", *file_args], capture_output=True, timeout=15)
        except Exception:
            pass

    if wait:
        _run()
    else:
        threading.Thread(target=_run, daemon=True).start()


def notify(title: str, content: str, notif_id: str = "media_grab") -> None:
    """Show Android notification when running in Termux."""
    if has_cmd("termux-notification"):
        try:
            subprocess.run(
                [
                    "termux-notification",
                    "--id",
                    notif_id,
                    "--title",
                    title,
                    "--content",
                    content,
                ],
                capture_output=True,
                timeout=5,
            )
            return
        except Exception:
            pass
    if has_cmd("termux-toast"):
        try:
            subprocess.run(["termux-toast", f"{title}: {content}"], capture_output=True, timeout=5)
        except Exception:
            pass


def toast(message: str) -> None:
    if has_cmd("termux-toast"):
        try:
            subprocess.run(["termux-toast", message], capture_output=True, timeout=5)
        except Exception:
            pass


def wake_lock() -> None:
    """Acquire Termux partial wake lock so Android does not freeze local background sockets."""
    if has_cmd("termux-wake-lock"):
        try:
            subprocess.run(["termux-wake-lock"], capture_output=True, timeout=5)
        except Exception:
            pass


def wake_unlock() -> None:
    """Release Termux partial wake lock when exiting or explicitly requested."""
    if has_cmd("termux-wake-unlock"):
        try:
            subprocess.run(["termux-wake-unlock"], capture_output=True, timeout=5)
        except Exception:
            pass
