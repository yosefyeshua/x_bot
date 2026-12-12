from __future__ import annotations

import argparse
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import feedparser
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

STATE_FILE = Path(__file__).resolve().parent / "state.json"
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
MESSAGE_DELAY_SECONDS = 1.5

USERNAME_RE = re.compile(r"^[a-z0-9_]{1,15}$")
TWEET_URL_RE = re.compile(
    r"https?://(?:(?:www\.|mobile\.)?(?:x|twitter|fxtwitter|fixupx|vxtwitter)\.com)/([^/]+)/status/(\d+)",
    re.IGNORECASE,
)


class TelegramAPIError(RuntimeError):
    """Raised when the Telegram Bot API returns an error response."""

    def __init__(self, method: str, description: str, error_code: Optional[int] = None) -> None:
        self.method = method
        self.description = description
        self.error_code = error_code
        super().__init__(f"Telegram API error in {method} ({error_code}): {description}")

    @property
    def is_thread_not_found(self) -> bool:
        return "message thread not found" in self.description.lower()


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
    if not path.exists():
        return {
            "last_update_id": 0,
            "panel_message_id": None,
            "pending_action": None,
            "users": {},
        }

    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        return {
            "last_update_id": 0,
            "panel_message_id": None,
            "pending_action": None,
            "users": {},
        }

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


HEBREW_CHAR_RE = re.compile(r"[\u0590-\u05FF]")
LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
STRIP_NON_PROSE_RE = re.compile(r"https?://\S+|@\w+|\$[A-Za-z]{1,6}\b|#\w+")


def needs_hebrew_translation(text: str, lang: Optional[str] = None) -> bool:
    if not text or not text.strip():
        return False
    if lang and lang.lower() in ("iw", "he"):
        return False

    prose = STRIP_NON_PROSE_RE.sub(" ", text)
    he_count = len(HEBREW_CHAR_RE.findall(prose))
    en_count = len(LATIN_CHAR_RE.findall(prose))

    # Do not translate Hebrew posts that merely mention English tickers or terms
    if he_count >= 5:
        return False
    return en_count >= 20 and en_count > he_count * 3


def _translate_via_google(session: requests.Session, text: str) -> Optional[str]:
    try:
        resp = session.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": "iw", "dt": "t", "q": text},
            timeout=15,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if isinstance(data, list) and data and isinstance(data[0], list):
            translated = "".join(str(seg[0]) for seg in data[0] if isinstance(seg, list) and seg and seg[0])
            if translated.strip():
                return translated.strip()
    except Exception:
        pass
    return None


def _translate_chunk_via_mymemory(session: requests.Session, chunk: str) -> Optional[str]:
    try:
        resp = session.get(
            "https://api.mymemory.translated.net/get",
            params={"q": chunk, "langpair": "en|he"},
            timeout=15,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if int(data.get("responseStatus") or 0) != 200:
            return None
        translated = str((data.get("responseData") or {}).get("translatedText") or "").strip()
        if translated and "MYMEMORY WARNING" not in translated.upper():
            return translated
    except Exception:
        pass
    return None


def translate_to_hebrew(session: requests.Session, text: str) -> Optional[str]:
    # 1. Try Google Translate in chunks of up to 1800 chars
    gt_chunks = split_text(text, 1800)
    gt_results: list[str] = []
    gt_ok = True
    for chunk in gt_chunks:
        res = _translate_via_google(session, chunk)
        if not res:
            gt_ok = False
            break
        gt_results.append(res)
    if gt_ok and gt_results:
        return "\n".join(gt_results).strip()

    # 2. Fallback: MyMemory API in <= 450-char chunks, preserving line breaks
    translated_lines: list[str] = []
    for para in text.split("\n"):
        stripped = para.strip()
        if not stripped:
            translated_lines.append("")
            continue
        sub_chunks = split_text(stripped, 450)
        sub_out: list[str] = []
        for sc in sub_chunks:
            res = _translate_chunk_via_mymemory(session, sc)
            if not res:
                return None
            sub_out.append(res)
        translated_lines.append(" ".join(sub_out))

    result = "\n".join(translated_lines).strip()
    return result or None


def parse_display_name_from_feed_title(title: str, username: str) -> Optional[str]:
    cleaned = title.strip()
    if not cleaned:
        return None
    # Typical formats: "משאם אחזקות (@nav09284172) / X" or "Posts by משאם אחזקות (@nav09284172)"
    cleaned = re.sub(r"^Posts\s+by\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(rf"\s*\(@?{re.escape(username)}\).*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*/\s*(?:X|Twitter)\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip(" -–—:")
    if not cleaned or cleaned.lower() == username.lower():
        return None
    return cleaned[:128]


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

    # Fallback: extract display name from RSS feed title or first own tweet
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


def get_topic_display_name(username: str, user_data: dict[str, Any]) -> str:
    name = str(user_data.get("name") or "").strip()
    return (name or username)[:128]


def build_control_panel_markup() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "➕ הוסף משתמש (ADD)", "callback_data": "menu:add"},
                {"text": "➖ הסר משתמש (REMOVE)", "callback_data": "menu:remove"},
            ],
            [
                {"text": "🔄 טען פוסטים עכשיו", "callback_data": "menu:sync"},
            ],
        ]
    }


