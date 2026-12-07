"""Bilibili extractor: BV/av/b23.tv videos and bangumi episodes via pure Python stdlib."""

import hashlib
import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from .. import android
from ..config import Config
from ..http_client import HttpClient, HttpError, warm_urls
from ..utils import dedupe_keep_order, extract_balanced_json, normalize_http_url
from . import ExtractResult, ExtractionError, MediaAsset

logger = logging.getLogger("media_grab.bilibili")

BILI_API_HEADERS = {
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

_MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)

_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_AV_RE = re.compile(r"(?:/video/|\b)av(\d+)\b", re.IGNORECASE)
_EP_RE = re.compile(r"/bangumi/play/ep(\d+)", re.IGNORECASE)
_SS_RE = re.compile(r"/bangumi/play/ss(\d+)", re.IGNORECASE)
_SHORT_HOSTS = ("b23.tv", "bili2233.cn")

_WBI_LOCK = threading.Lock()
_WBI_CACHE: Dict[str, Any] = {"key": "", "expires_at": 0.0}
_WBI_TTL_SECONDS = 7200.0

_RESULT_CACHE_LOCK = threading.Lock()
_RESULT_CACHE: Dict[Tuple[str, int, bool], Tuple[float, ExtractResult]] = {}
_RESULT_CACHE_TTL = 90.0
_RESULT_CACHE_MAX = 24

_QN_LABELS = {
    120: "4K 超清",
    116: "1080P 60帧",
    112: "1080P 高码率",
    80: "高清 1080P",
    64: "高清 720P",
    32: "清晰 480P",
    16: "流畅 360P",
}


def _has_bili_cookie(config: Config) -> bool:
    if config.bilibili_cookie:
        return True
    return any(dom == "bilibili.com" or dom.endswith(".bilibili.com") for dom in config.cookies_by_domain)


def _quality_label(play_data: Dict[str, Any]) -> str:
    qn = int(play_data.get("quality") or 0)
    aq = play_data.get("accept_quality")
    ad = play_data.get("accept_description")
    if isinstance(aq, list) and isinstance(ad, list) and qn in aq:
        idx = aq.index(qn)
        if 0 <= idx < len(ad) and str(ad[idx]).strip():
            return str(ad[idx]).strip()
    return _QN_LABELS.get(qn, f"{qn}P" if qn else "")


def _cache_get(key: Tuple[str, int, bool]) -> Optional[ExtractResult]:
    now = time.monotonic()
    with _RESULT_CACHE_LOCK:
        item = _RESULT_CACHE.get(key)
        if not item:
            return None
        ts, res = item
        if (now - ts) > _RESULT_CACHE_TTL:
            _RESULT_CACHE.pop(key, None)
            return None
        return ExtractResult(
            platform=res.platform,
            item_id=res.item_id,
            title=res.title,
            author=res.author,
            assets=list(res.assets),
            meta=dict(res.meta),
        )


def _cache_put(key: Tuple[str, int, bool], res: ExtractResult) -> None:
    now = time.monotonic()
    with _RESULT_CACHE_LOCK:
        _RESULT_CACHE[key] = (now, res)
        if len(_RESULT_CACHE) > _RESULT_CACHE_MAX:
            oldest = min(_RESULT_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _RESULT_CACHE.pop(oldest, None)


def _configure_log_from_env() -> None:
    raw = os.environ.get("MEDIA_GRAB_LOG", "").strip().upper()
    if not raw:
        return
    level = getattr(logging, raw, None)
    if not isinstance(level, int):
        return
    logger.setLevel(level)
    if not getattr(logger, "_media_grab_env_handler", False) and not logging.getLogger().handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
        logger._media_grab_env_handler = True  # type: ignore[attr-defined]
        logger.propagate = False


def _upgrade_bili_https(url: str) -> str:
    u = normalize_http_url(url)
    if u.startswith("http://"):
        host = (urlparse(u).hostname or "").lower()
        if any(host.endswith(d) for d in ("hdslb.com", "bilivideo.com", "bilivideo.cn", "akamaized.net")):
            return "https://" + u[len("http://") :]
    return u


def _extract_bili_ref(url: str) -> Dict[str, Any]:
    """Parse BV/av/ep/ss IDs and optional ?p=N part number from a Bilibili URL."""
    parsed = urlparse(url or "")
    qs = parse_qs(parsed.query)
    raw_p = (qs.get("p") or ["1"])[0]
    page_num = int(raw_p) if str(raw_p).isdigit() and int(raw_p) >= 1 else 1

    bvid = ""
    aid = ""
    ep_id = ""
    season_id = ""

    m_bv = _BV_RE.search(url or "")
    if m_bv:
        bvid = m_bv.group(1)
    m_av = _AV_RE.search(url or "")
    if m_av:
        aid = m_av.group(1)
    m_ep = _EP_RE.search(parsed.path or "")
    if m_ep:
        ep_id = m_ep.group(1)
    m_ss = _SS_RE.search(parsed.path or "")
    if m_ss:
        season_id = m_ss.group(1)

    return {"bvid": bvid, "aid": aid, "ep_id": ep_id, "season_id": season_id, "page": page_num}


def _is_short_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in _SHORT_HOSTS)


