import os

# Tesseract: one OpenMP thread is much faster on small images (set BEFORE any OCR call)
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

import asyncio
import hashlib
import io
import json
import re
import sys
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


class FloodCount(logging.Filter):
    """Counts Telethon's 'Sleeping for Ns ... flood wait' lines, so each answer shows how many it hit."""
    n = 0
    secs = 0

    def filter(self, record):
        mm = re.search(r"Sleeping (?:early )?for (\d+)s", record.getMessage())
        if mm:
            FloodCount.n += 1
            FloodCount.secs += int(mm.group(1))
        return True


logging.getLogger("telethon.client.users").addFilter(FloodCount())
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
LOOKUP_TIMEOUT = 4.0               # Telethon waits out a 2s flood wait INSIDE the call; cancelling it earlier made every retry flood again
SEND_TIMEOUT = 0.8                 # seconds before a slow send is re-sent (same random_id = no duplicate)
UPSCALE = 1

# ----- DOWNLOAD (the part that was slow: sometimes 0.2s, sometimes 60s) -----
# None = biggest photo size. The script ALSO starts a second download of a smaller size (~800px tall,
# tested: OCR still reads it correctly) at the same time, and uses whichever arrives first.
DOWNLOAD_THUMB = None
USE_SMALL_HEDGE = True             # True = also download the smaller size in parallel
SMALL_MIN_SIDE = 700               # smaller size must have at least this many pixels on its long side
RETRY_EVERY = 0.5                  # seconds: if nothing arrived, start ANOTHER download attempt
MAX_INFLIGHT = 4                   # never more than this many downloads at once
DOWNLOAD_GIVE_UP = 15.0            # seconds before giving up on the download completely
FALLBACK_WAIT = 3.0                # if the small image can't be read, wait this long for the full one

# ----- FAST POLLER (fixes the 4-5s delay: Telegram delivers channel updates to us late) -----
POLL_ON = os.environ.get("POLL", "0") == "1"   # default OFF: updates already arrive in 0.5-1s and polling gets flood-waited. POLL=1 turns it on
POLL_NORMAL = 1.5                  # seconds between checks (was 0.35 = Telegram rate-limited us for 15s at a time)
POLL_BURST = 0.6                   # seconds between checks right after a "ready" message
BURST_SECONDS = 900                # how long the fast mode stays on after a "ready" message

# ----- NOTIFICATIONS + WIN/LOSS CHECK -----
NOTIFY_ON = True                   # send messages to yourself about what the bot did
NOTIFY_TO = os.environ.get("NOTIFY_TO", "me")   # "me" = your Saved Messages (or a chat id / @username)
RESULT_DELAY = 0.5                 # seconds after answering before checking if you were first
CHECK_LIMIT = 50                   # how many earlier comments to look at

ONE_SHOT = False                   # False = stay active ALWAYS and answer every new post
READY_WORDS = ["ready"]            # a text message containing one of these = "get ready" -> warm up again
WARM_EVERY = 25                    # seconds: keep connections hot while waiting (was 300 = too slow)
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
    """While waiting for questions: refresh the connections every few seconds
    (skipped if a post is being processed, so it never slows a real answer)."""
    while not done:
        await asyncio.sleep(WARM_EVERY)
        if not done and in_flight == 0:
            await warm_connections()


def alert(text):
    print(f"[!] {text}")
    notify(f"⚠️ {text}", urgent=True)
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


async def get_discussion_target(post_id, give_up=15.0):
    """Ask Telegram for the comment thread, GENTLY: attempts are spaced 2.2s apart.
    Before, a failed try was repeated after 0.05s = ~20 requests/second -> Telegram answered with
    FLOOD_WAIT (2s each, see your log) which only made us slower."""
    start = time.perf_counter()
    n = 0
    while time.perf_counter() - start < give_up:
        try:
            r = await asyncio.wait_for(
                client(GetDiscussionMessageRequest(peer=CHANNEL_INPUT, msg_id=post_id)),
                timeout=LOOKUP_TIMEOUT,
            )
            m = r.messages[0]
            chat = next(c for c in r.chats if c.id == m.peer_id.channel_id)
            return utils.get_input_peer(chat), m.id
        except Exception:                      # not ready yet / slow / any failure: wait a bit, try again
            pass
        n += 1
        await asyncio.sleep(2.2)               # this request allows ~1 call per 2s (your log: FLOOD_WAIT_2 on every faster retry)
    return None