def build_remove_keyboard(users: dict[str, dict[str, Any]]) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    for uname in sorted(users.keys()):
        display = str(users[uname].get("name") or "").strip()
        label = f"🗑️ {display} (@{uname})" if display and display.lower() != uname.lower() else f"🗑️ @{uname}"
        rows.append([{"text": label[:60], "callback_data": f"rm:{uname}"}])
    rows.append([{"text": "❌ ביטול", "callback_data": "menu:cancel"}])
    return {"inline_keyboard": rows}


class TelegramClient:
    def __init__(self, session: requests.Session, bot_token: str, chat_id: str) -> None:
        self.session = session
        self.bot_token = bot_token
        self.chat_id = str(chat_id)

    def _call(
        self,
        method: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        data: Optional[dict[str, Any]] = None,
        files: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        timeout: int = REQUEST_TIMEOUT,
    ) -> Any:
        url = f"{TELEGRAM_API_BASE}/bot{self.bot_token}/{method}"
        if params is not None and json_body is None and data is None and files is None:
            response = self.session.get(url, params=params, timeout=timeout)
        else:
            response = self.session.post(
                url,
                json=json_body,
                data=data,
                files=files,
                timeout=timeout,
            )

        try:
            payload = response.json()
        except ValueError:
            response.raise_for_status()
            raise TelegramAPIError(method, f"Invalid JSON response (HTTP {response.status_code})", response.status_code)

        if not payload.get("ok"):
            raise TelegramAPIError(
                method,
                str(payload.get("description") or f"HTTP {response.status_code}"),
                payload.get("error_code") or response.status_code,
            )
        return payload.get("result")

    def set_my_commands(self) -> None:
        commands = [
            {"command": "add", "description": "הוספת משתמש X"},
            {"command": "remove", "description": "הסרת משתמש X"},
        ]
        try:
            self._call("setMyCommands", json_body={"commands": commands})
        except Exception as exc:
            print(f"setMyCommands failed (non-fatal): {exc}")

    def get_me(self) -> dict[str, Any]:
        return self._call("getMe")

    def get_updates(self, offset: Optional[int] = None, *, poll_timeout: int = 0) -> list[dict[str, Any]]:
        updates: list[dict[str, Any]] = []
        current_offset = offset
        while True:
            params: dict[str, Any] = {
                "timeout": poll_timeout,
                "limit": 100,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            }
            if current_offset is not None:
                params["offset"] = current_offset

            batch = self._call("getUpdates", params=params, timeout=max(REQUEST_TIMEOUT, poll_timeout + 15))
            if not batch:
                break
            updates.extend(batch)
            current_offset = int(batch[-1]["update_id"]) + 1
            if poll_timeout > 0 or len(batch) < 100:
                break
        return updates

    def answer_callback_query(self, callback_query_id: str, text: Optional[str] = None) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        try:
            self._call("answerCallbackQuery", json_body=payload)
        except Exception as exc:
            # Expected if callback was clicked minutes earlier before a scheduled run
            print(f"answerCallbackQuery skipped ({exc})")

    def create_forum_topic(self, name: str) -> int:
        result = self._call(
            "createForumTopic",
            json_body={"chat_id": self.chat_id, "name": name[:128]},
        )
        return int(result["message_thread_id"])

    def edit_forum_topic(self, topic_id: int, name: str) -> None:
        self._call(
            "editForumTopic",
            json_body={"chat_id": self.chat_id, "message_thread_id": topic_id, "name": name[:128]},
        )

    def delete_forum_topic(self, topic_id: int) -> None:
        self._call(
            "deleteForumTopic",
            json_body={"chat_id": self.chat_id, "message_thread_id": topic_id},
        )

    def close_forum_topic(self, topic_id: int) -> None:
        self._call(
            "closeForumTopic",
            json_body={"chat_id": self.chat_id, "message_thread_id": topic_id},
        )

    def pin_chat_message(self, message_id: int, *, disable_notification: bool = True) -> None:
        try:
            self._call(
                "pinChatMessage",
                json_body={
                    "chat_id": self.chat_id,
                    "message_id": message_id,
                    "disable_notification": disable_notification,
                },
            )
        except Exception as exc:
            print(f"pinChatMessage failed (non-fatal): {exc}")

    def delete_message(self, message_id: int) -> None:
        try:
            self._call(
                "deleteMessage",
                json_body={"chat_id": self.chat_id, "message_id": message_id},
            )
        except Exception:
            pass

    def send_message(
        self,
        text: str,
        *,
        topic_id: Optional[int] = None,
        disable_web_page_preview: bool = True,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if topic_id is not None:
            payload["message_thread_id"] = topic_id
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call("sendMessage", json_body=payload)

    def send_text_chunks(
        self,
        text: str,
        *,
        topic_id: Optional[int] = None,
        disable_web_page_preview: bool = True,
    ) -> None:
        chunks = split_text(text, MAX_MESSAGE_LEN)
        for idx, chunk in enumerate(chunks):
            self.send_message(
                chunk,
                topic_id=topic_id,
                disable_web_page_preview=disable_web_page_preview,
            )
            if idx < len(chunks) - 1:
                time.sleep(MESSAGE_DELAY_SECONDS)

    def send_photo(
        self,
        photo_url: str,
        *,
        caption: Optional[str] = None,
        topic_id: Optional[int] = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "photo": photo_url,
        }
        if caption:
            payload["caption"] = caption
        if topic_id is not None:
            payload["message_thread_id"] = topic_id
        self._call("sendPhoto", json_body=payload)

    def _download_video_bytes(self, video_url: str) -> Optional[bytes]:
        with self.session.get(video_url, stream=True, timeout=VIDEO_DOWNLOAD_TIMEOUT) as resp:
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

    def send_video(
        self,
        video_url: str,
        *,
        caption: Optional[str] = None,
        topic_id: Optional[int] = None,
        fallback_urls: Optional[list[str]] = None,
    ) -> None:
        candidates: list[str] = []
        for u in [video_url] + (fallback_urls or []):
            if u and u not in candidates:
                candidates.append(u)

        # 1. Try sending by URL in preferred order (best quality <= 5MB first)
        for candidate_url in candidates:
            payload: dict[str, Any] = {
                "chat_id": self.chat_id,
                "video": candidate_url,
                "supports_streaming": True,
            }
            if caption:
                payload["caption"] = caption
            if topic_id is not None:
                payload["message_thread_id"] = topic_id

            try:
                self._call("sendVideo", json_body=payload)
                return
            except TelegramAPIError as exc:
                if exc.is_thread_not_found:
                    raise
                print(f"sendVideo by URL failed ({exc.description}); trying next quality / upload fallback...")

        # 2. Fallback: download MP4 into memory (< 48MB) and upload via multipart/form-data
        for candidate_url in candidates:
            try:
                video_bytes = self._download_video_bytes(candidate_url)
            except requests.RequestException as exc:
                print(f"Video download failed ({exc}); trying next variant...")
                continue
            if not video_bytes:
                continue

            data: dict[str, Any] = {
                "chat_id": self.chat_id,
                "supports_streaming": "true",
            }
            if caption:
                data["caption"] = caption
            if topic_id is not None:
                data["message_thread_id"] = str(topic_id)

            files = {"video": ("video.mp4", io.BytesIO(video_bytes), "video/mp4")}
            self._call("sendVideo", data=data, files=files, timeout=VIDEO_DOWNLOAD_TIMEOUT)
            return

        raise RuntimeError("Video could not be sent or downloaded under the 48MB limit.")

    def send_media_group(
        self,
        media_items: list[dict[str, Any]],
        *,
        caption: Optional[str] = None,
        topic_id: Optional[int] = None,
    ) -> None:
        tg_media: list[dict[str, Any]] = []
        for idx, item in enumerate(media_items[:MAX_MEDIA_GROUP_SIZE]):
            entry: dict[str, Any] = {
                "type": item["type"],
                "media": item["url"],
            }
            if item["type"] == "video":
                entry["supports_streaming"] = True
            if idx == 0 and caption:
                entry["caption"] = caption
            tg_media.append(entry)

        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "media": tg_media,
        }
        if topic_id is not None:
            payload["message_thread_id"] = topic_id
        self._call("sendMediaGroup", json_body=payload)


