"""Generic webpage and direct media extractor (pure Python stdlib)."""

import base64
import hashlib
import html as html_mod
import ipaddress
import json
import logging
import os
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlparse

from .. import android
from ..config import Config
from ..hls import is_hls_url
from ..http_client import HttpClient, HttpError
from ..utils import dedupe_keep_order, guess_ext_from_bytes, normalize_http_url
from . import ExtractResult, ExtractionError, MediaAsset

logger = logging.getLogger("media_grab.generic")

_MAX_HTML_BYTES = 4 * 1024 * 1024
_VIDEO_EXTS = (".mp4", ".mov", ".webm", ".m4v")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic")
_INLINE_VIDEO_RE = re.compile(
    r"""(?:https?:)?//[A-Za-z0-9\-._~:/@!$&*+=%]+?\.(?:mp4|mov|webm|m4v)(?:[?#][A-Za-z0-9\-._~:/?#@!$&*+=%]*)?""",
    re.IGNORECASE,
)
_INLINE_HLS_RE = re.compile(
    r"""(?:https?:)?//[A-Za-z0-9\-._~:/@!$&*+=%]+?\.m3u8(?:[?#][A-Za-z0-9\-._~:/?#@!$&*+=%]*)?""",
    re.IGNORECASE,
)
_PCT_VIDEO_RE = re.compile(
    r"""https?%3A%2F%2F[A-Za-z0-9\-._~%]+?\.(?:mp4|mov|webm|m4v)(?:(?:%3F|%23)[A-Za-z0-9\-._~%+]*)?""",
    re.IGNORECASE,
)
_PCT_HLS_RE = re.compile(
    r"""https?%3A%2F%2F[A-Za-z0-9\-._~%]+?\.m3u8(?:(?:%3F|%23)[A-Za-z0-9\-._~%+]*)?""",
    re.IGNORECASE,
)
_B64_HTTP_RE = re.compile(r"""["'(=](aHR0c[A-Za-z0-9+/=_-]{16,560})["'),;\s<]""")
_RES_HINT_RE = re.compile(r"(4k|2160|2k|1440|1080|720|540|480|360)", re.IGNORECASE)
_RES_STRIP_RE = re.compile(
    r"(?:^|[._\-/])(?:2160p?|1440p?|1080p?|720p?|540p?|480p?|360p?|4k|2k|uhd|fhd|hd|sd|low|high|origin|original|preview|trailer)(?=[._\-/]|$)",
    re.IGNORECASE,
)
_PLAYER_CONFIG_ATTRS = ("data-setup", "data-config", "data-video", "data-options", "data-player")
_JUNK_URL_RE = re.compile(
    r"(?:favicon|sprite|spacer|pixel|1x1|blank\.(?:mp4|gif|png)|empty\.mp4|doubleclick|googlesyndication|googletagmanager|google-analytics|adsystem|/ads?/|/avatar|/emoji|/icon[_/-]|logo[_.-])",
    re.IGNORECASE,
)
_JUNK_IMG_ATTR_RE = re.compile(r"\b(?:avatar|logo|icon|emoji|badge|favicon|sprite)\b", re.IGNORECASE)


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


