from __future__ import annotations

import io
from typing import Any, Optional

import requests

from bot.state import (
    HEAD_TIMEOUT,
    MAX_VIDEO_UPLOAD_BYTES,
    PREFERRED_VIDEO_MAX_BYTES,
    VIDEO_DOWNLOAD_TIMEOUT,
)


def _probe_content_length(session: Optional[requests.Session], url: str) -> Optional[int]:
    if session is None:
        return None
    try:
        resp = session.head(url, allow_redirects=True, timeout=HEAD_TIMEOUT)
        cl = resp.headers.get("Content-Length")
        if cl:
            return int(cl)
    except Exception:
        pass
    return None


def select_video_urls(
    item: dict[str, Any],
    session: Optional[requests.Session] = None,
    max_preferred_bytes: int = PREFERRED_VIDEO_MAX_BYTES,
) -> list[str]:
    duration = float(item.get("duration") or 0.0)
    by_url: dict[str, int] = {}

    for key in ("formats", "variants"):
        raw = item.get(key)
        if not isinstance(raw, list):
            continue
        for fmt in raw:
            if not isinstance(fmt, dict):
                continue
            u = fmt.get("url")
            if not isinstance(u, str) or not u:
                continue
            container = str(fmt.get("container") or fmt.get("content_type") or "").lower()
            if "mp4" in container or ".mp4" in u.lower():
                bitrate = int(fmt.get("bitrate") or 0)
                if u not in by_url or bitrate > by_url[u]:
                    by_url[u] = bitrate

    direct_url = item.get("url")
    if isinstance(direct_url, str) and direct_url and direct_url not in by_url:
        max_br = max(by_url.values()) + 1 if by_url else 0
        by_url[direct_url] = max_br

    if not by_url:
        return []

    sorted_variants = sorted(by_url.items(), key=lambda kv: kv[1], reverse=True)
    if len(sorted_variants) == 1:
        return [sorted_variants[0][0]]

    under_limit: list[str] = []
    over_limit: list[tuple[int, str]] = []

    for url, bitrate in sorted_variants:
        size_bytes: Optional[int] = None
        est_bytes = int((bitrate * duration) / 8) if (bitrate > 0 and duration > 0) else None

        if est_bytes is None or est_bytes <= max_preferred_bytes * 2:
            size_bytes = _probe_content_length(session, url)
        if size_bytes is None:
            size_bytes = est_bytes

        if size_bytes is not None and size_bytes <= max_preferred_bytes:
            under_limit.append(url)
        else:
            over_limit.append((size_bytes if size_bytes is not None else bitrate, url))

    # Best quality <= 5MB first; if none fit <= 5MB, smallest file first
    over_limit.sort(key=lambda pair: pair[0])
    return under_limit + [u for _, u in over_limit]


def _extract_media_from_block(
    media_block: Any,
    session: Optional[requests.Session] = None,
) -> list[dict[str, Any]]:
    if not isinstance(media_block, dict):
        return []

    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def add_photo(url: Optional[str]) -> None:
        if not url or url in seen_urls:
            return
        seen_urls.add(url)
        items.append({"type": "photo", "url": url})

    def add_video(video_obj: dict[str, Any]) -> None:
        urls = select_video_urls(video_obj, session=session)
        if not urls or urls[0] in seen_urls:
            return
        seen_urls.add(urls[0])
        items.append({"type": "video", "url": urls[0], "fallback_urls": urls[1:]})

    all_media = media_block.get("all")
    if isinstance(all_media, list) and all_media:
        for m in all_media:
            if not isinstance(m, dict):
                continue
            mtype = str(m.get("type") or "").lower()
            if mtype == "photo":
                add_photo(m.get("url"))
            elif mtype in ("video", "gif"):
                add_video(m)
        if items:
            return items

    for photo in media_block.get("photos") or []:
        if isinstance(photo, dict):
            add_photo(photo.get("url"))

    for video in media_block.get("videos") or []:
        if isinstance(video, dict):
            add_video(video)

    return items


def extract_tweet_media(
    tweet: dict[str, Any],
    session: Optional[requests.Session] = None,
) -> list[dict[str, Any]]:
    media = _extract_media_from_block(tweet.get("media"), session=session)
    if media:
        return media
    quote = tweet.get("quote")
    if isinstance(quote, dict):
        return _extract_media_from_block(quote.get("media"), session=session)
    return []


def download_video_bytes(session: requests.Session, video_url: str) -> Optional[bytes]:
    with session.get(video_url, stream=True, timeout=VIDEO_DOWNLOAD_TIMEOUT) as resp:
        resp.raise_for_status()
        content_length = resp.headers.get("Content-Length")
        if content_length:
            try:
                if int(content_length) > MAX_VIDEO_UPLOAD_BYTES:
                    print(f"Video exceeds 48MB limit ({content_length} bytes), skipping direct upload.")
                    return None
            except ValueError:
                pass

        buf = io.BytesIO()
        total = 0
        for chunk in resp.iter_content(chunk_size=256 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_VIDEO_UPLOAD_BYTES:
                print("Video stream exceeded 48MB limit while downloading, skipping direct upload.")
                return None
            buf.write(chunk)
        return buf.getvalue()