def _resolve_shortlink(url: str, client: HttpClient, timeout: int) -> str:
    """Resolve b23.tv / bili2233.cn shortlinks to the canonical Bilibili target URL."""
    curr = url
    hop_timeout = min(max(3, int(timeout)), 8)
    for _ in range(3):
        if not _is_short_url(curr):
            break
        try:
            resp = client.get(curr, headers=BILI_API_HEADERS, mobile=False, follow_redirects=False, timeout=hop_timeout)
        except HttpError:
            break
        loc = resp.headers.get("location") or ""
        if loc:
            nxt = urljoin(curr, loc.strip())
            if nxt != curr:
                curr = nxt
                continue
        if resp.url and resp.url != curr:
            curr = resp.url
        break
    return curr


def _compute_mixin_key(img_url: str, sub_url: str) -> str:
    img_key = (img_url or "").rsplit("/", 1)[-1].split(".", 1)[0]
    sub_key = (sub_url or "").rsplit("/", 1)[-1].split(".", 1)[0]
    raw = img_key + sub_key
    if len(raw) < 64:
        return ""
    return "".join(raw[i] for i in _MIXIN_KEY_ENC_TAB)[:32]


def _sign_wbi_params(params: Dict[str, Any], mixin_key: str, wts: Optional[int] = None) -> str:
    signed = dict(params)
    signed["wts"] = int(time.time()) if wts is None else int(wts)
    clean_items = []
    for k in sorted(signed.keys()):
        val = "".join(ch for ch in str(signed[k]) if ch not in "!'()*")
        clean_items.append((k, val))
    query = urlencode(clean_items)
    w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return f"{query}&w_rid={w_rid}"


def _get_wbi_mixin_key(client: HttpClient, timeout: int) -> str:
    now = time.monotonic()
    with _WBI_LOCK:
        if _WBI_CACHE["key"] and now < float(_WBI_CACHE["expires_at"]):
            return str(_WBI_CACHE["key"])
    try:
        resp = client.get(
            "https://api.bilibili.com/x/web-interface/nav",
            headers=BILI_API_HEADERS,
            mobile=False,
            follow_redirects=True,
            timeout=min(max(3, int(timeout)), 8),
        )
        data = json.loads(resp.text())
        wbi = (data.get("data") or {}).get("wbi_img") or {}
        mk = _compute_mixin_key(str(wbi.get("img_url") or ""), str(wbi.get("sub_url") or ""))
    except Exception as exc:
        logger.debug("bilibili nav wbi key failed: %s", exc)
        return ""

    if mk:
        with _WBI_LOCK:
            _WBI_CACHE["key"] = mk
            _WBI_CACHE["expires_at"] = now + _WBI_TTL_SECONDS
    return mk


def _extract_durl_candidates(play_data: Dict[str, Any]) -> List[str]:
    """Collect single-file progressive MP4 URLs (primary + backups) from Bilibili playurl data."""
    if not isinstance(play_data, dict):
        return []
    durl = play_data.get("durl")
    if not isinstance(durl, list) or not durl:
        return []

    first = durl[0] if isinstance(durl[0], dict) else {}
    urls: List[str] = []
    if first.get("url"):
        urls.append(_upgrade_bili_https(str(first["url"])))
    for backup in first.get("backup_url") or first.get("backupUrl") or []:
        if backup:
            urls.append(_upgrade_bili_https(str(backup)))
    return dedupe_keep_order(urls)


