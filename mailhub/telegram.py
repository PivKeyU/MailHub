"""Messages of a Telegram bot to one chat."""

import os
from html import escape

import httpx

API = os.environ.get("MAILHUB_TELEGRAM_API", "https://api.telegram.org")
CONFIG_ERRORS = ("chat not found", "bot was blocked", "bot was kicked")


class Refused(Exception):
    """final: this message is refused for good. wait: seconds Telegram asks to wait."""

    def __init__(self, why: str, final=False, wait: float | None = None):
        super().__init__(why)
        self.final, self.wait = final, wait


def to_html(note: dict) -> str:
    """The message for a note (see channels.py)."""
    if note["kind"] == "alert":
        return f"<b>{escape(note['title'])}</b>" + (f"\n{escape(note['text'][:3000])}" if note["text"] else "")
    if note["kind"] == "ai":
        return "🤖 " + escape(note["text"])
    # The code comes first, so that the notification already shows it. Tapping it copies it, too.
    lines = [f"🔑 验证码 <code>{escape(note['code'])}</code>"] if note["code"] else []
    lines += [
        f"📬 <b>{escape(note['subject'])}</b>",
        f"发件人: {escape(note['sender'])}",
        f"邮箱: {escape(note['account'])}",
    ]
    if note["files"]:
        lines.append(f"📎 {escape(', '.join(note['files'])[:200])}")
    if note["text"]:
        lines += ["", f"<blockquote expandable>{escape(note['text'])}</blockquote>"]  # long ones start folded
    return "\n".join(lines)


def call(token: str, method: str, proxy: str = "", **params) -> tuple[int, dict]:
    """Call the Bot API. Never raise_for_status(): its message would contain the token."""
    r = httpx.post(f"{API}/bot{token}/{method}", json=params, timeout=20, proxy=proxy or None)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


def problem(status: int, why: str) -> str:
    if status in (401, 404):
        return "Bot Token 不正确"
    if "chat not found" in why.lower():
        return "找不到这个 Chat ID。请先在 Telegram 给 bot 发一条消息"
    return f"Telegram 返回 {status}：{why}"


def send(token: str, chat_id: str, note: dict, proxy: str = ""):
    message = {"chat_id": chat_id, "text": to_html(note), "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    status, reply = 400, {}
    if code := note.get("code"):
        button = {"text": f"复制 {code}", "copy_text": {"text": code}}
        status, reply = call(token, "sendMessage", proxy, **message, reply_markup={"inline_keyboard": [[button]]})
    refused = status == 400 and not any(c in str(reply.get("description", "")).lower() for c in CONFIG_ERRORS)
    if refused:  # there is no button, or perhaps only the button was refused
        status, reply = call(token, "sendMessage", proxy, **message)
    if status == 200:
        return
    why = str(reply.get("description", ""))
    if status == 429:
        raise Refused("发送太频繁，稍后自动重试", wait=float(reply.get("parameters", {}).get("retry_after", 30)) + 1)
    raise Refused(problem(status, why), final=status == 400 and not any(c in why.lower() for c in CONFIG_ERRORS))


def chats(token: str, proxy: str = "") -> list[dict]:
    """Chats that recently wrote to the bot."""
    status, reply = call(token, "getUpdates", proxy)
    if status != 200:
        raise Refused(problem(status, str(reply.get("description", ""))))
    found = {}
    for update in reply.get("result", []):
        for event in update.values():
            if isinstance(event, dict) and "chat" in event:
                c = event["chat"]
                found[c["id"]] = c.get("title") or c.get("username") or c.get("first_name") or ""
    return [{"id": str(i), "name": n} for i, n in found.items()]
