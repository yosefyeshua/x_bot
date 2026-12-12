/**
 * 24/7 Free Cloudflare Worker for X-to-Telegram Forum Bot
 *
 * Handles instant Telegram button clicks (ADD / REMOVE / LOAD POSTS NOW)
 * even when your PC is turned off, updating state.json in GitHub and
 * triggering GitHub Actions on demand.
 *
 * Required Cloudflare Worker Environment Variables (Secrets):
 * - BOT_TOKEN:      Telegram Bot Token
 * - CHAT_ID:        Telegram Supergroup Chat ID (e.g. -1005917818831)
 * - GITHUB_TOKEN:   GitHub Fine-Grained PAT (Contents: Read & Write, Actions: Read & Write on this repo)
 * - GITHUB_REPO:    "owner/repo" (e.g. "yosefyeshua/x_bot")
 * - WEBHOOK_SECRET: Any random secret string (e.g. "my_secret_12345")
 */

const WORKFLOW_FILE = "run_bot.yml";
const BRANCH = "main";
const STATE_PATH = "state.json";
const USERNAME_RE = /^[a-z0-9_]{1,15}$/;

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    // One-time setup helper: open https://<your-worker>.workers.dev/setup?secret=<WEBHOOK_SECRET>
    if (request.method === "GET" && url.pathname === "/setup") {
      if (!env.WEBHOOK_SECRET || url.searchParams.get("secret") !== env.WEBHOOK_SECRET) {
        return new Response("Unauthorized: invalid or missing ?secret= parameter", { status: 401 });
      }
      const webhookUrl = `${url.origin}/`;
      const tgRes = await tgCall(env, "setWebhook", {
        url: webhookUrl,
        secret_token: env.WEBHOOK_SECRET,
        allowed_updates: ["message", "callback_query"],
      });
      await tgCall(env, "setMyCommands", {
        commands: [
          { command: "add", description: "הוספת משתמש X" },
          { command: "remove", description: "הסרת משתמש X" },
          { command: "sync", description: "טעינת פוסטים עכשיו" },
        ],
      }).catch(() => {});
      await tgCall(env, "sendMessage", {
        chat_id: env.CHAT_ID,
        text: "✅ הבוט מחובר עכשיו 24/7!\nבחר פעולה:",
        reply_markup: controlPanelMarkup(),
      }).catch(() => {});

      return new Response(JSON.stringify({ ok: true, webhookUrl, telegram: tgRes }, null, 2), {
        headers: { "Content-Type": "application/json; charset=utf-8" },
      });
    }

    if (request.method !== "POST") {
      return new Response("X-to-Telegram Worker is running 24/7.", { status: 200 });
    }

    // Verify Telegram webhook secret header
    if (env.WEBHOOK_SECRET) {
      const headerSecret = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
      if (headerSecret !== env.WEBHOOK_SECRET) {
        return new Response("Forbidden", { status: 403 });
      }
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("Bad Request", { status: 400 });
    }

    // Process in background so Telegram gets an instant 200 OK
    ctx.waitUntil(
      handleUpdate(env, update).catch((err) => {
        console.error("Error handling update:", err);
      })
    );

    return new Response("OK", { status: 200 });
  },
};

function controlPanelMarkup() {
  return {
    inline_keyboard: [
      [
        { text: "➕ הוסף משתמש (ADD)", callback_data: "menu:add" },
        { text: "➖ הסר משתמש (REMOVE)", callback_data: "menu:remove" },
      ],
      [
        { text: "🔄 טען פוסטים עכשיו", callback_data: "menu:sync" },
      ],
    ],
  };
}

function removeKeyboard(users) {
  const rows = Object.keys(users)
    .sort()
    .map((uname) => {
      const display = String(users[uname]?.name || "").trim();
      const label =
        display && display.toLowerCase() !== uname.toLowerCase()
          ? `🗑️ ${display} (@${uname})`
          : `🗑️ @${uname}`;
      return [{ text: label.slice(0, 60), callback_data: `rm:${uname}` }];
    });
  rows.push([{ text: "❌ ביטול", callback_data: "menu:cancel" }]);
  return { inline_keyboard: rows };
}

