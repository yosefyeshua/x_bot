from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

STATE_FILE = Path(__file__).resolve().parent.parent / "state.json"
TELEGRAM_API_BASE = "https://api.telegram.org"
FXTWITTER_WEB_BASE = "https://fxtwitter.com"
FXTWITTER_API_BASE = "https://api.fxtwitter.com"

REQUEST_TIMEOUT = 20
HEAD_TIMEOUT = 5
VIDEO_DOWNLOAD_TIMEOUT = 60
MAX_CAPTION_LEN = 1024
MAX_MESSAGE_LEN = 4000
MAX_MEDIA_GROUP_SIZE = 10
PREFERRED_VIDEO_MAX_BYTES = 5 * 1024 * 1024  # 5 MB target for mobile-friendly videos
MAX_VIDEO_UPLOAD_BYTES = 48 * 1024 * 1024  # 48 MB Telegram Bot API upload cap
MAX_SEEN_PER_USER = 250
INITIAL_POST_LIMIT = 3
MAX_POSTS_PER_RUN = 10
MESSAGE_DELAY_SECONDS = 1.5
USER_DELAY_SECONDS = 4.0

USERNAME_RE = re.compile(r"^[a-z0-9_]{1,15}$")


def create_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST", "HEAD"]),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": "Mozilla/5.0"})
    return session


def load_state(path: Path = STATE_FILE) -> dict[str, Any]:
    default_state: dict[str, Any] = {
        "last_update_id": 0,
        "panel_message_id": None,
        "pending_action": None,
        "users": {},
    }
    if not path.exists():
        return default_state

    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        return default_state

    last_update_id = int(data.get("last_update_id", 0) or 0)
    panel_message_id = data.get("panel_message_id")
    if panel_message_id is not None:
        panel_message_id = int(panel_message_id)
    pending_action = data.get("pending_action")
    if pending_action is not None:
        pending_action = str(pending_action)

    raw_users = data.get("users")
    users: dict[str, dict[str, Any]] = {}
    if isinstance(raw_users, dict):
        for uname, udata in raw_users.items():
            clean_name = str(uname).strip().lstrip("@").lower()
            if not clean_name:
                continue
            if not isinstance(udata, dict):
                udata = {}
            topic_id = udata.get("topic_id")
            if topic_id is not None:
                topic_id = int(topic_id)
            display_name = str(udata.get("name") or "").strip() or None
            seen = [str(tid) for tid in (udata.get("seen") or [])]
            entry: dict[str, Any] = {
                "topic_id": topic_id,
                "seen": seen[-MAX_SEEN_PER_USER:],
            }
            if display_name:
                entry["name"] = display_name
            users[clean_name] = entry

    return {
        "last_update_id": last_update_id,
        "panel_message_id": panel_message_id,
        "pending_action": pending_action,
        "users": users,
    }


def state_snapshot(state: dict[str, Any]) -> str:
    return json.dumps(state, ensure_ascii=False, sort_keys=True)


def save_state(state: dict[str, Any], path: Path = STATE_FILE) -> None:
    content = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    path.write_text(content, encoding="utf-8")


def normalize_username(raw: str) -> Optional[str]:
    value = raw.strip()
    if not value:
        return None

    if "://" in value or value.lower().startswith(("x.com/", "twitter.com/", "fxtwitter.com/", "www.")):
        url_str = value if "://" in value else f"https://{value}"
        parsed = urlparse(url_str)
        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments:
            return None
        value = segments[0]

    value = value.lstrip("@").strip().lower()
    if not USERNAME_RE.match(value):
        return None
    return value


def get_topic_display_name(username: str, user_data: dict[str, Any]) -> str:
    name = str(user_data.get("name") or "").strip()
    return (name or username)[:128]


def split_text(text: str, max_len: int = MAX_MESSAGE_LEN) -> list[str]:
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at < max_len // 2:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks
