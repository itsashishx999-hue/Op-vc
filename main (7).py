"""
OP VOICE BOOSTER  -  Telegram userbot + control bot (Render ready)
------------------------------------------------------------------
* Recording  : sirf "Saved Messages" mein bhejo (ya reply karke /play)
* Control    : helper bot ke buttons (group, boost, effects, TTS, loop, quality ...)
* Group      : koi message nahi jata, sirf VC mein audio bajti hai
* Stability  : restart par panel wapas edit hota hai (spam nahi), overlap-safe startup,
               auto retry, self-ping, diagnose button
"""
import asyncio
import json
import logging
import os
import re
import resource
import time
import uuid
from pathlib import Path

from aiohttp import ClientSession, web
from pyrogram import Client, enums, filters, idle, raw
from pyrogram.errors import (
    AuthKeyDuplicated,
    AuthKeyUnregistered,
    BadRequest,
    FloodWait,
    MessageNotModified,
    PasswordHashInvalid,
    PeerIdInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    PhoneNumberInvalid,
    SessionPasswordNeeded,
)
from pyrogram.types import InlineKeyboardButton as Btn
from pyrogram.types import InlineKeyboardMarkup as Kb
from pytgcalls import PyTgCalls
from pytgcalls import filters as call_filters
from pytgcalls.types import AudioQuality, MediaStream
from pytgcalls.types.raw import AudioParameters
import edge_tts
from gtts import gTTS

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("vcbooster")

loop = asyncio.new_event_loop()  # Pyrogram + PyTgCalls isi ek loop par chalte hain
asyncio.set_event_loop(loop)

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])  # aapki Telegram numeric id (@userinfobot)
STARTUP_DELAY = int(os.getenv("STARTUP_DELAY", "20"))  # deploy overlap se session conflict bachane ke liye

BASE = Path(__file__).parent
TMP = BASE / "tmp"
TMP.mkdir(exist_ok=True)
SESSION_FILE = BASE / "session.txt"
SESSION_STRING = os.getenv("SESSION_STRING") or (
    SESSION_FILE.read_text().strip() if SESSION_FILE.exists() else None
)
CFG_TAG = "#vcboost_cfg"  # settings ka ek chhota message Saved Messages mein (delete mat karna)
START = time.time()
PREFIX = ["/", "."]

# ───────────────────────── Effects / options ─────────────────────────
FX = {
    "none": [],
    "bass": ["bass=g=18:f=90:w=0.6"],
    "ultrabass": ["bass=g=30:f=60:w=0.7", "equalizer=f=60:t=q:w=1:g=12"],
    "echo": ["aecho=0.8:0.88:60|1000:0.4|0.3"],
    "reverb": ["aecho=0.8:0.9:40|70|110:0.4|0.3|0.2"],
    "cave": ["aecho=0.8:0.9:500|900|1400:0.35|0.25|0.15"],
    "nightcore": ["aresample=44100", "asetrate=44100*1.25", "aresample=44100"],
    "deep": ["aresample=44100", "asetrate=44100*0.8", "aresample=44100", "atempo=1.25"],
    "chipmunk": ["aresample=44100", "asetrate=44100*1.45", "aresample=44100"],
    "8d": ["apulsator=hz=0.2"],
    "robot": ["tremolo=f=30:d=0.9", "aecho=0.8:0.88:6:0.4"],
    "radio": ["highpass=f=300", "lowpass=f=3400"],
    "clear": [
        "highpass=f=120", "afftdn=nf=-30",
        "equalizer=f=3000:t=q:w=1.2:g=5", "equalizer=f=200:t=q:w=1:g=3",
    ],
    "megaphone": ["highpass=f=500", "lowpass=f=3000", "acompressor=threshold=0.05:ratio=12"],
}
BOOSTS = [2, 5, 10, 20, 30, 50, 100]
VOICES = {
    "hi_m": ("🇮🇳 Hindi Male", "hi-IN-MadhurNeural"),
    "hi_f": ("🇮🇳 Hindi Female", "hi-IN-SwaraNeural"),
    "en_m": ("🇺🇸 English Male", "en-US-GuyNeural"),
    "en_f": ("🇺🇸 English Female", "en-US-JennyNeural"),
    "en_in": ("🇮🇳 English (India) Male", "en-IN-PrabhatNeural"),
}
MAX_TTS_CHARS = 800


# ───────────────────────── Config / State ─────────────────────────
class Config:
    KEYS = ("chat_id", "chat_title", "boost", "fx", "voice", "hd", "panel")

    def __init__(self):
        env_chat = os.getenv("CHAT_ID", "").strip()
        self.chat_id = int(env_chat) if env_chat.lstrip("-").isdigit() else None
        self.chat_title = None
        self.boost = 10
        self.fx = "bass"
        self.voice = "hi_m"
        self.hd = False  # False = Fast (mono, kam CPU) | True = HD (stereo 48k)
        self.panel = None  # [chat_id, message_id] - restart par isi panel ko edit karte hain

    def save(self):
        loop.create_task(persist_cfg())