async def first_target(rpc_task, fut, timeout=8.0):
    """Whichever finds the comment thread first wins: the group update or the request.
    Never waits longer than `timeout`: then the caller uses the slow built-in way instead of hanging."""
    pending = {rpc_task, fut}
    end = time.perf_counter() + timeout
    while pending:
        left = end - time.perf_counter()
        if left <= 0:
            break
        done_set, pending = await asyncio.wait(pending, timeout=left, return_when=asyncio.FIRST_COMPLETED)
        if not done_set:
            break
        for d in done_set:
            if d.cancelled():
                continue
            try:
                result = d.result()
            except Exception:
                continue
            if result:
                for p in pending:
                    p.cancel()
                return result
    return None


# ---------------- FAST DOWNLOAD ----------------
def pick_small_type(msg):
    """Letter of the smallest photo size that is still big enough to OCR (about 800px tall),
    or None if the biggest size is already that small / no such size exists."""
    try:
        sizes = []
        for s in msg.photo.sizes:
            w, h = getattr(s, "w", None), getattr(s, "h", None)
            if w and h:
                sizes.append((max(w, h), s.type))
        if len(sizes) < 2:
            return None
        sizes.sort()
        biggest = sizes[-1][1]
        for side, typ in sizes:
            if side >= SMALL_MIN_SIDE:
                return None if typ == biggest else typ
    except Exception:
        pass
    return None


async def _download(msg, thumb):
    return await msg.download_media(bytes, thumb=thumb)


def cancel_all(tasks):
    for t in tasks:
        if not t.done():
            t.cancel()


async def fetch_image(msg):
    """Starts the small and the full download AT ONCE and uses whichever arrives first.
    If nothing arrives within RETRY_EVERY seconds it starts another attempt (a stuck download
    can no longer block us for 60s). Returns (bytes, label, other_running_tasks)."""
    small = pick_small_type(msg) if USE_SMALL_HEDGE else None
    plan = [(small, "small"), (DOWNLOAD_THUMB, "full")] if small else [(DOWNLOAD_THUMB, "full")]
    tasks = {}          # task -> label
    attempt = 0

    def launch():
        nonlocal attempt
        thumb, label = plan[attempt % len(plan)]
        attempt += 1
        tasks[asyncio.ensure_future(_download(msg, thumb))] = label

    for _ in range(len(plan)):   # start every kind right away
        launch()

    start = time.perf_counter()
    try:
        while time.perf_counter() - start < DOWNLOAD_GIVE_UP:
            finished, _ = await asyncio.wait(set(tasks), timeout=RETRY_EVERY,
                                             return_when=asyncio.FIRST_COMPLETED)
            for d in finished:
                label = tasks.pop(d)
                try:
                    data = d.result()
                except BaseException:
                    data = None
                if data:
                    return data, label, list(tasks.items())
            if len(tasks) < MAX_INFLIGHT or not tasks:
                launch()
    except asyncio.CancelledError:
        cancel_all(tasks)
        raise
    cancel_all(tasks)
    return None, None, []


def reply_kwargs(reply_id):
    # Telethon versions differ in how a reply is passed to SendMessageRequest
    if hasattr(types, "InputReplyToMessage"):
        return {"reply_to": types.InputReplyToMessage(reply_to_msg_id=reply_id)}
    return {"reply_to_msg_id": reply_id}


ID_SALT = os.urandom(4).hex()   # replaced by the account id at startup (see print_account)


