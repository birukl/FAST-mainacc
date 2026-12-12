import os

# Tesseract: one OpenMP thread is much faster on small images (set BEFORE any OCR call)
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

import asyncio
import hashlib
import io
import json
import re
import time
import logging

try:
    import winsound  # Windows beep (not on Linux/cloud)
except ImportError:
    winsound = None

try:  # optional: faster event loop on Linux  (pip install uvloop)
    import uvloop
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
except ImportError:
    pass

import pytesseract
from PIL import Image, ImageOps
from telethon import TelegramClient, events, errors, utils
from telethon.tl import types
from telethon.tl.functions import PingRequest
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.help import GetNearestDcRequest
from telethon.tl.functions.messages import GetDiscussionMessageRequest, SendMessageRequest
from telethon.sessions import StringSession

logging.basicConfig(level=logging.WARNING, format="%(asctime)s.%(msecs)03d %(name)s: %(message)s",
                    datefmt="%H:%M:%S")
logging.getLogger("telethon.client.users").setLevel(logging.INFO)   # shows flood waits


class DuplicateWatch(logging.Filter):
    """Telethon hides RANDOM_ID_DUPLICATE inside its own retry loop (it only logs a warning and
    sleeps 2s). We catch that warning to learn instantly that this comment was ALREADY sent
    (by the other copy of the script, or by an earlier try of this one)."""
    waiters = []   # asyncio.Event objects of sends that are waiting right now

    def filter(self, record):
        if "RandomIdDuplicate" in record.getMessage():
            for ev in list(DuplicateWatch.waiters):
                ev.set()
            return False   # hide the noisy warning
        return True


logging.getLogger("telethon.client.users").addFilter(DuplicateWatch())
DUPLICATE = object()   # send_fast result: "someone already sent this exact comment"

# ---------- SETTINGS ----------
API_ID = int(os.environ.get("API_ID", 12345))   # from my.telegram.org
API_HASH = os.environ.get("API_HASH", "your_api_hash")
CHANNEL = os.environ.get("CHANNEL", "channel_username")   # channel to watch (without @)
DEDUPE_ID = os.environ.get("DEDUPE_ID", "1") == "1"   # 1 = same comment id on every copy (needed for 2 copies)
                                                       # 0 = old behaviour (random id) -> use when running ONE copy
INSTANCE = os.environ.get("INSTANCE", "B")   # label for this copy (A, B ...) when running 2 copies; only used in logs

DATA_FILE = "data.json"            # symbols with high/low
ALIASES_FILE = "aliases.json"      # {"gold": "XAUUSD", "us tech 100": "NAS100", ...}

CROP_FRAC = (20 / 720, 315 / 1280, 700 / 720, 410 / 1280)
LOOKUP_TIMEOUT = 0.5               # seconds before a slow discussion lookup is retried
SEND_TIMEOUT = 0.8                 # seconds before a slow send is re-sent (same random_id = no duplicate)
UPSCALE = 1
# None = download the biggest photo size (best OCR). -2 = next smaller size: smaller file, faster
# download, but TEST that OCR still reads every question correctly before using it.
DOWNLOAD_THUMB = None

ONE_SHOT = False                   # False = stay active ALWAYS and answer every new post
READY_WORDS = ["ready"]            # a text message containing one of these = "get ready" -> warm up again
WARM_EVERY = 300                   # seconds: keep connections hot while waiting for the question
KEEP_ANSWERED = 500                # how many answered post ids to remember (memory cleanup)
PING_COUNT = 5                     # startup location report: number of pings to measure latency

DC_PLACES = {
    1: "Miami", 2: "Amsterdam", 3: "Miami", 4: "Amsterdam", 5: "Singapore",
}

TESSERACT_CMD = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
if os.name == "nt":
    pytesseract.pytesseract.tesseract_cmd = TESSERACT_CMD
OCR_CONFIG = "--oem 1 --psm 6"
# ------------------------------


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f, parse_float=str)   # keep numbers exactly as written


raw = load_json(DATA_FILE)
if isinstance(raw, list):
    DATA = {str(item["symbol"]).upper(): item for item in raw}
else:
    DATA = {str(k).upper(): v for k, v in raw.items()}

ALIASES = {k.upper(): v.upper() for k, v in load_json(ALIASES_FILE).items()}

