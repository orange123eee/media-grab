"""Persistent sequential pure-numeric naming for downloaded images (01, 02, 03, ...)."""

import json
import os
import re
import threading
from pathlib import Path
from typing import List, Optional

from . import android
from .config import DEFAULT_CONFIG_DIR

_SEQ_LOCK = threading.Lock()
_SEQ_FILENAME = "image_seq.json"
_MAX_REASONABLE_SEQ = 999_999
_NUMERIC_IMAGE_RE = re.compile(
    r"^(\d+)\.(?:jpe?g|png|webp|gif|heic|heif|avif|bmp)$",
    re.IGNORECASE,
)


def _resolve_config_dir(config_dir: Optional[Path] = None) -> Path:
    if config_dir is not None:
        return Path(config_dir)
    return Path(os.environ.get("MEDIA_GRAB_CONFIG_DIR", str(DEFAULT_CONFIG_DIR)))


def _seq_file(config_dir: Optional[Path] = None) -> Path:
    return _resolve_config_dir(config_dir) / _SEQ_FILENAME


def format_image_seq(seq: int) -> str:
    """Format a 1-based sequence integer as zero-padded pure digits (01..99, 100...)."""
    return f"{max(1, int(seq)):02d}"


def parse_numeric_image_stem(filename: str) -> int:
    """Return 1-based numeric stem for an image filename, or 0 if non-numeric/timestamp."""
    m = _NUMERIC_IMAGE_RE.match(str(filename or "").strip())
    if not m:
        return 0
    try:
        val = int(m.group(1))
    except ValueError:
        return 0
    if 1 <= val <= _MAX_REASONABLE_SEQ:
        return val
    return 0


def scan_dir_max_image_seq(directory: Optional[Path]) -> int:
    """Scan a local directory for existing numeric image files and return the highest sequence."""
    if directory is None:
        return 0
    try:
        path = Path(directory)
        if not path.is_dir():
            return 0
        highest = 0
        for entry in path.iterdir():
            if not entry.is_file():
                continue
            seq = parse_numeric_image_stem(entry.name)
            if seq > highest:
                highest = seq
        return highest
    except OSError:
        return 0


def _read_stored_next_unlocked(config_dir: Optional[Path] = None) -> int:
    path = _seq_file(config_dir)
    if not path.is_file():
        return 1
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        val = int(raw.get("next_seq", 1))
        if 1 <= val <= _MAX_REASONABLE_SEQ + 1:
            return val
    except Exception:
        pass
    return 1


def _write_stored_next_unlocked(next_seq: int, config_dir: Optional[Path] = None) -> None:
    path = _seq_file(config_dir)
    val = max(1, min(int(next_seq), _MAX_REASONABLE_SEQ + 1))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps({"next_seq": val}, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _effective_next_unlocked(
    config_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
) -> int:
    stored = _read_stored_next_unlocked(config_dir)
    disk_max = scan_dir_max_image_seq(output_dir)
    ext_max = android.get_max_existing_image_seq()
    if ext_max > _MAX_REASONABLE_SEQ:
        ext_max = 0
    return max(stored, disk_max + 1, ext_max + 1, 1)


def get_next_image_seq(
    config_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
) -> int:
    """Peek the next pure-numeric image sequence number without consuming it."""
    with _SEQ_LOCK:
        return _effective_next_unlocked(config_dir=config_dir, output_dir=output_dir)


def allocate_image_stems(
    count: int,
    config_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
) -> List[str]:
    """Atomically reserve `count` consecutive numeric image stems and persist the new counter."""
    if count <= 0:
        return []
    with _SEQ_LOCK:
        start = _effective_next_unlocked(config_dir=config_dir, output_dir=output_dir)
        stems = [format_image_seq(start + i) for i in range(count)]
        _write_stored_next_unlocked(start + count, config_dir=config_dir)
        return stems


def advance_image_seq_past(used_seq: int, config_dir: Optional[Path] = None) -> int:
    """Ensure persisted next_seq is strictly greater than a sequence number confirmed on device."""
    val = int(used_seq or 0)
    if val <= 0 or val > _MAX_REASONABLE_SEQ:
        with _SEQ_LOCK:
            return _read_stored_next_unlocked(config_dir)
    with _SEQ_LOCK:
        cur = _read_stored_next_unlocked(config_dir)
        nxt = max(cur, val + 1)
        if nxt != cur:
            _write_stored_next_unlocked(nxt, config_dir=config_dir)
        return nxt


def set_next_image_seq(next_seq: int, config_dir: Optional[Path] = None) -> int:
    """Explicitly set the persisted next image sequence number (clamped to valid range)."""
    val = max(1, min(int(next_seq), _MAX_REASONABLE_SEQ))
    with _SEQ_LOCK:
        _write_stored_next_unlocked(val, config_dir=config_dir)
        return val