def make_random_id(channel_id, post_id):
    """Same post -> same random_id on EVERY copy of this script (any machine, any session of the
    same account). Telegram treats a second message with the same random_id as a duplicate and
    ignores it, so when 2 copies race, only the first comment is posted."""
    if not DEDUPE_ID:
        return int.from_bytes(os.urandom(8), "big", signed=True)
    # the ACCOUNT id is part of the hash: copies of the SAME account still share the id (no double
    # comment), but DIFFERENT accounts never collide (before: 3 accounts, same id -> 2 of them got
    # RANDOM_ID_DUPLICATE and lost ~1.2s)
    h = hashlib.sha256(f"{ID_SALT}:{channel_id}:{post_id}".encode()).digest()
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


async def verify_duplicate(peer, reply_id, post_id):
    """Background only: after a 'duplicate' answer make sure my comment is really there. Tells me if not."""
    await asyncio.sleep(2.0)
    await wait_idle()
    exists = await comment_exists(peer, reply_id)
    if exists is False:
        await asyncio.sleep(1.0)
        exists = await comment_exists(peer, reply_id)
    if exists is False:
        notify(f"⚠️ Telegram said 'duplicate' for post {post_id} but I can NOT see my comment in the thread. "
               f"CHECK THE THREAD BY HAND.", urgent=True)


async def comment_exists(peer, reply_id):
    """True/False: is there a comment of MY account in this thread? None = could not check.
    Only used after a 'duplicate' answer, so it never slows the first copy."""
    try:
        async for m in client.iter_messages(peer, reply_to=reply_id, limit=60):
            if m.out:
                return True
        return False
    except Exception as e:
        print(f"[{INSTANCE}] could not verify duplicate: {type(e).__name__}: {e}")
        return None


def sent_id(result):
    """The message id inside Telegram's reply to our send (None if there is none). Logs only."""
    if hasattr(result, "id"):
        return result.id
    for u in getattr(result, "updates", []):
        if isinstance(u, types.UpdateMessageID):
            return u.id
    return None


seen_text = set()
burst_until = 0.0
last_seen_id = 0


@client.on(events.NewMessage(chats=CHANNEL))
async def handler(event):
    await handle_post(event.message, "update")


