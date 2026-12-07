"""
BACKUP (runs on GitHub): channel post -> @GPT4Telegrambot -> answer -> TARGET.
TEST: type 1 in the terminal OR send "1" to your Saved Messages -> processes the LAST channel post.
Secrets / env: API_ID, API_HASH, SESSION. Optional: CHANNEL, TARGET, BOT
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
CHANNEL = "@algotradelab"
TARGET ="@algoswingtrade"
BOT = "@GPT4Telegrambot"
BOT_TIMEOUT_S = 25
MAX_TRIES = 4
POLL_S = 1.5
# ----------------------------------------

PROMPT = (
    "Answer like a real person typing fast in a chat. Reply with ONLY the answer: a few words or one short "
    "sentence, casual, no markdown, no explanation, no reasoning. If it has options (A/B/C/D), give just the "
    "letter and short text. Same language as the question. If unsure, give your best short guess.\n\nQUESTION:\n"
)

tg = TelegramClient(StringSession(SESSION), API_ID, API_HASH, connection_retries=-1, retry_delay=1)
channel_entity = None
target_entity = None
bot_entity = None
bot_id = None
st = {"id": 0, "skip": True, "text": "", "photo": None, "tries": 0, "done": True}
seen = set()
last_post_id = 0


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def clean(text: str) -> str:
    t = (text or "").strip()
    cut = re.split(r"(?im)^\W*reasoning\b.*$", t, maxsplit=1)[0].strip()
    return cut or t


def is_ad_image(msg) -> bool:
    return bool(msg.photo or msg.video or msg.gif or (msg.document and not msg.web_preview))


def looks_processing(text: str) -> bool:
    t = (text or "").strip().lower()
    return len(t) < 60 and any(w in t for w in ("process", "answering", "wait", "thinking", "generating"))


async def ask_bot():
    st["skip"] = True
    st["tries"] += 1
    qid, tries = st["id"], st["tries"]
    if st["photo"]:
        bio = io.BytesIO(st["photo"])
        bio.name = "q.jpg"
        await tg.send_file(bot_entity, bio, caption=PROMPT + "(the question is in the image)\n" + st["text"])
    else:
        await tg.send_message(bot_entity, PROMPT + st["text"])
    log(f"asked bot (try {tries})")
    asyncio.create_task(watchdog(qid, tries))


async def watchdog(qid: int, tries: int):
    await asyncio.sleep(BOT_TIMEOUT_S)
    if st["id"] == qid and not st["done"] and st["tries"] == tries:
        if st["tries"] >= MAX_TRIES:
            log("gave up: no usable answer")
            st["done"] = True
            return
        log("timeout -> asking again")
        await ask_bot()


async def handle_post(msg, force=False):
    """force=True is used by the test trigger: ignores the 'already seen' check."""
    global last_post_id
    if msg.id in seen and not force:
        return
    seen.add(msg.id)
    last_post_id = max(last_post_id, msg.id)
    try:
        text = (msg.message or "").strip()
        photo = None
        if msg.photo:
            photo = await msg.download_media(file=bytes)
            if not photo:
                log(f"post {msg.id}: photo download failed")
                return
        elif not text:
            log(f"post {msg.id}: no text and no photo, skipped")
            return
        st.update(id=st["id"] + 1, text=text, photo=photo, tries=0, done=False)
        log(f"new post {msg.id}: {text[:80]!r} {'[photo]' if photo else ''}")
        await ask_bot()
    except Exception as e:
        log(f"error in handle_post: {e}")


async def test_last_post():
    msgs = await tg.get_messages(channel_entity, limit=1)
    if not msgs:
        log("TEST: channel has no posts")
        return
    log(f"TEST: using last post {msgs[0].id}")
    await handle_post(msgs[0], force=True)


async def on_post(event):
    await handle_post(event.message)


async def on_bot_message(event):
    try:
        msg = event.message
        log(f"bot msg: text={ (msg.message or '')[:80]!r} media={bool(msg.media)} | done={st['done']} skip={st['skip']}")
        if st["done"]:
            return
        if st["skip"]:
            st["skip"] = False
            if looks_processing(msg.message) or not msg.message:
                log("  -> ignored (processing message)")
                return
        if is_ad_image(msg):
            if st["tries"] >= MAX_TRIES:
                log("gave up: only ads")
                st["done"] = True
                return
            log("  -> image/ad in answer, asking again")
            await ask_bot()
            return
        answer = clean(msg.message)
        if not answer or looks_processing(answer):
            log("  -> empty/processing, waiting")
            return
        st["done"] = True
        await tg.send_message(target_entity, answer)
        log(f"SENT to target: {answer!r}")
    except Exception as e:
        log(f"error in on_bot_message: {e}")


async def on_saved_test(event):
    if (event.raw_text or "").strip() == "1":
        await test_last_post()


async def terminal_listener():
    """type 1 + Enter in the terminal. On GitHub there is no keyboard, so it just stops."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            line = await loop.run_in_executor(None, input)
        except EOFError:
            log("no terminal input here (use Saved Messages '1' instead)")
            return
        if line.strip() == "1":
            await test_last_post()


async def poller():
    while True:
        try:
            msgs = await tg.get_messages(channel_entity, limit=3, min_id=last_post_id)
            for m in sorted(msgs, key=lambda x: x.id):
                if m.id > last_post_id:
                    log(f"poller found post {m.id}")
                    await handle_post(m)
        except Exception as e:
            log(f"poll error: {e}")
        await asyncio.sleep(POLL_S)


async def heartbeat():
    while True:
        await asyncio.sleep(30)
        log(f"alive connected={tg.is_connected()} last_post={last_post_id}")


async def main():
    global channel_entity, target_entity, bot_entity, bot_id, last_post_id
    await tg.connect()
    if not await tg.is_user_authorized():
        raise SystemExit("SESSION secret is missing or invalid")
    await tg.get_dialogs()
    channel_entity = await tg.get_entity(CHANNEL)
    target_entity = await tg.get_input_entity(TARGET)
    bot_entity = await tg.get_input_entity(BOT)
    bot_id = bot_entity.user_id

    latest = await tg.get_messages(channel_entity, limit=1)
    if latest:
        last_post_id = latest[0].id
        seen.add(last_post_id)

    tg.add_event_handler(on_post, events.NewMessage(chats=channel_entity))
    tg.add_event_handler(on_bot_message, events.NewMessage(incoming=True, from_users=bot_entity))
    tg.add_event_handler(on_saved_test, events.NewMessage(outgoing=True, chats="me"))

    log(f"Backup watching {CHANNEL} -> {BOT} -> {TARGET} (last post {last_post_id})")
    log("TEST: type 1 here, or send 1 to Saved Messages")
    asyncio.create_task(poller())
    asyncio.create_task(heartbeat())
    asyncio.create_task(terminal_listener())
    await tg.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
