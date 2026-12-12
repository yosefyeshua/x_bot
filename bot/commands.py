from __future__ import annotations

from typing import Any, Callable, Dict, Optional

import requests

from bot.state import get_topic_display_name, normalize_username
from bot.telegram_client import TelegramAPIError, TelegramClient
from bot.x_fetcher import fetch_profile_display_name

SyncCallback = Callable[[requests.Session, TelegramClient, Dict[str, Any]], int]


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


def send_action_menu(
    tg: TelegramClient,
    state: dict[str, Any],
    text: str = "בחר פעולה:",
    *,
    topic_id: Optional[int] = None,
) -> None:
    res = tg.send_message(text, topic_id=topic_id, reply_markup=build_control_panel_markup())
    if topic_id is None and isinstance(res, dict) and res.get("message_id"):
        state["panel_message_id"] = int(res["message_id"])


def ensure_general_control_panel(tg: TelegramClient, state: dict[str, Any], *, force: bool = False) -> None:
    if state.get("panel_message_id") is not None and not force:
        return
    try:
        send_action_menu(tg, state, "בחר פעולה:", topic_id=None)
        print(f"Posted General control panel (message_id={state.get('panel_message_id')})")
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
        send_action_menu(tg, state, "שם משתמש לא תקין. נסה שוב:", topic_id=reply_topic_id)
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
        send_action_menu(tg, state, "שם משתמש לא תקין. נסה שוב:", topic_id=reply_topic_id)
        return

    users: dict[str, dict[str, Any]] = state["users"]
    if username not in users:
        send_action_menu(
            tg,
            state,
            f"המשתמש @{username} לא נמצא ברשימת המעקב.\nבחר פעולה:",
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

    confirm_topic_id = (
        None if (removed_topic_id is not None and reply_topic_id == int(removed_topic_id)) else reply_topic_id
    )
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
        send_action_menu(tg, state, "אין כרגע משתמשים פעילים במעקב.\nבחר פעולה:", topic_id=reply_topic_id)
        return
    lines = [f"משתמשים פעילים במעקב ({len(users)}):"]
    for uname in sorted(users.keys()):
        display = str(users[uname].get("name") or "").strip()
        if display and display.lower() != uname.lower():
            lines.append(f"• {display} (@{uname})")
        else:
            lines.append(f"• @{uname}")
    send_action_menu(tg, state, "\n".join(lines), topic_id=reply_topic_id)


def handle_callback_query(
    session: requests.Session,
    tg: TelegramClient,
    state: dict[str, Any],
    callback: dict[str, Any],
    *,
    is_listener: bool = False,
    on_sync: Optional[SyncCallback] = None,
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
        tg.send_message("הקש שם משתמש:", topic_id=reply_topic_id)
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
        if is_listener and on_sync is not None:
            tg.send_message("🔄 טוען פוסטים חדשים מכל המשתמשים...", topic_id=reply_topic_id)
            sent_count = on_sync(session, tg, state)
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


def handle_command(
    session: requests.Session,
    tg: TelegramClient,
    state: dict[str, Any],
    cmd: str,
    rest: str,
    reply_topic_id: Optional[int],
    *,
    is_listener: bool = False,
    on_sync: Optional[SyncCallback] = None,
) -> None:
    if cmd == "/add":
        if not rest:
            state["pending_action"] = "add"
            tg.send_message("הקש שם משתמש:", topic_id=reply_topic_id)
            return
        state["pending_action"] = None
        add_tracked_user(session, tg, state, rest, reply_topic_id)
    elif cmd == "/remove":
        state["pending_action"] = None
        if not rest:
            users = state["users"]
            if not users:
                send_action_menu(tg, state, "אין כרגע משתמשים להסרה.\nבחר פעולה:", topic_id=reply_topic_id)
            else:
                tg.send_message(
                    "בחר משתמש להסרה:",
                    topic_id=reply_topic_id,
                    reply_markup=build_remove_keyboard(users),
                )
            return
        remove_tracked_user(tg, state, rest.split()[0], reply_topic_id)
    elif cmd == "/sync":
        if is_listener and on_sync is not None:
            tg.send_message("🔄 טוען פוסטים חדשים מכל המשתמשים...", topic_id=reply_topic_id)
            sent_count = on_sync(session, tg, state)
            send_action_menu(
                tg,
                state,
                f"✅ הסתיימה הטעינה ({sent_count} פוסטים חדשים נשלחו).\nבחר פעולה:",
                topic_id=reply_topic_id,
            )
    elif cmd == "/list":
        send_user_list(tg, state, reply_topic_id)
    elif cmd == "/menu":
        ensure_general_control_panel(tg, state, force=True)


def process_commands(
    session: requests.Session,
    tg: TelegramClient,
    state: dict[str, Any],
    *,
    poll_timeout: int = 0,
    bot_username: Optional[str] = None,
    is_listener: bool = False,
    on_sync: Optional[SyncCallback] = None,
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
                handle_callback_query(
                    session,
                    tg,
                    state,
                    callback,
                    is_listener=is_listener,
                    on_sync=on_sync,
                )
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
                handle_command(
                    session,
                    tg,
                    state,
                    cmd,
                    rest,
                    reply_topic_id,
                    is_listener=is_listener,
                    on_sync=on_sync,
                )
            except Exception as exc:
                print(f"Error handling command '{text}': {exc}")
        elif text.lower() == "add":
            handle_command(session, tg, state, "/add", "", reply_topic_id, is_listener=is_listener, on_sync=on_sync)
        elif text.lower() == "remove":
            handle_command(session, tg, state, "/remove", "", reply_topic_id, is_listener=is_listener, on_sync=on_sync)
        elif state.get("pending_action") == "add" and reply_topic_id is None:
            state["pending_action"] = None
            try:
                add_tracked_user(session, tg, state, text, reply_topic_id=None)
            except Exception as exc:
                print(f"Error handling pending add '{text}': {exc}")

    state["last_update_id"] = max_update_id
    return True