async def handle_post(msg, source):
    """Called by BOTH the Telegram update and the fast poller. The first one wins,
    `answered` makes sure we never comment twice."""
    global in_flight, done, burst_until
    if not msg.photo:
        if msg.text and not msg.document:
            if msg.id in seen_text:
                return
            seen_text.add(msg.id)
            if len(seen_text) > KEEP_ANSWERED:
                seen_text.clear()
            low = msg.text.lower()
            if any(w in low for w in READY_WORDS):
                burst_until = time.time() + BURST_SECONDS
                print(f"[READY] get-ready message seen ({source}): {msg.text[:60]!r} -> warming up + fast polling")
                spawn(warm_connections())
            else:
                print("txt ignored")
        return
    if msg.id in answered or done:
        return
    lag = time.time() - msg.date.timestamp()   # how late Telegram delivered this post to us
    answered.add(msg.id)  # mark first so we never comment twice
    global last_photo_msg
    last_photo_msg = msg
    if len(answered) > KEEP_ANSWERED:          # memory cleanup for long runs
        for old in sorted(answered)[: len(answered) - KEEP_ANSWERED]:
            answered.discard(old)
    in_flight += 1
    flood0 = (FloodCount.n, FloodCount.secs)

    rest = []
    try:
        t0 = time.perf_counter()
        # find the comment thread NOW (two ways at once) while we download + OCR the image
        rpc_task = spawn(get_discussion_target(msg.id))
        fut = thread_future(msg.id)

        image_bytes, img_label, rest = await fetch_image(msg)
        t1 = time.perf_counter()
        if not image_bytes:
            rpc_task.cancel()
            fut.cancel()
            thread_waiters.pop(msg.id, None)
            alert(f"Download failed for post {msg.id}")
            return

        text = await asyncio.to_thread(ocr_image, image_bytes)
        symbol = find_symbol(text)

        # small image unreadable? wait a moment for the full-size one and read that instead
        if not symbol and img_label == "small" and rest:
            pending = {t for t, _ in rest}
            fin, _ = await asyncio.wait(pending, timeout=FALLBACK_WAIT)
            for d in fin:
                try:
                    data = d.result()
                except BaseException:
                    data = None
                if data:
                    text = await asyncio.to_thread(ocr_image, data)
                    symbol = find_symbol(text)
                    img_label = "full (fallback)"
                    break
        t2 = time.perf_counter()

        if not symbol:
            rpc_task.cancel()
            fut.cancel()
            thread_waiters.pop(msg.id, None)
            link = f"https://t.me/{CHANNEL}/{msg.id}" if not str(CHANNEL).lstrip("-").isdigit() else ""
            alert(f"COULD NOT ANSWER post {msg.id} - ANSWER BY HAND! {link}\nOCR read: {text.strip()!r}")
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
            # Telegram says it already has this exact comment (earlier try of mine, or another copy on the
            # same account). Do NOT send again: that could post the comment twice. Check quietly later.
            how = "duplicate -> Telegram already has this comment"
            spawn(verify_duplicate(peer, reply_id, msg.id))
        if sent is None:   # fallback: the slow built-in way
            sent = await client.send_message(CHANNEL, answer, comment_to=msg)
            how = "sent by slow fallback"
        if how == "sent":
            how = f"sent | msg id {sent_id(sent)} | at {time.strftime('%H:%M:%S')}"
        t4 = time.perf_counter()

        if target:
            spawn(report_result(peer, reply_id, sent, answer, symbol, msg.id))
        else:
            notify(f"✅ Answered post {msg.id} ({symbol}) by slow fallback - win/loss not checked.")

        if ONE_SHOT:
            done = True
            spawn(stop_soon())
        print(f"[{INSTANCE}] [LAG] seen via {source.upper()} {lag:.2f}s after the post was made")
        print(f"[{INSTANCE}] RESULT: {how} | answer: {answer!r}")
        print(f"[{INSTANCE}] {symbol} | image {img_label} | download {t1-t0:.2f}s | OCR {t2-t1:.2f}s | "
              f"wait-thread {t3-t2:.2f}s | send {t4-t3:.2f}s | total {t4-t0:.2f}s | "
              f"flood-waits {FloodCount.n - flood0[0]} ({FloodCount.secs - flood0[1]}s) | account DC {client.session.dc_id}")
    except Exception as e:   # an error on one post never blocks the next posts
        print(f"[error] post {msg.id}: {type(e).__name__}: {e}")
        notify(f"⚠️ Error on post {msg.id}: {type(e).__name__}: {e}", urgent=True)
    finally:
        cancel_all([t for t, _ in rest])   # stop the download that lost the race
        in_flight -= 1


async def poller():
    """Asks Telegram for new posts. It SLOWS DOWN by itself if Telegram starts rate-limiting it
    (your log: 14-16s flood waits on GetHistory when it ran every 0.35s)."""
    global last_seen_id
    slow = 1.0
    while not done:
        if in_flight > 0:          # never compete with an answer that is being sent
            await asyncio.sleep(0.1)
            continue
        t = time.perf_counter()
        try:
            msgs = await client.get_messages(CHANNEL_INPUT, limit=5, min_id=last_seen_id)
            for m in sorted(msgs, key=lambda x: x.id):
                if m.id > last_seen_id:
                    last_seen_id = m.id
                spawn(handle_post(m, "poll"))
        except errors.FloodWaitError as e:
            print(f"[poll] flood wait {e.seconds}s")
            await asyncio.sleep(e.seconds + 0.5)
        except Exception as e:
            print(f"[poll] {type(e).__name__}: {e}")
            await asyncio.sleep(0.5)
        took = time.perf_counter() - t
        if took > 2.0:             # Telethon slept inside the call = Telegram is rate-limiting us
            slow = min(slow * 2, 8.0)
            print(f"[poll] rate-limited (call took {took:.0f}s) -> polling slower x{slow:.0f}")
        else:
            slow = max(1.0, slow * 0.9)
        await asyncio.sleep((POLL_BURST if time.time() < burst_until else POLL_NORMAL) * slow)


bg_tasks = set()   # keeps a strong reference to background tasks so Python never drops them half-way