def _stream_entry_urls(entry: Dict[str, Any]) -> List[str]:
    urls: List[str] = []
    for key in ("baseUrl", "base_url", "url"):
        val = entry.get(key)
        if val:
            urls.append(_upgrade_bili_https(str(val)))
    for key in ("backupUrl", "backup_url"):
        baks = entry.get(key)
        if isinstance(baks, list):
            for b in baks:
                if b:
                    urls.append(_upgrade_bili_https(str(b)))
    return dedupe_keep_order(urls)


def _extract_dash_pair(play_data: Dict[str, Any]) -> Tuple[List[str], List[str], int, int]:
    """Pick the best mux-compatible DASH video (AVC/HEVC) and audio (AAC) stream candidates."""
    dash = play_data.get("dash") if isinstance(play_data, dict) else None
    if not isinstance(dash, dict):
        return [], [], 0, 0
    videos = [v for v in (dash.get("video") or []) if isinstance(v, dict) and _stream_entry_urls(v)]
    if not videos:
        return [], [], 0, 0

    def _video_rank(v: Dict[str, Any]) -> Tuple[int, int, int, int]:
        qid = int(v.get("id") or 0)
        codecs = str(v.get("codecs") or "").lower()
        codecid = int(v.get("codecid") or 0)
        # Prefer AVC (7) and HEVC (12) over AV1 (13) for universal Android MediaMuxer & gallery playback.
        not_av1 = 0 if (codecid == 13 or codecs.startswith("av01")) else 1
        pref_codec = 2 if (codecid == 7 or codecs.startswith("avc")) else (1 if (codecid == 12 or codecs.startswith(("hev", "hvc"))) else 0)
        bw = int(v.get("bandwidth") or 0)
        return (not_av1, qid, pref_codec, bw)

    videos.sort(key=_video_rank, reverse=True)
    best_v = videos[0]
    chosen_qn = int(best_v.get("id") or play_data.get("quality") or 0)
    video_urls = _stream_entry_urls(best_v)
    # Add same-quality alternate codec as secondary fallback
    for alt in videos[1:]:
        if int(alt.get("id") or 0) == chosen_qn and not str(alt.get("codecs") or "").lower().startswith("av01"):
            video_urls.extend(_stream_entry_urls(alt))
    video_urls = dedupe_keep_order(video_urls)

    audios = [a for a in (dash.get("audio") or []) if isinstance(a, dict) and _stream_entry_urls(a)]
    audio_urls: List[str] = []
    best_a_bw = 0
    if audios:
        def _audio_rank(a: Dict[str, Any]) -> Tuple[int, int]:
            codecs = str(a.get("codecs") or "").lower()
            is_aac = 1 if (not codecs or codecs.startswith("mp4a")) else 0
            return (is_aac, int(a.get("bandwidth") or 0))

        audios.sort(key=_audio_rank, reverse=True)
        best_a_bw = int(audios[0].get("bandwidth") or 0)
        for a in audios[:2]:
            audio_urls.extend(_stream_entry_urls(a))
        audio_urls = dedupe_keep_order(audio_urls)

    dur_sec = float(dash.get("duration") or 0) or (float(play_data.get("timelength") or 0) / 1000.0)
    est_bytes = int(((int(best_v.get("bandwidth") or 0) + best_a_bw) * dur_sec) / 8.0) if dur_sec > 0 else 0
    return video_urls, audio_urls, chosen_qn, est_bytes


def _has_usable_playurl(play_data: Dict[str, Any], allow_dash: bool = False) -> bool:
    if _extract_durl_candidates(play_data):
        return True
    if allow_dash:
        v_urls, _, _, _ = _extract_dash_pair(play_data)
        return bool(v_urls)
    return False


