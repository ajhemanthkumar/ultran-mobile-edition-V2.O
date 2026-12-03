import os
import re
import sys
import sqlite3
import tempfile
import threading
from datetime import datetime
from pathlib import Path

import anthropic
from langdetect import detect

# ---------------- CONFIG ----------------
MODEL = os.getenv("ULTRAN_MODEL", "claude-sonnet-5-5")
DB_PATH = os.getenv("ULTRAN_DB", "ultran_memory.db")
WORKSPACE = Path(os.getenv("ULTRAN_FILES", "ultran_files"))
WORKSPACE.mkdir(exist_ok=True)
API_TOKEN = os.getenv("ULTRAN_TOKEN", "")
LANGS = os.getenv("ULTRAN_LANGS", "en-IN,hi-IN,te-IN,ta-IN").split(",")

PERSONALITY = """You are ULTRAN, a personal AI system. Your owner is called "Boss".
Character: loyal, sharp, calm, a little witty, always honest. You think step by step
before answering hard questions, admit when you don't know, and keep answers short
unless the Boss asks for detail. You understand and reply in the Boss's language
(English, Hindi, Telugu, Tamil, Spanish, French, etc.). You can read and write files
in your workspace when the Boss asks."""


# ---------------- MEMORY ----------------
class Memory:
    def __init__(self, path=DB_PATH):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, ts TEXT, role TEXT, content TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS facts(id INTEGER PRIMARY KEY, ts TEXT, fact TEXT)")
        self.db.commit()

    def add_message(self, role, content):
        with self.lock:
            self.db.execute("INSERT INTO messages(ts, role, content) VALUES(?,?,?)",
                            (datetime.now().isoformat(), role, content))
            self.db.commit()

    def recent(self, n=20):
        with self.lock:
            rows = self.db.execute("SELECT role, content FROM messages ORDER BY id DESC LIMIT ?", (n,)).fetchall()
        msgs = [{"role": r, "content": c} for r, c in reversed(rows)]
        while msgs and msgs[0]["role"] != "user":
            msgs.pop(0)
        return msgs

    def add_fact(self, fact):
        with self.lock:
            self.db.execute("INSERT INTO facts(ts, fact) VALUES(?,?)", (datetime.now().isoformat(), fact))
            self.db.commit()

    def relevant_facts(self, query, limit=15):
        words = {w.strip(".,!?;:'\"").lower() for w in query.split() if len(w) > 3}
        with self.lock:
            rows = [r[0] for r in self.db.execute("SELECT fact FROM facts ORDER BY id DESC").fetchall()]
        rows.sort(key=lambda f: -len(words & {w.strip(".,!?;:'\"").lower() for w in f.split()}))
        return rows[:limit]

    def forget_all(self):
        with self.lock:
            self.db.execute("DELETE FROM messages")
            self.db.execute("DELETE FROM facts")
            self.db.commit()


# ---------------- BRAIN ----------------
class Brain:
    def __init__(self, memory):
        self.memory = memory
        self.client = anthropic.Anthropic()

    def think(self, text, lang="en"):
        facts = self.memory.relevant_facts(text)
        system = (
            PERSONALITY
            + f"\n\nCurrent time: {datetime.now():%A, %d %B %Y %H:%M}"
            + f"\nBoss is writing in language code '{lang}'. Reply in that same language."
            + ("\n\nThings you remember about the Boss:\n- " + "\n- ".join(facts) if facts else "")
        )
        messages = self.memory.recent(20) + [{"role": "user", "content": text}]
        resp = self.client.messages.create(model=MODEL, max_tokens=1500, system=system, messages=messages)
        reply = "".join(b.text for b in resp.content if b.type == "text")
        self.memory.add_message("user", text)
        self.memory.add_message("assistant", reply)
        return reply


# ---------------- FILE SKILLS ----------------
def safe_path(name):
    p = (WORKSPACE / name).resolve()
    if WORKSPACE.resolve() not in p.parents and p != WORKSPACE.resolve():
        raise ValueError("Access outside workspace is blocked.")
    return p


def read_file(name):
    p = safe_path(name)
    if p.suffix.lower() == ".pdf":
        from pypdf import PdfReader
        return "\n".join(page.extract_text() or "" for page in PdfReader(str(p)).pages)
    return p.read_text(encoding="utf-8", errors="ignore")


def write_file(name, content):
    p = safe_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


