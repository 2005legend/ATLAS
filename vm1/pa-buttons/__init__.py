"""Done / postpone buttons under reminders. The Cloudflare worker sends them (callback data "pa:<action>:<reminder id>");
a tap arrives here, goes to pa-service, and the message is updated. No model is involved."""
import asyncio
import json
import logging
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)
PATTERN = r"^pa:(done|doneR|15|60|180|1440):(r[0-9a-f]{8})$"
BASE = os.environ.get("PA_URL", "http://127.0.0.1:8100")
TOKEN = Path(os.environ.get("PA_TOKEN_FILE", "/data/pa/token"))


def call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + TOKEN.read_text().strip(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def act(data: str, text: str, api=call) -> str:
    """Do what the button says; returns the line to put under the reminder. Raises when it could not be done."""
    action, rid = re.match(PATTERN, data).groups()
    if action == "doneR":
        return "✅ Done for now. The next one comes as usual."
    if action == "done":
        said = re.match(r"⏰ Reminder: (.*?)(?: \(late: was due [^()]*\))?\n\[#r[0-9a-f]{8}\]", text or "", re.S)
        title = said[1].strip() if said else ""
        if title:                                       # a task with exactly this title is finished too; anything less certain is left alone
            same = [t for t in api("GET", "/tasks?q=" + urllib.parse.quote(title[:100]))["tasks"]
                    if t["status"] == "open" and t["title"].strip().casefold() == title.casefold()]
            if len(same) == 1:
                api("POST", f"/tasks/{same[0]['id']}/done", {})
                return f"✅ Done. Task #{same[0]['id']} is finished too."
        return "✅ Done"
    return "⏰ Postponed to " + api("POST", f"/reminders/{rid}/snooze", {"minutes": int(action)})["due_local"]


def register(ctx):
    def factory(app, adapter):
        from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler
        busy = set()

        async def answer(q, text="", alert=False):
            try:
                await q.answer(text or None, show_alert=alert)
            except Exception:                           # older than Telegram allows, e.g. the assistant was asleep: the edit below still shows
                log.debug("button answer failed", exc_info=True)

        async def tapped(update, context):
            q = update.callback_query
            m = q.message
            chat = getattr(m, "chat", None)
            key = (getattr(chat, "id", None), getattr(m, "message_id", None))
            if not adapter._is_callback_user_authorized(str(q.from_user.id), chat_id=str(key[0]), chat_type=str(getattr(chat, "type", "")) or None):
                await answer(q, "Not allowed")
            elif key in busy:
                await answer(q)
            else:
                getattr(adapter, "_accept_update", lambda: None)()      # handled here: never replay this tap after a restart
                busy.add(key)
                try:
                    text = getattr(m, "text", None) or ""
                    line = await asyncio.to_thread(act, q.data, text)
                except Exception as e:
                    log.warning("reminder button failed: %s", type(e).__name__)
                    await answer(q, "That didn't work. Please tap again in a minute, or just tell me.", True)
                else:
                    await answer(q, line)
                    try:                                # also removes the buttons, so nothing is done twice
                        await q.edit_message_text(f"{text}\n\n{line}" if text else line, disable_web_page_preview=True)
                    except Exception as e:
                        log.warning("reminder message not updated: %s", type(e).__name__)
                finally:
                    busy.discard(key)
            raise ApplicationHandlerStop                # Hermes's own button handler must not see this tap

        app.add_handler(CallbackQueryHandler(tapped, pattern=PATTERN), group=-1)
    ctx.register_telegram_handler(factory)