def parse_bilibili_playurl(
    view_data: Dict[str, Any],
    play_data: Dict[str, Any],
    page_num: int = 1,
    fallback_id: str = "",
    has_cookie: bool = False,
) -> ExtractResult:
    """Build ExtractResult from Bilibili view metadata and playurl response."""
    bvid = str(view_data.get("bvid") or fallback_id or "bilibili").strip()
    base_title = str(view_data.get("title") or "").strip()
    author = str((view_data.get("owner") or {}).get("name") or "").strip()
    cover = _upgrade_bili_https(str(view_data.get("pic") or ""))
    pages = view_data.get("pages") if isinstance(view_data.get("pages"), list) else []

    title = base_title or f"bilibili_{bvid}"
    active_p = 1
    duration = int(view_data.get("duration") or 0)
    if len(pages) > 1:
        idx = max(0, min(page_num - 1, len(pages) - 1))
        active_p = idx + 1
        chosen_pg = pages[idx] if isinstance(pages[idx], dict) else {}
        part_name = str(chosen_pg.get("part") or "").strip()
        if chosen_pg.get("duration"):
            duration = int(chosen_pg["duration"])
        if part_name and part_name != base_title:
            title = f"{title} P{active_p} {part_name}"
        else:
            title = f"{title} P{active_p}"
    elif len(pages) == 1 and isinstance(pages[0], dict) and pages[0].get("duration"):
        duration = int(pages[0]["duration"])

    urls = _extract_durl_candidates(play_data)
    audio_urls: List[str] = []
    stream_type = ""
    dash_qn = 0
    dash_size = 0
    if not urls and isinstance(play_data, dict) and play_data.get("dash"):
        if android.can_mux_av():
            dash_v, dash_a, dash_qn, dash_size = _extract_dash_pair(play_data)
            if dash_v:
                urls = dash_v
                audio_urls = dash_a
                stream_type = "dash"
        if not urls:
            raise ExtractionError("该 B站 视频仅提供音视频分离 DASH 流，暂不支持无 ffmpeg 单文件合并。")
    if not urls:
        raise ExtractionError("未能从 B站 接口获取到可播放的 MP4 视频直链（可能需要配置 B站 Cookie 或视频受限）。")

    if not duration and isinstance(play_data.get("timelength"), (int, float)) and play_data["timelength"] > 0:
        duration = int(play_data["timelength"] // 1000)

    durl = play_data.get("durl") if isinstance(play_data.get("durl"), list) else []
    size_bytes = int(durl[0].get("size") or 0) if (durl and isinstance(durl[0], dict)) else dash_size
    qn = dash_qn or int(play_data.get("quality") or 0)
    qlabel = _QN_LABELS.get(dash_qn, "") if dash_qn else _quality_label(play_data)
    if not qlabel:
        qlabel = _quality_label(play_data)

    meta: Dict[str, Any] = {}
    if qlabel:
        meta["quality"] = qlabel
    if stream_type == "dash":
        meta["stream_type"] = "dash"
    if duration > 0:
        meta["duration"] = duration
    if size_bytes > 0:
        meta["size_bytes"] = size_bytes
    if not has_cookie and 0 < qn < 80:
        meta["cookie_upgrade_hint"] = True
    if len(pages) > 1 and bvid:
        base_url = (
            f"https://www.bilibili.com/video/{bvid}"
            if bvid.startswith("BV")
            else f"https://www.bilibili.com/video/av{bvid.lstrip('av')}"
        )
        meta["pages"] = [
            {
                "p": i + 1,
                "title": str((pg or {}).get("part") or f"P{i + 1}").strip(),
                "duration": int((pg or {}).get("duration") or 0),
                "url": f"{base_url}?p={i + 1}",
                "active": (i + 1) == active_p,
            }
            for i, pg in enumerate(pages[:50])
            if isinstance(pg, dict)
        ]

    referer = f"https://www.bilibili.com/video/{bvid}/" if bvid.startswith("BV") else "https://www.bilibili.com/"
    asset = MediaAsset(
        kind="video",
        urls=urls,
        default_ext=".mp4",
        headers={"Referer": referer, "Origin": "https://www.bilibili.com"},
        mobile=False,
        thumb_urls=[cover] if cover else [],
        audio_urls=audio_urls,
        stream_type=stream_type,
    )
    return ExtractResult(
        platform="bilibili",
        item_id=bvid,
        title=title,
        author=author,
        assets=[asset],
        meta=meta,
    )


def _select_page_cid(view_data: Dict[str, Any], page_num: int) -> Tuple[int, int]:
    pages = view_data.get("pages")
    if isinstance(pages, list) and pages:
        idx = max(0, min(page_num - 1, len(pages) - 1))
        chosen = pages[idx] if isinstance(pages[idx], dict) else {}
        cid = int(chosen.get("cid") or view_data.get("cid") or 0)
        return cid, idx + 1
    return int(view_data.get("cid") or 0), 1


def _fetch_playurl(bvid: str, aid: str, cid: int, client: HttpClient, config: Config) -> Dict[str, Any]:
    base_params: Dict[str, Any] = {
        "cid": cid,
        "qn": 80,
        "fnval": 1,
        "fnver": 0,
        "fourk": 1,
        "platform": "html5",
        "high_quality": 1,
    }
    if bvid:
        base_params["bvid"] = bvid
    elif aid:
        base_params["avid"] = aid

    timeout = min(max(5, int(config.timeout)), 12)
    last_err = ""
    has_cookie = _has_bili_cookie(config)
    allow_dash = android.can_mux_av()

    # 1. WBI-signed playurl (when authenticated + muxer available, request 4K/1080P60 DASH first)
    mixin_key = _get_wbi_mixin_key(client, timeout)
    if mixin_key:
        wbi_variants: List[Tuple[str, Dict[str, Any]]] = []
        dash_params = {k: v for k, v in base_params.items() if k not in ("platform", "high_quality")}
        dash_params["qn"] = 120
        dash_params["fnval"] = 4048
        if has_cookie and allow_dash:
            wbi_variants.append(("wbi_dash_hd", dash_params))
        if has_cookie:
            pc_params = {k: v for k, v in base_params.items() if k not in ("platform", "high_quality")}
            wbi_variants.append(("wbi_pc", pc_params))
        wbi_variants.append(("wbi_html5", base_params))
        if allow_dash and not has_cookie:
            wbi_variants.append(("wbi_dash_anon", dash_params))
        for tag, params in wbi_variants:
            wbi_url = f"https://api.bilibili.com/x/player/wbi/playurl?{_sign_wbi_params(params, mixin_key)}"
            try:
                resp = client.get(wbi_url, headers=BILI_API_HEADERS, mobile=False, follow_redirects=True, timeout=timeout)
                payload = json.loads(resp.text())
                if payload.get("code") == 0 and isinstance(payload.get("data"), dict):
                    if _has_usable_playurl(payload["data"], allow_dash=allow_dash):
                        logger.info("bilibili playurl succeeded via %s qn=%s", tag, payload["data"].get("quality"))
                        return payload["data"]
                last_err = f"{tag} code={payload.get('code')} msg={payload.get('message')}"
            except Exception as exc:
                last_err = f"{tag} err={exc}"
                logger.debug("bilibili %s playurl failed: %s", tag, exc)

    # 2. Classic playurl fallback
    legacy_url = f"https://api.bilibili.com/x/player/playurl?{urlencode(base_params)}"
    try:
        resp = client.get(legacy_url, headers=BILI_API_HEADERS, mobile=False, follow_redirects=True, timeout=timeout)
        payload = json.loads(resp.text())
        if payload.get("code") == 0 and isinstance(payload.get("data"), dict):
            if _has_usable_playurl(payload["data"], allow_dash=allow_dash):
                logger.info("bilibili playurl succeeded via legacy_html5 qn=%s", payload["data"].get("quality"))
                return payload["data"]
        last_err = f"legacy code={payload.get('code')} msg={payload.get('message')}"
    except Exception as exc:
        last_err = f"legacy err={exc}"
        logger.debug("bilibili legacy playurl failed: %s", exc)

    # 3. HTML SSR window.__playinfo__ fallback
    if bvid:
        try:
            page_resp = client.get(
                f"https://www.bilibili.com/video/{bvid}/",
                headers=BILI_API_HEADERS,
                mobile=False,
                follow_redirects=True,
                timeout=timeout,
            )
            raw_pi = extract_balanced_json(page_resp.text(), r"window\.__playinfo__\s*=")
            if raw_pi:
                pi = json.loads(raw_pi)
                if isinstance(pi.get("data"), dict) and _has_usable_playurl(pi["data"], allow_dash=allow_dash):
                    logger.info("bilibili playurl succeeded via html __playinfo__")
                    return pi["data"]
        except Exception as exc:
            logger.debug("bilibili html __playinfo__ fallback failed: %s", exc)

    raise ExtractionError(f"未能获取 B站 视频播放地址（{last_err or '请检查链接是否有效或需要登录 Cookie'}）。")


def _extract_bangumi(ref: Dict[str, Any], client: HttpClient, config: Config) -> ExtractResult:
    timeout = min(max(5, int(config.timeout)), 12)
    q = f"ep_id={ref['ep_id']}" if ref.get("ep_id") else f"season_id={ref['season_id']}"
    try:
        resp = client.get(
            f"https://api.bilibili.com/pgc/view/web/season?{q}",
            headers=BILI_API_HEADERS,
            mobile=False,
            follow_redirects=True,
            timeout=timeout,
        )
        season = json.loads(resp.text())
    except (HttpError, ValueError) as exc:
        raise ExtractionError(f"获取 B站 番剧/影视信息失败: {exc}") from exc
    if season.get("code") != 0 or not isinstance(season.get("result"), dict):
        raise ExtractionError(f"未能获取 B站 番剧/影视信息: {season.get('message') or '接口返回异常'}")

    res = season["result"]
    episodes = res.get("episodes") if isinstance(res.get("episodes"), list) else []
    chosen = None
    if ref.get("ep_id"):
        for ep in episodes:
            if isinstance(ep, dict) and str(ep.get("id") or "") == str(ref["ep_id"]):
                chosen = ep
                break
    if chosen is None and episodes and isinstance(episodes[0], dict):
        chosen = episodes[0]
    if not chosen or not chosen.get("cid"):
        raise ExtractionError("未在 B站 番剧页找到可播放剧集。")

    ep_id = str(chosen.get("id") or ref.get("ep_id") or "")
    cid = int(chosen["cid"])
    allow_dash = android.can_mux_av()
    fnval = 4048 if (allow_dash and _has_bili_cookie(config)) else 1
    qn_req = 120 if fnval == 4048 else 80
    play_url = f"https://api.bilibili.com/pgc/player/web/playurl?cid={cid}&ep_id={ep_id}&qn={qn_req}&fnval={fnval}&fourk=1"
    try:
        presp = client.get(play_url, headers=BILI_API_HEADERS, mobile=False, follow_redirects=True, timeout=timeout)
        pdata = json.loads(presp.text())
    except (HttpError, ValueError) as exc:
        raise ExtractionError(f"获取 B站 番剧播放地址失败: {exc}") from exc
    play_result = pdata.get("result") if isinstance(pdata.get("result"), dict) else {}
    urls = _extract_durl_candidates(play_result)
    audio_urls: List[str] = []
    stream_type = ""
    dash_qn = 0
    dash_size = 0
    if not urls and allow_dash and play_result.get("dash"):
        dash_v, dash_a, dash_qn, dash_size = _extract_dash_pair(play_result)
        if dash_v:
            urls = dash_v
            audio_urls = dash_a
            stream_type = "dash"
    if not urls:
        raise ExtractionError("该 B站 番剧/影视需要大会员或登录态，请在设置中配置 B站 Cookie 后重试。")

    season_title = str(res.get("title") or "").strip()
    ep_title = str(chosen.get("long_title") or chosen.get("share_copy") or chosen.get("title") or "").strip()
    full_title = f"{season_title} {ep_title}".strip() if season_title and ep_title not in season_title else (ep_title or season_title or f"bilibili_ep{ep_id}")
    cover = _upgrade_bili_https(str(chosen.get("cover") or res.get("cover") or ""))
    referer = f"https://www.bilibili.com/bangumi/play/ep{ep_id}" if ep_id else "https://www.bilibili.com/"
    durl = play_result.get("durl") if isinstance(play_result.get("durl"), list) else []
    size_bytes = int(durl[0].get("size") or 0) if (durl and isinstance(durl[0], dict)) else dash_size
    duration = int(play_result.get("timelength") or 0) // 1000
    bmeta: Dict[str, Any] = {}
    qlabel = _QN_LABELS.get(dash_qn, "") if dash_qn else _quality_label(play_result)
    if not qlabel:
        qlabel = _quality_label(play_result)
    if qlabel:
        bmeta["quality"] = qlabel
    if stream_type == "dash":
        bmeta["stream_type"] = "dash"
    if duration > 0:
        bmeta["duration"] = duration
    if size_bytes > 0:
        bmeta["size_bytes"] = size_bytes
    return ExtractResult(
        platform="bilibili",
        item_id=f"ep{ep_id}" if ep_id else f"cid{cid}",
        title=full_title,
        author="B站番剧",
        assets=[
            MediaAsset(
                kind="video",
                urls=urls,
                default_ext=".mp4",
                headers={"Referer": referer, "Origin": "https://www.bilibili.com"},
                mobile=False,
                thumb_urls=[cover] if cover else [],
                audio_urls=audio_urls,
                stream_type=stream_type,
            )
        ],
        meta=bmeta,
    )


def prewarm(config: Optional[Config] = None) -> None:
    """Warm DNS + TLS Keep-Alive connections for Bilibili API and shortlink domains."""
    warm_urls(
        [
            "https://api.bilibili.com/",
            "https://www.bilibili.com/",
            "https://b23.tv/",
        ],
        timeout=3.0,
    )


def extract_bilibili(url: str, client: HttpClient, config: Config) -> ExtractResult:
    """Extract highest available progressive MP4 video from a Bilibili link or b23.tv shortlink."""
    _configure_log_from_env()
    resolved = _resolve_shortlink(url.strip(), client, config.timeout)
    ref = _extract_bili_ref(resolved)
    logger.debug("bilibili resolved=%s ref=%s", resolved, ref)

    has_cookie = _has_bili_cookie(config)
    cache_item = (
        f"ep{ref['ep_id']}" if ref["ep_id"]
        else (f"ss{ref['season_id']}" if ref["season_id"] else (ref["bvid"] or (f"av{ref['aid']}" if ref["aid"] else "")))
    )
    cache_key = (cache_item, ref["page"], has_cookie) if cache_item else None
    if cache_key is not None:
        cached = _cache_get(cache_key)
        if cached is not None:
            logger.debug("bilibili result cache hit key=%s", cache_key)
            return cached

    if ref["ep_id"] or ref["season_id"]:
        res = _extract_bangumi(ref, client, config)
        if cache_key is not None:
            _cache_put(cache_key, res)
        return res

    if not ref["bvid"] and not ref["aid"]:
        # Bilibili dynamic/opus/article pages fall back cleanly to the generic extractor.
        from .generic import extract_generic

        return extract_generic(resolved, client, config)

    timeout = min(max(5, int(config.timeout)), 12)
    query = f"bvid={ref['bvid']}" if ref["bvid"] else f"aid={ref['aid']}"
    try:
        view_resp = client.get(
            f"https://api.bilibili.com/x/web-interface/view?{query}",
            headers=BILI_API_HEADERS,
            mobile=False,
            follow_redirects=True,
            timeout=timeout,
        )
        view_payload = json.loads(view_resp.text())
    except (HttpError, ValueError) as exc:
        raise ExtractionError(f"获取 B站 视频信息失败: {exc}") from exc
    if view_payload.get("code") != 0 or not isinstance(view_payload.get("data"), dict):
        msg = view_payload.get("message") or "视频不存在、已下架或需要登录"
        raise ExtractionError(f"获取 B站 视频信息失败: {msg}")

    view_data = view_payload["data"]
    bvid = str(view_data.get("bvid") or ref["bvid"] or "")
    aid = str(view_data.get("aid") or ref["aid"] or "")
    cid, actual_p = _select_page_cid(view_data, ref["page"])
    if not cid:
        raise ExtractionError("未在 B站 视频信息中找到有效分P (cid)。")

    play_data = _fetch_playurl(bvid, aid, cid, client, config)
    res = parse_bilibili_playurl(
        view_data,
        play_data,
        page_num=actual_p,
        fallback_id=bvid or f"av{aid}",
        has_cookie=has_cookie,
    )
    if cache_key is not None:
        _cache_put(cache_key, res)
    return res
