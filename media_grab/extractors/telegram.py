"""Telegram extractor: public channel/post videos, albums (grouped photos/videos), GIFs, and round videos."""

import html as html_mod
import queue
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from ..config import Config
from ..http_client import HttpClient, HttpError
from ..utils import dedupe_keep_order, normalize_http_url
from . import ExtractResult, ExtractionError, MediaAsset

TG_DL_HEADERS = {"Referer": "https://t.me/"}
_TG_HOSTS = ("t.me", "telegram.me", "telegram.dog")
_PROXY_ERR_KEYWORDS = (
    "timed out",
    "timeout",
    "ssl",
    "eof",
    "reset",
    "refused",
    "urlopen",
    "name or service",
    "nodename",
    "proxy",
    "tunnel",
)

_RESULT_CACHE_LOCK = threading.Lock()
_RESULT_CACHE: Dict[Tuple[str, str, bool], Tuple[float, ExtractResult]] = {}
_RESULT_CACHE_TTL = 60.0
_RESULT_CACHE_MAX = 24

_BG_URL_RE = re.compile(r"""background-image\s*:\s*url\(\s*['"]?([^'")]+)['"]?\s*\)""", re.IGNORECASE)
_VIDEO_SRC_RE = re.compile(r"""<(?:video|source)\b[^>]*\bsrc=["']([^"']+)["']""", re.IGNORECASE)
_IMG_SRC_RE = re.compile(r"""<img\b[^>]*\bsrc=["']([^"']+)["']""", re.IGNORECASE)
_HREF_RE = re.compile(r"""\bhref=["']([^"']+)["']""", re.IGNORECASE)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_DATA_POST_RE = re.compile(r"""\bdata-post=["']([^"']+)["']""", re.IGNORECASE)


def _get_cached_result(key: Tuple[str, str, bool]) -> Optional[ExtractResult]:
    now = time.monotonic()
    with _RESULT_CACHE_LOCK:
        entry = _RESULT_CACHE.get(key)
        if not entry:
            return None
        ts, res = entry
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