NAMES = {s: s for s in DATA}
NAMES.update(ALIASES)
PATTERNS = [
    (re.compile(r"(?<![A-Z0-9])" + re.escape(name) + r"(?![A-Z0-9])"), sym)
    for name, sym in sorted(NAMES.items(), key=lambda x: -len(x[0]))
]
# for the "glued words" fallback: precompute once instead of on every post
FLAT_NAMES = [
    (re.sub(r"[^A-Z0-9]", "", name), sym)
    for name, sym in sorted(NAMES.items(), key=lambda x: -len(x[0]))
    if len(re.sub(r"[^A-Z0-9]", "", name)) >= 5
]

answered = set()
in_flight = 0   # number of posts being processed right now
done = False    # only used when ONE_SHOT = True


async def stop_soon():
    await asyncio.sleep(1.5)
    print("Answered. Stopping.")
    await client.disconnect()


async def keep_warm():
    """While waiting for questions: refresh the connections every few minutes
    (skipped if a post is being processed, so it never slows a real answer)."""
    while not done:
        await asyncio.sleep(WARM_EVERY)
        if not done and in_flight == 0:
            await warm_up()


def alert(text):
    print(f"[!] {text}")
    if winsound:
        winsound.Beep(1200, 400)
        winsound.Beep(900, 400)


def ocr_image(image_bytes):
    img = Image.open(io.BytesIO(image_bytes))
    w, h = img.size
    l, t, r, b = CROP_FRAC
    img = img.crop((int(l * w), int(t * h), int(r * w), int(b * h)))   # crop first, convert after
    img = ImageOps.invert(ImageOps.grayscale(img))
    if UPSCALE != 1:
        img = img.resize((img.width * UPSCALE, img.height * UPSCALE))
    return pytesseract.image_to_string(img, config=OCR_CONFIG)


def find_symbol(text):
    text = re.sub(r"\s+", " ", text.upper())
    for pattern, symbol in PATTERNS:
        if pattern.search(text) and symbol in DATA:
            return symbol
    flat = re.sub(r"[^A-Z0-9]", "", text)
    for flat_name, symbol in FLAT_NAMES:
        if flat_name in flat and symbol in DATA:
            return symbol
    return None


def build_answer(symbol, text):
    item = DATA[symbol]
    t = text.upper()
    wants_high = "HIGH" in t
    wants_low = "LOW" in t
    if wants_high and not wants_low:
        return f"{item['high']}"
    if wants_low and not wants_high:
        return f"{item['low']}"
    return f"{item['high']}\n{item['low']}"


SESSION = os.environ.get("SESSION")
client = TelegramClient(
    StringSession(SESSION) if SESSION else "auto_answer_session",
    API_ID,
    API_HASH,
    connection_retries=None,   # never give up reconnecting
    retry_delay=1,
    auto_reconnect=True,
)

CHANNEL_INPUT = None   # resolved once at startup
CHANNEL_ID = None
thread_waiters = {}    # post id -> Future((group peer, message id in group))


def thread_future(post_id):
    fut = thread_waiters.get(post_id)
    if fut is None:
        fut = asyncio.get_running_loop().create_future()
        thread_waiters[post_id] = fut
        # memory cleanup: forget the oldest waiters that were never used
        if len(thread_waiters) > KEEP_ANSWERED:
            for old in list(thread_waiters)[: len(thread_waiters) - KEEP_ANSWERED]:
                thread_waiters.pop(old, None)
    return fut


async def group_handler(event):
    """The channel post is auto-forwarded into the discussion group. When that copy arrives
    we already know the comment thread: no extra request to Telegram needed."""
    m = event.message
    fwd = m.fwd_from
    if not (fwd and fwd.channel_post):
        return
    if getattr(fwd.from_id, "channel_id", None) != CHANNEL_ID:
        return
    fut = thread_future(fwd.channel_post)
    if not fut.done():
        fut.set_result((GROUP_INPUT, m.id))


GROUP_INPUT = None   # set in main()


