import asyncio
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types
from telegram import Update
from telegram.constants import ChatType
from telegram.ext import Application, ContextTypes, MessageHandler, filters

load_dotenv()
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
TRIGGER = os.getenv("TRIGGER", "bot")  # group mein is word se shuru karo

client = genai.Client(api_key=GEMINI_KEY)
WORKDIR = Path("workspace").resolve()
WORKDIR.mkdir(exist_ok=True)

DANGEROUS = re.compile(
    r"rm\s+-\w*r\w*f|rm\s+-\w*f\w*r|mkfs|dd\s+if=|shutdown|reboot|poweroff|"
    r"\bformat\s|del\s+/|rmdir\s+/s|:\(\)\s*\{|>\s*/dev/sd|chmod\s+-R\s+777\s+/",
    re.I,
)

SYSTEM = (
    "Tu owner ka personal AI agent hai jo ek Linux server (Render container) pe chalta hai. Owner Hinglish mein bolta "
    "hai, wo jo bole tools use karke seedha kar de. Kuch bhi kaam aaye to pehle try kar "
    "(shell, python, files, web search), 'nahi kar sakta' tab hi bol jab koi tool se "
    "possible na ho. Jawab chhota rakh, 1-3 line, lamba message mat bhej. Kaam ka result "
    "bata, apne steps ki kahani mat suna. Agar run_shell 'BLOCKED' de, to owner se "
    "poochh 'Pakka kar du?', aur owner 'haan' bole tabhi confirmed=True ke saath dobara "
    "chala. Kabhi apne aap confirmed=True mat laga."
)


def make_tools(bot, loop, chat_id):
    def run(coro, t=60):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(t)

    def p(path: str) -> Path:
        q = Path(path)
        return q if q.is_absolute() else (WORKDIR / q)

    def safe(fn):
        def wrapper(*a, **k):
            try:
                return fn(*a, **k)
            except Exception as e:
                return f"Error: {e}"
        wrapper.__name__ = fn.__name__
        wrapper.__doc__ = fn.__doc__
        wrapper.__annotations__ = fn.__annotations__
        return wrapper

    @safe
    def run_shell(command: str, confirmed: bool = False) -> str:
        """Computer pe shell/terminal command chalata hai (60 sec limit). Risky command
        ke liye confirmed=True sirf tab jab owner ne saaf haan bola ho."""
        if DANGEROUS.search(command) and not confirmed:
            return "BLOCKED: ye command risky hai, owner se confirm karo"
        r = subprocess.run(command, shell=True, cwd=WORKDIR, capture_output=True,
                           text=True, timeout=60)
        return ((r.stdout + r.stderr).strip() or "(koi output nahi)")[:3500]

    @safe
    def run_python(code: str) -> str:
        """Python code chalata hai (60 sec limit) aur output deta hai."""
        s = WORKDIR / "_tmp_run.py"
        s.write_text(code, encoding="utf-8")
        try:
            r = subprocess.run([sys.executable, str(s)], cwd=WORKDIR,
                               capture_output=True, text=True, timeout=60)
            return ((r.stdout + r.stderr).strip() or "(koi output nahi)")[:3500]
        finally:
            s.unlink(missing_ok=True)

    @safe
    def read_file(path: str) -> str:
        """Text file padhta hai (relative path workspace folder mein, ya poora path)."""
        return p(path).read_text(encoding="utf-8", errors="ignore")[:6000]

    @safe
    def write_file(path: str, content: str) -> str:
        """Text file likhta hai (relative path workspace folder mein, ya poora path)."""
        f = p(path)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
        return f"Likh diya: {f}"

    @safe
    def list_files(path: str = ".") -> str:
        """Folder ki files ki list deta hai."""
        items = sorted(x.name + ("/" if x.is_dir() else "") for x in p(path).iterdir())
        return "\n".join(items[:200]) or "(khali)"

    @safe
    def send_file(path: str) -> str:
        """Koi file Telegram pe owner ko bhejta hai."""
        with p(path).open("rb") as f:
            run(bot.send_document(chat_id, document=f), 120)
        return "File bhej di"

    @safe
    def fetch_url(url: str) -> str:
        """Kisi webpage ka text laata hai."""
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            html = r.read(400_000).decode("utf-8", errors="ignore")
        html = re.sub(r"(?s)<(script|style).*?</\1>", " ", html)
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))[:6000]

    @safe
    def web_search(query: str) -> str:
        """Internet pe search karta hai aur top results (title + link) deta hai."""
        url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            html = r.read().decode("utf-8", errors="ignore")
        out = []
        for href, title in re.findall(r'class="result__a" href="(.*?)">(.*?)</a>', html)[:6]:
            m = re.search(r"uddg=([^&]+)", href)
            link = urllib.parse.unquote(m.group(1)) if m else href
            out.append(f"{re.sub('<[^>]+>', '', title)}\n{link}")
        return "\n\n".join(out) or "Kuch nahi mila"

    @safe
    def get_time() -> str:
        """Abhi ki date aur time batata hai."""
        return datetime.now().strftime("%A, %d %B %Y, %I:%M %p")

    @safe
    def set_reminder(minutes: int, text: str) -> str:
        """'minutes' minute baad Telegram pe reminder bhejta hai (bot restart pe chala jaata hai)."""
        def fire():
            asyncio.ensure_future(bot.send_message(chat_id, f"⏰ {text}"))
        loop.call_soon_threadsafe(loop.call_later, max(1, int(minutes)) * 60, fire)
        return f"{minutes} min baad yaad dilaunga"

    return [run_shell, run_python, read_file, write_file, list_files, send_file,
            fetch_url, web_search, get_time, set_reminder]