def send_action_menu(tg: TelegramClient, state: dict[str, Any], text: str = "בחר פעולה:", *, topic_id: Optional[int] = None) -> None:
    res = tg.send_message(
        text,
        topic_id=topic_id,
        reply_markup=build_control_panel_markup(),
    )
    if topic_id is None and isinstance(res, dict) and res.get("message_id"):
        state["panel_message_id"] = int(res["message_id"])


def ensure_general_control_panel(tg: TelegramClient, state: dict[str, Any], *, force: bool = False) -> None:
    if state.get("panel_message_id") is not None and not force:
        return
    try:
        res = tg.send_message(
            "בחר פעולה:",
            topic_id=None,
            reply_markup=build_control_panel_markup(),
        )
        msg_id = int(res["message_id"])
        state["panel_message_id"] = msg_id
        print(f"Posted General control panel (message_id={msg_id})")
    except Exception as exc:
        print(f"Failed to post General control panel: {exc}")


def add_tracked_user(
    session: requests.Session,
    tg: TelegramClient,
    state: dict[str, Any],
    raw_input: str,
    reply_topic_id: Optional[int],
) -> None:
    parts = raw_input.strip().split(None, 1)
    raw_user = parts[0] if parts else ""
    custom_name = parts[1].strip() if len(parts) > 1 else ""

    username = normalize_username(raw_user)
    if not username:
        send_action_menu(
            tg,
            state,
            "שם משתמש לא תקין. נסה שוב:",
            topic_id=reply_topic_id,
        )
        return

    users: dict[str, dict[str, Any]] = state["users"]
    if username in users:
        existing_name = get_topic_display_name(username, users[username])
        send_action_menu(
            tg,
            state,
            f"המשתמש {existing_name} (@{username}) כבר נמצא ברשימת המעקב.\nבחר פעולה:",
            topic_id=reply_topic_id,
        )
        return

    display_name = custom_name or fetch_profile_display_name(session, username) or username
    topic_id = tg.create_forum_topic(display_name)
    user_entry: dict[str, Any] = {"topic_id": topic_id, "seen": []}
    if display_name and display_name.lower() != username.lower():
        user_entry["name"] = display_name
    users[username] = user_entry
    print(f"Added user @{username} ({display_name}) with topic_id={topic_id}")
    send_action_menu(
        tg,
        state,
        f"✅ נוסף: {display_name} (@{username}) — נפתחה לשונית חדשה.\nבחר פעולה:",
        topic_id=reply_topic_id,
    )


