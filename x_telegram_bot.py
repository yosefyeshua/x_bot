from __future__ import annotations

import argparse
import os
import random
import time
from typing import Any, Optional

import requests

from bot.commands import ensure_general_control_panel, process_commands
from bot.media import extract_tweet_media
from bot.state import (
    INITIAL_POST_LIMIT,
    MAX_POSTS_PER_RUN,
    MAX_SEEN_PER_USER,
    MESSAGE_DELAY_SECONDS,
    STATE_FILE,
    USER_DELAY_SECONDS,
    create_session,
    load_state,
    save_state,
    state_snapshot,
)
from bot.telegram_client import (
    TelegramClient,
    ensure_user_topic,
    send_post_with_topic_recovery,
    sync_topic_name,
)
from bot.x_fetcher import fetch_feed_tweets, fetch_tweet_json, format_tweet_text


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
        # Walk from top (newest) to bottom; once we pass 3+ consecutive known posts,
        # treat any deeper unseen IDs as historical RSS backfill (mark seen, do not spam).
        unseen_top: list[tuple[str, str]] = []
        backfill_ids: list[str] = []
        seen_streak = 0
        reached_history = False

        for h, tid in feed_items:
            if tid in seen_set:
                seen_streak += 1
                if seen_streak >= 3:
                    reached_history = True
                continue
            if reached_history:
                backfill_ids.append(tid)
            else:
                unseen_top.append((h, tid))

        if len(unseen_top) > MAX_POSTS_PER_RUN:
            overflow = unseen_top[MAX_POSTS_PER_RUN:]
            backfill_ids.extend(tid for _, tid in overflow)
            unseen_top = unseen_top[:MAX_POSTS_PER_RUN]

        for tid in reversed(backfill_ids):
            if tid not in seen_set:
                seen.append(tid)
                seen_set.add(tid)

        to_send = list(reversed(unseen_top))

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
    # Prioritize brand-new users (empty seen) first, then rotate existing users fairly
    new_users = [pair for pair in items if not pair[1].get("seen")]
    existing_users = [pair for pair in items if pair[1].get("seen")]
    random.shuffle(existing_users)
    ordered_items = new_users + existing_users

    for idx, (username, user_data) in enumerate(ordered_items):
        try:
            total_sent += process_user(session, tg, username, user_data)
        except Exception as exc:
            print(f"Error processing user @{username}: {exc}")
        if idx < len(ordered_items) - 1:
            time.sleep(USER_DELAY_SECONDS)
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
                on_sync=sync_all_users,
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
        help="Listen in real time for General buttons/commands without periodic feed polling.",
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