async def get_discussion_target(post_id, give_up=10.0):
    """Fallback: ask Telegram for the comment thread (retrying fast on slow/failed tries)."""
    start = time.perf_counter()
    while time.perf_counter() - start < give_up:
        try:
            r = await asyncio.wait_for(
                client(GetDiscussionMessageRequest(peer=CHANNEL_INPUT, msg_id=post_id)),
                timeout=LOOKUP_TIMEOUT,
            )
            m = r.messages[0]
            chat = next(c for c in r.chats if c.id == m.peer_id.channel_id)
            return utils.get_input_peer(chat), m.id
        except asyncio.TimeoutError:
            pass
        except errors.RPCError:
            await asyncio.sleep(0.05)
    return None


async def first_target(rpc_task, fut):
    """Whichever finds the comment thread first wins: the group update or the request."""
    pending = {rpc_task, fut}
    while pending:
        done_set, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        for d in done_set:
            if d.cancelled():
                continue
            result = d.result()
            if result:
                for p in pending:
                    p.cancel()
                return result
    return None


def reply_kwargs(reply_id):
    # Telethon versions differ in how a reply is passed to SendMessageRequest
    if hasattr(types, "InputReplyToMessage"):
        return {"reply_to": types.InputReplyToMessage(reply_to_msg_id=reply_id)}
    return {"reply_to_msg_id": reply_id}


def make_random_id(channel_id, post_id):
    """Same post -> same random_id on EVERY copy of this script (any machine, any session of the
    same account). Telegram treats a second message with the same random_id as a duplicate and
    ignores it, so when 2 copies race, only the first comment is posted."""
    if not DEDUPE_ID:
        return int.from_bytes(os.urandom(8), "big", signed=True)
    h = hashlib.sha256(f"{channel_id}:{post_id}".encode()).digest()
    return int.from_bytes(h[:8], "big", signed=True)


async def send_fast(peer, text, reply_id, post_id, give_up=10.0, fresh_id=False):
    """Direct SendMessage with a FIXED random_id (derived from the post id). If a try is slow
    (Telethon sleeps 2s on server errors) it is cancelled and re-sent at once.
    Returns: the sent result, DUPLICATE (this comment already exists, sent by the other copy or by
    an earlier try), or None (could not send)."""
    random_id = int.from_bytes(os.urandom(8), "big", signed=True) if fresh_id else make_random_id(CHANNEL_ID, post_id)
    req = SendMessageRequest(peer=peer, message=text, random_id=random_id,
                             no_webpage=True, **reply_kwargs(reply_id))
    dup = asyncio.Event()
    DuplicateWatch.waiters.append(dup)
    dup_task = asyncio.ensure_future(dup.wait())
    start = time.perf_counter()
    try:
        while time.perf_counter() - start < give_up:
            task = asyncio.ensure_future(client(req))
            finished, _ = await asyncio.wait({task, dup_task}, timeout=SEND_TIMEOUT,
                                             return_when=asyncio.FIRST_COMPLETED)
            if task in finished:
                return task.result()
            task.cancel()
            if dup_task in finished:
                return DUPLICATE
        return None
    finally:
        dup_task.cancel()
        if dup in DuplicateWatch.waiters:
            DuplicateWatch.waiters.remove(dup)


async def comment_exists(peer, reply_id):
    """True/False: is there a comment of MY account in this thread? None = could not check.
    Only used after a 'duplicate' answer, so it never slows the first copy."""
    try:
        async for m in client.iter_messages(peer, reply_to=reply_id, limit=15):
            if m.out:
                return True
        return False
    except Exception as e:
        print(f"[{INSTANCE}] could not verify duplicate: {type(e).__name__}: {e}")
        return None


async def verify_later(peer, reply_id, answer, post_id):
    """After a 'duplicate', check off the fast path; re-send only if the comment is truly missing."""
    try:
        for delay in (1.5, 3.0):
            await asyncio.sleep(delay)
            if await comment_exists(peer, reply_id):
                print(f"[{INSTANCE}] duplicate verified: comment exists")
                return
        print(f"[{INSTANCE}] duplicate but NO comment found after 4.5s -> re-sending")
        await send_fast(peer, answer, reply_id, post_id, fresh_id=True)
    except Exception as e:
        print(f"[{INSTANCE}] verify_later error: {type(e).__name__}: {e}")


def sent_id(result):
    """The message id inside Telegram's reply to our send (None if there is none). Logs only."""
    if hasattr(result, "id"):
        return result.id
    for u in getattr(result, "updates", []):
        if isinstance(u, types.UpdateMessageID):
            return u.id
    return None