def remove_tracked_user(
    tg: TelegramClient,
    state: dict[str, Any],
    raw_user: str,
    reply_topic_id: Optional[int],
) -> None:
    username = normalize_username(raw_user)
    if not username:
        tg.send_message(
            "שימוש: /remove <username>\nלדוגמה: /remove nav09284172",
            topic_id=reply_topic_id,
        )
        return

    users: dict[str, dict[str, Any]] = state["users"]
    if username not in users:
        tg.send_message(
            f"המשתמש @{username} לא נמצא ברשימת המעקב.",
            topic_id=reply_topic_id,
        )
        return

    removed = users.pop(username)
    removed_name = get_topic_display_name(username, removed)
    removed_topic_id = removed.get("topic_id")
    topic_action_note = ""
    if removed_topic_id is not None:
        try:
            tg.delete_forum_topic(int(removed_topic_id))
            topic_action_note = " (הלשונית נמחקה)"
        except Exception as del_exc:
            print(f"deleteForumTopic failed for @{username} ({removed_topic_id}): {del_exc}")
            try:
                tg.close_forum_topic(int(removed_topic_id))
                topic_action_note = " (הלשונית נסגרה)"
            except Exception as close_exc:
                print(f"closeForumTopic failed for @{username} ({removed_topic_id}): {close_exc}")

    # If the command was sent inside the topic we just deleted, reply in General instead.
    confirm_topic_id = None if (removed_topic_id is not None and reply_topic_id == int(removed_topic_id)) else reply_topic_id
    print(f"Removed user @{username}")
    send_action_menu(
        tg,
        state,
        f"🗑️ הוסר: {removed_name} (@{username}){topic_action_note}.\nבחר פעולה:",
        topic_id=confirm_topic_id,
    )


def send_user_list(tg: TelegramClient, state: dict[str, Any], reply_topic_id: Optional[int]) -> None:
    users: dict[str, dict[str, Any]] = state["users"]
    if not users:
        tg.send_message("אין כרגע משתמשים פעילים במעקב.", topic_id=reply_topic_id)
        return
    lines = [f"משתמשים פעילים במעקב ({len(users)}):"]
    for uname in sorted(users.keys()):
        display = str(users[uname].get("name") or "").strip()
        if display and display.lower() != uname.lower():
            lines.append(f"• {display} (@{uname})")
        else:
            lines.append(f"• @{uname}")
    tg.send_message("\n".join(lines), topic_id=reply_topic_id)


