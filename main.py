"""
OP VOICE BOOSTER  (Telegram userbot + control bot)
--------------------------------------------------
* Recording  -> sirf "Saved Messages" mein bhejo (ya reply karke /play)
* Baaki sab  -> helper bot mein buttons se: group chuno, boost, effects, TTS, pause/stop
* Group mein koi message nahi jata, sirf VC mein audio bajti hai
"""
import asyncio
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path

from aiohttp import ClientSession, web
from pyrogram import Client, enums, filters, idle, raw
from pyrogram.errors import (
    MessageNotModified,
    PeerIdInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    SessionPasswordNeeded,
)
from pyrogram.types import InlineKeyboardButton as Btn
from pyrogram.types import InlineKeyboardMarkup as Kb
from pytgcalls import PyTgCalls
from pytgcalls import filters as call_filters
from pytgcalls.types import AudioQuality, MediaStream
import edge_tts
from gtts import gTTS

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("vcbooster")

loop = asyncio.new_event_loop()  # Pyrogram isi loop par handlers chalata hai
asyncio.set_event_loop(loop)

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])  # aapki Telegram numeric id (@userinfobot)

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
    "megaphone": ["highpass=f=500", "lowpass=f=3000", "acompressor=threshold=0.05:ratio=12"],
}
BOOSTS = [2, 5, 10, 20, 30, 50]
VOICES = {
    "hi_m": ("🇮🇳 Hindi Male", "hi-IN-MadhurNeural"),
    "hi_f": ("🇮🇳 Hindi Female", "hi-IN-SwaraNeural"),
    "en_m": ("🇺🇸 English Male", "en-US-GuyNeural"),
    "en_f": ("🇺🇸 English Female", "en-US-JennyNeural"),
    "en_in": ("🇮🇳 English (India) Male", "en-IN-PrabhatNeural"),
}


# ───────────────────────── Config / State ─────────────────────────
class Config:
    def __init__(self):
        env_chat = os.getenv("CHAT_ID", "").strip()
        self.chat_id = int(env_chat) if env_chat.lstrip("-").isdigit() else None
        self.chat_title = None
        self.boost = 10
        self.fx = "bass"
        self.voice = "hi_m"

    def save(self):
        asyncio.get_running_loop().create_task(persist_cfg())


cfg = Config()


class State:
    allowed = set()
    awaiting_chat = False
    tts_mode = False
    awaiting_tts = False
    last_src = None
    last_out = None
    now = "—"
    status = "Ready"
    panel = None  # (chat_id, message_id)
    cfg_msg_id = None
    chats = []
    lock = asyncio.Lock()


state = State()
login = {}