@client.on(events.NewMessage(chats=CHANNEL))
async def handler(event):
    global in_flight, done
    msg = event.message
    if not msg.photo:
        if msg.text and not msg.document:
            low = msg.text.lower()
            if any(w in low for w in READY_WORDS):
                print(f"[READY] get-ready message seen: {msg.text[:60]!r} -> warming up")
                asyncio.create_task(warm_up())
            else:
                print("txt ignored")
        return
    if msg.id in answered or done:
        return
    lag = time.time() - msg.date.timestamp()   # how late Telegram delivered this post to us
    answered.add(msg.id)  # mark first so we never comment twice
    if len(answered) > KEEP_ANSWERED:          # memory cleanup for long runs
        for old in sorted(answered)[: len(answered) - KEEP_ANSWERED]:
            answered.discard(old)
    in_flight += 1

    try:
        t0 = time.perf_counter()
        # find the comment thread NOW (two ways at once) while we download + OCR the image
        rpc_task = asyncio.create_task(get_discussion_target(msg.id))
        fut = thread_future(msg.id)

        image_bytes = await msg.download_media(bytes, thumb=DOWNLOAD_THUMB)
        t1 = time.perf_counter()

        text = await asyncio.to_thread(ocr_image, image_bytes)
        t2 = time.perf_counter()

        symbol = find_symbol(text)
        if not symbol:
            rpc_task.cancel()
            fut.cancel()
            thread_waiters.pop(msg.id, None)
            alert(f"Could not answer post {msg.id}. OCR read: {text.strip()!r}")
            return

        answer = build_answer(symbol, text)
        target = await first_target(rpc_task, fut)
        thread_waiters.pop(msg.id, None)
        t3 = time.perf_counter()
        sent = None
        if target:
            peer, reply_id = target
            sent = await send_fast(peer, answer, reply_id, msg.id)
        how = "sent"
        if sent is DUPLICATE:
            # already posted (by an earlier try of this same account): do NOT wait, verify in background
            how = "duplicate -> already commented (verifying in background)"
            asyncio.create_task(verify_later(peer, reply_id, answer, msg.id))
        if sent is None:   # fallback: the slow built-in way
            await client.send_message(CHANNEL, answer, comment_to=msg)
            how = "sent by slow fallback"
        if how == "sent":
            how = f"sent | msg id {sent_id(sent)} | at {time.strftime('%H:%M:%S')}"
        t4 = time.perf_counter()

        if ONE_SHOT:
            done = True
            asyncio.create_task(stop_soon())
        print(f"[{INSTANCE}] [LAG] update arrived {lag:.2f}s after the post was made")
        print(f"[{INSTANCE}] RESULT: {how} | answer: {answer!r}")
        print(f"[{INSTANCE}] {symbol} | download {t1-t0:.2f}s | OCR {t2-t1:.2f}s | wait-thread {t3-t2:.2f}s | send {t4-t3:.2f}s | total {t4-t0:.2f}s")
    except Exception as e:   # an error on one post never blocks the next posts
        print(f"[error] post {msg.id}: {type(e).__name__}: {e}")
    finally:
        in_flight -= 1


async def warm_up():
    """Pay the one-time costs now, not on the first real post."""
    try:
        blank = Image.new("RGB", (720, 1280), "white")
        buf = io.BytesIO()
        blank.save(buf, "JPEG")
        await asyncio.to_thread(ocr_image, buf.getvalue())      # loads Tesseract + models into cache
    except Exception as e:
        print(f"OCR warm-up skipped: {e}")
    try:
        async for m in client.iter_messages(CHANNEL_INPUT, limit=30):
            if m.photo:
                await m.download_media(bytes)                   # opens the connection to the media DC
                break
    except Exception as e:
        print(f"Download warm-up skipped: {e}")


def dc_label(dc_id):
    if dc_id is None:
        return "unknown"
    return f"DC {dc_id} ({DC_PLACES.get(dc_id, '?')})"


def entity_dc(entity):
    """DC of a channel/group, read from its profile photo (None if it has no photo)."""
    photo = getattr(entity, "photo", None)
    return getattr(photo, "dc_id", None)