def handle_callback_query(
    session: requests.Session,
    tg: TelegramClient,
    state: dict[str, Any],
    callback: dict[str, Any],
    *,
    is_listener: bool = False,
) -> None:
    cb_id = str(callback.get("id") or "")
    cb_data = str(callback.get("data") or "").strip()
    msg = callback.get("message") or {}
    chat = msg.get("chat") or {}
    if str(chat.get("id")) != tg.chat_id:
        return

    reply_topic_id: Optional[int] = (
        int(msg["message_thread_id"])
        if msg.get("is_topic_message") is True and msg.get("message_thread_id") is not None
        else None
    )

    if cb_id:
        tg.answer_callback_query(cb_id)

    if cb_data == "menu:add":
        state["pending_action"] = "add"
        tg.send_message(
            "הקש שם משתמש:",
            topic_id=reply_topic_id,
        )
    elif cb_data == "menu:remove":
        users = state["users"]
        if not users:
            send_action_menu(tg, state, "אין כרגע משתמשים להסרה.\nבחר פעולה:", topic_id=reply_topic_id)
            return
        tg.send_message(
            "בחר משתמש להסרה:",
            topic_id=reply_topic_id,
            reply_markup=build_remove_keyboard(users),
        )
    elif cb_data == "menu:sync":
        if is_listener:
            tg.send_message("🔄 טוען פוסטים חדשים מכל המשתמשים...", topic_id=reply_topic_id)
            sent_count = sync_all_users(session, tg, state)
            send_action_menu(
                tg,
                state,
                f"✅ הסתיימה הטעינה ({sent_count} פוסטים חדשים נשלחו).\nבחר פעולה:",
                topic_id=reply_topic_id,
            )
    elif cb_data == "menu:list":
        send_user_list(tg, state, reply_topic_id)
    elif cb_data == "menu:cancel":
        state["pending_action"] = None
        if msg.get("message_id") and msg.get("message_id") != state.get("panel_message_id"):
            tg.delete_message(int(msg["message_id"]))
        send_action_menu(tg, state, "בוטל. בחר פעולה:", topic_id=reply_topic_id)
    elif cb_data.startswith("rm:"):
        target = cb_data[3:].strip()
        if msg.get("message_id") and msg.get("message_id") != state.get("panel_message_id"):
            tg.delete_message(int(msg["message_id"]))
        remove_tracked_user(tg, state, target, reply_topic_id)


def process_commands(
    session: requests.Session,
    tg: TelegramClient,
    state: dict[str, Any],
    *,
    poll_timeout: int = 0,
    bot_username: Optional[str] = None,
    is_listener: bool = False,
) -> bool:
    last_id = int(state.get("last_update_id", 0) or 0)
    offset = last_id + 1

    try:
        updates = tg.get_updates(offset=offset, poll_timeout=poll_timeout)
    except TelegramAPIError as exc:
        if exc.error_code == 409 or "webhook" in exc.description.lower():
            print("Webhook is active; skipping getUpdates (commands handled by Cloudflare Worker).")
            return False
        print(f"Failed to fetch Telegram updates: {exc}")
        return False
    except Exception as exc:
        print(f"Failed to fetch Telegram updates: {exc}")
        return False

    if not updates:
        return False

    max_update_id = last_id
    for update in updates:
        update_id = int(update.get("update_id", 0))
        if update_id > max_update_id:
            max_update_id = update_id

        callback = update.get("callback_query")
        if isinstance(callback, dict):
            try:
                handle_callback_query(session, tg, state, callback, is_listener=is_listener)
            except Exception as exc:
                print(f"Error handling callback_query: {exc}")
            continue

        msg = update.get("message")
        if not isinstance(msg, dict):
            continue

        chat = msg.get("chat") or {}
        if str(chat.get("id")) != tg.chat_id:
            continue

        text = (msg.get("text") or "").strip()
        if not text:
            continue

        reply_topic_id: Optional[int] = (
            int(msg["message_thread_id"])
            if msg.get("is_topic_message") is True and msg.get("message_thread_id") is not None
            else None
        )

        if text.startswith("/"):
            parts = text.split(None, 1)
            raw_cmd = parts[0]
            rest = parts[1].strip() if len(parts) > 1 else ""
            if "@" in raw_cmd:
                cmd_base, mention = raw_cmd.split("@", 1)
                cmd = cmd_base.lower()
                # Support accidental "/add@target_user" (no space) when mention isn't the bot itself
                if (
                    not rest
                    and cmd in ("/add", "/remove")
                    and mention
                    and (bot_username is None or mention.lower() != bot_username.lower())
                    and not mention.lower().endswith("bot")
                ):
                    rest = mention
            else:
                cmd = raw_cmd.lower()
            try:
                handle_command(session, tg, state, cmd, rest, reply_topic_id)
            except Exception as exc:
                print(f"Error handling command '{text}': {exc}")
        elif text.lower() == "add":
            try:
                handle_command(session, tg, state, "/add", "", reply_topic_id)
            except Exception as exc:
                print(f"Error handling plain ADD: {exc}")
        elif text.lower() == "remove":
            try:
                handle_command(session, tg, state, "/remove", "", reply_topic_id)
            except Exception as exc:
                print(f"Error handling plain REMOVE: {exc}")
        elif state.get("pending_action") == "add" and reply_topic_id is None:
            # User replied in General after clicking ADD
            state["pending_action"] = None
            try:
                add_tracked_user(session, tg, state, text, reply_topic_id=None)
            except Exception as exc:
                print(f"Error handling pending add '{text}': {exc}")

    state["last_update_id"] = max_update_id
    return True