app = Client("userbot", api_id=API_ID, api_hash=API_HASH, session_string=SESSION_STRING, in_memory=True)
bot = Client("helperbot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, in_memory=True)
call = PyTgCalls(app)


# ───────────────────────── Settings persistence ─────────────────────────
async def persist_cfg():
    if not app.is_initialized:
        return
    text = f"{CFG_TAG} " + json.dumps(cfg.__dict__)
    try:
        if state.cfg_msg_id:
            await app.edit_message_text("me", state.cfg_msg_id, text)
        else:
            state.cfg_msg_id = (await app.send_message("me", text)).id
    except MessageNotModified:
        pass
    except Exception as e:
        log.warning("cfg save failed: %s", e)


async def load_cfg():
    async for msg in app.search_messages("me", CFG_TAG, limit=5):
        if msg.text and msg.text.startswith(CFG_TAG):
            try:
                cfg.__dict__.update(json.loads(msg.text[len(CFG_TAG):]))
                state.cfg_msg_id = msg.id
            except Exception:
                pass
            break
    if cfg.voice not in VOICES:
        cfg.voice = "hi_m"
    if cfg.fx not in FX:
        cfg.fx = "bass"


# ───────────────────────── Web server + self ping (Render) ─────────────────────────
async def start_web():
    async def ping(_):
        return web.json_response({"status": "alive", "uptime_sec": int(time.time() - START)})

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
    return cfg.fx == "8d"  # baaki sab mono = kam CPU, tez start


async def process_audio(src: str, dst: str):
    """Gain -> compressor -> limiter = bahut loud par clip nahi."""
    chain = FX.get(cfg.fx, []) + [
        f"volume={cfg.boost}",
        "acompressor=threshold=0.1:ratio=20:attack=3:release=40:makeup=2",
        "alimiter=limit=0.98:level=0",
    ]
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn", "-sn", "-map_metadata", "-1",
        "-af", ",".join(chain), "-ar", "48000", "-ac", "2" if stereo() else "1", dst,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError("Audio process fail: " + err.decode()[-200:])


async def step(text: str):
    state.status = text
    await refresh_panel()


def cleanup(keep):
    now = time.time()
    for f in TMP.iterdir():
        try:
            if str(f) not in keep and now - f.stat().st_mtime > 180:
                f.unlink()
        except Exception:
            pass


async def play_source(src: str, label: str):
    if not cfg.chat_id:
        raise RuntimeError("Pehle 🎯 Set Group se group chuno.")
    async with state.lock:
        out = str(TMP / f"out_{uuid.uuid4().hex}.wav")
        t0 = time.time()
        await step("🎛 Boost + effect lag raha hai...")
        await process_audio(src, out)
        t1 = time.time()
        await step("📡 VC join ho raha hai...")
        quality = AudioQuality.STUDIO if stereo() else AudioQuality.HIGH
        await call.play(
            cfg.chat_id,
            MediaStream(out, audio_parameters=quality, video_flags=MediaStream.Flags.IGNORE),
        )
        log.info("process %.1fs | join %.1fs", t1 - t0, time.time() - t1)
        if state.last_out and state.last_out != out:
            Path(state.last_out).unlink(missing_ok=True)
        state.last_src, state.last_out, state.now = src, out, label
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
        log.warning("edge-tts fail (%s), gTTS try kar raha hoon", e)
    lang = "hi" if cfg.voice.startswith("hi") else "en"
    tld = "co.in" if cfg.voice == "en_in" else "com"
    await loop.run_in_executor(None, lambda: gTTS(text, lang=lang, tld=tld).save(path))
    return path


async def speak(text: str):
    await step("🗣 Voice ban rahi hai...")
    path = await tts_file(text)
    await play_source(path, f"TTS: {text[:25]}")


def is_audio(m) -> bool:
    return bool(m and (m.voice or m.audio or m.video_note or m.video))


async def download(msg) -> str:
    return await app.download_media(msg, file_name=str(TMP / f"in_{uuid.uuid4().hex}"))


async def play_last_saved():
    async for msg in app.get_chat_history("me", limit=60):
        if is_audio(msg):
            await step("⬇️ Recording download ho rahi hai...")
            return await play_source(await download(msg), "Recording")
    raise RuntimeError("Saved Messages mein recording nahi mili. Pehle wahan recording bhejo.")


def friendly(e: Exception) -> str:
    n, t = type(e).__name__, str(e)
    if "NoActiveGroupCall" in n or "GroupCall" in n:
        return "Group mein VC start nahi hai. Pehle VC chalu karo."
    if "ChatAdminRequired" in n or "UserNotParticipant" in n:
        return "Account us group ka member hona chahiye."
    return (t or n)[:180]


# ───────────────────────── Panel UI ─────────────────────────
def main_text() -> str:
    on = app.is_initialized
    return (
        "🎛 **OP VOICE BOOSTER**\n\n"
        f"👤 Userbot: {'✅ Online' if on else '❌ Login nahi hai'}\n"
        f"🎯 Group: **{cfg.chat_title or cfg.chat_id or 'set nahi'}**\n"
        f"🔊 Boost: **{cfg.boost}x**   🎚 Effect: **{cfg.fx}**\n"
        f"🎤 Voice: **{VOICES[cfg.voice][0]}**   🗣 TTS: **{'ON ✅' if state.tts_mode else 'OFF'}**\n"
        f"▶️ Now: {state.now}\n"
        f"📌 Status: {state.status}\n\n"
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
        [Btn("🔁 Replay (nayi setting ke saath)", callback_data="replay")],
        [Btn(f"🔊 Boost {cfg.boost}x", callback_data="m:boost"), Btn(f"🎚 {cfg.fx}", callback_data="m:fx")],
        [
            Btn("🗣 Text → Voice", callback_data="tts_once"),
            Btn(f"TTS Mode {'ON ✅' if state.tts_mode else 'OFF'}", callback_data="tts"),
        ],
        [Btn(f"🎤 Voice: {VOICES[cfg.voice][0]}", callback_data="m:voice")],
        [Btn("🎯 Set Group", callback_data="m:chat:0"), Btn("🔄 Refresh", callback_data="m:main")],
        [Btn("🔑 Session string", callback_data="session") if app.is_initialized else Btn("🔐 Login", callback_data="login")],
    ]
    return Kb(rows)


def tick(ok, t):
    return ("✅ " if ok else "") + t


def boost_kb() -> Kb:
    row = [Btn(tick(cfg.boost == b, f"{b}x"), callback_data=f"boost:{b}") for b in BOOSTS]
    return Kb([row[:3], row[3:], [Btn("⬅️ Back", callback_data="m:main")]])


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
    rows = [
        [Btn(tick(cfg.chat_id == cid, title[:30]), callback_data=f"chat:{cid}")] for cid, title in chunk
    ]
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
        text, kb = main_text(), main_kb()
    try:
        await q.edit_message_text(text, reply_markup=kb)
    except MessageNotModified:
        pass


async def refresh_panel():
    if not state.panel:
        return await new_panel()
    try:
        await bot.edit_message_text(*state.panel, main_text(), reply_markup=main_kb())
    except MessageNotModified:
        pass
    except Exception:
        await new_panel()


async def new_panel():
    old = state.panel
    msg = await bot.send_message(OWNER_ID, main_text(), reply_markup=main_kb())
    state.panel = (msg.chat.id, msg.id)
    if old:
        try:
            await bot.delete_messages(*old)
        except Exception:
            pass


async def run_play(job, fresh: bool):
    """job = async function jo audio chalata hai. fresh=True -> nayi panel message (notification ke saath)."""
    state.status = "⏳ Processing..."
    await refresh_panel()
    try:
        await job()
        state.status = "▶️ VC mein chal raha hai"
    except Exception as e:
        log.exception("play failed")
        state.status = f"❌ {friendly(e)}"
    if fresh:
        await new_panel()
    else:
        await refresh_panel()


# ───────────────────────── Bot: commands ─────────────────────────
owner_only = filters.create(lambda _, __, m: bool(m.from_user) and m.from_user.id == OWNER_ID)
BOT_CMDS = ["start", "panel", "menu", "add", "cancel", "session", "tts"]


@bot.on_message(filters.private & filters.command(["start", "panel", "menu"]))
async def start_cmd(_, m):
    if m.from_user.id != OWNER_ID:
        return await m.reply("🔒 Private bot.")
    state.panel = None
    await new_panel()


@bot.on_message(filters.private & owner_only & filters.command("tts"))
async def tts_cmd(_, m):
    if not app.is_initialized:
        return await m.reply("Pehle 🔐 Login karo (/add).")
    text = m.text.split(None, 1)[1] if len(m.command) > 1 else ""
    if not text:
        return await m.reply("Likho: `/tts aapka text`\nYa panel mein **TTS** ON karo, phir seedha text bhejo.")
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
    state.awaiting_chat = False
    state.awaiting_tts = False
    await m.reply("❌ Cancel.")


async def begin_login(m):
    if app.is_initialized:
        return await m.reply("✅ Already login hai.")
    login.clear()
    login["step"] = "phone"
    await m.reply("📱 Phone number bhejo country code ke saath\nJaise: `+919876543210`\n\n/cancel se ruko.")


# ───────────────────────── Bot: text router (login / chat id / TTS mode) ─────────────────────────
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
    await m.reply("ℹ️ Text bolwane ke liye panel mein **🗣 Text → Voice** dabao (ya `/tts text` likho).")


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
    step = login["step"]
    try:
        if step == "phone":
            if not app.is_connected:
                await app.connect()
            sent = await app.send_code(text)
            login.update(phone=text, hash=sent.phone_code_hash, step="code")
            await m.reply("📩 Telegram par OTP aaya hoga.\nOTP **spaces ke saath** bhejo, jaise `1 2 3 4 5` (seedha bhejne par Telegram block kar deta hai).")
        elif step == "code":
            try:
                await app.sign_in(login["phone"], login["hash"], re.sub(r"\D", "", text))
            except SessionPasswordNeeded:
                login["step"] = "pw"
                return await m.reply("🔐 2-step password bhejo.")
            await finish_login(m)
        elif step == "pw":
            await app.check_password(text)
            try:
                await m.delete()
            except Exception:
                pass
            await finish_login(m)
    except PhoneCodeInvalid:
        await m.reply("❌ OTP galat hai, dobara bhejo (spaces ke saath).")
    except PhoneCodeExpired:
        login.clear()
        await m.reply("⌛ OTP expire. /add se dobara try karo.")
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
    await go_online()
    await m.reply("✅ **Login ho gaya!** Restart ke baad auto-login chahiye to panel ka 🔑 Session string dabao "
                  "aur use Render env `SESSION_STRING` mein daal do.")


async def go_online():
    state.allowed = {OWNER_ID, app.me.id}
    await load_cfg()
    state.status = "✅ Userbot online"
    log.info("Userbot ready as %s", app.me.first_name)
    await new_panel()


# ───────────────────────── Bot: buttons ─────────────────────────
@bot.on_callback_query()
async def on_cb(_, q):
    if q.from_user.id != OWNER_ID:
        return await q.answer("🔒 Private bot", show_alert=True)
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
    if d == "tts":
        state.tts_mode = not state.tts_mode
        await q.answer("TTS ON: ab jo text bhejoge wo VC mein bolega" if state.tts_mode else "TTS OFF", show_alert=state.tts_mode)
        return await show(q, "main")

    if d == "tts_once":
        if not ready:
            return await q.answer("Pehle 🔐 Login karo", show_alert=True)
        state.awaiting_tts = True
        await q.answer()
        return await q.message.reply("🗣 Jo text VC mein bolwana hai wo ab bhejo.\n(Hindi voice ke liye Hindi/Devanagari text best chalta hai.)")

    # yahan se niche userbot chahiye
    if not ready:
        return await q.answer("Pehle 🔐 Login karo", show_alert=True)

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
    src = m if is_audio(m) else m.reply_to_message
    if not is_audio(src):
        state.status = "🎙 Recording par reply karke /play likho"
        return await new_panel()
    await run_play(lambda: _play_msg(src), fresh=True)


async def _play_msg(src):
    await step("⬇️ Recording download ho rahi hai...")
    await play_source(await download(src), "Recording")


@call.on_update(call_filters.stream_end)
async def on_end(_, update):
    try:
        await call.leave_call(update.chat_id)
    except Exception:
        pass
    state.now, state.status = "—", "✅ Recording khatam"
    await refresh_panel()


# ───────────────────────── Run ─────────────────────────
async def main():
    await start_web()  # Render ko port jaldi chahiye
    loop.create_task(self_ping())
    await bot.start()
    if SESSION_STRING:
        try:
            await app.start()
            await call.start()
            await go_online()
        except Exception as e:
            log.error("Session fail: %s", e)
            SESSION_FILE.unlink(missing_ok=True)
            await bot.send_message(OWNER_ID, f"⚠️ Session expire/invalid: `{e}`\nEnv se SESSION_STRING hata ke redeploy karo, phir /add.")
    else:
        log.info("Session nahi mila, helper bot mein /start bhejo")
        try:
            await new_panel()
        except Exception as e:
            log.warning("Owner ko msg nahi gaya (bot par pehle /start karo, OWNER_ID check karo): %s", e)
    await idle()
    if app.is_connected:
        await app.stop()
    await bot.stop()


if __name__ == "__main__":
    loop.run_until_complete(main())