function normalizeUsername(raw) {
  let value = String(raw || "").trim();
  if (!value) return null;

  if (
    value.includes("://") ||
    /^(?:www\.|x\.com\/|twitter\.com\/|fxtwitter\.com\/)/i.test(value)
  ) {
    try {
      const u = new URL(value.includes("://") ? value : `https://${value}`);
      const segs = u.pathname.split("/").filter(Boolean);
      if (!segs.length) return null;
      value = segs[0];
    } catch {
      return null;
    }
  }

  value = value.replace(/^@+/, "").trim().toLowerCase();
  return USERNAME_RE.test(value) ? value : null;
}

async function tgCall(env, method, body) {
  const resp = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await resp.json();
  if (!data.ok) {
    throw new Error(`Telegram ${method} failed (${data.error_code}): ${data.description}`);
  }
  return data.result;
}

async function sendMenu(env, text, topicId = null) {
  const body = {
    chat_id: env.CHAT_ID,
    text,
    disable_web_page_preview: true,
    reply_markup: controlPanelMarkup(),
  };
  if (topicId !== null && topicId !== undefined) {
    body.message_thread_id = topicId;
  }
  return tgCall(env, "sendMessage", body);
}

async function sendText(env, text, topicId = null, replyMarkup = null) {
  const body = {
    chat_id: env.CHAT_ID,
    text,
    disable_web_page_preview: true,
  };
  if (topicId !== null && topicId !== undefined) {
    body.message_thread_id = topicId;
  }
  if (replyMarkup) {
    body.reply_markup = replyMarkup;
  }
  return tgCall(env, "sendMessage", body);
}

function encodeBase64Utf8(str) {
  const bytes = new TextEncoder().encode(str);
  let binary = "";
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

function decodeBase64Utf8(b64) {
  const clean = b64.replace(/\s+/g, "");
  const binary = atob(clean);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return new TextDecoder().decode(bytes);
}

async function loadStateFromGitHub(env) {
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/contents/${STATE_PATH}?ref=${BRANCH}`;
  const resp = await fetch(url, {
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "x-telegram-bot-worker",
    },
  });
  if (!resp.ok) {
    throw new Error(`GitHub GET state.json failed: ${resp.status} ${await resp.text()}`);
  }
  const data = await resp.json();
  const state = JSON.parse(decodeBase64Utf8(data.content));
  if (!state.users || typeof state.users !== "object") {
    state.users = {};
  }
  return { state, sha: data.sha };
}

async function saveStateToGitHub(env, state, sha, commitMessage) {
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/contents/${STATE_PATH}`;
  const content = encodeBase64Utf8(JSON.stringify(state, null, 2) + "\n");
  const resp = await fetch(url, {
    method: "PUT",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "User-Agent": "x-telegram-bot-worker",
    },
    body: JSON.stringify({
      message: commitMessage,
      content,
      sha,
      branch: BRANCH,
    }),
  });
  if (!resp.ok) {
    throw new Error(`GitHub PUT state.json failed: ${resp.status} ${await resp.text()}`);
  }
}

async function triggerGitHubWorkflow(env) {
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${WORKFLOW_FILE}/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "User-Agent": "x-telegram-bot-worker",
    },
    body: JSON.stringify({ ref: BRANCH }),
  });
  if (!resp.ok) {
    throw new Error(`GitHub workflow_dispatch failed: ${resp.status} ${await resp.text()}`);
  }
}

async function fetchDisplayName(username) {
  try {
    const resp = await fetch(`https://api.fxtwitter.com/${username}`, {
      headers: { "User-Agent": "Mozilla/5.0" },
    });
    if (resp.ok) {
      const data = await resp.json();
      const name = String(data?.user?.name || "").trim();
      if (name) return name.slice(0, 128);
    }
  } catch {
    // Fallback to username; GitHub Actions will auto-rename once posts are fetched
  }
  return username;
}

