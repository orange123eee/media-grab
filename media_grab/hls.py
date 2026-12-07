"""Pure-Python HLS (.m3u8) playlist parser, concurrent segment downloader, and MP4 remuxer."""

import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from . import android
from .http_client import HttpClient, HttpError

_MAX_SEGMENTS = 2500
_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("([^"]*)"|[^,\s]+)')


def is_hls_url(url: str) -> bool:
    """Return True if a URL points to an HLS (.m3u8) playlist."""
    low = (url or "").lower()
    if not low.startswith(("http://", "https://")):
        return False
    parsed = urlparse(low)
    path = parsed.path or ""
    if path.endswith(".m3u8") or ".m3u8" in path:
        return True
    if "m3u8" in (parsed.query or ""):
        return True
    return False


def _parse_attrs(line: str) -> Dict[str, str]:
    attrs: Dict[str, str] = {}
    body = line.split(":", 1)[1] if ":" in line else line
    for m in _ATTR_RE.finditer(body):
        key = m.group(1).upper()
        val = m.group(3) if m.group(3) is not None else m.group(2)
        attrs[key] = val.strip()
    return attrs


def parse_m3u8(text: str, base_url: str) -> Dict[str, Any]:
    """Parse an HLS master or media playlist into a structured dictionary."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    variants: List[Dict[str, Any]] = []
    segments: List[Dict[str, Any]] = []
    init_url = ""
    media_seq = 0
    total_duration = 0.0
    cur_key: Dict[str, str] = {"method": "NONE", "uri": "", "iv": ""}
    pending_inf: Optional[Dict[str, Any]] = None
    pending_dur = 0.0
    unsupported_drm = ""

    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = _parse_attrs(line)
            bw = int(re.sub(r"\D+", "", attrs.get("BANDWIDTH", "0")) or "0")
            res = attrs.get("RESOLUTION", "")
            pixels = 0
            if "x" in res.lower():
                parts = res.lower().split("x", 1)
                try:
                    pixels = int(parts[0]) * int(parts[1])
                except ValueError:
                    pixels = 0
            pending_inf = {"bandwidth": bw, "pixels": pixels, "resolution": res}
            continue

        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_seq = int(line.split(":", 1)[1].strip())
            except ValueError:
                media_seq = 0
            continue

        if line.startswith("#EXT-X-MAP:"):
            attrs = _parse_attrs(line)
            uri = attrs.get("URI", "")
            if uri:
                init_url = urljoin(base_url, uri)
            continue

        if line.startswith("#EXT-X-KEY:"):
            attrs = _parse_attrs(line)
            method = attrs.get("METHOD", "NONE").upper()
            if method not in ("NONE", "AES-128"):
                unsupported_drm = method
            uri = urljoin(base_url, attrs["URI"]) if attrs.get("URI") else ""
            cur_key = {"method": method, "uri": uri, "iv": attrs.get("IV", "")}
            continue

        if line.startswith("#EXTINF:"):
            raw_dur = line.split(":", 1)[1].split(",", 1)[0].strip()
            try:
                pending_dur = max(0.0, float(raw_dur))
            except ValueError:
                pending_dur = 0.0
            continue

        if line.startswith("#"):
            continue

        resolved = urljoin(base_url, line)
        if pending_inf is not None:
            variants.append({**pending_inf, "url": resolved})
            pending_inf = None
        else:
            seq_num = media_seq + len(segments)
            segments.append(
                {
                    "index": len(segments),
                    "seq": seq_num,
                    "url": resolved,
                    "duration": pending_dur,
                    "key": dict(cur_key),
                }
            )
            total_duration += pending_dur
            pending_dur = 0.0

    if variants:
        variants.sort(key=lambda v: (v["pixels"], v["bandwidth"]), reverse=True)
        return {"kind": "master", "variants": variants}

    return {
        "kind": "media",
        "init_url": init_url,
        "segments": segments,
        "media_sequence": media_seq,
        "total_duration": total_duration,
        "unsupported_drm": unsupported_drm,
    }


def _iv_bytes_for_segment(iv_str: str, seq_num: int) -> bytes:
    raw = (iv_str or "").strip()
    if raw.lower().startswith("0x"):
        hex_part = raw[2:].rjust(32, "0")[-32:]
        try:
            return bytes.fromhex(hex_part)
        except ValueError:
            pass
    return int(seq_num).to_bytes(16, byteorder="big", signed=False)


def _fetch_raw_bytes(
    client: HttpClient,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    mobile: bool = False,
) -> bytes:
    resp = client.get(url, headers=headers, mobile=mobile, follow_redirects=True, max_bytes=32 * 1024 * 1024)
    if resp.status >= 400 or not resp.body:
        raise HttpError(f"分片拉取失败 HTTP {resp.status}")
    return resp.body


def download_hls_to_mp4(
    m3u8_url: str,
    client: HttpClient,
    dest_dir: Path,
    stem: str,
    headers: Optional[Dict[str, str]] = None,
    mobile: bool = False,
    max_workers: int = 4,
    on_progress: Optional[Callable[[int, Optional[int]], None]] = None,
) -> Path:
    """Download an HLS (.m3u8) stream concurrently, decrypt AES-128 if needed, and remux to MP4."""
    cur_url = m3u8_url
    parsed: Dict[str, Any] = {}
    for _ in range(3):
        resp = client.get(cur_url, headers=headers, mobile=mobile, follow_redirects=True)
        parsed = parse_m3u8(resp.text(), resp.url or cur_url)
        if parsed.get("kind") == "master":
            cur_url = parsed["variants"][0]["url"]
            continue
        break

    if parsed.get("kind") != "media" or not parsed.get("segments"):
        raise HttpError("未能从 m3u8 播放列表中解析到有效视频分片。")

    if parsed.get("unsupported_drm"):
        raise HttpError(f"该 HLS 流使用了受保护加密（{parsed['unsupported_drm']}），暂不支持直接下载。")

    segments: List[Dict[str, Any]] = parsed["segments"]
    if len(segments) > _MAX_SEGMENTS:
        raise HttpError(f"该流分片数过多（{len(segments)} 片，疑似直播流），已取消下载。")

    has_aes = any(s["key"]["method"] == "AES-128" for s in segments)
    if has_aes and not android.can_aes_decrypt():
        raise HttpError("该 m3u8 为 AES-128 加密流，当前环境缺少原生解密支持。")

    dest_dir.mkdir(parents=True, exist_ok=True)
    work_dir = dest_dir / f".{stem}.hls_{os.getpid()}_{threading.get_ident()}"
    work_dir.mkdir(parents=True, exist_ok=True)
    init_url = str(parsed.get("init_url") or "")
    is_fmp4 = bool(init_url)

    key_cache: Dict[str, bytes] = {}
    key_lock = threading.Lock()
    prog_lock = threading.Lock()
    bytes_done = 0
    seg_done = 0
    total_segs = len(segments)
    last_emit = 0.0

    def _emit_progress(force: bool = False) -> None:
        nonlocal last_emit
        if on_progress is None:
            return
        now = time.monotonic()
        if not force and (now - last_emit) < 0.15:
            return
        last_emit = now
        est_total = int(bytes_done * total_segs / seg_done) if seg_done > 0 else None
        try:
            on_progress(bytes_done, est_total)
        except Exception:
            pass

    def _get_key(uri: str) -> bytes:
        with key_lock:
            cached = key_cache.get(uri)
            if cached is not None:
                return cached
        raw_k = _fetch_raw_bytes(client, uri, headers=headers, mobile=mobile)
        if len(raw_k) != 16:
            raise HttpError(f"AES-128 密钥长度异常（{len(raw_k)} 字节）")
        with key_lock:
            key_cache[uri] = raw_k
        return raw_k

    def _download_seg(seg: Dict[str, Any]) -> Tuple[int, Path]:
        nonlocal bytes_done, seg_done
        raw = _fetch_raw_bytes(client, seg["url"], headers=headers, mobile=mobile)
        kinfo = seg["key"]
        if kinfo["method"] == "AES-128" and kinfo["uri"]:
            key_bytes = _get_key(kinfo["uri"])
            iv_bytes = _iv_bytes_for_segment(kinfo["iv"], seg["seq"])
            raw = android.aes128_cbc_decrypt(raw, key_bytes, iv_bytes)
        part = work_dir / f"seg_{seg['index']:06d}.bin"
        part.write_bytes(raw)
        with prog_lock:
            bytes_done += len(raw)
            seg_done += 1
            _emit_progress(force=(seg_done == total_segs))
        return seg["index"], part

    try:
        init_bytes = _fetch_raw_bytes(client, init_url, headers=headers, mobile=mobile) if init_url else b""
        ordered_parts: List[Optional[Path]] = [None] * total_segs
        workers = max(1, min(int(max_workers or 4), 4, total_segs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_download_seg, seg) for seg in segments]
            for fut in as_completed(futs):
                idx, path = fut.result()
                ordered_parts[idx] = path

        raw_ext = ".mp4" if is_fmp4 else ".ts"
        raw_concat = work_dir / f"concat{raw_ext}"
        with open(raw_concat, "wb") as out_fh:
            if init_bytes:
                out_fh.write(init_bytes)
            for p in ordered_parts:
                if p is None or not p.is_file():
                    raise HttpError("HLS 分片不完整，无法合成视频。")
                with open(p, "rb") as in_fh:
                    shutil.copyfileobj(in_fh, out_fh, 131072)

        final_mp4 = dest_dir / f"{stem}.mp4"
        tmp_mp4 = work_dir / "remuxed.mp4"
        if android.remux_to_mp4(raw_concat, tmp_mp4):
            os.replace(tmp_mp4, final_mp4)
            _emit_progress(force=True)
            return final_mp4

        if is_fmp4:
            os.replace(raw_concat, final_mp4)
            _emit_progress(force=True)
            return final_mp4

        # Fallback when neither Android MediaMuxer nor ffmpeg is present (e.g. desktop without ffmpeg)
        final_ts = dest_dir / f"{stem}.ts"
        os.replace(raw_concat, final_ts)
        _emit_progress(force=True)
        return final_ts
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def download_dash_to_mp4(
    video_urls: List[str],
    audio_urls: List[str],
    client: HttpClient,
    dest_dir: Path,
    stem: str,
    headers: Optional[Dict[str, str]] = None,
    mobile: bool = False,
    on_progress: Optional[Callable[[int, Optional[int]], None]] = None,
) -> Path:
    """Download separate DASH video + audio tracks concurrently and losslessly mux into MP4."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    work_dir = dest_dir / f".{stem}.dash_{os.getpid()}_{threading.get_ident()}"
    work_dir.mkdir(parents=True, exist_ok=True)
    prog_lock = threading.Lock()
    state: Dict[str, Tuple[int, int]] = {"v": (0, 0), "a": (0, 0)}

    def _report(key: str, done: int, total: Optional[int]) -> None:
        if on_progress is None:
            return
        with prog_lock:
            prev_d, prev_t = state[key]
            state[key] = (max(prev_d, int(done or 0)), max(prev_t, int(total or 0)) if total else prev_t)
            tot_d = state["v"][0] + state["a"][0]
            tot_t = state["v"][1] + state["a"][1]
        try:
            on_progress(tot_d, tot_t if tot_t > 0 else None)
        except Exception:
            pass

    def _dl_track(key: str, urls: List[str], track_stem: str) -> Path:
        kwargs: Dict[str, Any] = {
            "dest_dir": work_dir,
            "stem": track_stem,
            "default_ext": ".m4s",
            "expected_prefix": "video" if key == "v" else "audio",
            "headers": headers,
            "mobile": mobile,
        }
        if on_progress is not None:
            kwargs["on_progress"] = lambda d, t, k=key: _report(k, d, t)
        try:
            return client.download_candidates(urls, **kwargs)
        except TypeError:
            kwargs.pop("on_progress", None)
            return client.download_candidates(urls, **kwargs)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fv = pool.submit(_dl_track, "v", video_urls, "video_track")
            fa = pool.submit(_dl_track, "a", audio_urls, "audio_track") if audio_urls else None
            v_path = fv.result()
            a_path = fa.result() if fa is not None else None

        final_mp4 = dest_dir / f"{stem}.mp4"
        tmp_mp4 = work_dir / "muxed.mp4"
        if a_path is not None and android.mux_av_to_mp4(v_path, a_path, tmp_mp4):
            os.replace(tmp_mp4, final_mp4)
            return final_mp4
        if a_path is None and android.remux_to_mp4(v_path, tmp_mp4):
            os.replace(tmp_mp4, final_mp4)
            return final_mp4
        raise HttpError("音视频 DASH 流合并失败（当前设备不支持该编码或缺少原生合成器）。")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
