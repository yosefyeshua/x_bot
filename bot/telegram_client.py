from __future__ import annotations

import io
import json
import time
from typing import Any, Optional

import requests

from bot.media import download_video_bytes
from bot.state import (
    MAX_CAPTION_LEN,
    MAX_MEDIA_GROUP_SIZE,
    MAX_MESSAGE_LEN,
    MESSAGE_DELAY_SECONDS,
    REQUEST_TIMEOUT,
    TELEGRAM_API_BASE,
    VIDEO_DOWNLOAD_TIMEOUT,
    get_topic_display_name,
    split_text,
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
            raise TelegramAPIError(
                method,
                f"Invalid JSON response (HTTP {response.status_code})",
                response.status_code,
            )

        if not payload.get("ok"):
            raise TelegramAPIError(
                method,
                str(payload.get("description") or f"HTTP {response.status_code}"),
                payload.get("error_code") or response.status_code,
            )
        return payload.get("result")

    def get_me(self) -> dict[str, Any]:
        return self._call("getMe")

    def set_my_commands(self) -> None:
        commands = [
            {"command": "add", "description": "הוספת משתמש X"},
            {"command": "remove", "description": "הסרת משתמש X"},
            {"command": "sync", "description": "טעינת פוסטים עכשיו"},
        ]
        try:
            self._call("setMyCommands", json_body={"commands": commands})
        except Exception as exc:
            print(f"setMyCommands failed (non-fatal): {exc}")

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

        # 1. Try sending by URL (best quality <= 5MB first)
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
                video_bytes = download_video_bytes(self.session, candidate_url)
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
                    print(f"sendMediaGroup failed ({exc.description}); falling back to individual sends...")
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