async def report_location(channel_entity, group_entity):
    """Runs ONCE at startup (before warm-up). Prints where this server is and how far it is
    from the account, the channel and the discussion group. Never touches the answer path."""
    print("=" * 56)
    print("LOCATION REPORT")
    try:
        account_dc = client.session.dc_id
        nearest = await client(GetNearestDcRequest())
        print(f"Server country (seen by Telegram): {nearest.country}")
        print(f"Nearest Telegram DC to this server: {dc_label(nearest.nearest_dc)}")
        print(f"Your account DC:                    {dc_label(account_dc)}")
        ch_dc = entity_dc(channel_entity)
        gr_dc = entity_dc(group_entity) if group_entity else None
        print(f"Channel DC (photos come from):      {dc_label(ch_dc)}")
        if group_entity is not None:
            print(f"Discussion group DC (comments go):  {dc_label(gr_dc)}")
        else:
            print("Discussion group DC:                no linked group found")

        # latency to the account's DC (round trip of a tiny request)
        times = []
        for _ in range(PING_COUNT):
            t = time.perf_counter()
            await client(PingRequest(ping_id=int.from_bytes(os.urandom(6), "big")))
            times.append((time.perf_counter() - t) * 1000)
        print(f"Ping to account DC: avg {sum(times)/len(times):.0f} ms "
              f"(min {min(times):.0f} / max {max(times):.0f})")

        # simple advice
        far = []
        if ch_dc is not None and ch_dc != nearest.nearest_dc:
            far.append(f"channel on {dc_label(ch_dc)}")
        if gr_dc is not None and gr_dc != nearest.nearest_dc:
            far.append(f"group on {dc_label(gr_dc)}")
        if account_dc != nearest.nearest_dc:
            far.append(f"account on {dc_label(account_dc)}")
        if far:
            print("Slower parts (not on the nearest DC): " + ", ".join(far))
        else:
            print("Everything is on the DC nearest to this server. Good.")
    except Exception as e:
        print(f"Location report skipped: {type(e).__name__}: {e}")
    print("=" * 56)


def set_high_priority():
    """Windows: give this process priority over other programs so nothing slows OCR/network."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x00000080)
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)   # do not let the PC sleep while waiting
    except Exception:
        pass


async def print_account():
    """Runs ONCE at startup: prints which Telegram account this copy is using.
    Not part of the answer path; gives up after 5s so it can never hold up the startup."""
    try:
        me = await asyncio.wait_for(client.get_me(), timeout=5)
        name = utils.get_display_name(me) or "(no name)"
        username = f" (@{me.username})" if me.username else ""
        print(f"[{INSTANCE}] ACCOUNT: {name}{username} | id {me.id}")
    except Exception as e:
        print(f"[{INSTANCE}] ACCOUNT: could not read the name ({type(e).__name__}: {e})")


async def main():
    print(f"v10 (always active + location report + 2-copy safe) | instance {INSTANCE}")
    set_high_priority()
    await client.start()
    await print_account()
    global CHANNEL_INPUT, CHANNEL_ID, GROUP_INPUT
    CHANNEL_INPUT = await client.get_input_entity(CHANNEL)
    entity = await client.get_entity(CHANNEL_INPUT)
    CHANNEL_ID = entity.id

    # discussion group of the channel -> listen to it for instant comment-thread ids
    group = None
    try:
        full = await client(GetFullChannelRequest(CHANNEL_INPUT))
        gid = full.full_chat.linked_chat_id
        if gid:
            group = next(c for c in full.chats if c.id == gid)
            GROUP_INPUT = utils.get_input_peer(group)
            client.add_event_handler(group_handler, events.NewMessage(chats=GROUP_INPUT))
            member = "NO -> join it, otherwise no group updates arrive" if getattr(group, "left", False) else "yes"
            print(f"Listening to discussion group: {getattr(group, 'title', gid)} | member: {member}")
    except Exception as e:
        print(f"Group listener off (using request lookup only): {e}")

    await report_location(entity, group)

    await warm_up()
    asyncio.create_task(keep_warm())

    name = getattr(entity, "title", None) or CHANNEL
    username = f" (@{entity.username})" if getattr(entity, "username", None) else ""
    print(f"Watching channel: {name}{username} ... (Ctrl+C to stop)")
    await client.run_until_disconnected()


if __name__ == "__main__":
    client.loop.run_until_complete(main())
