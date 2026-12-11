"""
OP VC Booster Userbot
---------------------
* Login: helper bot mein /add bhejo -> phone -> OTP -> (2FA). Bas.
* Saare commands sirf "Saved Messages" mein kaam karte hain
* Group mein koi message nahi jata, sirf VC mein audio bajti hai
* Audio 10x boost + effects (FFmpeg) + Text-to-Speech (edge-tts)
* Buttons ke liye ek helper bot (BotFather token) use hota hai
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
from pyrogram import Client, filters, idle, raw
from pyrogram.errors import (
    MessageNotModified,
    PeerIdInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    SessionPasswordNeeded,
)
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
)
from pytgcalls import PyTgCalls
from pytgcalls import filters as call_filters
from pytgcalls.types import AudioQuality, MediaStream
import edge_tts

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("vcbooster")

loop = asyncio.new_event_loop()  # Pyrogram isi loop par handlers chalata hai
asyncio.set_event_loop(loop)

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])  # aapki Telegram numeric id (@userinfobot se milegi)
SESSION_FILE = Path(__file__).parent / "session.txt"
SESSION_STRING = os.getenv("SESSION_STRING") or (
    SESSION_FILE.read_text().strip() if SESSION_FILE.exists() else None
)

BASE = Path(__file__).parent
TMP = BASE / "tmp"
TMP.mkdir(exist_ok=True)
CFG_TAG = "#vcboost_cfg"  # settings Saved Messages mein save hoti hain (Render restart par bhi bachti hain)
START = time.time()
PREFIX = ["/", "."]

# ───────────────────────── Effects ─────────────────────────
FX = {
    "none": [],
    "bass": ["bass=g=18:f=90:w=0.6"],
    "ultrabass": ["bass=g=30:f=60:w=0.7", "equalizer=f=60:t=q:w=1:g=12"],
    "echo": ["aecho=0.8:0.88:60|1000:0.4|0.3"],
    "reverb": ["aecho=0.8:0.9:40|70|110:0.4|0.3|0.2"],
    "nightcore": ["asetrate=44100*1.25", "aresample=44100"],
    "deep": ["asetrate=44100*0.8", "aresample=44100", "atempo=1.25"],
    "chipmunk": ["asetrate=44100*1.45", "aresample=44100"],
    "8d": ["apulsator=hz=0.2"],
    "robot": ["tremolo=f=30:d=0.9", "aecho=0.8:0.88:6:0.4"],
}
BOOSTS = [2, 5, 10, 20]
VOICES = {"male": "hi-IN-MadhurNeural", "female": "hi-IN-SwaraNeural"}


# ───────────────────────── Config / State ─────────────────────────
class Config:
    def __init__(self):
        env_chat = os.getenv("CHAT_ID", "").strip()
        self.chat_id = int(env_chat) if env_chat.lstrip("-").isdigit() else None
        self.boost = 10
        self.fx = "bass"
        self.voice = "male"

    def save(self):
        asyncio.get_running_loop().create_task(persist_cfg())


cfg = Config()


class State:
    allowed = set()
    awaiting_chat = False
    last_src = None
    last_out = None
    now = "—"
    cfg_msg_id = None


state = State()

app = Client("userbot", api_id=API_ID, api_hash=API_HASH, session_string=SESSION_STRING, in_memory=True)
bot = Client("helperbot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, in_memory=True)
call = PyTgCalls(app)
BOT_USERNAME = ""


# ───────────────────────── Persistent settings (Saved Messages) ─────────────────────────
async def persist_cfg():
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
                log.info("Settings loaded from Saved Messages")
            except Exception:
                pass
            return


# ───────────────────────── Web server + Ping system (Render) ─────────────────────────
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
            await asyncio.sleep(240)  # Render 15 min idle par sula deta hai
            try:
                async with sess.get(url, timeout=20) as r:
                    log.info("self-ping %s -> %s", url, r.status)
            except Exception as e:
                log.warning("self-ping failed: %s", e)


# ───────────────────────── Audio processing ─────────────────────────
async def process_audio(src: str, dst: str):
    chain = ["aresample=44100"] + FX.get(cfg.fx, [])
    chain += [
        "acompressor=threshold=0.089:ratio=9:attack=5:release=50",
        f"volume={cfg.boost}",
        "alimiter=limit=0.95:level=0",
    ]
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-i", src, "-vn", "-af", ",".join(chain),
        "-ar", "48000", "-ac", "2", dst,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError("FFmpeg error: " + err.decode()[-300:])


async def make_tts(text: str) -> str:
    path = str(TMP / f"tts_{uuid.uuid4().hex}.mp3")
    await edge_tts.Communicate(text, VOICES[cfg.voice]).save(path)
    return path


async def play_source(src: str, label: str):
    if not cfg.chat_id:
        raise RuntimeError("Pehle .rec likho aur gc ki chat id do.")
    out = str(TMP / f"out_{uuid.uuid4().hex}.wav")
    await process_audio(src, out)
    await call.play(
        cfg.chat_id,
        MediaStream(out, audio_parameters=AudioQuality.STUDIO, video_flags=MediaStream.Flags.IGNORE),
    )
    if state.last_out and state.last_out != out:
        Path(state.last_out).unlink(missing_ok=True)
    state.last_src, state.last_out, state.now = src, out, label


async def resolve_chat(target):
    try:
        return await app.get_chat(target)
    except PeerIdInvalid:
        async for _ in app.get_dialogs():
            pass
        return await app.get_chat(target)


# ───────────────────────── Panel (buttons) ─────────────────────────
def panel_text() -> str:
    return (
        "🎛 **OP VC BOOSTER**\n\n"
        f"🎯 Target chat: `{cfg.chat_id or 'set nahi (.rec likho)'}`\n"
        f"🔊 Boost: **{cfg.boost}x**\n"
        f"🎚 Effect: **{cfg.fx}**\n"
        f"🗣 TTS voice: **{cfg.voice}**\n"
        f"▶️ Now: {state.now}"
    )


def panel_kb() -> InlineKeyboardMarkup:
    mark = lambda ok, t: ("✅ " if ok else "") + t
    rows = [
        [
            InlineKeyboardButton("⏸ Pause", callback_data="pause"),
            InlineKeyboardButton("▶️ Resume", callback_data="resume"),
            InlineKeyboardButton("⏹ Stop", callback_data="stop"),
            InlineKeyboardButton("🔁 Replay", callback_data="replay"),
        ],
        [InlineKeyboardButton(mark(cfg.boost == b, f"{b}x"), callback_data=f"boost:{b}") for b in BOOSTS],
    ]
    names = list(FX)
    for i in range(0, len(names), 3):
        rows.append(
            [InlineKeyboardButton(mark(cfg.fx == n, n), callback_data=f"fx:{n}") for n in names[i:i + 3]]
        )
    rows.append(
        [
            InlineKeyboardButton(mark(cfg.voice == "male", "👨 Male"), callback_data="voice:male"),
            InlineKeyboardButton(mark(cfg.voice == "female", "👩 Female"), callback_data="voice:female"),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def send_panel():
    res = await app.get_inline_bot_results(BOT_USERNAME, "panel")
    await app.send_inline_bot_result("me", res.query_id, res.results[0].id)


@bot.on_inline_query()
async def inline_panel(_, q):
    if q.from_user.id not in state.allowed:
        return await q.answer([], cache_time=0)
    await q.answer(
        [
            InlineQueryResultArticle(
                title="Booster Panel",
                input_message_content=InputTextMessageContent(panel_text()),
                reply_markup=panel_kb(),
            )
        ],
        cache_time=0,
    )


@bot.on_callback_query()
async def panel_buttons(_, q):
    if q.from_user.id not in state.allowed:
        return await q.answer("Ye panel aapka nahi hai.", show_alert=True)
    d, toast = q.data, "Done ✅"
    try:
        if d == "pause":
            await call.pause(cfg.chat_id)
        elif d == "resume":
            await call.resume(cfg.chat_id)
        elif d == "stop":
            await call.leave_call(cfg.chat_id)
            state.now = "—"
        elif d == "replay":
            if not state.last_src:
                toast = "Pehle kuch play karo."
            else:
                await play_source(state.last_src, state.now)
                toast = "Nayi settings ke saath replay 🔁"
        elif d.startswith("boost:"):
            cfg.boost = int(d.split(":")[1]); cfg.save()
        elif d.startswith("fx:"):
            cfg.fx = d.split(":")[1]; cfg.save()
        elif d.startswith("voice:"):
            cfg.voice = d.split(":")[1]; cfg.save()
    except Exception as e:
        toast = f"Error: {str(e)[:150]}"
    await q.answer(toast, show_alert=len(toast) > 40)
    try:
        await q.edit_message_text(panel_text(), reply_markup=panel_kb())
    except MessageNotModified:
        pass


# ───────────────────────── Userbot commands (Saved Messages only) ─────────────────────────
saved = filters.create(lambda _, c, m: bool(m.chat) and m.chat.id == c.me.id)
CMDS = ["rec", "play", "tts", "fx", "boost", "panel", "help", "stop"]


def media_of(m):
    for x in (m, m.reply_to_message):
        if x and (x.voice or x.audio or x.video_note or x.video or x.document):
            return x
    return None


@app.on_message(saved & filters.command(["help", "start"], PREFIX))
async def help_cmd(_, m):
    await m.reply(
        "🎛 **OP VC BOOSTER – Commands**\n\n"
        "`.rec` – gc ki chat id set karo\n"
        "`/play` – recording par reply karo, VC mein bajegi (boost + effect)\n"
        "`/tts text` – text ko voice bana ke VC mein bajao\n"
        "`/boost 10` – volume multiplier\n"
        "`/fx bass` – effect (" + ", ".join(FX) + ")\n"
        "`/stop` – VC se nikalo\n"
        "`/panel` – buttons wala control panel"
    )


@app.on_message(saved & filters.command("rec", PREFIX))
async def rec_cmd(_, m):
    if len(m.command) > 1:
        return await save_chat(m, m.command[1])
    state.awaiting_chat = True
    await m.reply("📍 Jis gc mein recording bajani hai uski **chat id** (ya @username) bhejo.")


async def save_chat(m, raw: str):
    try:
        target = int(raw)
    except ValueError:
        target = raw.lstrip("@")
    try:
        chat = await resolve_chat(target)
    except Exception as e:
        return await m.reply(f"❌ Chat nahi mili: `{e}`\nSahi id bhejo (jaise `-100123456789`).")
    cfg.chat_id = chat.id
    cfg.save()
    state.awaiting_chat = False
    await m.reply(f"✅ Saved: **{chat.title or chat.first_name}** (`{chat.id}`)\nAb kisi bhi recording par `/play` likho.")


@app.on_message(saved & filters.text & ~filters.command(CMDS, PREFIX), group=1)
async def chat_id_catcher(_, m):
    if state.awaiting_chat and not m.text.startswith(CFG_TAG):
        await save_chat(m, m.text.strip())


@app.on_message(saved & filters.command("play", PREFIX))
async def play_cmd(_, m):
    src_msg = media_of(m)
    if not src_msg:
        return await m.reply("🎙 Kisi recording/audio par reply karke `/play` likho.")
    status = await m.reply("⏳ Download + boost ho raha hai...")
    try:
        path = await app.download_media(src_msg, file_name=str(TMP / f"in_{uuid.uuid4().hex}"))
        await play_source(path, "Recording")
        await status.edit(f"▶️ VC mein chal rahi hai!\n🔊 {cfg.boost}x | 🎚 {cfg.fx}")
        await send_panel()
    except Exception as e:
        await status.edit(f"❌ {e}\n\n(VC gc mein start honi chahiye aur aap member hone chahiye.)")


@app.on_message(saved & filters.command("tts", PREFIX))
async def tts_cmd(_, m):
    text = m.text.split(None, 1)[1] if len(m.command) > 1 else (m.reply_to_message.text if m.reply_to_message else None)
    if not text:
        return await m.reply("Likho: `/tts aapka text`")
    status = await m.reply("🗣 Voice ban rahi hai...")
    try:
        path = await make_tts(text)
        await play_source(path, f"TTS: {text[:30]}")
        await status.edit(f"▶️ TTS VC mein chal rahi hai!\n🔊 {cfg.boost}x | 🎚 {cfg.fx} | 🗣 {cfg.voice}")
        await send_panel()
    except Exception as e:
        await status.edit(f"❌ {e}")


@app.on_message(saved & filters.command("boost", PREFIX))
async def boost_cmd(_, m):
    try:
        cfg.boost = max(1, min(50, int(m.command[1])))
        cfg.save()
        await m.reply(f"🔊 Boost = **{cfg.boost}x** (agli play se lagega, ya panel mein Replay dabao)")
    except Exception:
        await m.reply("Use: `/boost 10`")


@app.on_message(saved & filters.command("fx", PREFIX))
async def fx_cmd(_, m):
    name = m.command[1].lower() if len(m.command) > 1 else ""
    if name not in FX:
        return await m.reply("Effects: " + ", ".join(f"`{n}`" for n in FX))
    cfg.fx = name
    cfg.save()
    await m.reply(f"🎚 Effect = **{name}**")


@app.on_message(saved & filters.command("stop", PREFIX))
async def stop_cmd(_, m):
    try:
        await call.leave_call(cfg.chat_id)
        state.now = "—"
        await m.reply("⏹ VC se nikal gaya.")
    except Exception as e:
        await m.reply(f"❌ {e}")


@app.on_message(saved & filters.command("panel", PREFIX))
async def panel_cmd(_, m):
    await send_panel()


@call.on_update(call_filters.stream_end)
async def on_end(_, update):
    try:
        await call.leave_call(update.chat_id)
        state.now = "—"
        await app.send_message("me", "✅ Recording khatam, VC se nikal gaya.")
    except Exception:
        pass


# ───────────────────────── /add login (helper bot ke andar) ─────────────────────────
login = {}
owner_only = filters.create(lambda _, __, m: bool(m.from_user) and m.from_user.id == OWNER_ID)


async def go_online():
    """Userbot ke start hone ke baad ka common setup."""
    state.allowed = {OWNER_ID, app.me.id}
    await load_cfg()
    await app.send_message("me", "🚀 **OP VC Booster online!**\n`/help` likho commands ke liye.")
    log.info("Userbot ready as %s", app.me.first_name)


@bot.on_message(filters.private & filters.command("start"))
async def bot_start(_, m):
    if m.from_user.id != OWNER_ID:
        return await m.reply("🔒 Private bot.")
    await m.reply("👋 Login ke liye /add bhejo." if not app.is_initialized else "✅ Userbot chalu hai. Saved Messages mein `/help` likho.")


@bot.on_message(filters.private & owner_only & filters.command("add"))
async def add_cmd(_, m):
    if app.is_initialized:
        return await m.reply("✅ Already login hai.")
    login.clear()
    login["step"] = "phone"
    await m.reply("📱 Apna phone number bhejo country code ke saath\nJaise: `+919876543210`\n\n/cancel se ruk sakte ho.")


@bot.on_message(filters.private & owner_only & filters.command("cancel"))
async def cancel_cmd(_, m):
    login.clear()
    await m.reply("❌ Login cancel.")


@bot.on_message(filters.private & owner_only & filters.text & ~filters.command(["start", "add", "cancel"]))
async def login_flow(_, m):
    step, text = login.get("step"), m.text.strip()
    if not step:
        return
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
    await m.reply("✅ **Login ho gaya!** Ab Saved Messages mein `/help` likho.\n\n"
                  "ℹ️ Render restart hone par dobara `/add` karna pad sakta hai. Auto-login chahiye to "
                  "`/session` bhejo, wo string Render env `SESSION_STRING` mein daal dena.")


@bot.on_message(filters.private & owner_only & filters.command("session"))
async def session_cmd(_, m):
    if not app.is_initialized:
        return await m.reply("Pehle /add se login karo.")
    await m.reply(f"🔑 `{await app.export_session_string()}`\n\n⚠️ Ye kisi ko mat dena. Render env mein daal ke ye message delete kar do.")


# ───────────────────────── Run ─────────────────────────
async def main():
    global BOT_USERNAME
    await start_web()  # Render ko port jaldi chahiye
    asyncio.get_running_loop().create_task(self_ping())
    await bot.start()
    BOT_USERNAME = (await bot.get_me()).username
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
        log.info("Session nahi mila, helper bot mein /add bhejo")
        try:
            await bot.send_message(OWNER_ID, "👋 Login ke liye /add bhejo.")
        except Exception as e:
            log.warning("Owner ko msg nahi gaya (bot par pehle /start karo, OWNER_ID check karo): %s", e)
    await idle()
    if app.is_connected:
        await app.stop()
    await bot.stop()


if __name__ == "__main__":
    loop.run_until_complete(main())