async function handleUpdate(env, update) {
  const allowedChatId = String(env.CHAT_ID);

  // 1. Handle button clicks (callback_query)
  if (update.callback_query) {
    const cb = update.callback_query;
    const msg = cb.message || {};
    if (String(msg.chat?.id) !== allowedChatId) return;

    const replyTopicId =
      msg.is_topic_message === true && msg.message_thread_id != null
        ? Number(msg.message_thread_id)
        : null;

    await tgCall(env, "answerCallbackQuery", { callback_query_id: cb.id }).catch(() => {});

    const data = String(cb.data || "");

    if (data === "menu:add") {
      const { state, sha } = await loadStateFromGitHub(env);
      state.pending_action = "add";
      await saveStateToGitHub(env, state, sha, "bot: set pending add action");
      await sendText(env, "הקש שם משתמש:", replyTopicId);
      return;
    }

    if (data === "menu:remove") {
      const { state } = await loadStateFromGitHub(env);
      const users = state.users || {};
      if (Object.keys(users).length === 0) {
        await sendMenu(env, "אין כרגע משתמשים להסרה.\nבחר פעולה:", replyTopicId);
        return;
      }
      await sendText(env, "בחר משתמש להסרה:", replyTopicId, removeKeyboard(users));
      return;
    }

    if (data === "menu:sync") {
      await triggerGitHubWorkflow(env);
      await sendMenu(
        env,
        "🔄 טוען פוסטים חדשים מכל המשתמשים (יגיעו ללשוניות תוך כדקה)!\nבחר פעולה:",
        replyTopicId
      );
      return;
    }

    if (data === "menu:cancel") {
      const { state, sha } = await loadStateFromGitHub(env);
      if (state.pending_action) {
        state.pending_action = null;
        await saveStateToGitHub(env, state, sha, "bot: cancel pending action");
      }
      if (msg.message_id && msg.message_id !== state.panel_message_id) {
        await tgCall(env, "deleteMessage", {
          chat_id: env.CHAT_ID,
          message_id: msg.message_id,
        }).catch(() => {});
      }
      await sendMenu(env, "בוטל. בחר פעולה:", replyTopicId);
      return;
    }

    if (data.startsWith("rm:")) {
      const target = data.slice(3).trim();
      const { state, sha } = await loadStateFromGitHub(env);
      if (msg.message_id && msg.message_id !== state.panel_message_id) {
        await tgCall(env, "deleteMessage", {
          chat_id: env.CHAT_ID,
          message_id: msg.message_id,
        }).catch(() => {});
      }
      await removeUser(env, state, sha, target, replyTopicId);
      return;
    }
    return;
  }

  // 2. Handle text messages / commands
  const msg = update.message;
  if (!msg || String(msg.chat?.id) !== allowedChatId) return;

  const text = String(msg.text || "").trim();
  if (!text) return;

  const replyTopicId =
    msg.is_topic_message === true && msg.message_thread_id != null
      ? Number(msg.message_thread_id)
      : null;

  // Plain "ADD" / "REMOVE" / "/add" / "/remove" / "/sync"
  const lower = text.toLowerCase();
  if (lower === "add" || lower.startsWith("/add")) {
    let rest = "";
    if (text.includes(" ")) {
      rest = text.slice(text.indexOf(" ") + 1).trim();
    } else if (lower.startsWith("/add@")) {
      const mention = text.slice(5).trim();
      if (mention && !mention.toLowerCase().endsWith("bot")) {
        rest = mention;
      }
    }

    const { state, sha } = await loadStateFromGitHub(env);
    if (!rest) {
      state.pending_action = "add";
      await saveStateToGitHub(env, state, sha, "bot: set pending add action");
      await sendText(env, "הקש שם משתמש:", replyTopicId);
      return;
    }
    state.pending_action = null;
    await addUser(env, state, sha, rest, replyTopicId);
    return;
  }

  if (lower === "remove" || lower.startsWith("/remove")) {
    const rest = text.includes(" ") ? text.slice(text.indexOf(" ") + 1).trim() : "";
    const { state, sha } = await loadStateFromGitHub(env);
    if (!rest) {
      const users = state.users || {};
      if (Object.keys(users).length === 0) {
        await sendMenu(env, "אין כרגע משתמשים להסרה.\nבחר פעולה:", replyTopicId);
      } else {
        await sendText(env, "בחר משתמש להסרה:", replyTopicId, removeKeyboard(users));
      }
      return;
    }
    await removeUser(env, state, sha, rest.split(/\s+/)[0], replyTopicId);
    return;
  }

  if (lower.startsWith("/sync")) {
    await triggerGitHubWorkflow(env);
    await sendMenu(
      env,
      "🔄 טוען פוסטים חדשים מכל המשתמשים (יגיעו ללשוניות תוך כדקה)!\nבחר פעולה:",
      replyTopicId
    );
    return;
  }

  // Non-command message in General: check if we're waiting for a username to add
  if (replyTopicId === null && !text.startsWith("/")) {
    const { state, sha } = await loadStateFromGitHub(env);
    if (state.pending_action === "add") {
      state.pending_action = null;
      await addUser(env, state, sha, text, null);
    }
  }
}

