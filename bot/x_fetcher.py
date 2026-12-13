from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import re
import time
from typing import Any, Optional

import feedparser
import requests

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python 3.8 fallback
    ZoneInfo = None  # type: ignore

from bot.state import FXTWITTER_API_BASE, FXTWITTER_WEB_BASE, REQUEST_TIMEOUT
from bot.translator import needs_hebrew_translation, translate_to_hebrew

ISRAEL_TZ = ZoneInfo("Asia/Jerusalem") if ZoneInfo is not None else timezone(timedelta(hours=2))

TWEET_URL_RE = re.compile(
    r"https?://(?:(?:www\.|mobile\.)?(?:x|twitter|fxtwitter|fixupx|vxtwitter)\.com)/([^/]+)/status/(\d+)",
    re.IGNORECASE,
)


def parse_display_name_from_feed_title(title: str, username: str) -> Optional[str]:
    cleaned = title.strip()
    if not cleaned:
        return None
    cleaned = re.sub(r"^Posts\s+by\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(rf"\s*\(@?{re.escape(username)}\).*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*/\s*(?:X|Twitter)\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip(" -–—:")
    if not cleaned or cleaned.lower() == username.lower():
        return None
    return cleaned[:128]


def fetch_feed_tweets(session: requests.Session, username: str) -> tuple[list[tuple[str, str]], Optional[str]]:
    candidates = [
        (f"{FXTWITTER_WEB_BASE}/{username}/feed.xml", 2),
        (f"{FXTWITTER_WEB_BASE}/{username}/feed.atom.xml", 3),
        (f"{FXTWITTER_WEB_BASE}/{username}/feed.xml", 4),
        (f"{FXTWITTER_WEB_BASE}/{username}/feed.atom.xml", 6),
        (f"{FXTWITTER_WEB_BASE}/{username}/feed.xml", 0),
    ]
    last_exc: Optional[Exception] = None
    resp: Optional[requests.Response] = None

    for url, delay in candidates:
        try:
            candidate = session.get(url, timeout=REQUEST_TIMEOUT)
            if candidate.status_code == 200 and candidate.text.strip():
                resp = candidate
                break
            last_exc = requests.HTTPError(
                f"{candidate.status_code} Client/Server Error for url: {url}",
                response=candidate,
            )
        except requests.RequestException as exc:
            last_exc = exc
        if delay > 0:
            time.sleep(delay)

    if resp is None:
        assert last_exc is not None
        raise last_exc

    feed = feedparser.parse(resp.text)
    feed_title = str(feed.feed.get("title") or "") if hasattr(feed, "feed") else ""
    display_name = parse_display_name_from_feed_title(feed_title, username)

    results: list[tuple[str, str]] = []
    seen_ids: set[str] = set()

    for entry in feed.entries:
        links = [
            entry.get("link") or "",
            entry.get("id") or "",
            entry.get("guid") or "",
        ]
        matched: Optional[tuple[str, str]] = None
        for link in links:
            m = TWEET_URL_RE.search(link)
            if m:
                matched = (m.group(1), m.group(2))
                break
        if matched and matched[1] not in seen_ids:
            seen_ids.add(matched[1])
            results.append(matched)

    return results, display_name


def fetch_tweet_json(session: requests.Session, handle: str, tweet_id: str) -> dict[str, Any]:
    url = f"{FXTWITTER_API_BASE}/{handle}/status/{tweet_id}"
    resp = session.get(url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    tweet = data.get("tweet")
    if not isinstance(tweet, dict):
        raise ValueError(f"Unexpected FxTwitter API payload for {handle}/{tweet_id}")
    return tweet


def fetch_profile_display_name(session: requests.Session, username: str) -> Optional[str]:
    try:
        resp = session.get(f"{FXTWITTER_API_BASE}/{username}", timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            user = data.get("user")
            if isinstance(user, dict):
                name = str(user.get("name") or "").strip()
                if name:
                    return name[:128]
    except Exception:
        pass

    try:
        feed_items, feed_name = fetch_feed_tweets(session, username)
        if feed_name:
            return feed_name[:128]
        for h, tid in feed_items:
            if h.lower() == username.lower():
                tweet = fetch_tweet_json(session, h, tid)
                author = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
                name = str(author.get("name") or "").strip()
                if name:
                    return name[:128]
                break
    except Exception:
        pass
    return None


def format_tweet_date(tweet: dict[str, Any]) -> Optional[str]:
    dt: Optional[datetime] = None

    ts = tweet.get("created_timestamp")
    if ts is not None:
        try:
            dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            dt = None

    if dt is None:
        raw_date = tweet.get("created_at")
        if isinstance(raw_date, str) and raw_date.strip():
            try:
                dt = parsedate_to_datetime(raw_date.strip())
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                dt = None

    if dt is None:
        return None
    local_dt = dt.astimezone(ISRAEL_TZ)
    return local_dt.strftime("%d/%m/%Y %H:%M")


def format_tweet_text(
    tweet: dict[str, Any],
    tracked_username: str,
    fallback_handle: str,
    session: Optional[requests.Session] = None,
) -> str:
    author = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
    author_handle = str(author.get("screen_name") or fallback_handle).strip()
    author_name = str(author.get("name") or "").strip()

    lines: list[str] = []
    if author_handle.lower() != tracked_username.lower():
        lines.append(f"🔁 ריפוסט על ידי @{tracked_username}")

    if author_name and author_name.lower() != author_handle.lower():
        lines.append(f"👤 {author_name} (@{author_handle})")
    else:
        lines.append(f"👤 @{author_handle}")

    post_date = format_tweet_date(tweet)
    if post_date:
        lines.append(f"🕒 {post_date}")

    body = str(tweet.get("text") or "").strip()
    if body:
        body_translated: Optional[str] = None
        if needs_hebrew_translation(body, tweet.get("lang")):
            fx_trans = tweet.get("translation")
            if isinstance(fx_trans, dict) and fx_trans.get("text"):
                body_translated = str(fx_trans["text"]).strip()
            elif session is not None:
                body_translated = translate_to_hebrew(session, body)
        lines.append("")
        if body_translated:
            lines.append("🌐 מתורגם לעברית:")
            lines.append(body_translated)
        else:
            lines.append(body)

    quote = tweet.get("quote")
    if isinstance(quote, dict):
        q_author = quote.get("author") if isinstance(quote.get("author"), dict) else {}
        q_handle = str(q_author.get("screen_name") or "").strip()
        q_name = str(q_author.get("name") or "").strip()
        q_text = str(quote.get("text") or "").strip()
        q_date = format_tweet_date(quote)
        q_date_suffix = f" • {q_date}" if q_date else ""

        q_translated: Optional[str] = None
        if q_text and needs_hebrew_translation(q_text, quote.get("lang")):
            q_fx_trans = quote.get("translation")
            if isinstance(q_fx_trans, dict) and q_fx_trans.get("text"):
                q_translated = str(q_fx_trans["text"]).strip()
            elif session is not None:
                q_translated = translate_to_hebrew(session, q_text)

        q_header = ""
        if q_name and q_handle:
            q_header = f"💬 ציטוט של {q_name} (@{q_handle}){q_date_suffix}:"
        elif q_handle:
            q_header = f"💬 ציטוט של @{q_handle}{q_date_suffix}:"
        elif q_text:
            q_header = f"💬 פוסט מצוטט{q_date_suffix}:"

        if q_header or q_text:
            lines.append("")
            if q_header:
                lines.append(q_header)
            if q_translated:
                lines.append("🌐 מתורגם לעברית:")
                lines.append(q_translated)
            elif q_text:
                lines.append(q_text)

    return "\n".join(lines).strip()