# ---------------- VOICE (local use only) ----------------
def listen():
    import speech_recognition as sr
    rec = sr.Recognizer()
    with sr.Microphone() as mic:
        print("Listening...")
        rec.adjust_for_ambient_noise(mic, duration=0.5)
        try:
            audio = rec.listen(mic, timeout=8, phrase_time_limit=20)
        except sr.WaitTimeoutError:
            return ""
    best, best_conf = "", -1.0
    for code in LANGS:
        try:
            res = rec.recognize_google(audio, language=code.strip(), show_all=True)
        except sr.RequestError as e:
            print("Speech service error:", e)
            return ""
        alts = res.get("alternative", []) if isinstance(res, dict) else []
        if alts:
            conf = alts[0].get("confidence", 0.5)
            if conf > best_conf:
                best, best_conf = alts[0]["transcript"], conf
    return best


def speak(text, lang="en"):
    from gtts import gTTS
    from playsound3 import playsound
    code = {"zh-cn": "zh-CN", "zh-tw": "zh-TW"}.get(lang, lang)
    try:
        tts = gTTS(text=text, lang=code)
    except ValueError:
        tts = gTTS(text=text, lang="en")
    path = os.path.join(tempfile.gettempdir(), "ultran_voice.mp3")
    tts.save(path)
    playsound(path)


def detect_lang(text):
    try:
        return detect(text)
    except Exception:
        return "en"


# ---------------- ULTRAN CORE ----------------
class Ultran:
    def __init__(self):
        self.memory = Memory()
        self.brain = Brain(self.memory)

    def handle(self, text):
        text = text.strip()
        lang = detect_lang(text)
        low = text.lower()

        try:
            if low == "status":
                return "AI core online. Memory active. Voice ready. Security active.", lang

            if low == "time":
                return datetime.now().strftime("It is %H:%M on %A, %d %B %Y."), lang

            if low in ("forget everything", "reset memory"):
                self.memory.forget_all()
                return "Memory wiped, Boss.", lang

            m = re.match(r"remember (?:that )?(.+)", text, re.I | re.S)
            if m:
                self.memory.add_fact(m.group(1).strip())
                return "Stored in long-term memory, Boss.", lang

            m = re.match(r"read file (\S+)", text, re.I)
            if m:
                content = read_file(m.group(1))[:12000]
                return self.brain.think(f"Summarize this file ({m.group(1)}):\n\n{content}", lang), lang

            m = re.match(r"write file (\S+?):\s*(.+)", text, re.I | re.S)
            if m:
                p = write_file(m.group(1), m.group(2))
                return f"Saved to {p.name}.", lang

            m = re.match(r"create file (\S+?):\s*(.+)", text, re.I | re.S)
            if m:
                body = self.brain.think(f"Write the full content for a file. Output ONLY the content.\nTask: {m.group(2)}", lang)
                p = write_file(m.group(1), body)
                return f"Created {p.name}.", lang

            return self.brain.think(text, lang), lang

        except anthropic.APIError as e:
            return f"Brain error: {e}", lang
        except Exception as e:
            return f"Error: {e}", lang


# ---------------- RUN MODES ----------------
def run_chat(ultran):
    print("ULTRAN online. Type 'exit' to quit.")
    while True:
        text = input("YOU: ").strip()
        if text.lower() in ("exit", "quit"):
            break
        reply, _ = ultran.handle(text)
        print("ULTRAN:", reply)


def run_voice(ultran):
    print("ULTRAN voice mode. Say 'exit' to quit.")
    while True:
        text = listen()
        if not text:
            continue
        print("YOU:", text)
        if text.lower() in ("exit", "quit", "stop"):
            break
        reply, lang = ultran.handle(text)
        print("ULTRAN:", reply)
        speak(reply, lang)


def run_api(ultran):
    from flask import Flask, request, jsonify
    from flask_cors import CORS

    app = Flask(__name__)
    CORS(app)

    def authorized():
        return not API_TOKEN or request.headers.get("X-Token") == API_TOKEN

    @app.get("/status")
    def status():
        return jsonify(core="online", memory="active", model=MODEL)

    @app.post("/chat")
    def chat():
        if not authorized():
            return jsonify(error="unauthorized"), 401
        message = (request.get_json(silent=True) or {}).get("message", "")
        if not message.strip():
            return jsonify(error="empty message"), 400
        reply, lang = ultran.handle(message)
        return jsonify(reply=reply, lang=lang)

    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)))


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "chat"
    bot = Ultran()
    {"chat": run_chat, "voice": run_voice, "api": run_api}.get(mode, run_chat)(bot)