async function addUser(env, state, sha, rawInput, replyTopicId) {
  const parts = rawInput.trim().split(/\s+/);
  const rawUser = parts[0] || "";
  const customName = parts.slice(1).join(" ").trim();

  const username = normalizeUsername(rawUser);
  if (!username) {
    await saveStateToGitHub(env, state, sha, "bot: clear pending action");
    await sendMenu(env, "שם משתמש לא תקין. נסה שוב:", replyTopicId);
    return;
  }

  if (state.users[username]) {
    await saveStateToGitHub(env, state, sha, "bot: clear pending action");
    const existingName = state.users[username].name || username;
    await sendMenu(
      env,
      `המשתמש ${existingName} (@${username}) כבר נמצא ברשימת המעקב.\nבחר פעולה:`,
      replyTopicId
    );
    return;
  }

  const displayName = customName || (await fetchDisplayName(username)) || username;
  const topic = await tgCall(env, "createForumTopic", {
    chat_id: env.CHAT_ID,
    name: displayName.slice(0, 128),
  });
  const topicId = Number(topic.message_thread_id);

  const entry = { topic_id: topicId, seen: [] };
  if (displayName && displayName.toLowerCase() !== username.toLowerCase()) {
    entry.name = displayName;
  }
  state.users[username] = entry;

  const menuMsg = await sendMenu(
    env,
    `✅ נוסף: ${displayName} (@${username}) — נפתחה לשונית חדשה.\nבחר פעולה:`,
    replyTopicId
  );
  if (replyTopicId === null && menuMsg?.message_id) {
    state.panel_message_id = Number(menuMsg.message_id);
  }

  await saveStateToGitHub(env, state, sha, `bot: add @${username}`);
}

async function removeUser(env, state, sha, rawUser, replyTopicId) {
  const username = normalizeUsername(rawUser);
  if (!username || !state.users[username]) {
    await sendMenu(env, `המשתמש @${username || rawUser} לא נמצא ברשימה.\nבחר פעולה:`, replyTopicId);
    return;
  }

  const removed = state.users[username];
  delete state.users[username];

  const removedName = removed.name || username;
  const removedTopicId = removed.topic_id;
  let note = "";

  if (removedTopicId != null) {
    try {
      await tgCall(env, "deleteForumTopic", {
        chat_id: env.CHAT_ID,
        message_thread_id: Number(removedTopicId),
      });
      note = " (הלשונית נמחקה)";
    } catch {
      try {
        await tgCall(env, "closeForumTopic", {
          chat_id: env.CHAT_ID,
          message_thread_id: Number(removedTopicId),
        });
        note = " (הלשונית נסגרה)";
      } catch {
        // Ignore if topic already deleted manually
      }
    }
  }

  const confirmTopicId =
    removedTopicId != null && replyTopicId === Number(removedTopicId) ? null : replyTopicId;

  const menuMsg = await sendMenu(
    env,
    `🗑️ הוסר: ${removedName} (@${username})${note}.\nבחר פעולה:`,
    confirmTopicId
  );
  if (confirmTopicId === null && menuMsg?.message_id) {
    state.panel_message_id = Number(menuMsg.message_id);
  }

  await saveStateToGitHub(env, state, sha, `bot: remove @${username}`);
}