def _put_cached_result(key: Tuple[str, str, bool], res: ExtractResult) -> None:
    now = time.monotonic()
    with _RESULT_CACHE_LOCK:
        _RESULT_CACHE[key] = (now, res)
        if len(_RESULT_CACHE) > _RESULT_CACHE_MAX:
            oldest = min(_RESULT_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _RESULT_CACHE.pop(oldest, None)


def parse_telegram_url(url: str) -> Dict[str, Any]:
    """Parse a t.me / telegram.me / telegram.dog URL into normalized post info."""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if not any(host == d or host.endswith("." + d) for d in _TG_HOSTS):
        raise ExtractionError(f"不是有效的 Telegram 链接: {url}")

    parts = [p for p in (parsed.path or "").split("/") if p]
    if not parts:
        raise ExtractionError("未在 Telegram 链接中识别到频道名或消息 ID（示例：https://t.me/频道名/123）。")

    first = parts[0]
    if first.startswith("+") or first.lower() == "joinchat":
        raise ExtractionError("这是 Telegram 邀请链接，请打开频道后复制具体消息链接（如 t.me/频道名/123）。")

    if first.lower() == "c":
        raise ExtractionError(
            "这是 Telegram 私密频道/群组链接（t.me/c/...），Telegram 不对网页公开私密消息媒体，暂不支持直接提取。"
        )

    if first.lower() == "s":
        parts = parts[1:]
        if not parts:
            raise ExtractionError("未在 Telegram 链接中识别到频道名（示例：https://t.me/s/频道名/123）。")

    reserved = {"addstickers", "addemoji", "addtheme", "proxy", "socks", "iv", "share", "boost", "login", "setlanguage"}
    if parts[0].lower() in reserved:
        raise ExtractionError("该 Telegram 链接不是视频/图片消息链接，请复制频道或公开消息链接。")

    username = parts[0]
    post_id = ""
    topic_id = ""
    if len(parts) == 2 and parts[1].isdigit():
        post_id = parts[1]
    elif len(parts) >= 3 and parts[-1].isdigit() and parts[-2].isdigit():
        topic_id = parts[-2]
        post_id = parts[-1]
    elif len(parts) >= 2 and parts[1].isdigit():
        post_id = parts[1]

    if not post_id:
        raise ExtractionError(
            "请复制具体的 Telegram 消息链接（包含消息编号，如 https://t.me/频道名/123），而不是仅频道主页。"
        )

    qs = parse_qs(parsed.query, keep_blank_values=True)
    single = "single" in qs
    comment_id = (qs.get("comment") or [""])[0].strip()

    return {
        "username": username,
        "post_id": post_id,
        "topic_id": topic_id,
        "single": single,
        "comment_id": comment_id,
    }


def _clean_html_text(fragment: str) -> str:
    if not fragment:
        return ""
    s = re.sub(r"<br\s*/?>", " ", fragment, flags=re.IGNORECASE)
    s = _TAG_STRIP_RE.sub("", s)
    s = html_mod.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _find_matching_element_end(html: str, start_idx: int, tag_name: str = "div") -> int:
    """Return index immediately after matching closing </tag_name> starting from an opening tag."""
    pattern = re.compile(rf"<(/?){re.escape(tag_name)}\b[^>]*>", re.IGNORECASE)
    depth = 0
    for m in pattern.finditer(html, start_idx):
        closing = bool(m.group(1))
        token = m.group(0)
        if not closing:
            if token.endswith("/>"):
                if depth == 0:
                    return m.end()
                continue
            depth += 1
        else:
            depth -= 1
            if depth <= 0:
                return m.end()
    return len(html)


def _extract_div_by_class(html: str, class_token: str) -> str:
    """Extract first <div>...</div> whose class attribute contains class_token."""
    pat = re.compile(
        rf"""<div\b[^>]*\bclass=["'][^"']*\b{re.escape(class_token)}\b[^"']*["'][^>]*>""",
        re.IGNORECASE,
    )
    m = pat.search(html)
    if not m:
        return ""
    end = _find_matching_element_end(html, m.start(), "div")
    return html[m.start() : end]


def _extract_post_block(html: str, username: str, post_id: str) -> str:
    """Extract the tgme_widget_message block matching data-post='<username>/<post_id>'."""
    target = f"{username.lower()}/{post_id}"
    pat = re.compile(
        r"""<div\b[^>]*\bclass=["'][^"']*\btgme_widget_message\b[^"']*["'][^>]*>""",
        re.IGNORECASE,
    )
    fallback_block = ""
    for m in pat.finditer(html):
        open_tag = m.group(0)
        # Skip sub-elements like tgme_widget_message_bubble / _wrap / _text
        cls_m = re.search(r"""\bclass=["']([^"']*)["']""", open_tag, re.IGNORECASE)
        if not cls_m:
            continue
        classes = cls_m.group(1).split()
        if "tgme_widget_message" not in classes:
            continue
        end = _find_matching_element_end(html, m.start(), "div")
        block = html[m.start() : end]
        dp_m = _DATA_POST_RE.search(open_tag)
        if dp_m and dp_m.group(1).strip().lower() == target:
            return block
        if not fallback_block:
            fallback_block = block
    return fallback_block


def _strip_noise_blocks(html: str) -> str:
    """Remove reply previews, link previews, avatars, and stickers so only post media remains."""
    noise_classes = (
        "tgme_widget_message_reply",
        "tgme_widget_message_link_preview",
        "tgme_widget_message_user_photo",
        "tgme_widget_message_author",
        "tgme_widget_message_forwarded_from",
        "tgme_widget_message_footer",
        "tgme_widget_message_sticker_wrap",
    )
    cleaned = html
    for cls in noise_classes:
        pat = re.compile(
            rf"""<(div|a)\b[^>]*\bclass=["'][^"']*\b{re.escape(cls)}\b[^"']*["'][^>]*>""",
            re.IGNORECASE,
        )
        pieces: List[str] = []
        pos = 0
        while True:
            m = pat.search(cleaned, pos)
            if not m:
                pieces.append(cleaned[pos:])
                break
            pieces.append(cleaned[pos : m.start()])
            tag = m.group(1).lower()
            pos = _find_matching_element_end(cleaned, m.start(), tag)
        cleaned = "".join(pieces)
    return cleaned


def _clean_media_url(raw: str) -> str:
    u = html_mod.unescape(str(raw or "").strip().strip("'\""))
    if not u or u.startswith(("data:", "blob:", "javascript:")):
        return ""
    u = normalize_http_url(u)
    if not u.startswith(("http://", "https://")):
        return ""
    return u


def _guess_image_ext(url: str) -> str:
    path = (urlparse(url).path or "").lower()
    for ext in (".png", ".webp", ".gif", ".heic", ".jpg", ".jpeg"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def _guess_video_ext(url: str) -> str:
    path = (urlparse(url).path or "").lower()
    for ext in (".webm", ".mov", ".mp4", ".m4v"):
        if path.endswith(ext):
            return ".mp4" if ext == ".m4v" else ext
    return ".mp4"


def _extract_bg_urls(fragment: str) -> List[str]:
    out: List[str] = []
    for raw in _BG_URL_RE.findall(fragment or ""):
        u = _clean_media_url(raw)
        if u:
            out.append(u)
    return dedupe_keep_order(out)


def _matches_single_post(open_tag: str, post_id: str) -> bool:
    hm = _HREF_RE.search(open_tag)
    if not hm:
        return True
    href = html_mod.unescape(hm.group(1))
    return bool(re.search(rf"/{re.escape(post_id)}(?:[?#]|$)", href))


def _is_inside_spans(pos: int, spans: List[Tuple[int, int]]) -> bool:
    return any(s <= pos < e for s, e in spans)


def _is_too_big_video_notice(html: str) -> bool:
    low = (html or "").lower()
    return any(
        tok in low
        for tok in (
            "media is too big",
            "video is too big",
            "file is too big",
            "not supported in your browser",
            "please open telegram to view this post",
        )
    )


def _is_protected_content_notice(html: str) -> bool:
    low = (html or "").lower()
    return any(
        tok in low
        for tok in (
            "saving content is not allowed",
            "copying and forwarding",
            "this content is restricted",
            "restricted content",
        )
    )


def _is_post_error(html: str) -> str:
    err_div = _extract_div_by_class(html, "tgme_widget_message_error")
    if err_div:
        txt = _clean_html_text(err_div)
        low = txt.lower()
        if "not found" in low or "doesn't exist" in low:
            return "未找到该 Telegram 消息（可能已删除、链接有误或频道未公开）。"
        if "private" in low:
            return "该 Telegram 频道/群组为私密状态，无法公开提取。"
        return f"Telegram 返回错误：{txt}" if txt else "未找到该 Telegram 消息。"
    return ""


def parse_telegram_html(
    html: str,
    username: str,
    post_id: str,
    *,
    is_channel_view: bool = False,
    single_mode: bool = False,
) -> Tuple[Optional[ExtractResult], Dict[str, Any]]:
    """Parse Telegram embed or t.me/s/ HTML into (ExtractResult|None, diagnostics dict)."""
    diag: Dict[str, Any] = {"error": "", "too_big": False, "protected": False, "has_media_wrap": False}
    if not html:
        return None, diag

    block = _extract_post_block(html, username, post_id)
    if not block:
        err_msg = _is_post_error(html)
        if err_msg:
            diag["error"] = err_msg
        if _is_too_big_video_notice(html):
            diag["too_big"] = True
        if _is_protected_content_notice(html):
            diag["protected"] = True
        return None, diag

    err_msg = _is_post_error(block)
    if err_msg:
        diag["error"] = err_msg
        return None, diag

    # Author & caption text
    author_raw = _extract_div_by_class(block, "tgme_widget_message_owner_name")
    if not author_raw:
        author_raw = _extract_div_by_class(block, "tgme_widget_message_author")
    author = _clean_html_text(author_raw) or f"@{username}"

    text_raw = _extract_div_by_class(block, "tgme_widget_message_text")
    caption = _clean_html_text(text_raw)
    title = caption[:120].strip() if caption else f"Telegram {username} #{post_id}"

    # Strip reply, link preview, avatar, forwarded header, footer, sticker before scanning media
    cleaned = _strip_noise_blocks(block)
    if _is_too_big_video_notice(cleaned):
        diag["too_big"] = True
    if _is_protected_content_notice(cleaned):
        diag["protected"] = True

    found: List[Tuple[int, MediaAsset]] = []
    video_spans: List[Tuple[int, int]] = []
    seen_media_urls: set = set()

    # 1. Video players (regular video, GIF/animation, round video)
    vid_player_re = re.compile(
        r"""<(a|div)\b[^>]*\bclass=["'][^"']*\b(?:tgme_widget_message_video_player|tgme_widget_message_roundvideo_player|tgme_widget_message_video_wrap)\b[^"']*["'][^>]*>""",
        re.IGNORECASE,
    )
    for m in vid_player_re.finditer(cleaned):
        start = m.start()
        if _is_inside_spans(start, video_spans):
            continue
        tag_name = m.group(1).lower()
        open_tag = m.group(0)
        end = _find_matching_element_end(cleaned, start, tag_name)
        video_spans.append((start, end))
        if single_mode and not _matches_single_post(open_tag, post_id):
            # Only enforce single filter when the block contains grouped items
            if "tgme_widget_message_grouped" in cleaned:
                continue

        inner = cleaned[start:end]
        diag["has_media_wrap"] = True
        if _is_too_big_video_notice(inner):
            diag["too_big"] = True

        v_urls: List[str] = []
        for raw_src in _VIDEO_SRC_RE.findall(inner):
            u = _clean_media_url(raw_src)
            if u:
                v_urls.append(u)
        v_urls = dedupe_keep_order(v_urls)

        thumbs = _extract_bg_urls(inner)
        if not v_urls:
            # Telegram withheld direct MP4 (usually >20MB video or unsupported codec preview)
            if not _is_too_big_video_notice(inner) and thumbs:
                diag["too_big"] = True
            continue

        primary = v_urls[0]
        if primary in seen_media_urls:
            continue
        seen_media_urls.add(primary)
        found.append(
            (
                start,
                MediaAsset(
                    kind="video",
                    urls=v_urls,
                    default_ext=_guess_video_ext(primary),
                    headers=TG_DL_HEADERS,
                    mobile=False,
                    thumb_urls=thumbs[:2],
                ),
            )
        )

    # 2. Standalone <video> tags outside known player wrappers
    raw_vid_re = re.compile(r"<video\b[^>]*>.*?</video>|<video\b[^>]*>", re.IGNORECASE | re.DOTALL)
    for m in raw_vid_re.finditer(cleaned):
        start = m.start()
        if _is_inside_spans(start, video_spans):
            continue
        frag = m.group(0)
        v_urls = dedupe_keep_order([_clean_media_url(u) for u in _VIDEO_SRC_RE.findall(frag)])
        v_urls = [u for u in v_urls if u]
        if not v_urls:
            continue
        primary = v_urls[0]
        if primary in seen_media_urls:
            continue
        seen_media_urls.add(primary)
        found.append(
            (
                start,
                MediaAsset(
                    kind="video",
                    urls=v_urls,
                    default_ext=_guess_video_ext(primary),
                    headers=TG_DL_HEADERS,
                    mobile=False,
                    thumb_urls=[],
                ),
            )
        )

    # 3. Photo wraps (single photo or grouped album photos)
    photo_re = re.compile(
        r"""<(a|div)\b[^>]*\bclass=["'][^"']*\btgme_widget_message_photo_wrap\b[^"']*["'][^>]*>""",
        re.IGNORECASE,
    )
    has_grouped = "tgme_widget_message_grouped" in cleaned
    for m in photo_re.finditer(cleaned):
        start = m.start()
        if _is_inside_spans(start, video_spans):
            continue
        tag_name = m.group(1).lower()
        open_tag = m.group(0)
        end = _find_matching_element_end(cleaned, start, tag_name)
        if single_mode and has_grouped and not _matches_single_post(open_tag, post_id):
            continue
        inner = cleaned[start:end]
        diag["has_media_wrap"] = True
        p_urls = _extract_bg_urls(open_tag) or _extract_bg_urls(inner)
        if not p_urls:
            for raw_im in _IMG_SRC_RE.findall(inner):
                cu = _clean_media_url(raw_im)
                if cu:
                    p_urls.append(cu)
        p_urls = dedupe_keep_order([u for u in p_urls if u])
        if not p_urls:
            continue
        primary = p_urls[0]
        if primary in seen_media_urls:
            continue
        seen_media_urls.add(primary)
        found.append(
            (
                start,
                MediaAsset(
                    kind="image",
                    urls=p_urls,
                    default_ext=_guess_image_ext(primary),
                    headers=TG_DL_HEADERS,
                    mobile=False,
                    thumb_urls=p_urls[:1],
                ),
            )
        )

    found.sort(key=lambda pair: pair[0])
    assets = [asset for _, asset in found]
    if not assets:
        return None, diag

    return (
        ExtractResult(
            platform="telegram",
            item_id=f"{username}_{post_id}",
            title=title,
            author=author,
            assets=assets,
            meta={"source": "telegram_web"},
        ),
        diag,
    )


def _parse_og_fallback(html: str, username: str, post_id: str) -> Optional[ExtractResult]:
    """Last-resort OpenGraph image extraction from standard https://t.me/<user>/<id> page."""
    if not html or _is_too_big_video_notice(html):
        return None

    def _meta(prop: str) -> str:
        pat = re.compile(
            rf"""<meta\b[^>]*\b(?:property|name)=["']{re.escape(prop)}["'][^>]*\bcontent=["']([^"']+)["']""",
            re.IGNORECASE,
        )
        m = pat.search(html)
        if m:
            return html_mod.unescape(m.group(1)).strip()
        pat_rev = re.compile(
            rf"""<meta\b[^>]*\bcontent=["']([^"']+)["'][^>]*\b(?:property|name)=["']{re.escape(prop)}["']""",
            re.IGNORECASE,
        )
        m2 = pat_rev.search(html)
        return html_mod.unescape(m2.group(1)).strip() if m2 else ""

    og_img = _clean_media_url(_meta("og:image") or _meta("twitter:image"))
    if not og_img:
        return None
    # Ignore generic Telegram default site logo / channel avatar placeholders
    low = og_img.lower()
    if "telegram.org/img/" in low or "t_logo" in low or "/i/userpic/" in low:
        return None

    title = _meta("og:description") or _meta("og:title") or f"Telegram {username} #{post_id}"
    author = _meta("og:title") or f"@{username}"
    return ExtractResult(
        platform="telegram",
        item_id=f"{username}_{post_id}",
        title=title[:120].strip(),
        author=author,
        assets=[
            MediaAsset(
                kind="image",
                urls=[og_img],
                default_ext=_guess_image_ext(og_img),
                headers=TG_DL_HEADERS,
                mobile=False,
                thumb_urls=[og_img],
            )
        ],
        meta={"source": "telegram_og"},
    )


def _is_proxy_error(err_text: str) -> bool:
    low = (err_text or "").lower()
    return any(k in low for k in _PROXY_ERR_KEYWORDS)


def _tg_get(client: HttpClient, url: str, timeout: int, retries: int = 0):
    try:
        return client.get(
            url,
            headers=TG_DL_HEADERS,
            mobile=False,
            follow_redirects=True,
            timeout=timeout,
            retries=retries,
        )
    except TypeError:
        return client.get(
            url,
            headers=TG_DL_HEADERS,
            mobile=False,
            follow_redirects=True,
            timeout=timeout,
        )


def extract_telegram(url: str, client: HttpClient, config: Config) -> ExtractResult:
    """Extract videos, GIFs, or photos from a public Telegram post URL."""
    info = parse_telegram_url(url)
    username = info["username"]
    post_id = info["post_id"]
    single_mode = bool(info["single"])

    use_cache = type(client) is HttpClient
    cache_key = (username.lower(), post_id, single_mode)
    if use_cache:
        cached = _get_cached_result(cache_key)
        if cached is not None:
            return cached

    fast_timeout = max(6, min(int(getattr(config, "timeout", 25) or 25), 9))
    og_timeout = max(5, min(fast_timeout, 6))
    single_qs = "&single=1" if single_mode else ""
    embed_url = f"https://t.me/{username}/{post_id}?embed=1&mode=tme{single_qs}"
    channel_url = f"https://t.me/s/{username}/{post_id}"
    plain_url = f"https://t.me/{username}/{post_id}"

    errors: List[str] = []
    saw_too_big = False
    saw_protected = False
    saw_error_msg = ""

    def _fetch_and_parse(target_url: str, is_channel_view: bool):
        resp = _tg_get(client, target_url, timeout=fast_timeout, retries=0)
        return parse_telegram_html(
            resp.text(),
            username,
            post_id,
            is_channel_view=is_channel_view,
            single_mode=single_mode,
        )

    if use_cache:
        # Real network: race embed and t.me/s/ concurrently for sub-second first hit.
        q: queue.Queue = queue.Queue()
        legs = ((embed_url, False), (channel_url, True))
        for t_url, is_ch in legs:
            def _worker(u=t_url, ch=is_ch) -> None:
                try:
                    q.put((True, _fetch_and_parse(u, ch)))
                except Exception as exc:
                    q.put((False, str(exc)))

            threading.Thread(target=_worker, daemon=True).start()

        for _ in range(len(legs)):
            ok, payload = q.get()
            if not ok:
                errors.append(str(payload))
                continue
            cand_res, cand_diag = payload
            if cand_res and cand_res.assets:
                _put_cached_result(cache_key, cand_res)
                return cand_res
            saw_too_big = saw_too_big or bool(cand_diag.get("too_big"))
            saw_protected = saw_protected or bool(cand_diag.get("protected"))
            if not saw_error_msg and cand_diag.get("error"):
                saw_error_msg = str(cand_diag["error"])
    else:
        # Deterministic sequential order for unit tests / mock clients.
        for t_url, is_ch in ((embed_url, False), (channel_url, True)):
            try:
                cand_res, cand_diag = _fetch_and_parse(t_url, is_ch)
                if cand_res and cand_res.assets:
                    return cand_res
                saw_too_big = saw_too_big or bool(cand_diag.get("too_big"))
                saw_protected = saw_protected or bool(cand_diag.get("protected"))
                if not saw_error_msg and cand_diag.get("error"):
                    saw_error_msg = str(cand_diag["error"])
            except Exception as exc:
                errors.append(str(exc))

    if saw_protected:
        raise ExtractionError(
            "该 Telegram 频道/消息已开启「禁止保存/转发」保护，网页端不提供媒体直链，无法通过公开链接提取。"
        )
    if saw_too_big:
        raise ExtractionError(
            "该 Telegram 消息的视频体积较大（超过网页端预览限制，Telegram 仅在客户端内提供下载），"
            "无法通过公开链接直接提取。"
        )
    if saw_error_msg:
        raise ExtractionError(saw_error_msg)

    # 3. Last-resort OpenGraph image fallback on https://t.me/<user>/<id>
    try:
        resp_p = _tg_get(client, plain_url, timeout=og_timeout, retries=0)
        res_p = _parse_og_fallback(resp_p.text(), username, post_id)
        if res_p and res_p.assets:
            if use_cache:
                _put_cached_result(cache_key, res_p)
            return res_p
    except Exception as exc:
        errors.append(str(exc))

    if errors and _is_proxy_error(errors[0]):
        raise ExtractionError(
            f"连接 Telegram 服务超时或失败，请检查代理（梯子）是否开启或切换节点后重试（{errors[0]}）。"
        )
    if info.get("comment_id"):
        raise ExtractionError("未能提取该 Telegram 评论中的媒体（评论区媒体受限或需要客户端查看）。")
    if errors:
        raise ExtractionError(f"未能获取该 Telegram 消息的视频或图片：{errors[0]}")
    raise ExtractionError("该 Telegram 消息中未检测到可公开提取的视频或图片（可能为纯文字、私密频道、禁止保存内容或大文件）。")