def spawn(coro):
    t = asyncio.ensure_future(coro)
    bg_tasks.add(t)
    t.add_done_callback(bg_tasks.discard)
    return t


notify_q = None   # created in main()


def notify(text, urgent=False):
    """Queue a message to myself. Returns at once, never sends anything itself, never blocks."""
    if not NOTIFY_ON or notify_q is None:
        return
    if notify_q.qsize() >= 20:   # never build a backlog
        return
    notify_q.put_nowait((text, urgent))


async def wait_idle(max_wait=10.0):
    """Wait until no post is being answered, so background work never competes with an answer."""
    waited = 0.0
    while in_flight > 0 and waited < max_wait:
        await asyncio.sleep(0.2)
        waited += 0.2


async def notify_worker():
    target = NOTIFY_TO
    if target.lstrip("-").isdigit():
        target = int(target)
    while True:
        text, urgent = await notify_q.get()
        try:
            if not urgent:
                await wait_idle()      # normal messages wait until the answer is fully done
            await asyncio.wait_for(
                client.send_message(target, f"[{INSTANCE}] {text}", link_preview=False), timeout=15)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[notify] failed: {type(e).__name__}: {e}")
        await asyncio.sleep(0.5)       # small gap between messages (no flood)


def numbers_of(t):
    return {x.replace(",", ".") for x in re.findall(r"\d+(?:[.,]\d+)?", t or "")}


def same_answer(mine, theirs):
    a, b = numbers_of(mine), numbers_of(theirs)
    if a and b:
        return a <= b or b <= a
    return re.sub(r"\W+", "", (mine or "").lower()) == re.sub(r"\W+", "", (theirs or "").lower())


async def find_my_comment_id(peer, reply_id):
    try:
        async for m in client.iter_messages(peer, reply_to=reply_id, limit=100):
            if m.out:
                return m.id
    except Exception:
        pass
    return None


async def resolve_my_id(peer, reply_id, sent):
    """The id of MY comment. Uses the id from the send result but VERIFIES it is really mine."""
    cand = sent_id(sent) if (sent is not None and sent is not DUPLICATE) else None
    if cand:
        try:
            m = await client.get_messages(peer, ids=cand)
            if m and m.out:
                return cand
        except Exception:
            pass
    return await find_my_comment_id(peer, reply_id)


async def fetch_earlier(peer, reply_id, my_id):
    """Comments written BEFORE mine (by other people). Reads the nearest ones AND the oldest ones
    and keeps only messages with a smaller id than mine, so a wrong order can never fool it.
    Returns (list oldest->newest, complete). complete=False means some in the middle may be unseen."""
    found = {}

    async def nearest():
        async for m in client.iter_messages(peer, reply_to=reply_id, offset_id=my_id, limit=CHECK_LIMIT):
            found[m.id] = m

    async def oldest():
        async for m in client.iter_messages(peer, reply_to=reply_id, reverse=True, limit=CHECK_LIMIT):
            found[m.id] = m

    ok = 0
    for fn in (nearest, oldest):
        try:
            await fn()
            ok += 1
        except Exception as e:
            print(f"[result] read failed ({fn.__name__}): {type(e).__name__}: {e}")
    if ok == 0:
        raise RuntimeError("could not read the comments")
    earlier = sorted((m for m in found.values() if m.id < my_id and not m.out), key=lambda m: m.id)
    complete = len(earlier) < (2 * CHECK_LIMIT if ok == 2 else CHECK_LIMIT)
    return earlier, complete