# ---------------- AI SESSION (memory ke saath) ----------------
SESSIONS = {}


def get_chat(chat_id, bot, loop):
    s = SESSIONS.get(chat_id)
    if s is None or s["n"] >= 25:  # 25 baat ke baad fresh start (tokens bachane ke liye)
        cfg = types.GenerateContentConfig(
            system_instruction=SYSTEM, tools=make_tools(bot, loop, chat_id)
        )
        s = {"chat": client.chats.create(model=MODEL, config=cfg), "n": 0}
        SESSIONS[chat_id] = s
    s["n"] += 1
    return s["chat"]


def ask(chat, text: str) -> str:
    for attempt in range(3):
        try:
            return (chat.send_message(text).text or "Ho gaya").strip()
        except Exception as e:
            if "429" in str(e) and attempt < 2:
                time.sleep(20 * (attempt + 1))
                continue
            return f"Error: {str(e)[:200]}"


def chunks(text: str, size: int = 1500, limit: int = 4):
    out, cur = [], ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > size and cur:
            out.append(cur)
            cur = ""
        cur += line[:size]
    if cur:
        out.append(cur)
    return out[:limit] or ["Ho gaya"]


# ---------------- TELEGRAM ----------------
async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not msg or not msg.text or not user or user.id != OWNER_ID:
        return
    text = msg.text.strip()

    if text.lower() in ("/reset", "/new"):
        SESSIONS.pop(chat.id, None)
        await ctx.bot.send_message(chat.id, "Naya chat shuru ✅")
        return

    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        m = re.match(rf"(?is)^\s*(?:{re.escape(TRIGGER)}|/cmd(?:@\w+)?)\b[\s,:\-]*(.*)$", text)
        if not m:
            return
        text = m.group(1).strip()
    elif text.startswith("/cmd"):
        text = text[4:].strip()
    elif text.startswith("/"):
        return
    if not text:
        return

    await ctx.bot.send_chat_action(chat.id, "typing")
    session = get_chat(chat.id, ctx.bot, asyncio.get_running_loop())
    answer = await asyncio.to_thread(ask, session, text)
    for part in chunks(answer):
        await ctx.bot.send_message(chat.id, part)


class Ping(BaseHTTPRequestHandler):
    """Render ke liye chhota web server, taaki service 'web service' ki tarah chale."""

    def _ok(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self._ok()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self._ok()

    def log_message(self, *args):
        pass


def start_keepalive():
    port = os.getenv("PORT")
    if port:
        server = HTTPServer(("0.0.0.0", int(port)), Ping)
        threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    start_keepalive()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