def _is_loopback_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").strip().lower().strip("[]")
    if not host or host in ("localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_unspecified
    except ValueError:
        return False


def _url_path_ext(url: str) -> str:
    path = (urlparse(url).path or "").lower()
    for ext in _VIDEO_EXTS + _IMAGE_EXTS:
        if path.endswith(ext):
            return ".mp4" if ext == ".m4v" else (".jpg" if ext == ".jpeg" else ext)
    return ""


def _resolve_media_url(raw: str, base_url: str) -> str:
    s = html_mod.unescape(str(raw or "")).strip().strip("\"'")
    if not s or s.startswith(("data:", "blob:", "javascript:", "mailto:", "#")):
        return ""
    if s.startswith("//"):
        s = "https:" + s
    else:
        s = urljoin(base_url, s)
    parsed = urlparse(s)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return s


def _video_rank_key(url: str, hint: str = "") -> Tuple[int, int, int]:
    low = f"{hint} {url}".lower()
    is_preview = 1 if any(tok in low for tok in ("preview", "trailer", "thumb", "sample")) else 0
    m = _RES_HINT_RE.search(low)
    res = 0
    if m:
        tok = m.group(1).lower()
        res = 2160 if tok == "4k" else (1440 if tok == "2k" else int(tok))
    path = (urlparse(url).path or "").lower()
    ext_pri = 0 if path.endswith(".mp4") else (1 if path.endswith(".mov") else 2)
    return (is_preview, -res, ext_pri)


def _best_srcset_url(srcset: str, base_url: str) -> str:
    best_url = ""
    best_score = -1.0
    for part in (srcset or "").split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        cand = _resolve_media_url(tokens[0], base_url)
        if not cand:
            continue
        score = 0.0
        if len(tokens) > 1:
            desc = tokens[1].strip().lower()
            if desc.endswith("w") and desc[:-1].isdigit():
                score = float(desc[:-1])
            elif desc.endswith("x"):
                try:
                    score = float(desc[:-1]) * 1000.0
                except ValueError:
                    score = 0.0
        if score >= best_score:
            best_score = score
            best_url = cand
    return best_url


def _video_group_key(url: str) -> Tuple[str, str]:
    """Cluster resolution variants of the same clip while separating genuinely distinct videos."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    stem = path.rsplit(".", 1)[0] if "." in path else path
    norm = _RES_STRIP_RE.sub("", stem)
    norm = re.sub(r"[._\-/]+", "/", norm).strip("/")
    return (host, norm or path)


def _decode_b64_urls(text: str) -> List[str]:
    """Safely decode lightweight Base64-wrapped http(s) URLs found in embed players."""
    out: List[str] = []
    seen: set = set()
    for token in _B64_HTTP_RE.findall(text or ""):
        if token in seen or len(out) >= 12:
            continue
        seen.add(token)
        raw = token.replace("-", "+").replace("_", "/")
        pad = (-len(raw)) % 4
        try:
            decoded = base64.b64decode(raw + ("=" * pad), validate=False).decode("utf-8", errors="ignore").strip()
        except Exception:
            continue
        if decoded.startswith(("http://", "https://")):
            out.append(decoded)
    return out


class _GenericPageParser(HTMLParser):
    """Lightweight stdlib HTML parser harvesting video, image, meta, iframe, and JSON-LD tags."""

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.meta: Dict[str, List[str]] = {}
        self.title_chunks: List[str] = []
        self._in_title = False
        self._in_ld_json = False
        self._ld_chunks: List[str] = []
        self.ld_jsons: List[str] = []
        self._in_video = False
        self._cur_video_urls: List[Tuple[str, str]] = []
        self._cur_video_poster: str = ""
        self.video_groups: List[Tuple[List[Tuple[str, str]], str]] = []
        self.attr_videos: List[Tuple[str, str]] = []
        self.link_videos: List[Tuple[str, str]] = []
        self.iframes: List[str] = []
        self.images: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}

        if t == "base":
            bh = _resolve_media_url(amap.get("href", ""), self.base_url)
            if bh:
                self.base_url = bh
            return

        for pattr in _PLAYER_CONFIG_ATTRS:
            val = amap.get(pattr, "")
            if not val:
                continue
            un = val.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
            for m in _INLINE_VIDEO_RE.findall(un):
                ru = _resolve_media_url(m, self.base_url)
                if ru and not _JUNK_URL_RE.search(ru):
                    self.attr_videos.append((ru, pattr))
            if un.startswith(("http://", "https://", "//", "/")) and _url_path_ext(un) in _VIDEO_EXTS:
                ru = _resolve_media_url(un, self.base_url)
                if ru and not _JUNK_URL_RE.search(ru):
                    self.attr_videos.append((ru, pattr))

        if t == "a":
            href = _resolve_media_url(amap.get("href", ""), self.base_url)
            if href and _url_path_ext(href) in _VIDEO_EXTS and not _JUNK_URL_RE.search(href):
                self.link_videos.append((href, amap.get("title", "")))
            return

        if t == "title":
            self._in_title = True
            return

        if t == "script":
            stype = amap.get("type", "").lower()
            if "ld+json" in stype:
                self._in_ld_json = True
                self._ld_chunks = []
            return

        if t == "meta":
            key = (amap.get("property") or amap.get("name") or "").strip().lower()
            content = amap.get("content", "").strip()
            if key and content:
                self.meta.setdefault(key, []).append(content)
            return

        if t == "video":
            self._in_video = True
            self._cur_video_urls = []
            self._cur_video_poster = _resolve_media_url(amap.get("poster", ""), self.base_url)
            for attr in ("src", "data-src", "data-url", "data-video-src"):
                u = _resolve_media_url(amap.get(attr, ""), self.base_url)
                if u:
                    self._cur_video_urls.append((u, amap.get("data-res", "")))
            return

        if t == "source":
            stype = amap.get("type", "").lower()
            if self._in_video or stype.startswith("video/"):
                for attr in ("src", "data-src"):
                    u = _resolve_media_url(amap.get(attr, ""), self.base_url)
                    if u:
                        hint = f"{amap.get('size', '')} {amap.get('label', '')} {amap.get('res', '')}"
                        if self._in_video:
                            self._cur_video_urls.append((u, hint))
                        else:
                            self.video_groups.append(([(u, hint)], ""))
            return

        if t == "iframe":
            for attr in ("src", "data-src"):
                u = _resolve_media_url(amap.get(attr, ""), self.base_url)
                if u and not _JUNK_URL_RE.search(u):
                    self.iframes.append(u)
                    break
            return

        if t == "img":
            # Skip tiny icons / avatars / decorative SVGs.
            meta_txt = f"{amap.get('class', '')} {amap.get('id', '')} {amap.get('alt', '')}"
            if _JUNK_IMG_ATTR_RE.search(meta_txt):
                return
            for dim_attr in ("width", "height"):
                dv = amap.get(dim_attr, "").strip().rstrip("px")
                if dv.isdigit() and 0 < int(dv) < 120:
                    return
            cand = ""
            for attr in ("data-original", "data-src", "data-lazy-src", "data-url"):
                cand = _resolve_media_url(amap.get(attr, ""), self.base_url)
                if cand:
                    break
            if not cand and amap.get("srcset"):
                cand = _best_srcset_url(amap.get("srcset", ""), self.base_url)
            if not cand:
                cand = _resolve_media_url(amap.get("src", ""), self.base_url)
            if cand and not cand.lower().split("?", 1)[0].endswith(".svg") and not _JUNK_URL_RE.search(cand):
                self.images.append(cand)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "script" and self._in_ld_json:
            self._in_ld_json = False
            raw = "".join(self._ld_chunks).strip()
            if raw:
                self.ld_jsons.append(raw)
        elif t == "video" and self._in_video:
            self._in_video = False
            if self._cur_video_urls:
                self.video_groups.append((list(self._cur_video_urls), self._cur_video_poster))
            self._cur_video_urls = []
            self._cur_video_poster = ""

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_chunks.append(data)
        elif self._in_ld_json:
            self._ld_chunks.append(data)


def _walk_ld_json(obj: Any, videos: List[Tuple[str, str]], images: List[str], embeds: List[str], info: Dict[str, str]) -> None:
    if isinstance(obj, list):
        for item in obj:
            _walk_ld_json(item, videos, images, embeds, info)
        return
    if not isinstance(obj, dict):
        return

    otype = str(obj.get("@type") or "").lower()
    if not info.get("title") and isinstance(obj.get("name"), str) and obj["name"].strip():
        info["title"] = obj["name"].strip()
    if not info.get("author"):
        auth = obj.get("author")
        if isinstance(auth, dict) and isinstance(auth.get("name"), str):
            info["author"] = auth["name"].strip()
        elif isinstance(auth, str) and auth.strip():
            info["author"] = auth.strip()

    if "video" in otype or obj.get("contentUrl"):
        cu = obj.get("contentUrl")
        if isinstance(cu, str) and cu.strip():
            videos.append((cu.strip(), str(obj.get("videoQuality") or "")))
        eu = obj.get("embedUrl")
        if isinstance(eu, str) and eu.strip():
            embeds.append(eu.strip())

    for img_key in ("thumbnailUrl", "image"):
        val = obj.get(img_key)
        if isinstance(val, str) and val.strip():
            images.append(val.strip())
        elif isinstance(val, list):
            for el in val:
                if isinstance(el, str) and el.strip():
                    images.append(el.strip())
                elif isinstance(el, dict) and isinstance(el.get("url"), str):
                    images.append(el["url"].strip())
        elif isinstance(val, dict) and isinstance(val.get("url"), str):
            images.append(val["url"].strip())

    for v in obj.values():
        if isinstance(v, (dict, list)):
            _walk_ld_json(v, videos, images, embeds, info)


def _is_direct_video_url(url: str) -> bool:
    path = (urlparse(url).path or "").lower()
    if any(path.endswith(ext) for ext in _VIDEO_EXTS):
        return True
    if any(tok in (url or "").lower() for tok in ("mime=video", "video/mp4", "video%2fmp4")):
        return True
    return False


def _short_id_for(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8", "ignore")).hexdigest()[:10]


def _parse_generic_html_full(
    html: str,
    page_url: str,
) -> Tuple[Optional[ExtractResult], List[str], List[str], str, List[str]]:
    """Parse arbitrary webpage HTML into (ExtractResult|None, embed_urls, hls_urls, page_title, cover_thumbs)."""
    parser = _GenericPageParser(page_url)
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:
        pass

    ld_videos: List[Tuple[str, str]] = []
    ld_images: List[str] = []
    ld_embeds: List[str] = []
    ld_info: Dict[str, str] = {}
    for raw_ld in parser.ld_jsons:
        try:
            _walk_ld_json(json.loads(raw_ld), ld_videos, ld_images, ld_embeds, ld_info)
        except Exception:
            continue

    host = (urlparse(page_url).hostname or "web").lower()
    meta_title = (
        (parser.meta.get("og:title") or [""])[0]
        or (parser.meta.get("twitter:title") or [""])[0]
        or ld_info.get("title", "")
        or "".join(parser.title_chunks).strip()
    )
    meta_author = (
        ld_info.get("author", "")
        or (parser.meta.get("og:site_name") or [""])[0]
        or host
    )

    # Covers / poster images
    meta_images: List[str] = []
    for k in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
        for raw_u in parser.meta.get(k, []):
            resolved = _resolve_media_url(raw_u, page_url)
            if resolved and not _JUNK_URL_RE.search(resolved):
                meta_images.append(resolved)
    for raw_u in ld_images:
        resolved = _resolve_media_url(raw_u, page_url)
        if resolved and not _JUNK_URL_RE.search(resolved):
            meta_images.append(resolved)
    cover_thumbs = dedupe_keep_order(meta_images)[:3]

    # Collect video assets
    assets: List[MediaAsset] = []
    seen_video_urls: set = set()
    req_headers = {"Referer": page_url}
    hls_urls: List[str] = []

    def _record_hls(raw_u: str) -> None:
        ru = _resolve_media_url(raw_u.rstrip("\\\"'),]"), page_url)
        if ru and not _JUNK_URL_RE.search(ru) and not _is_loopback_host(ru):
            hls_urls.append(ru)

    def _add_video_group(raw_pairs: List[Tuple[str, str]], poster: str = "") -> None:
        cleaned: List[Tuple[str, str]] = []
        for u, hint in raw_pairs:
            ru = _resolve_media_url(u, page_url)
            if not ru or _JUNK_URL_RE.search(ru):
                continue
            if ".m3u8" in (urlparse(ru).path or "").lower():
                _record_hls(ru)
                continue
            cleaned.append((ru, hint))
        if not cleaned:
            return
        cleaned.sort(key=lambda item: _video_rank_key(item[0], item[1]))
        ordered = dedupe_keep_order([u for u, _ in cleaned])
        if all(u in seen_video_urls for u in ordered):
            return
        seen_video_urls.update(ordered)
        ext = _url_path_ext(ordered[0]) or ".mp4"
        if ext not in _VIDEO_EXTS:
            ext = ".mp4"
        thumbs = dedupe_keep_order(([poster] if poster else []) + cover_thumbs)[:2]
        assets.append(
            MediaAsset(
                kind="video",
                urls=ordered,
                default_ext=ext,
                headers=req_headers,
                mobile=False,
                thumb_urls=thumbs,
            )
        )

    # 1. HTML5 <video> / <source> groups
    for group_pairs, poster in parser.video_groups:
        _add_video_group(group_pairs, poster=poster)

    # 2. OpenGraph / Twitter meta video streams (non-media player URLs go to embed list)
    embed_candidates: List[str] = list(parser.iframes)
    for eu in ld_embeds:
        ru = _resolve_media_url(eu, page_url)
        if ru and not _JUNK_URL_RE.search(ru):
            embed_candidates.append(ru)

    meta_video_pairs: List[Tuple[str, str]] = []
    for k in ("og:video:secure_url", "og:video:url", "og:video", "twitter:player:stream"):
        for raw_u in parser.meta.get(k, []):
            ru = _resolve_media_url(raw_u, page_url)
            if not ru or _JUNK_URL_RE.search(ru):
                continue
            if _is_direct_video_url(ru):
                meta_video_pairs.append((ru, k))
            elif ".m3u8" in ru.lower():
                _record_hls(ru)
            else:
                embed_candidates.append(ru)
    if meta_video_pairs:
        _add_video_group(meta_video_pairs)

    # 3. JSON-LD VideoObject.contentUrl & player data-* attributes
    if ld_videos:
        _add_video_group(ld_videos)
    if parser.attr_videos:
        _add_video_group(parser.attr_videos)

    # 4. Inline script / JSON escaped, percent-encoded, Base64-wrapped, and <a href> video URLs
    unescaped = (
        (html or "")
        .replace("\\\\/", "/")
        .replace("\\/", "/")
        .replace("\\u0026", "&")
        .replace("\\u002F", "/")
        .replace("\\u002f", "/")
        .replace("&amp;", "&")
    )
    for hm in _INLINE_HLS_RE.findall(unescaped):
        _record_hls(hm)
    for phm in _PCT_HLS_RE.findall(html or ""):
        _record_hls(unquote(phm))

    if not assets:
        inline_found: List[Tuple[str, str]] = list(parser.link_videos)
        for m in _INLINE_VIDEO_RE.findall(unescaped):
            ru = _resolve_media_url(m.rstrip("\\\"'),]"), page_url)
            if ru and not _JUNK_URL_RE.search(ru):
                inline_found.append((ru, ""))
        for pm in _PCT_VIDEO_RE.findall(html or ""):
            ru = _resolve_media_url(unquote(pm), page_url)
            if ru and not _JUNK_URL_RE.search(ru):
                inline_found.append((ru, ""))
        for b64_u in _decode_b64_urls(html or ""):
            for hm in _INLINE_HLS_RE.findall(b64_u):
                _record_hls(hm)
            for m in _INLINE_VIDEO_RE.findall(b64_u):
                ru = _resolve_media_url(m, page_url)
                if ru and not _JUNK_URL_RE.search(ru):
                    inline_found.append((ru, ""))
        if inline_found:
            # Cluster resolution variants of the same video together, while keeping distinct clips separate.
            clusters: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
            for pair in inline_found:
                key = _video_group_key(pair[0])
                clusters.setdefault(key, []).append(pair)
            for group_pairs in list(clusters.values())[:8]:
                _add_video_group(group_pairs)

    dedup_hls = dedupe_keep_order(hls_urls)
    if assets:
        return (
            ExtractResult(
                platform="generic",
                item_id=_short_id_for(page_url),
                title=meta_title or host,
                author=meta_author,
                assets=assets[:12],
            ),
            dedupe_keep_order(embed_candidates),
            dedup_hls,
            meta_title,
            cover_thumbs,
        )

    # 5. Image gallery fallback when page has no direct video
    img_urls = dedupe_keep_order(meta_images + parser.images)[:30]
    if img_urls:
        img_assets = [
            MediaAsset(
                kind="image",
                urls=[u],
                default_ext=_url_path_ext(u) if _url_path_ext(u) in _IMAGE_EXTS else ".jpg",
                headers=req_headers,
                mobile=False,
                thumb_urls=[u],
            )
            for u in img_urls
        ]
        return (
            ExtractResult(
                platform="generic",
                item_id=_short_id_for(page_url),
                title=meta_title or host,
                author=meta_author,
                assets=img_assets,
            ),
            dedupe_keep_order(embed_candidates),
            dedup_hls,
            meta_title,
            cover_thumbs,
        )

    return None, dedupe_keep_order(embed_candidates), dedup_hls, meta_title, cover_thumbs


def parse_generic_html(html: str, page_url: str) -> Tuple[Optional[ExtractResult], List[str], bool]:
    """Parse arbitrary webpage HTML into video/image MediaAssets, player iframe URLs, and HLS presence."""
    res, embeds, hls_urls, _, _ = _parse_generic_html_full(html, page_url)
    return res, embeds, bool(hls_urls)


def _hls_extract_result(
    hls_urls: List[str],
    page_url: str,
    title: str = "",
    headers: Optional[Dict[str, str]] = None,
    thumb_urls: Optional[List[str]] = None,
    sniffed: bool = False,
) -> ExtractResult:
    host = (urlparse(page_url).hostname or "web").lower()
    req_hdrs = dict(headers or {"Referer": page_url})
    meta: Dict[str, Any] = {"stream_type": "hls", "quality": "HLS 流媒体"}
    if sniffed:
        meta["sniffed"] = True
    return ExtractResult(
        platform="generic",
        item_id=_short_id_for(page_url),
        title=(title or "").strip() or host,
        author=host,
        assets=[
            MediaAsset(
                kind="video",
                urls=dedupe_keep_order(hls_urls),
                default_ext=".mp4",
                headers=req_hdrs,
                mobile=False,
                thumb_urls=list(thumb_urls or [])[:2],
                stream_type="hls",
            )
        ],
        meta=meta,
    )


def _build_sniffed_result(
    sniffed: Dict[str, Any],
    page_url: str,
    fallback_title: str = "",
    fallback_thumbs: Optional[List[str]] = None,
) -> Optional[ExtractResult]:
    """Convert Android native headless WebView sniffer output into ExtractResult."""
    host = (urlparse(page_url).hostname or "web").lower()
    title = str(sniffed.get("title") or "").strip() or fallback_title or host
    raw_videos = sniffed.get("videos") if isinstance(sniffed.get("videos"), list) else []
    raw_hls = sniffed.get("hls") if isinstance(sniffed.get("hls"), list) else []
    raw_images = sniffed.get("images") if isinstance(sniffed.get("images"), list) else []
    posters = dedupe_keep_order(
        [str(u) for u in (sniffed.get("posters") or []) if isinstance(u, str) and u.startswith(("http://", "https://"))]
        + list(fallback_thumbs or [])
    )[:2]

    def _clean_hdrs(h: Any) -> Dict[str, str]:
        out: Dict[str, str] = {"Referer": page_url}
        if isinstance(h, dict):
            for k, v in h.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip():
                    if k.lower() in ("referer", "origin", "cookie", "user-agent"):
                        out[k] = v.strip()
        return out

    # 1. Direct videos captured by WebView network interceptor
    vid_entries: List[Tuple[str, Dict[str, str]]] = []
    for item in raw_videos:
        if isinstance(item, dict):
            u = str(item.get("url") or "").strip()
            hdrs = _clean_hdrs(item.get("headers"))
        else:
            u = str(item or "").strip()
            hdrs = {"Referer": page_url}
        if not u.startswith(("http://", "https://")) or _is_loopback_host(u) or _JUNK_URL_RE.search(u):
            continue
        if is_hls_url(u):
            raw_hls.append({"url": u, "headers": hdrs})
            continue
        vid_entries.append((u, hdrs))

    if vid_entries:
        vid_entries.sort(key=lambda pair: _video_rank_key(pair[0]))
        ordered_urls = dedupe_keep_order([u for u, _ in vid_entries])
        ext = _url_path_ext(ordered_urls[0]) or ".mp4"
        if ext not in _VIDEO_EXTS:
            ext = ".mp4"
        return ExtractResult(
            platform="generic",
            item_id=_short_id_for(page_url),
            title=title,
            author=host,
            assets=[
                MediaAsset(
                    kind="video",
                    urls=ordered_urls[:8],
                    default_ext=ext,
                    headers=vid_entries[0][1],
                    mobile=True,
                    thumb_urls=posters,
                )
            ],
            meta={"sniffed": True},
        )

    # 2. HLS (.m3u8) streams captured by WebView network interceptor
    hls_entries: List[Tuple[str, Dict[str, str]]] = []
    for item in raw_hls:
        if isinstance(item, dict):
            u = str(item.get("url") or "").strip()
            hdrs = _clean_hdrs(item.get("headers"))
        else:
            u = str(item or "").strip()
            hdrs = {"Referer": page_url}
        if not u.startswith(("http://", "https://")) or _is_loopback_host(u) or _JUNK_URL_RE.search(u):
            continue
        hls_entries.append((u, hdrs))

    if hls_entries and android.can_mux_av():
        return _hls_extract_result(
            [u for u, _ in hls_entries],
            page_url,
            title=title,
            headers=hls_entries[0][1],
            thumb_urls=posters,
            sniffed=True,
        )

    # 3. High-res images captured from rendered DOM
    imgs: List[str] = []
    for item in raw_images:
        u = str(item.get("url") if isinstance(item, dict) else item or "").strip()
        if u.startswith(("http://", "https://")) and not _is_loopback_host(u) and not _JUNK_URL_RE.search(u):
            if not u.lower().split("?", 1)[0].endswith(".svg"):
                imgs.append(u)
    imgs = dedupe_keep_order(imgs)[:30]
    if imgs:
        return ExtractResult(
            platform="generic",
            item_id=_short_id_for(page_url),
            title=title,
            author=host,
            assets=[
                MediaAsset(
                    kind="image",
                    urls=[u],
                    default_ext=_url_path_ext(u) if _url_path_ext(u) in _IMAGE_EXTS else ".jpg",
                    headers={"Referer": page_url},
                    mobile=True,
                    thumb_urls=[u],
                )
                for u in imgs
            ],
            meta={"sniffed": True},
        )
    return None


def _direct_media_result(url: str, kind: str, ext: str, content_type: str = "") -> ExtractResult:
    parsed = urlparse(url)
    host = (parsed.hostname or "web").lower()
    fname = (parsed.path or "").rsplit("/", 1)[-1]
    stem = fname.rsplit(".", 1)[0] if "." in fname else fname
    title = stem or host
    return ExtractResult(
        platform="generic",
        item_id=_short_id_for(url),
        title=title,
        author=host,
        assets=[
            MediaAsset(
                kind=kind,
                urls=[url],
                default_ext=ext,
                headers={"Referer": f"{parsed.scheme}://{parsed.netloc}/"},
                mobile=False,
                thumb_urls=[url] if kind == "image" else [],
            )
        ],
    )


def _safe_get(
    client: HttpClient,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    mobile: bool = False,
    timeout: int = 12,
):
    """Fetch page with bounded body size and early-stop for binary media streams."""
    try:
        return client.get(
            url,
            headers=headers,
            mobile=mobile,
            follow_redirects=True,
            timeout=timeout,
            max_bytes=_MAX_HTML_BYTES,
            skip_media_body=True,
        )
    except TypeError:
        try:
            return client.get(url, headers=headers, mobile=mobile, follow_redirects=True, timeout=timeout)
        except TypeError:
            return client.get(url, headers=headers, mobile=mobile, follow_redirects=True)


def _detect_direct_media_response(resp: Any, final_url: str) -> Optional[ExtractResult]:
    """Identify direct video/image responses by Content-Type or magic bytes (octet-stream)."""
    ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ct.startswith("video/"):
        ext = ".webm" if "webm" in ct else (".mov" if "quicktime" in ct else ".mp4")
        return _direct_media_result(final_url, "video", ext, ct)
    if ct.startswith("image/") and "svg" not in ct:
        ext_map = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "image/heic": ".heic"}
        return _direct_media_result(final_url, "image", ext_map.get(ct, ".jpg"), ct)
    if ct in ("application/octet-stream", "binary/octet-stream") and resp.body:
        ext = guess_ext_from_bytes(resp.body[:64], ct, default="")
        if ext in _VIDEO_EXTS:
            return _direct_media_result(final_url, "video", ext, ct)
        if ext in _IMAGE_EXTS:
            return _direct_media_result(final_url, "image", ext, ct)
    return None


def extract_generic(url: str, client: HttpClient, config: Config) -> ExtractResult:
    """Extract direct videos or images from an arbitrary http(s) webpage or media URL."""
    _configure_log_from_env()
    target = normalize_http_url(url)
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ExtractionError(f"无效的网页链接: {url}")
    if _is_loopback_host(target):
        raise ExtractionError("出于安全限制，不允许提取本机回环地址。")

    # Fast path: direct .m3u8 playlist URL pasted directly
    if is_hls_url(target) and android.can_mux_av():
        return _hls_extract_result([target], target)

    # Fast path: if URL ends with a direct video/image extension, probe headers/magic lightly without downloading whole file.
    path_ext = _url_path_ext(target)
    if path_ext and hasattr(client, "open_media_candidates"):
        expected = "video" if path_ext in _VIDEO_EXTS else "image"
        try:
            stream = client.open_media_candidates(
                [target],
                default_ext=path_ext,
                expected_prefix=expected,
                range_header="bytes=0-63",
            )
            real_ext = stream.ext or path_ext
            real_ct = stream.content_type
            stream.close()
            logger.info("generic direct media fast-path hit kind=%s ext=%s", expected, real_ext)
            return _direct_media_result(target, expected, real_ext, real_ct)
        except Exception as exc:
            logger.debug("generic direct probe fell through to HTML parse: %s", exc)

    timeout = min(max(6, int(config.timeout)), 15)
    try:
        resp = _safe_get(client, target, mobile=False, timeout=timeout)
    except HttpError as exc:
        raise ExtractionError(f"无法访问目标网页: {exc}") from exc

    final_url = resp.url or target
    if _is_loopback_host(final_url):
        raise ExtractionError("出于安全限制，不允许提取本机回环地址。")
    direct = _detect_direct_media_response(resp, final_url)
    if direct is not None:
        return direct

    html = resp.text()
    res, embeds, hls_urls, outer_title, outer_thumbs = _parse_generic_html_full(html, final_url)
    if res and any(a.kind == "video" for a in res.assets):
        logger.info("generic extracted %d video(s) from desktop HTML", len(res.assets))
        return res

    # Follow up to 2 embedded player iframes when outer page lacks direct video URLs.
    best_fallback = res
    collected_hls: List[str] = list(hls_urls)
    for embed_url in embeds[:2]:
        if embed_url == final_url or _is_loopback_host(embed_url):
            continue
        try:
            eresp = _safe_get(client, embed_url, headers={"Referer": final_url}, mobile=False, timeout=min(timeout, 8))
            efinal = eresp.url or embed_url
            if _is_loopback_host(efinal):
                continue
            edirect = _detect_direct_media_response(eresp, efinal)
            if edirect is not None and any(a.kind == "video" for a in edirect.assets):
                if outer_title:
                    edirect.title = outer_title
                return edirect
            eres, _, ehls, _, _ = _parse_generic_html_full(eresp.text(), efinal)
            collected_hls.extend(ehls)
            if eres and any(a.kind == "video" for a in eres.assets):
                if outer_title:
                    eres.title = outer_title
                logger.info("generic extracted %d video(s) from iframe %s", len(eres.assets), embed_url)
                return eres
            if best_fallback is None and eres is not None:
                best_fallback = eres
        except Exception as exc:
            logger.debug("generic iframe probe failed url=%s: %s", embed_url, exc)

    # Mobile UA fallback when desktop HTML yielded no video (some sites only serve direct MP4 on mobile H5).
    if best_fallback is None or not any(a.kind == "video" for a in best_fallback.assets):
        try:
            mresp = _safe_get(client, target, mobile=True, timeout=min(timeout, 8))
            mfinal = mresp.url or target
            if not _is_loopback_host(mfinal):
                mdirect = _detect_direct_media_response(mresp, mfinal)
                if mdirect is not None and any(a.kind == "video" for a in mdirect.assets):
                    return mdirect
                mhtml = mresp.text()
                if mhtml != html:
                    mres, _, mhls, _, _ = _parse_generic_html_full(mhtml, mfinal)
                    collected_hls.extend(mhls)
                    if mres and any(a.kind == "video" for a in mres.assets):
                        if outer_title and mres.title == (urlparse(mfinal).hostname or ""):
                            mres.title = outer_title
                        logger.info("generic extracted %d video(s) from mobile HTML", len(mres.assets))
                        return mres
                    if best_fallback is None and mres is not None:
                        best_fallback = mres
        except Exception as exc:
            logger.debug("generic mobile HTML fallback failed: %s", exc)

    collected_hls = dedupe_keep_order(collected_hls)

    # Return directly captured HLS (.m3u8) stream if muxing is supported
    if collected_hls and android.can_mux_av():
        logger.info("generic extracted HLS stream (%d url(s))", len(collected_hls))
        return _hls_extract_result(collected_hls, final_url, title=outer_title, thumb_urls=outer_thumbs)

    # Android headless WebView sniffer fallback for JS-rendered pages when no video was found statically
    if android.has_web_sniffer() and (best_fallback is None or not any(a.kind == "video" for a in best_fallback.assets)):
        sniffed = android.sniff_webpage(final_url, timeout_sec=10)
        if sniffed:
            sres = _build_sniffed_result(sniffed, final_url, fallback_title=outer_title, fallback_thumbs=outer_thumbs)
            if sres is not None and (any(a.kind == "video" for a in sres.assets) or best_fallback is None):
                logger.info("generic extracted %d asset(s) via native WebView sniffer", len(sres.assets))
                return sres

    if best_fallback is not None:
        return best_fallback

    if collected_hls:
        raise ExtractionError(
            "该网页视频采用分段流媒体 (HLS / .m3u8)，当前环境缺少合成器暂不支持直接下载；"
            "建议在 MediaGrab 安卓独立 App 中打开，或在 X浏览器用视频提取器插件下载。"
        )
    raise ExtractionError("未能从该网页提取到可下载的视频或图片（可能依赖动态 JS 加密加载、需要登录或受保护）。")