cfg = Config()


class State:
    awaiting_chat = False
    awaiting_tts = False
    tts_mode = False
    loop_on = False
    busy = False
    view = "main"
    now = "—"
    status = "Ready"
    timing = "—"
    last_src = None
    last_out = None
    last_params = None
    last_info = ""
    panel = None  # (chat_id, message_id)
    cfg_msg_id = None
    chats = []
    lock = asyncio.Lock()
    cfg_lock = asyncio.Lock()
    dirty = asyncio.Event()


state = State()
login = {}

app = Client("userbot", api_id=API_ID, api_hash=API_HASH, session_string=SESSION_STRING, in_memory=True)
bot = Client("helperbot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, in_memory=True)
call = PyTgCalls(app)


# ───────────────────────── Settings persistence (Saved Messages) ─────────────────────────
async def persist_cfg():
    if not app.is_initialized:
        return
    async with state.cfg_lock:
        text = f"{CFG_TAG} " + json.dumps({k: getattr(cfg, k) for k in Config.KEYS})
        try:
            if state.cfg_msg_id:
                await app.edit_message_text("me", state.cfg_msg_id, text)
            else:
                state.cfg_msg_id = (await app.send_message("me", text)).id
        except MessageNotModified:
            pass
        except BadRequest:  # message delete ho gaya tha
            try:
                state.cfg_msg_id = (await app.send_message("me", text)).id
            except Exception as e:
                log.warning("cfg save failed: %s", e)
        except Exception as e:
            log.warning("cfg save failed: %s", e)


async def load_cfg():
    async for msg in app.search_messages("me", CFG_TAG, limit=5):
        if msg.text and msg.text.startswith(CFG_TAG):
            try:
                data = json.loads(msg.text[len(CFG_TAG):])
                for k in Config.KEYS:
                    if k in data:
                        setattr(cfg, k, data[k])
                state.cfg_msg_id = msg.id
            except Exception as e:
                log.warning("cfg parse fail: %s", e)
            break
    if cfg.voice not in VOICES:
        cfg.voice = "hi_m"
    if cfg.fx not in FX:
        cfg.fx = "bass"


# ───────────────────────── Web server + self ping (Render) ─────────────────────────
async def start_web():
    async def ping(_):
        return web.json_response(
            {"status": "alive", "userbot": bool(app.is_initialized), "uptime_sec": int(time.time() - START)}
        )

    web_app = web.Application()
    web_app.router.add_get("/", ping)
    web_app.router.add_get("/ping", ping)
    runner = web.AppRunner(web_app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Web server running on port %s", port)


async def self_ping():
    base = os.getenv("PING_URL") or os.getenv("RENDER_EXTERNAL_URL")
    if not base:
        log.info("PING_URL/RENDER_EXTERNAL_URL nahi mila, self-ping off")
        return
    url = base.rstrip("/") + "/ping"
    async with ClientSession() as sess:
        while True:
            await asyncio.sleep(240)
            try:
                async with sess.get(url, timeout=20) as r:
                    log.info("self-ping -> %s", r.status)
            except Exception as e:
                log.warning("self-ping failed: %s", e)


# ───────────────────────── Audio ─────────────────────────
def stereo() -> bool:
    return cfg.hd or cfg.fx == "8d"


def audio_params():
    return AudioQuality.HIGH if stereo() else AudioParameters(48000, 1)


async def process_audio(src: str, dst: str, boost=None, fx=None):
    """Voice leveler -> effect -> GAIN -> soft-clip -> limiter.
    Pehle ka compressor (ratio 20) boost ko dabaa deta tha, isliye awaaz same rehti thi."""
    boost = boost or cfg.boost
    fx = fx if fx in FX else cfg.fx
    chain = ["highpass=f=70"]
    chain += FX.get(fx, [])
    if boost >= 5:  # dheemi awaaz pehle upar uthao, phir gain do
        chain.append("dynaudnorm=f=200:g=11:p=0.9:m=20")
    chain += [
        f"volume={boost}:precision=float",
        "asoftclip=type=tanh",  # clip hone ki jagah loud + garam saturation
        "alimiter=limit=0.95:attack=2:release=30:level=0",
    ]
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn", "-sn", "-map_metadata", "-1",
        "-af", ",".join(chain), "-ar", "48000", "-ac", "2" if stereo() else "1",
        "-c:a", "pcm_s16le", dst,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError("Audio process fail: " + err.decode()[-200:])


async def loudness(path: str) -> str:
    """Mean volume (dB) - proof ki boost sach mein laga."""
    try:
        p = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-i", path, "-af", "volumedetect", "-f", "null", "-",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await p.communicate()
        m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", err.decode())
        return f"{float(m.group(1)):.0f} dB" if m else "?"
    except Exception:
        return "?"


def cleanup(keep):
    now = time.time()
    for f in TMP.iterdir():
        try:
            if str(f) not in keep and now - f.stat().st_mtime > 180:
                f.unlink()
        except Exception:
            pass


async def step(text: str):
    state.status = text
    request_refresh()


async def play_source(src: str, label: str, boost=None, fx=None, notify=None):
    if not cfg.chat_id:
        raise RuntimeError("Pehle 🎯 Set Group se group chuno.")
    boost = boost or cfg.boost
    fx = fx if fx in FX else cfg.fx

    async def say(t):
        await step(t)
        if notify:
            try:
                await notify(t)
            except Exception:
                pass

    async with state.lock:
        out = str(TMP / f"out_{uuid.uuid4().hex}.wav")
        t0 = time.time()
        await say(f"🎛 {boost}x boost + {fx} lag raha hai...")
        await process_audio(src, out, boost, fx)
        t1 = time.time()
        before, after = await asyncio.gather(loudness(src), loudness(out))
        await say("📡 VC join ho raha hai...")
        params = audio_params()
        await call.play(
            cfg.chat_id,
            MediaStream(out, audio_parameters=params, video_flags=MediaStream.Flags.IGNORE),
        )
        try:  # Telegram VC ka apna volume bhi 200% (max)
            await call.change_volume_call(cfg.chat_id, 200)
        except Exception as e:
            log.info("VC volume 200 set nahi hua: %s", e)
        t2 = time.time()
        state.timing = f"boost {t1 - t0:.1f}s + join {t2 - t1:.1f}s | {before} → {after}"
        log.info("play | %s", state.timing)
        if state.last_out and state.last_out != out:
            Path(state.last_out).unlink(missing_ok=True)
        state.last_src, state.last_out, state.last_params, state.now = src, out, params, label
        state.last_info = f"🔊 {boost}x | 🎚 {fx} | 📈 {before} → {after} | ⏱ {t2 - t0:.1f}s"
        cleanup({src, out})


async def tts_file(text: str) -> str:
    """Pehle edge-tts (best voices), fail ho to Google TTS fallback."""
    path = str(TMP / f"tts_{uuid.uuid4().hex}.mp3")
    try:
        await asyncio.wait_for(edge_tts.Communicate(text, VOICES[cfg.voice][1]).save(path), 30)
        if Path(path).exists() and Path(path).stat().st_size > 500:
            return path
        raise RuntimeError("empty audio")
    except Exception as e:
        log.warning("edge-tts fail (%s) -> gTTS", e)
    lang = "hi" if cfg.voice.startswith("hi") else "en"
    tld = "co.in" if cfg.voice == "en_in" else "com"
    await loop.run_in_executor(None, lambda: gTTS(text, lang=lang, tld=tld).save(path))
    return path


async def speak(text: str):
    await step("🗣 Voice ban rahi hai...")
    path = await tts_file(text[:MAX_TTS_CHARS])
    await play_source(path, f"TTS: {text[:25]}")


def is_audio(m) -> bool:
    if not m:
        return False
    if m.voice or m.audio or m.video_note or m.video:
        return True
    return bool(m.document and (m.document.mime_type or "").startswith(("audio", "video")))


async def download(msg) -> str:
    for attempt in range(3):
        try:
            path = await app.download_media(msg, file_name=str(TMP / f"in_{uuid.uuid4().hex}"))
            if path:
                return path
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            log.warning("download try %s fail: %s", attempt + 1, e)
        await asyncio.sleep(1)
    raise RuntimeError("Recording download nahi ho payi, dobara try karo.")


async def play_last_saved():
    async for msg in app.get_chat_history("me", limit=60):
        if is_audio(msg):
            await step("⬇️ Recording download ho rahi hai...")
            return await play_source(await download(msg), "Recording")
    raise RuntimeError("Saved Messages mein recording nahi mili. Pehle wahan recording bhejo.")


def friendly(e: Exception) -> str:
    n, t = type(e).__name__, str(e)
    if "NoActiveGroupCall" in n:
        return "Group mein VC start nahi hai. Pehle VC chalu karo."
    if "NotInCallError" in n:
        return "Abhi VC mein kuch chal nahi raha."
    if "ChatAdminRequired" in n or "UserNotParticipant" in n or isinstance(e, PeerIdInvalid):
        return "Account us group ka member hona chahiye (aur group sahi hona chahiye)."
    if isinstance(e, FloodWait):
        return f"Telegram limit: {e.value}s ruko."
    if isinstance(e, FileNotFoundError):
        return "Audio file nahi mili, dobara bhejo."
    return (t or n)[:180]


# ───────────────────────── Panel UI ─────────────────────────
def main_text() -> str:
    on = app.is_initialized
    return (
        "🎛 **OP VOICE BOOSTER**\n\n"
        f"👤 Userbot: {'✅ Online' if on else '❌ Login nahi hai'}\n"
        f"🎯 Group: **{cfg.chat_title or cfg.chat_id or 'set nahi'}**\n"
        f"🔊 Boost: **{cfg.boost}x**   🎚 Effect: **{cfg.fx}**\n"
        f"🎤 Voice: **{VOICES[cfg.voice][0]}**\n"
        f"🗣 TTS mode: **{'ON ✅' if state.tts_mode else 'OFF'}**   "
        f"🔂 Loop: **{'ON ✅' if state.loop_on else 'OFF'}**   "
        f"{'💎 HD' if stereo() else '⚡ Fast'}\n"
        f"▶️ Now: {state.now}\n"
        f"📌 Status: {state.status}\n"
        f"⏱ Last: {state.timing}\n\n"
        "📥 Recording **Saved Messages** mein bhejo, phir **Play Last** dabao "
        "(ya recording par reply karke `/play`)."
    )


def main_kb() -> Kb:
    rows = [
        [Btn("🎙 Play Last Recording", callback_data="play_last")],
        [
            Btn("⏸ Pause", callback_data="pause"),
            Btn("▶️ Resume", callback_data="resume"),
            Btn("⏹ Stop", callback_data="stop"),
        ],
        [
            Btn("🔁 Replay", callback_data="replay"),
            Btn(f"🔂 Loop {'ON ✅' if state.loop_on else 'OFF'}", callback_data="loop"),
        ],
        [Btn(f"🔊 Boost {cfg.boost}x", callback_data="m:boost"), Btn(f"🎚 {cfg.fx}", callback_data="m:fx")],
        [
            Btn("🗣 Text → Voice", callback_data="tts_once"),
            Btn(f"TTS Mode {'ON ✅' if state.tts_mode else 'OFF'}", callback_data="tts"),
        ],
        [Btn(f"🎤 Voice: {VOICES[cfg.voice][0]}", callback_data="m:voice")],
        [
            Btn(f"{'💎 HD' if cfg.hd else '⚡ Fast'} (badlo)", callback_data="hd"),
            Btn("🩺 Diagnose", callback_data="diag"),
        ],
        [Btn("🎯 Set Group", callback_data="m:chat:0"), Btn("🔄 Refresh", callback_data="m:main")],
        [Btn("🔑 Session string", callback_data="session") if app.is_initialized else Btn("🔐 Login", callback_data="login")],
    ]
    return Kb(rows)


def tick(ok, t):
    return ("✅ " if ok else "") + t


def boost_kb() -> Kb:
    row = [Btn(tick(cfg.boost == b, f"{b}x"), callback_data=f"boost:{b}") for b in BOOSTS]
    return Kb([row[:4], row[4:], [Btn("⬅️ Back", callback_data="m:main")]])


def fx_kb() -> Kb:
    names = list(FX)
    rows = [
        [Btn(tick(cfg.fx == n, n), callback_data=f"fx:{n}") for n in names[i:i + 3]]
        for i in range(0, len(names), 3)
    ]
    rows.append([Btn("⬅️ Back", callback_data="m:main")])
    return Kb(rows)


def voice_kb() -> Kb:
    rows = [[Btn(tick(cfg.voice == k, v[0]), callback_data=f"voice:{k}")] for k, v in VOICES.items()]
    rows.append([Btn("⬅️ Back", callback_data="m:main")])
    return Kb(rows)


def chat_kb(page: int) -> Kb:
    per = 8
    chunk = state.chats[page * per:(page + 1) * per]
    rows = [[Btn(tick(cfg.chat_id == cid, title[:30]), callback_data=f"chat:{cid}")] for cid, title in chunk]
    nav = []
    if page > 0:
        nav.append(Btn("◀️", callback_data=f"m:chat:{page - 1}"))
    if (page + 1) * per < len(state.chats):
        nav.append(Btn("▶️", callback_data=f"m:chat:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([Btn("✍️ ID/@username khud dalo", callback_data="chat_manual")])
    rows.append([Btn("⬅️ Back", callback_data="m:main")])
    return Kb(rows)


async def load_chats():
    chats = []
    async for d in app.get_dialogs(limit=200):
        c = d.chat
        if c.type in (enums.ChatType.GROUP, enums.ChatType.SUPERGROUP, enums.ChatType.CHANNEL):
            chats.append((c.id, c.title or str(c.id)))
    state.chats = chats


async def show(q, view="main", page=0):
    state.view = view
    if view == "boost":
        text, kb = "🔊 **Boost** chuno (volume multiplier):", boost_kb()
    elif view == "fx":
        text, kb = "🎚 **Effect** chuno:", fx_kb()
    elif view == "voice":
        text, kb = "🎤 **TTS voice** chuno:", voice_kb()
    elif view == "chat":
        if not state.chats or page == 0:
            await load_chats()
        text = "🎯 Jis **group** ki VC mein bajana hai wo chuno:" if state.chats else "Koi group nahi mila. ✍️ se ID do."
        kb = chat_kb(page)
    else:
        state.view = "main"
        text, kb = main_text(), main_kb()
    try:
        await q.edit_message_text(text, reply_markup=kb)
    except MessageNotModified:
        pass


def request_refresh():
    state.dirty.set()


async def panel_worker():
    """Panel updates debounce hote hain: kam API calls, FloodWait nahi."""
    while True:
        await state.dirty.wait()
        state.dirty.clear()
        if state.panel and state.view == "main":
            try:
                await bot.edit_message_text(*state.panel, main_text(), reply_markup=main_kb())
            except MessageNotModified:
                pass
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
            except Exception as e:
                log.warning("panel edit fail: %s", e)
        await asyncio.sleep(0.8)


async def new_panel():
    old = state.panel
    msg = await bot.send_message(OWNER_ID, main_text(), reply_markup=main_kb())
    state.panel, state.view = (msg.chat.id, msg.id), "main"
    cfg.panel = list(state.panel)
    cfg.save()
    if old:
        try:
            await bot.delete_messages(*old)
        except Exception:
            pass


async def restore_panel():
    """Restart ke baad purana panel hi edit karo, naya message mat bhejo."""
    if cfg.panel:
        state.panel, state.view = tuple(cfg.panel), "main"
        try:
            await bot.edit_message_text(*state.panel, main_text(), reply_markup=main_kb())
            return
        except MessageNotModified:
            return
        except Exception as e:
            log.info("purana panel nahi mila (%s), naya bhej raha hoon", e)
    await new_panel()


async def run_play(job, fresh: bool):
    """job = async function jo audio chalata hai. fresh=True -> nayi panel message (notification ke saath)."""
    if state.busy:
        state.status = "⏳ Pehla kaam chal raha hai, thoda ruko"
        return request_refresh()
    state.busy = True
    t = time.time()
    try:
        state.status = "⏳ Shuru ho raha hai..."
        request_refresh()
        await job()
        state.status = f"▶️ VC mein chal raha hai ({time.time() - t:.1f}s mein start)"
    except Exception as e:
        log.exception("play failed")
        state.status = f"❌ {friendly(e)}"
    finally:
        state.busy = False
    if fresh:
        await new_panel()
    else:
        request_refresh()


async def diagnose() -> str:
    L = ["🩺 **Diagnose**"]
    try:
        p = await asyncio.create_subprocess_exec(
            "ffmpeg", "-version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, _ = await p.communicate()
        L.append("✅ FFmpeg: " + out.decode().split("\n")[0][:45])
    except Exception as e:
        L.append(f"❌ FFmpeg: {e}")
    t = time.time()
    try:
        path = TMP / "diag.mp3"
        await asyncio.wait_for(edge_tts.Communicate("test", VOICES[cfg.voice][1]).save(str(path)), 20)
        L.append(f"✅ edge-tts ({time.time() - t:.1f}s)" if path.stat().st_size > 500 else "❌ edge-tts: empty audio")
    except Exception as e:
        L.append(f"❌ edge-tts: {str(e)[:90]}")
    t = time.time()
    try:
        await loop.run_in_executor(None, lambda: gTTS("test", lang="en").save(str(TMP / "diag2.mp3")))
        L.append(f"✅ Google TTS ({time.time() - t:.1f}s)")
    except Exception as e:
        L.append(f"❌ Google TTS: {str(e)[:90]}")
    L.append(f"👤 Userbot: {'online' if app.is_initialized else 'login nahi'}")
    L.append(f"🎯 Group: {cfg.chat_title or cfg.chat_id or 'set nahi'}")
    try:
        load = os.getloadavg()[0]
    except Exception:
        load = 0
    mem = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    L.append(f"🖥 Load: {load:.2f} | RAM peak: {mem:.0f} MB | Uptime: {int(time.time() - START) // 60} min")
    L.append(f"⏱ Last play: {state.timing}")
    L.append("\nℹ️ Render free plan ka CPU bahut kam hota hai; 'join' ya 'boost' time zyada aaye to Starter plan lo.")
    return "\n".join(L)


# ───────────────────────── Bot: commands ─────────────────────────
owner_only = filters.create(lambda _, __, m: bool(m.from_user) and m.from_user.id == OWNER_ID)
BOT_CMDS = ["start", "panel", "menu", "add", "cancel", "session", "tts", "help", "diag"]
HELP = (
    "🎛 **OP VOICE BOOSTER**\n\n"
    "• Recording **Saved Messages** mein bhejo → panel mein **Play Last** dabao (ya reply karke `/play`)\n"
    "• `/start` – panel   • `/tts text` – text bolwao\n"
    "• `/add` – login   • `/session` – session string\n"
    "• `/diag` – check (FFmpeg/TTS/CPU)   • `/cancel` – ruko"
)


@bot.on_message(filters.private & filters.command(["start", "panel", "menu"]))
async def start_cmd(_, m):
    if m.from_user.id != OWNER_ID:
        return await m.reply("🔒 Private bot.")
    await new_panel()


@bot.on_message(filters.private & owner_only & filters.command("help"))
async def help_cmd(_, m):
    await m.reply(HELP)


@bot.on_message(filters.private & owner_only & filters.command("diag"))
async def diag_cmd(_, m):
    wait = await m.reply("🩺 Check ho raha hai...")
    await wait.edit(await diagnose())


@bot.on_message(filters.private & owner_only & filters.command("tts"))
async def tts_cmd(_, m):
    if not app.is_initialized:
        return await m.reply("Pehle 🔐 Login karo (/add).")
    text = m.text.split(None, 1)[1] if len(m.command) > 1 else ""
    if not text:
        return await m.reply("Likho: `/tts aapka text`\nYa panel mein **🗣 Text → Voice** dabao.")
    await run_play(lambda: speak(text), fresh=True)


@bot.on_message(filters.private & owner_only & filters.command("session"))
async def session_cmd(_, m):
    await send_session(m)


async def send_session(m):
    if not app.is_initialized:
        return await m.reply("Pehle login karo.")
    await m.reply(
        f"🔑 `{await app.export_session_string()}`\n\n⚠️ Kisi ko mat dena. Render env `SESSION_STRING` mein "
        "daal ke ye message delete kar do (restart par auto-login hoga)."
    )


@bot.on_message(filters.private & owner_only & filters.command("add"))
async def add_cmd(_, m):
    await begin_login(m)


@bot.on_message(filters.private & owner_only & filters.command("cancel"))
async def cancel_cmd(_, m):
    login.clear()
    state.awaiting_chat = state.awaiting_tts = False
    await m.reply("❌ Cancel.")


async def begin_login(m):
    if app.is_initialized:
        return await m.reply("✅ Already login hai.")
    login.clear()
    login["step"] = "phone"
    await m.reply("📱 Phone number bhejo country code ke saath\nJaise: `+919876543210`\n\n/cancel se ruko.")


# ───────────────────────── Bot: text router (login / chat id / TTS) ─────────────────────────
@bot.on_message(filters.private & owner_only & filters.text & ~filters.command(BOT_CMDS))
async def text_router(_, m):
    t = m.text.strip()
    if login.get("step"):
        return await login_step(m, t)
    if state.awaiting_chat:
        return await set_chat_manual(m, t)
    if state.awaiting_tts or state.tts_mode:
        if not app.is_initialized:
            return await m.reply("Pehle 🔐 Login karo.")
        state.awaiting_tts = False
        return await run_play(lambda: speak(t), fresh=True)
    await m.reply("ℹ️ Text bolwane ke liye panel mein **🗣 Text → Voice** dabao (ya `/tts text`). /help dekho.")


async def set_chat_manual(m, raw_id: str):
    try:
        target = int(raw_id)
    except ValueError:
        target = raw_id.lstrip("@")
    try:
        try:
            chat = await app.get_chat(target)
        except PeerIdInvalid:
            async for _ in app.get_dialogs():
                pass
            chat = await app.get_chat(target)
    except Exception as e:
        return await m.reply(f"❌ Chat nahi mili: `{e}`\nDobara bhejo ya /cancel.")
    cfg.chat_id, cfg.chat_title = chat.id, chat.title or str(chat.id)
    cfg.save()
    state.awaiting_chat = False
    state.status = f"🎯 Group set: {cfg.chat_title}"
    await new_panel()


# ───────────────────────── Bot: /add login flow ─────────────────────────
async def login_step(m, text):
    step_ = login["step"]
    try:
        if step_ == "phone":
            if not app.is_connected:
                await app.connect()
            sent = await app.send_code(text)
            login.update(phone=text, hash=sent.phone_code_hash, step="code")
            await m.reply("📩 Telegram par OTP aaya hoga.\nOTP **spaces ke saath** bhejo, jaise `1 2 3 4 5` (seedha bhejne par Telegram block kar deta hai).")
        elif step_ == "code":
            try:
                await app.sign_in(login["phone"], login["hash"], re.sub(r"\D", "", text))
            except SessionPasswordNeeded:
                login["step"] = "pw"
                return await m.reply("🔐 2-step password bhejo.")
            await finish_login(m)
        elif step_ == "pw":
            await app.check_password(text)
            try:
                await m.delete()
            except Exception:
                pass
            await finish_login(m)
    except PhoneNumberInvalid:
        await m.reply("❌ Number galat hai. `+91...` format mein dobara bhejo.")
    except PhoneCodeInvalid:
        await m.reply("❌ OTP galat hai, dobara bhejo (spaces ke saath).")
    except PasswordHashInvalid:
        await m.reply("❌ Password galat hai, dobara bhejo.")
    except PhoneCodeExpired:
        login.clear()
        await m.reply("⌛ OTP expire. /add se dobara try karo.")
    except FloodWait as e:
        await m.reply(f"⏳ Telegram limit: {e.value}s baad try karo.")
    except Exception as e:
        login.clear()
        await m.reply(f"❌ Error: `{e}`\n/add se dobara try karo.")


async def finish_login(m):
    login.clear()
    SESSION_FILE.write_text(await app.export_session_string())
    app.me = await app.get_me()
    await app.invoke(raw.functions.updates.GetState())
    await app.initialize()
    await call.start()
    await go_online(fresh=True)
    await m.reply("✅ **Login ho gaya!** Restart ke baad auto-login chahiye to panel ka 🔑 Session string dabao "
                  "aur use Render env `SESSION_STRING` mein daal do.")


async def go_online(fresh: bool):
    await load_cfg()
    state.status = "✅ Userbot online"
    log.info("Userbot ready as %s", app.me.first_name)
    if fresh:
        await new_panel()
    else:
        await restore_panel()


# ───────────────────────── Bot: buttons ─────────────────────────
@bot.on_callback_query()
async def on_cb(_, q):
    if q.from_user.id != OWNER_ID:
        return await q.answer("🔒 Private bot", show_alert=True)
    try:
        await handle_cb(q)
    except FloodWait as e:
        await safe_answer(q, f"Slow down: {e.value}s ruko")
    except Exception as e:
        log.exception("callback error")
        await safe_answer(q, "❌ " + friendly(e), alert=True)


async def safe_answer(q, text="", alert=False):
    try:
        await q.answer(text, show_alert=alert)
    except Exception:
        pass


async def handle_cb(q):
    d, ready = q.data, app.is_initialized
    state.panel = (q.message.chat.id, q.message.id)

    if d.startswith("m:"):
        parts = d.split(":")
        await q.answer()
        return await show(q, parts[1], int(parts[2]) if len(parts) > 2 else 0)
    if d == "login":
        await q.answer()
        return await begin_login(q.message)
    if d == "session":
        await q.answer()
        return await send_session(q.message)
    if d == "diag":
        await q.answer("🩺 Check ho raha hai...")
        return await q.message.reply(await diagnose())

    # settings (userbot ke bina bhi chalti hain)
    if d.startswith("boost:"):
        cfg.boost = int(d.split(":")[1]); cfg.save()
        await q.answer(f"Boost {cfg.boost}x")
        return await show(q, "boost")
    if d.startswith("fx:"):
        cfg.fx = d.split(":")[1]; cfg.save()
        await q.answer(f"Effect: {cfg.fx}")
        return await show(q, "fx")
    if d.startswith("voice:"):
        cfg.voice = d.split(":")[1]; cfg.save()
        await q.answer(VOICES[cfg.voice][0])
        return await show(q, "voice")
    if d == "hd":
        cfg.hd = not cfg.hd; cfg.save()
        await q.answer("💎 HD (stereo, zyada CPU)" if cfg.hd else "⚡ Fast (mono, kam CPU)")
        return await show(q, "main")
    if d == "loop":
        state.loop_on = not state.loop_on
        await q.answer("🔂 Loop ON" if state.loop_on else "Loop OFF")
        return await show(q, "main")
    if d == "tts":
        state.tts_mode = not state.tts_mode
        await q.answer("TTS ON: ab jo text bhejoge wo VC mein bolega" if state.tts_mode else "TTS OFF", show_alert=state.tts_mode)
        return await show(q, "main")

    # yahan se niche userbot chahiye
    if not ready:
        return await q.answer("Pehle 🔐 Login karo", show_alert=True)

    if d == "tts_once":
        state.awaiting_tts = True
        await q.answer()
        return await q.message.reply("🗣 Jo text VC mein bolwana hai wo ab bhejo.\n(Hindi voice ke liye Devanagari text best chalta hai.)")
    if d.startswith("chat:"):
        cid = int(d.split(":")[1])
        cfg.chat_id = cid
        cfg.chat_title = next((t for c, t in state.chats if c == cid), str(cid))
        cfg.save()
        state.status = f"🎯 Group set: {cfg.chat_title}"
        await q.answer("Group save ho gaya ✅")
        return await show(q, "main")
    if d == "chat_manual":
        state.awaiting_chat = True
        await q.answer()
        return await q.message.reply("✍️ Group ki chat id (`-100...`) ya @username bhejo. /cancel se ruko.")
    if d == "play_last":
        await q.answer("⏳ Recording dhundh raha hoon...")
        return await run_play(play_last_saved, fresh=False)
    if d == "replay":
        if not state.last_src:
            return await q.answer("Pehle kuch play karo", show_alert=True)
        await q.answer("🔁 Replay")
        return await run_play(lambda: play_source(state.last_src, state.now), fresh=False)
    if d in ("pause", "resume", "stop"):
        if not cfg.chat_id:
            return await q.answer("Pehle group set karo", show_alert=True)
        try:
            if d == "pause":
                await call.pause(cfg.chat_id)
            elif d == "resume":
                await call.resume(cfg.chat_id)
            else:
                await call.leave_call(cfg.chat_id)
                state.now = "—"
            state.status = {"pause": "⏸ Paused", "resume": "▶️ Resumed", "stop": "⏹ Stopped"}[d]
            await q.answer(state.status)
        except Exception as e:
            state.status = f"❌ {friendly(e)}"
            await q.answer(state.status, show_alert=True)
        return await show(q, "main")


# ───────────────────────── Userbot: Saved Messages (sirf recording) ─────────────────────────
saved = filters.create(lambda _, c, m: bool(m.chat) and m.chat.id == c.me.id)


@app.on_message(saved & filters.command("play", PREFIX))
async def play_cmd(_, m):
    """/play  |  /play 30  |  /play 30 ultrabass   (recording par reply karke)"""
    src = m if is_audio(m) else m.reply_to_message
    if not is_audio(src):
        return await m.reply("🎙 Recording par **reply** karke `/play` likho.\nExtra: `/play 30` ya `/play 30 ultrabass`")
    boost, fx = None, None
    for a in m.command[1:]:
        a = a.lower().rstrip("x")
        if a.isdigit() and 1 <= int(a) <= 200:
            boost = int(a)
        elif a in FX:
            fx = a
    status = await m.reply("⏳ Recording mil gayi, kaam shuru...")

    async def notify(t):
        try:
            await status.edit_text(t)
        except MessageNotModified:
            pass

    async def job():
        await notify("⬇️ Recording download ho rahi hai...")
        path = await download(src)
        await play_source(path, "Recording", boost, fx, notify)

    await run_play(job, fresh=False)
    ok = state.status.startswith("▶️")
    try:
        await status.edit_text(
            f"✅ **VC mein chal raha hai!**\n{state.last_info}\n🎯 {cfg.chat_title or cfg.chat_id}"
            if ok else f"{state.status}"
        )
    except Exception:
        pass


@call.on_update(call_filters.stream_end())
async def on_end(_, update):
    if update.chat_id != cfg.chat_id:
        return
    if state.loop_on and state.last_out and Path(state.last_out).exists():
        try:
            await call.play(
                update.chat_id,
                MediaStream(state.last_out, audio_parameters=state.last_params, video_flags=MediaStream.Flags.IGNORE),
            )
            return
        except Exception as e:
            log.warning("loop replay fail: %s", e)
    try:
        await call.leave_call(update.chat_id)
    except Exception:
        pass
    state.now, state.status = "—", "✅ Recording khatam"
    request_refresh()


# ───────────────────────── Run ─────────────────────────
async def notify_owner(text: str):
    try:
        await bot.send_message(OWNER_ID, text)
    except Exception as e:
        log.warning("owner ko msg nahi gaya (bot par /start karo, OWNER_ID check karo): %s", e)


async def boot_bot():
    for attempt in range(1, 6):
        try:
            await bot.start()
            return
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            log.error("bot start fail (%s): %s", attempt, e)
            await asyncio.sleep(5 * attempt)
    raise SystemExit("Helper bot start nahi hua: BOT_TOKEN/API_ID/API_HASH check karo.")


async def boot_userbot():
    for attempt in range(1, 4):
        try:
            await app.start()
            await call.start()
            await go_online(fresh=False)
            return
        except (AuthKeyDuplicated, AuthKeyUnregistered) as e:
            log.error("Session invalid: %s", e)
            SESSION_FILE.unlink(missing_ok=True)
            return await notify_owner(
                "⚠️ Session invalid ho gaya (same session do jagah chal raha tha ya logout hua).\n"
                "Render env se `SESSION_STRING` hata ke redeploy karo, phir /add se login karo."
            )
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except Exception as e:
            log.error("userbot start fail (%s): %s", attempt, e)
            await asyncio.sleep(5 * attempt)
    await notify_owner("⚠️ Userbot start nahi ho paya. Render logs check karo.")


async def main():
    await start_web()  # Render health check jaldi pass ho
    loop.create_task(self_ping())
    loop.create_task(panel_worker())
    if SESSION_STRING and STARTUP_DELAY:
        log.info("Overlap-safe startup: %ss wait (purana instance band hone do)", STARTUP_DELAY)
        await asyncio.sleep(STARTUP_DELAY)
    await boot_bot()
    if SESSION_STRING:
        await boot_userbot()
    else:
        log.info("Session nahi mila: helper bot mein /start bhejo, phir 🔐 Login")
    await idle()
    log.info("Shutting down...")
    try:
        if app.is_connected:
            await app.stop()
        await bot.stop()
    except Exception:
        pass


if __name__ == "__main__":
    loop.run_until_complete(main())
