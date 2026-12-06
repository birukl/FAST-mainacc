"""
BACKUP (runs on GitHub): channel post -> sent to @GPT4Telegrambot -> its answer -> sent to TARGET.
  - the bot's FIRST reply ("processing") is ignored
  - the SECOND message is the answer; if it contains an image (an ad) -> ask the bot again

Secrets / env: API_ID, API_HASH, SESSION (Telethon StringSession). Optional: CHANNEL, TARGET, BOT
    pip install telethon
"""
import asyncio
import io
import os
import re
import time

from telethon import TelegramClient, events
from telethon.sessions import StringSession

# ---------------- CONFIG ----------------
API_ID = int(os.environ.get("API_ID", 12345))
API_HASH = os.environ.get("API_HASH", "your_api_hash")
SESSION = os.environ.get("SESSION", "")
CHANNEL = os.environ.get("CHANNEL") or "@algotradelab"
TARGET = os.environ.get("TARGET") or "@algoswingtrade"
BOT = os.environ.get("BOT") or "@GPT4Telegrambot"
BOT_TIMEOUT_S = 25                   # no good answer after this many seconds -> ask again
MAX_TRIES = 4                        # first ask + retries (ad image / timeout)
# ----------------------------------------

PROMPT = (
    "Answer like a real person typing fast in a chat. Reply with ONLY the answer: a few words or one short "
    "sentence, casual, no markdown, no explanation, no reasoning. If it has options (A/B/C/D), give just the "
    "letter and short text. Same language as the question. If unsure, give your best short guess.\n\nQUESTION:\n"
)

tg = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
target_entity = None
bot_entity = None
st = {"id": 0, "skip": True, "text": "", "photo": None, "tries": 0, "done": True}


def clean(text: str) -> str:
    """drop the 'reasoning ...' part some bot answers have (cut from the line that starts with 'reasoning')."""
    t = (text or "").strip()
    cut = re.split(r"(?im)^\W*reasoning\b.*$", t, maxsplit=1)[0].strip()
    return cut or t


def is_ad_image(msg) -> bool:
    return bool(msg.photo or msg.video or msg.gif or (msg.document and not msg.web_preview))


async def ask_bot():
    """send the current question to the bot; the next bot message will be the 'processing' one (skipped)."""
    st["skip"] = True
    st["tries"] += 1
    qid, tries = st["id"], st["tries"]
    if st["photo"]:
        bio = io.BytesIO(st["photo"])
        bio.name = "q.jpg"
        await tg.send_file(bot_entity, bio, caption=PROMPT + "(the question is in the image)\n" + st["text"])
    else:
        await tg.send_message(bot_entity, PROMPT + st["text"])
    print(f"asked bot (try {tries})")
    asyncio.create_task(watchdog(qid, tries))


async def watchdog(qid: int, tries: int):
    await asyncio.sleep(BOT_TIMEOUT_S)
    if st["id"] == qid and not st["done"] and st["tries"] == tries:
        if st["tries"] >= MAX_TRIES:
            print("gave up: no usable answer")
            st["done"] = True
            return
        print("timeout -> asking again")
        await ask_bot()


@tg.on(events.NewMessage(chats=CHANNEL))
async def on_post(event):
    try:
        msg = event.message
        text = (msg.message or "").strip()
        photo = None
        if msg.photo:
            photo = await msg.download_media(file=bytes)      # works on protected channels
            if not photo:
                return
        elif not text:
            return
        st.update(id=st["id"] + 1, text=text, photo=photo, tries=0, done=False)
        print(f"\nnew post: {text[:80]!r} {'[photo]' if photo else ''}")
        await ask_bot()
    except Exception as e:
        print(f"error in on_post: {e}")


@tg.on(events.NewMessage(incoming=True))
async def on_bot_message(event):
    try:
        if st["done"] or event.sender_id != getattr(bot_entity, "user_id", None):
            return
        if st["skip"]:                         # 1st reply = "processing..." -> ignore
            st["skip"] = False
            return
        msg = event.message
        if is_ad_image(msg):                   # image in the answer = ad -> ask again
            if st["tries"] >= MAX_TRIES:
                print("gave up: only ads")
                st["done"] = True
                return
            print("answer had an image (ad) -> asking again")
            await ask_bot()
            return
        answer = clean(msg.message)
        if not answer:
            return
        st["done"] = True
        await tg.send_message(target_entity, answer)
        print(f"sent: {answer!r}")
    except Exception as e:
        print(f"error in on_bot_message: {e}")


async def main():
    global target_entity, bot_entity
    await tg.connect()
    if not await tg.is_user_authorized():
        raise SystemExit("SESSION secret is missing or invalid")
    target_entity = await tg.get_input_entity(TARGET)
    bot_entity = await tg.get_input_entity(BOT)
    await tg.get_input_entity(CHANNEL)
    print(f"Backup watching {CHANNEL} -> {BOT} -> {TARGET}")
    await tg.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
