"""Common extractor data models and platform router."""

from dataclasses import dataclass, field
from typing import Any, Dict, List

from ..config import Config
from ..http_client import HttpClient
from ..utils import detect_platform


class ExtractionError(RuntimeError):
    """Raised when a share link cannot be parsed into downloadable media."""


@dataclass
class MediaAsset:
    """Single downloadable media item with fallback candidate URLs ordered best-first."""

    kind: str  # "video" | "image" | "live_video"
    urls: List[str]
    default_ext: str
    headers: Dict[str, str] = field(default_factory=dict)
    mobile: bool = False
    thumb_urls: List[str] = field(default_factory=list)
    audio_urls: List[str] = field(default_factory=list)
    stream_type: str = ""  # "" / "direct" | "dash" | "hls"


@dataclass
class ExtractResult:
    """Parsed post/note metadata and extracted media assets."""

    platform: str
    item_id: str
    title: str
    author: str
    assets: List[MediaAsset]
    meta: Dict[str, Any] = field(default_factory=dict)


def extract(url: str, client: HttpClient, config: Config) -> ExtractResult:
    """Route URL to the matching platform extractor, falling back to the generic extractor."""
    platform = detect_platform(url)
    if platform == "douyin":
        from .douyin import extract_douyin

        return extract_douyin(url, client, config)
    if platform == "xiaohongshu":
        from .xiaohongshu import extract_xiaohongshu

        return extract_xiaohongshu(url, client, config)
    if platform == "bilibili":
        from .bilibili import extract_bilibili

        return extract_bilibili(url, client, config)
    if platform == "x":
        from .x import extract_x

        return extract_x(url, client, config)
    if platform == "telegram":
        from .telegram import extract_telegram

        return extract_telegram(url, client, config)
    from .generic import extract_generic

    return extract_generic(url, client, config)