def handle_command(
    session: requests.Session,
    tg: TelegramClient,
    state: dict[str, Any],
    cmd: str,
    rest: str,
    reply_topic_id: Optional[int],
) -> None:
    if cmd == "/add":
        if not rest:
            state["pending_action"] = "add"
            tg.send_message(
                "הקש שם משתמש:",
                topic_id=reply_topic_id,
            )
            return
        state["pending_action"] = None
        add_tracked_user(session, tg, state, rest, reply_topic_id)
    elif cmd == "/remove":
        state["pending_action"] = None
        if not rest:
            users = state["users"]
            if not users:
                tg.send_message("אין כרגע משתמשים פעילים להסרה.", topic_id=reply_topic_id)
            else:
                tg.send_message(
                    "➖ בחר את המשתמש שברצונך להסיר מהמעקב:",
                    topic_id=reply_topic_id,
                    reply_markup=build_remove_keyboard(users),
                )
            return
        remove_tracked_user(tg, state, rest.split()[0], reply_topic_id)
    elif cmd == "/list":
        send_user_list(tg, state, reply_topic_id)
    elif cmd == "/menu":
        ensure_general_control_panel(tg, state, force=True)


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
        candidates = [
            entry.get("link") or "",
            entry.get("id") or "",
            entry.get("guid") or "",
        ]
        matched: Optional[tuple[str, str]] = None
        for candidate in candidates:
            m = TWEET_URL_RE.search(candidate)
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