async def report_result(peer, reply_id, sent, answer, symbol, post_id):
    """Runs in the background AFTER the answer is sent. Tells me WIN or LOSS."""
    try:
        await asyncio.sleep(RESULT_DELAY)
        await wait_idle()
        my_id = await resolve_my_id(peer, reply_id, sent)
        if not my_id:
            notify(f"⚠️ Answered post {post_id} ({symbol}) but could not find my comment to check the result.")
            return
        earlier, complete = await fetch_earlier(peer, reply_id, my_id)
        head = f"post {post_id} | {symbol} | my answer: {answer.replace(chr(10), ' / ')}"
        if not earlier:
            notify(f"🏆 WIN - I was the FIRST comment.\n{head}")
            return
        n = len(earlier) if complete else f"{len(earlier)}+"
        first_text = (earlier[0].text or "(no text)").replace("\n", " / ")[:120]
        if any(same_answer(answer, m.text) for m in earlier):
            notify(f"❌ LOSS - {n} comment(s) came before me and one has the SAME answer.\nFirst one: {first_text}\n{head}")
        elif complete:
            notify(f"🏆 WIN - {n} comment(s) came before me, but none has my answer "
                   f"(theirs were different/wrong), so I am the first CORRECT one.\nFirst one: {first_text}\n{head}")
        else:
            notify(f"⚠️ UNSURE - {n} comments came before me and none of the ones I could read has my answer. "
                   f"Check the thread by hand.\nFirst one: {first_text}\n{head}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        notify(f"⚠️ Could not check win/loss for post {post_id}: {type(e).__name__}: {e}")


async def warm_ocr():
    """Pay the one-time OCR cost (loads Tesseract + models into cache). Startup only."""
    try:
        blank = Image.new("RGB", (720, 1280), "white")
        buf = io.BytesIO()
        blank.save(buf, "JPEG")
        await asyncio.to_thread(ocr_image, buf.getvalue())
    except Exception as e:
        print(f"OCR warm-up skipped: {e}")


last_photo_msg = None   # newest photo post seen (used by the warm-up)


async def warm_connections():
    """Keeps the connection to the media DC and to Telegram open, so the first real
    download is not the one that pays for opening it. Safe to call often."""
    global last_photo_msg
    if in_flight > 0:
        return
    try:
        if last_photo_msg is not None:               # re-use the last photo post: no GetHistory request
            await asyncio.wait_for(last_photo_msg.download_media(bytes), timeout=8)
        else:                                        # only at startup / after a failure
            async for m in client.iter_messages(CHANNEL_INPUT, limit=30):
                if m.photo:
                    last_photo_msg = m
                    await asyncio.wait_for(m.download_media(bytes), timeout=8)
                    break
    except Exception as e:
        last_photo_msg = None
        print(f"Download warm-up skipped: {type(e).__name__}: {e}")
    try:
        await asyncio.wait_for(client(PingRequest(ping_id=int.from_bytes(os.urandom(6), "big"))), timeout=3)
    except Exception:
        pass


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
        global ID_SALT
        ID_SALT = str(me.id)
        print(f"[{INSTANCE}] ACCOUNT: {name}{username} | id {me.id}")
    except Exception as e:
        print(f"[{INSTANCE}] ACCOUNT: could not read the name ({type(e).__name__}: {e})")


async def main():
    print(f"v15 (poller off by default + 2.2s lookups + no GetHistory warm-up + first_target timeout) | instance {INSTANCE}")
    global notify_q
    set_high_priority()
    await client.start()
    notify_q = asyncio.Queue()
    spawn(notify_worker())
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

    await warm_ocr()
    await warm_connections()
    global last_seen_id
    latest = await client.get_messages(CHANNEL_INPUT, limit=1)
    last_seen_id = latest[0].id if latest else 0
    if POLL_ON:
        spawn(poller())
    spawn(keep_warm())

    name = getattr(entity, "title", None) or CHANNEL
    username = f" (@{entity.username})" if getattr(entity, "username", None) else ""
    print(f"Watching channel: {name}{username} ... (Ctrl+C to stop)")
    notify(f"✅ Bot started and watching: {name}")
    await client.run_until_disconnected()


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--test":
        # offline check, no Telegram: python auto_answer_v13.py --test question.jpg
        with open(sys.argv[2], "rb") as f:
            txt = ocr_image(f.read())
        sym = find_symbol(txt)
        print("OCR read :", repr(txt.strip()))
        print("Symbol   :", sym)
        print("Answer   :", repr(build_answer(sym, txt)) if sym else "NONE (would alert you)")
        sys.exit(0)
    client.loop.run_until_complete(main())