def _select_video_urls(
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
        # Highest known bitrate fallback for the main URL if it wasn't listed in formats
        max_br = max(by_url.values()) + 1 if by_url else 0
        by_url[direct_url] = max_br

    if not by_url:
        return []

    # Sort variants from highest quality (bitrate) to lowest quality
    sorted_variants = sorted(by_url.items(), key=lambda kv: kv[1], reverse=True)
    if len(sorted_variants) == 1:
        return [sorted_variants[0][0]]

    under_limit: list[str] = []
    over_limit: list[tuple[int, str]] = []

    for url, bitrate in sorted_variants:
        size_bytes: Optional[int] = None
        est_bytes = int((bitrate * duration) / 8) if (bitrate > 0 and duration > 0) else None

        # Only spend a HEAD request if the estimate isn't wildly above 2x limit (or if estimate is unknown)
        if est_bytes is None or est_bytes <= max_preferred_bytes * 2:
            size_bytes = _probe_content_length(session, url)
        if size_bytes is None:
            size_bytes = est_bytes

        if size_bytes is not None and size_bytes <= max_preferred_bytes:
            under_limit.append(url)
        else:
            over_limit.append((size_bytes if size_bytes is not None else bitrate, url))

    # Best quality that stays <= 5MB first; if nothing is <= 5MB, smallest file first!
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
        urls = _select_video_urls(video_obj, session=session)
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

        q_translated: Optional[str] = None
        if q_text and needs_hebrew_translation(q_text, quote.get("lang")):
            q_fx_trans = quote.get("translation")
            if isinstance(q_fx_trans, dict) and q_fx_trans.get("text"):
                q_translated = str(q_fx_trans["text"]).strip()
            elif session is not None:
                q_translated = translate_to_hebrew(session, q_text)

        q_header = ""
        if q_name and q_handle:
            q_header = f"💬 ציטוט של {q_name} (@{q_handle}):"
        elif q_handle:
            q_header = f"💬 ציטוט של @{q_handle}:"
        elif q_text:
            q_header = "💬 פוסט מצוטט:"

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


def send_single_media(
    tg: TelegramClient,
    item: dict[str, Any],
    *,
    caption: Optional[str],
    topic_id: int,
) -> None:
    if item["type"] == "photo":
        tg.send_photo(item["url"], caption=caption, topic_id=topic_id)
    else:
        tg.send_video(
            item["url"],
            caption=caption,
            topic_id=topic_id,
            fallback_urls=item.get("fallback_urls"),
        )


def send_post_to_topic(
    tg: TelegramClient,
    text: str,
    media: list[dict[str, Any]],
    topic_id: int,
) -> None:
    if not media:
        tg.send_text_chunks(text, topic_id=topic_id, disable_web_page_preview=True)
        return

    fits_caption = len(text) <= MAX_CAPTION_LEN
    caption = text if fits_caption else None

    if len(media) == 1:
        send_single_media(tg, media[0], caption=caption, topic_id=topic_id)
    else:
        chunks = [media[i : i + MAX_MEDIA_GROUP_SIZE] for i in range(0, len(media), MAX_MEDIA_GROUP_SIZE)]
        for c_idx, group in enumerate(chunks):
            group_caption = caption if c_idx == 0 else None
            if len(group) == 1:
                send_single_media(tg, group[0], caption=group_caption, topic_id=topic_id)
            else:
                try:
                    tg.send_media_group(group, caption=group_caption, topic_id=topic_id)
                except TelegramAPIError as exc:
                    if exc.is_thread_not_found:
                        raise
                    print(f"sendMediaGroup failed ({exc.description}); falling back to individual media sends...")
                    for m_idx, item in enumerate(group):
                        item_caption = group_caption if m_idx == 0 else None
                        send_single_media(tg, item, caption=item_caption, topic_id=topic_id)
                        if m_idx < len(group) - 1:
                            time.sleep(MESSAGE_DELAY_SECONDS)
            if c_idx < len(chunks) - 1:
                time.sleep(MESSAGE_DELAY_SECONDS)

    if not fits_caption and text:
        time.sleep(MESSAGE_DELAY_SECONDS)
        tg.send_text_chunks(text, topic_id=topic_id, disable_web_page_preview=True)


def sync_topic_name(
    tg: TelegramClient,
    username: str,
    user_data: dict[str, Any],
    discovered_name: Optional[str],
) -> None:
    if not discovered_name:
        return
    clean_name = discovered_name.strip()[:128]
    if not clean_name or clean_name.lower() == username.lower():
        return

    current_name = str(user_data.get("name") or "").strip()
    if current_name == clean_name:
        return

    user_data["name"] = clean_name
    topic_id = user_data.get("topic_id")
    if topic_id is not None:
        try:
            tg.edit_forum_topic(int(topic_id), clean_name)
            print(f"Renamed topic {topic_id} for @{username} -> '{clean_name}'")
        except Exception as exc:
            print(f"Failed to rename topic {topic_id} for @{username}: {exc}")


def ensure_user_topic(tg: TelegramClient, username: str, user_data: dict[str, Any]) -> int:
    topic_id = user_data.get("topic_id")
    if topic_id is not None:
        return int(topic_id)

    topic_name = get_topic_display_name(username, user_data)
    new_topic_id = tg.create_forum_topic(topic_name)
    user_data["topic_id"] = new_topic_id
    print(f"Auto-created topic for @{username} ('{topic_name}'): topic_id={new_topic_id}")
    return new_topic_id


def send_post_with_topic_recovery(
    tg: TelegramClient,
    username: str,
    user_data: dict[str, Any],
    text: str,
    media: list[dict[str, Any]],
) -> None:
    topic_id = ensure_user_topic(tg, username, user_data)
    try:
        send_post_to_topic(tg, text, media, topic_id)
    except TelegramAPIError as exc:
        if not exc.is_thread_not_found:
            raise
        print(f"Topic {topic_id} for @{username} was not found; recreating topic and retrying...")
        user_data["topic_id"] = None
        new_topic_id = ensure_user_topic(tg, username, user_data)
        send_post_to_topic(tg, text, media, new_topic_id)


def process_user(
    session: requests.Session,
    tg: TelegramClient,
    username: str,
    user_data: dict[str, Any],
) -> int:
    feed_items, feed_display_name = fetch_feed_tweets(session, username)
    if feed_display_name and not user_data.get("name"):
        sync_topic_name(tg, username, user_data, feed_display_name)

    if not feed_items:
        print(f"No posts found in feed for @{username}.")
        return 0

    # If user still doesn't have a real display name stored, peek at one own tweet to get it
    if not user_data.get("name"):
        for h, tid in feed_items:
            if h.lower() == username.lower():
                try:
                    sample_tweet = fetch_tweet_json(session, h, tid)
                    author = sample_tweet.get("author") if isinstance(sample_tweet.get("author"), dict) else {}
                    sync_topic_name(tg, username, user_data, str(author.get("name") or ""))
                except Exception:
                    pass
                break

    seen: list[str] = user_data.setdefault("seen", [])
    seen_set = set(seen)
    is_new_user = len(seen) == 0

    if is_new_user:
        older_items = feed_items[INITIAL_POST_LIMIT:]
        for _, tid in reversed(older_items):
            if tid not in seen_set:
                seen.append(tid)
                seen_set.add(tid)
        to_send = list(reversed(feed_items[:INITIAL_POST_LIMIT]))
    else:
        unseen = [(h, tid) for (h, tid) in feed_items if tid not in seen_set]
        to_send = list(reversed(unseen))

    if not to_send:
        if len(seen) > MAX_SEEN_PER_USER:
            user_data["seen"] = seen[-MAX_SEEN_PER_USER:]
        print(f"No new posts for @{username}.")
        return 0

    ensure_user_topic(tg, username, user_data)
    sent_count = 0

    for idx, (handle, tweet_id) in enumerate(to_send):
        try:
            tweet = fetch_tweet_json(session, handle, tweet_id)
            if handle.lower() == username.lower():
                author = tweet.get("author") if isinstance(tweet.get("author"), dict) else {}
                sync_topic_name(tg, username, user_data, str(author.get("name") or ""))

            text = format_tweet_text(tweet, username, handle, session=session)
            media = extract_tweet_media(tweet, session=session)
            send_post_with_topic_recovery(tg, username, user_data, text, media)

            if tweet_id not in seen_set:
                seen.append(tweet_id)
                seen_set.add(tweet_id)
            if len(seen) > MAX_SEEN_PER_USER:
                del seen[:-MAX_SEEN_PER_USER]

            sent_count += 1
            print(f"Sent post {handle}/{tweet_id} to @{username} (topic_id={user_data['topic_id']})")
        except Exception as exc:
            print(f"Error processing post {handle}/{tweet_id} for @{username}: {exc}")

        if idx < len(to_send) - 1:
            time.sleep(MESSAGE_DELAY_SECONDS)

    if len(seen) > MAX_SEEN_PER_USER:
        user_data["seen"] = seen[-MAX_SEEN_PER_USER:]
    return sent_count


def sync_all_users(session: requests.Session, tg: TelegramClient, state: dict[str, Any]) -> int:
    total_sent = 0
    items = list(state["users"].items())
    for idx, (username, user_data) in enumerate(items):
        try:
            total_sent += process_user(session, tg, username, user_data)
        except Exception as exc:
            print(f"Error processing user @{username}: {exc}")
        if idx < len(items) - 1:
            time.sleep(2)
    return total_sent


def run_listener(session: requests.Session, tg: TelegramClient, bot_username: Optional[str]) -> None:
    print("Listening for Telegram buttons & commands in real time (Ctrl+C to stop)...", flush=True)
    state = load_state(STATE_FILE)
    before = state_snapshot(state)
    tg.set_my_commands()
    ensure_general_control_panel(tg, state, force=True)
    after = state_snapshot(state)
    if after != before:
        save_state(state, STATE_FILE)

    try:
        while True:
            state = load_state(STATE_FILE)
            before = state_snapshot(state)
            had_updates = process_commands(
                session,
                tg,
                state,
                poll_timeout=25,
                bot_username=bot_username,
                is_listener=True,
            )
            if had_updates:
                after = state_snapshot(state)
                if after != before:
                    save_state(state, STATE_FILE)
                    print("Saved updated state.json.", flush=True)
    except KeyboardInterrupt:
        print("\nStopped listener.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="X-to-Telegram Forum Bot")
    parser.add_argument(
        "--listen",
        action="store_true",
        help="Listen in real time for General buttons/commands (add/remove/list) without fetching feeds.",
    )
    args = parser.parse_args()

    bot_token = os.environ["BOT_TOKEN"].strip()
    chat_id = os.environ["CHAT_ID"].strip()
    if not bot_token or not chat_id:
        raise ValueError("Environment variables BOT_TOKEN and CHAT_ID must be non-empty.")

    session = create_session()
    tg = TelegramClient(session, bot_token, chat_id)

    bot_username: Optional[str] = None
    try:
        me = tg.get_me()
        bot_username = str(me.get("username") or "").strip() or None
    except Exception:
        pass

    if args.listen:
        run_listener(session, tg, bot_username)
        return

    state = load_state(STATE_FILE)
    before = state_snapshot(state)

    tg.set_my_commands()
    ensure_general_control_panel(tg, state)
    process_commands(session, tg, state, bot_username=bot_username)

    sync_all_users(session, tg, state)

    after = state_snapshot(state)
    if after != before:
        save_state(state, STATE_FILE)
        print("Saved updated state.json.")
    else:
        print("No changes to state.json.")


if __name__ == "__main__":
    main()
