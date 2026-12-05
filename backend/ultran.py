"""
ULTRAN - Personal AI System (offline, no API key)

Features
  * Memory      : SQLite (facts, conversation history, taught knowledge)
  * Owner       : passphrase (PBKDF2) + optional face check
  * Thinking    : perceive -> recall -> plan -> act -> reflect loop
  * Intelligence: rules + math + self-learning + optional LOCAL LLM (Ollama)
  * Speech      : offline STT (Vosk) and offline TTS (pyttsx3), multi-language
  * Languages   : detect (langdetect) + translate offline (argostranslate)
  * Files       : read / write / list inside a safe folder
  * Web bridge  : Flask API so your GitHub Pages UI can talk to it

Install (core):   pip install flask
Install (extras): pip install pyttsx3 vosk sounddevice langdetect argostranslate
Optional face:    pip install face_recognition opencv-python
Optional LLM:     install Ollama, then: ollama pull llama3.2

Run:
  python ultran.py chat     # text chat in terminal
  python ultran.py voice    # speak and listen
  python ultran.py serve    # API for your website (port 5000)
"""
import ast, difflib, hashlib, hmac, json, operator, os, re, secrets
import sqlite3, sys, time, urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent
DB_PATH = BASE / "ultran_brain.db"
FILES = BASE / "ultran_files"
VOSK_DIR = BASE / "vosk_models"          # vosk_models/en, vosk_models/hi, ...
OWNER_FACE = BASE / "owner.jpg"          # optional
OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = os.environ.get("ULTRAN_MODEL", "llama3.2")
FILES.mkdir(exist_ok=True)

LANG_NAMES = {"en": "english", "hi": "hindi", "te": "telugu", "ta": "tamil",
              "kn": "kannada", "ml": "malayalam", "es": "spanish",
              "fr": "french", "de": "german", "ar": "arabic"}
NAME_TO_CODE = {v: k for k, v in LANG_NAMES.items()}


# ---------------------------------------------------------------- MEMORY
class Memory:
    def __init__(self):
        self.db = sqlite3.connect(DB_PATH, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS facts(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS history(ts TEXT, role TEXT, text TEXT, lang TEXT);
            CREATE TABLE IF NOT EXISTS knowledge(q TEXT PRIMARY KEY, a TEXT);
        """)

    def set(self, k, v):
        self.db.execute("REPLACE INTO facts VALUES(?,?)", (k.lower().strip(), v.strip()))
        self.db.commit()

    def get(self, k):
        r = self.db.execute("SELECT v FROM facts WHERE k=?", (k.lower().strip(),)).fetchone()
        return r[0] if r else None

    def log(self, role, text, lang="en"):
        self.db.execute("INSERT INTO history VALUES(?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"), role, text, lang))
        self.db.commit()

    def recent(self, n=6):
        rows = self.db.execute(
            "SELECT role,text FROM history ORDER BY rowid DESC LIMIT ?", (n,)).fetchall()
        return rows[::-1]

    def teach(self, q, a):
        self.db.execute("REPLACE INTO knowledge VALUES(?,?)", (q.lower().strip(), a.strip()))
        self.db.commit()

    def recall(self, q, cutoff=0.6):
        rows = self.db.execute("SELECT q,a FROM knowledge").fetchall()
        best = difflib.get_close_matches(q.lower().strip(), [r[0] for r in rows], 1, cutoff)
        return dict(rows)[best[0]] if best else None


# ----------------------------------------------------------------- OWNER
class Owner:
    def __init__(self, mem):
        self.mem = mem
        self.tokens = set()

    @property
    def enrolled(self):
        return self.mem.get("owner_hash") is not None

    def enroll(self, name, passphrase):
        salt = secrets.token_bytes(16)
        h = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, 200_000)
        self.mem.set("owner_name", name)
        self.mem.set("owner_salt", salt.hex())
        self.mem.set("owner_hash", h.hex())

    def login(self, passphrase):
        if not self.enrolled:
            return None
        salt = bytes.fromhex(self.mem.get("owner_salt"))
        h = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, 200_000).hex()
        if hmac.compare_digest(h, self.mem.get("owner_hash")):
            t = secrets.token_hex(16)
            self.tokens.add(t)
            return t
        return None

    def verify_face(self):
        """Optional: compare webcam frame with owner.jpg. Returns True/False/None."""
        try:
            import cv2, face_recognition
        except ImportError:
            return None
        if not OWNER_FACE.exists():
            return None
        known = face_recognition.face_encodings(face_recognition.load_image_file(str(OWNER_FACE)))
        cam = cv2.VideoCapture(0)
        ok, frame = cam.read()
        cam.release()
        if not ok or not known:
            return False
        found = face_recognition.face_encodings(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        return any(face_recognition.compare_faces(known, f)[0] for f in found)


# -------------------------------------------------------------- LANGUAGE
def detect_lang(text):
    try:
        from langdetect import detect
        return detect(text)
    except Exception:
        return "en"


def translate(text, src, dst):
    try:
        import argostranslate.translate as t
        return t.translate(text, src, dst)
    except Exception:
        return None


# ------------------------------------------------------------------ MATH
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
        ast.USub: operator.neg}


def safe_math(expr):
    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        raise ValueError
    return ev(ast.parse(expr.replace("^", "**"), mode="eval").body)


def safe_path(name):
    p = (FILES / name).resolve()
    if FILES.resolve() not in p.parents and p != FILES.resolve():
        raise PermissionError("Outside safe folder")
    return p


# ----------------------------------------------------------------- BRAIN
class Brain:
    def __init__(self):
        self.mem = Memory()
        self.owner = Owner(self.mem)
        self.lang = self.mem.get("language") or "en"
        self.thoughts = []

    # the thinking loop
    def think(self, text, is_owner=False):
        self.thoughts = []
        lang = detect_lang(text) if len(text) > 12 else self.lang
        self.thoughts.append(f"perceive: '{text}' (lang={lang}, owner={is_owner})")
        self.mem.log("user", text, lang)

        reply = self.act(text.strip(), is_owner)
        self.thoughts.append("act: rule/skill matched" if reply else "act: no rule, trying recall/LLM")
        if not reply:
            reply = self.mem.recall(text) or self.ask_local_llm(text) or (
                "I don't know that yet. Teach me: teach: <question> => <answer>")
        if self.lang != "en" and self.lang != lang:
            reply = translate(reply, "en", self.lang) or reply
        self.mem.log("ultran", reply, self.lang)
        self.thoughts.append("reflect: stored exchange in memory")
        return reply

    def need_owner(self, is_owner):
        return None if is_owner else "Access denied. Only my owner can do that. Please log in."

    def act(self, t, is_owner):
        low = t.lower().replace("\u2019", "'")
        name = self.mem.get("owner_name") or "boss"

        try:
            from ultran_media import parse, run   # image / audio / music / video
            req = parse(t)
        except ImportError:
            req = None
        if req:
            return self.need_owner(is_owner) or run(*req, lang=self.lang)

        if re.search(r"\b(hello|hi|hey|namaste)\b", low):
            return f"Hello {name if is_owner else 'there'}! ULTRAN is online."
        if re.search(r"who am i|who is your owner|do you know me", low):
            return (f"You are {name}, my owner." if is_owner
                    else f"My owner is {name}. I can't confirm you are them until you log in.")
        if "status" in low:
            n = self.mem.db.execute("SELECT COUNT(*) FROM history").fetchone()[0]
            return f"Core online. Memory holds {n} messages. Language: {LANG_NAMES.get(self.lang, self.lang)}."
        if re.search(r"\b(weather|temperature|raining|forecast)\b", low):
            return "I can't check live weather offline. I can tell you the time, date, or do maths."
        bare = low.strip(" ?.!")
        if bare == "time" or re.search(
                r"\b(what('s| is)( the)? time|what time|current time|time now|tell me the time)\b", low):
            return datetime.now().strftime("It is %I:%M %p.")
        if bare in ("date", "today") or re.search(
                r"\b(today'?s date|what('s| is)( the)? date|current date|what day|which day)\b", low):
            return datetime.now().strftime("Today is %A, %d %B %Y.")

        m = re.match(r"(?:calculate|calc|what is)?\s*([\d\s.+\-*/%^()]+)$", low)
        if m and re.search(r"\d", m.group(1)):
            try:
                return f"{m.group(1).strip()} = {safe_math(m.group(1))}"
            except Exception:
                pass

        m = re.match(r"remember (?:that )?(.+?) (?:is|=) (.+)", t, re.I)
        if m:
            return self.need_owner(is_owner) or (self.mem.set(m[1], m[2]) or f"Saved: {m[1]} is {m[2]}.")
        m = re.match(r"(?:what is|what's) my (.+?)\??$", t, re.I)
        if m:
            v = self.mem.get(m[1])
            return f"Your {m[1]} is {v}." if v else f"I don't know your {m[1]} yet."
        m = re.match(r"teach:\s*(.+?)\s*=>\s*(.+)", t, re.I)
        if m:
            return self.need_owner(is_owner) or (self.mem.teach(m[1], m[2]) or "Learned. Thank you.")

        m = re.match(r"(?:speak|language|talk in)\s+(\w+)", low)
        if m and m[1] in NAME_TO_CODE:
            self.lang = NAME_TO_CODE[m[1]]
            self.mem.set("language", self.lang)
            return f"Language set to {m[1]}."
        m = re.match(r"translate (.+) to (\w+)", t, re.I)
        if m and m[2].lower() in NAME_TO_CODE:
            r = translate(m[1], detect_lang(m[1]), NAME_TO_CODE[m[2].lower()])
            return r or "Install a language pack: pip install argostranslate"

        if low.startswith("list files"):
            return ", ".join(p.name for p in FILES.iterdir()) or "No files yet."
        m = re.match(r"read file (\S+)", t, re.I)
        if m:
            if (d := self.need_owner(is_owner)): return d
            try: return safe_path(m[1]).read_text(encoding="utf-8")[:2000]
            except Exception as e: return f"Cannot read: {e}"
        m = re.match(r"write file (\S+) (.+)", t, re.I | re.S)
        if m:
            if (d := self.need_owner(is_owner)): return d
            try:
                safe_path(m[1]).write_text(m[2], encoding="utf-8")
                return f"Written to {m[1]}."
            except Exception as e: return f"Cannot write: {e}"
        return None

    def ask_local_llm(self, text):
        """Local model through Ollama. No API key, no internet."""
        ctx = "\n".join(f"{r}: {x}" for r, x in self.mem.recent(6))
        body = json.dumps({"model": OLLAMA_MODEL, "stream": False,
                           "prompt": f"You are ULTRAN, a helpful personal AI.\n{ctx}\nuser: {text}\nultran:"}).encode()
        try:
            req = urllib.request.Request(OLLAMA_URL, body, {"Content-Type": "application/json"})
            return json.load(urllib.request.urlopen(req, timeout=60))["response"].strip()
        except Exception:
            return None


# ---------------------------------------------------------------- SPEECH
class Voice:
    def __init__(self):
        try:
            import pyttsx3
            self.tts = pyttsx3.init()
        except Exception:
            self.tts = None

    def speak(self, text, lang="en"):
        print("ULTRAN:", text)
        if not self.tts:
            return
        for v in self.tts.getProperty("voices"):
            blob = (v.name + " " + " ".join(map(str, getattr(v, "languages", [])))).lower()
            if lang in blob or LANG_NAMES.get(lang, "?") in blob:
                self.tts.setProperty("voice", v.id)
                break
        self.tts.say(text)
        self.tts.runAndWait()

    def listen(self, lang="en"):
        try:
            import sounddevice as sd
            from vosk import KaldiRecognizer, Model
        except ImportError:
            return input("YOU (voice libs missing): ")
        path = VOSK_DIR / lang
        if not path.exists():
            return input(f"YOU (put a Vosk model in {path}): ")
        rec = KaldiRecognizer(Model(str(path)), 16000)
        with sd.RawInputStream(samplerate=16000, blocksize=8000, dtype="int16", channels=1) as s:
            print("Listening...")
            while True:
                data, _ = s.read(4000)
                if rec.AcceptWaveform(bytes(data)):
                    text = json.loads(rec.Result()).get("text", "")
                    if text:
                        print("YOU:", text)
                        return text


# ------------------------------------------------------------------ MODES
def setup_owner(brain):
    if brain.owner.enrolled:
        return
    print("First run: create your owner profile.")
    import getpass
    brain.owner.enroll(input("Your name: "), getpass.getpass("Secret passphrase: "))


def login(brain):
    import getpass
    for _ in range(3):
        if brain.owner.login(getpass.getpass("Passphrase (blank = guest): ") or "\0"):
            face = brain.owner.verify_face()
            if face is False:
                print("Face did not match.")
                continue
            return True
        else:
            break
    return False


def run_chat(voice_mode=False):
    brain, voice = Brain(), Voice()
    setup_owner(brain)
    owner = login(brain)
    voice.speak(f"Welcome {brain.mem.get('owner_name')}." if owner else "Guest mode.", brain.lang)
    while True:
        text = voice.listen(brain.lang) if voice_mode else input("YOU: ")
        if text.lower() in ("exit", "quit", "bye"):
            voice.speak("Goodbye.", brain.lang)
            break
        voice.speak(brain.think(text, owner), brain.lang) if voice_mode else print("ULTRAN:", brain.think(text, owner))


def run_server():
    from flask import Flask, abort, jsonify, request, send_from_directory
    app, brain = Flask(__name__), Brain()

    @app.after_request
    def cors(r):
        r.headers["Access-Control-Allow-Origin"] = "https://ajhemanthkumar.github.io"
        r.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Token"
        r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        r.headers["Access-Control-Allow-Private-Network"] = "true"
        return r

    @app.route("/api/setup", methods=["POST"])
    def setup():
        d = request.get_json(force=True)
        if brain.owner.enrolled:
            return jsonify(error="Owner already set"), 403
        brain.owner.enroll(d["name"], d["passphrase"])
        return jsonify(ok=True)

    @app.route("/api/login", methods=["POST"])
    def do_login():
        t = brain.owner.login(request.get_json(force=True).get("passphrase", ""))
        return (jsonify(token=t), 200) if t else (jsonify(error="Wrong passphrase"), 401)

    @app.route("/api/command", methods=["POST", "OPTIONS"])
    def command():
        if request.method == "OPTIONS":
            return "", 204
        text = request.get_json(force=True).get("text", "")
        is_owner = request.headers.get("X-Token", "") in brain.owner.tokens
        return jsonify(reply=brain.think(text, is_owner), thoughts=brain.thoughts)

    @app.route("/api/file/<path:name>")
    def get_file(name):
        if request.args.get("token", "") not in brain.owner.tokens:
            abort(403)
        return send_from_directory(FILES, name)

    @app.route("/api/status")
    def status():
        return jsonify(core="online", owner_enrolled=brain.owner.enrolled, language=brain.lang)

    app.run(host="0.0.0.0", port=5000)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "chat"
    {"chat": run_chat, "voice": lambda: run_chat(True), "serve": run_server}.get(mode, run_chat)()


"""
ULTRAN - Personal AI System (offline, no API key)

Features
  * Memory      : SQLite (facts, conversation history, taught knowledge)
  * Owner       : passphrase (PBKDF2) + optional face check
  * Thinking    : perceive -> recall -> plan -> act -> reflect loop
  * Intelligence: rules + math + self-learning + optional LOCAL LLM (Ollama)
  * Speech      : offline STT (Vosk) and offline TTS (pyttsx3), multi-language
  * Languages   : detect (langdetect) + translate offline (argostranslate)
  * Files       : read / write / list inside a safe folder
  * Web bridge  : Flask API so your GitHub Pages UI can talk to it

Install (core):   pip install flask
Install (extras): pip install pyttsx3 vosk sounddevice langdetect argostranslate
Optional face:    pip install face_recognition opencv-python
Optional LLM:     install Ollama, then: ollama pull llama3.2

Run:
  python ultran.py chat     # text chat in terminal
  python ultran.py voice    # speak and listen
  python ultran.py serve    # API for your website (port 5000)
"""
import ast, difflib, hashlib, hmac, json, operator, os, re, secrets
import sqlite3, sys, time, urllib.parse, urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent
DB_PATH = BASE / "ultran_brain.db"
FILES = BASE / "ultran_files"
VOSK_DIR = BASE / "vosk_models"          # vosk_models/en, vosk_models/hi, ...
OWNER_FACE = BASE / "owner.jpg"          # optional
OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = os.environ.get("ULTRAN_MODEL", "llama3.2")
FILES.mkdir(exist_ok=True)

LANG_NAMES = {"en": "english", "hi": "hindi", "te": "telugu", "ta": "tamil",
              "kn": "kannada", "ml": "malayalam", "es": "spanish",
              "fr": "french", "de": "german", "ar": "arabic"}
NAME_TO_CODE = {v: k for k, v in LANG_NAMES.items()}


# ---------------------------------------------------------------- MEMORY
class Memory:
    def __init__(self):
        self.db = sqlite3.connect(DB_PATH, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS facts(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS history(ts TEXT, role TEXT, text TEXT, lang TEXT);
            CREATE TABLE IF NOT EXISTS knowledge(q TEXT PRIMARY KEY, a TEXT);
        """)

    def set(self, k, v):
        self.db.execute("REPLACE INTO facts VALUES(?,?)", (k.lower().strip(), v.strip()))
        self.db.commit()

    def get(self, k):
        r = self.db.execute("SELECT v FROM facts WHERE k=?", (k.lower().strip(),)).fetchone()
        return r[0] if r else None

    def log(self, role, text, lang="en"):
        self.db.execute("INSERT INTO history VALUES(?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"), role, text, lang))
        self.db.commit()

    def recent(self, n=6):
        rows = self.db.execute(
            "SELECT role,text FROM history ORDER BY rowid DESC LIMIT ?", (n,)).fetchall()
        return rows[::-1]

    def teach(self, q, a):
        self.db.execute("REPLACE INTO knowledge VALUES(?,?)", (q.lower().strip(), a.strip()))
        self.db.commit()

    def recall(self, q, cutoff=0.6):
        rows = self.db.execute("SELECT q,a FROM knowledge").fetchall()
        best = difflib.get_close_matches(q.lower().strip(), [r[0] for r in rows], 1, cutoff)
        return dict(rows)[best[0]] if best else None


# ----------------------------------------------------------------- OWNER
class Owner:
    def __init__(self, mem):
        self.mem = mem
        self.tokens = set()

    @property
    def enrolled(self):
        return self.mem.get("owner_hash") is not None

    def enroll(self, name, passphrase):
        salt = secrets.token_bytes(16)
        h = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, 200_000)
        self.mem.set("owner_name", name)
        self.mem.set("owner_salt", salt.hex())
        self.mem.set("owner_hash", h.hex())

    def login(self, passphrase):
        if not self.enrolled:
            return None
        salt = bytes.fromhex(self.mem.get("owner_salt"))
        h = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, 200_000).hex()
        if hmac.compare_digest(h, self.mem.get("owner_hash")):
            t = secrets.token_hex(16)
            self.tokens.add(t)
            return t
        return None

    def verify_face(self):
        """Optional: compare webcam frame with owner.jpg. Returns True/False/None."""
        try:
            import cv2, face_recognition
        except ImportError:
            return None
        if not OWNER_FACE.exists():
            return None
        known = face_recognition.face_encodings(face_recognition.load_image_file(str(OWNER_FACE)))
        cam = cv2.VideoCapture(0)
        ok, frame = cam.read()
        cam.release()
        if not ok or not known:
            return False
        found = face_recognition.face_encodings(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        return any(face_recognition.compare_faces(known, f)[0] for f in found)


# -------------------------------------------------------------- LANGUAGE
def detect_lang(text):
    try:
        from langdetect import detect
        return detect(text)
    except Exception:
        return "en"


def translate(text, src, dst):
    try:
        import argostranslate.translate as t
        return t.translate(text, src, dst)
    except Exception:
        return None


# ------------------------------------------------------------------ MATH
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
        ast.USub: operator.neg}


def safe_math(expr):
    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        raise ValueError
    return ev(ast.parse(expr.replace("^", "**"), mode="eval").body)


def safe_path(name):
    p = (FILES / name).resolve()
    if FILES.resolve() not in p.parents and p != FILES.resolve():
        raise PermissionError("Outside safe folder")
    return p


# ----------------------------------------------------------------- BRAIN
WMO = {0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast",
       45: "fog", 48: "fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
       61: "light rain", 63: "rain", 65: "heavy rain", 71: "light snow", 73: "snow",
       75: "heavy snow", 80: "rain showers", 81: "rain showers", 82: "heavy rain showers",
       95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail"}


def _get_json(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.load(r)


def get_weather(city):
    """Live weather from Open-Meteo. Free, no API key, needs internet."""
    try:
        q = urllib.parse.quote(city)
        g = _get_json(f"https://geocoding-api.open-meteo.com/v1/search?name={q}&count=1")
        if not g.get("results"):
            return f"I couldn't find a city called {city}."
        p = g["results"][0]
        w = _get_json(
            "https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
            "&current=temperature_2m,apparent_temperature,relative_humidity_2m,"
            "weather_code,wind_speed_10m&timezone=auto" % (p["latitude"], p["longitude"]))["current"]
        desc = WMO.get(w["weather_code"], "unsettled")
        return (f"{p['name']}: {desc}, {w['temperature_2m']} C "
                f"(feels like {w['apparent_temperature']} C), "
                f"humidity {w['relative_humidity_2m']}%, wind {w['wind_speed_10m']} km/h.")
    except Exception:
        return "I couldn't reach the weather service. Check your internet and try again."


class Brain:
    def __init__(self):
        self.mem = Memory()
        self.owner = Owner(self.mem)
        self.lang = self.mem.get("language") or "en"
        self.thoughts = []

    # the thinking loop
    def think(self, text, is_owner=False):
        self.thoughts = []
        lang = detect_lang(text) if len(text) > 12 else self.lang
        self.thoughts.append(f"perceive: '{text}' (lang={lang}, owner={is_owner})")
        self.mem.log("user", text, lang)

        reply = self.act(text.strip(), is_owner)
        self.thoughts.append("act: rule/skill matched" if reply else "act: no rule, trying recall/LLM")
        if not reply:
            reply = self.mem.recall(text) or self.ask_local_llm(text) or (
                "I don't know that yet. Teach me: teach: <question> => <answer>")
        if self.lang != "en" and self.lang != lang:
            reply = translate(reply, "en", self.lang) or reply
        self.mem.log("ultran", reply, self.lang)
        self.thoughts.append("reflect: stored exchange in memory")
        return reply

    def need_owner(self, is_owner):
        return None if is_owner else "Access denied. Only my owner can do that. Please log in."

    def act(self, t, is_owner):
        low = t.lower().replace("\u2019", "'")
        name = self.mem.get("owner_name") or "boss"

        try:
            from ultran_media import parse, run   # image / audio / music / video
            req = parse(t)
        except ImportError:
            req = None
        if req:
            return self.need_owner(is_owner) or run(*req, lang=self.lang)

        if re.search(r"\b(hello|hi|hey|namaste)\b", low):
            return f"Hello {name if is_owner else 'there'}! ULTRAN is online."
        if re.search(r"who am i|who is your owner|do you know me", low):
            return (f"You are {name}, my owner." if is_owner
                    else f"My owner is {name}. I can't confirm you are them until you log in.")
        if "status" in low:
            n = self.mem.db.execute("SELECT COUNT(*) FROM history").fetchone()[0]
            return f"Core online. Memory holds {n} messages. Language: {LANG_NAMES.get(self.lang, self.lang)}."
        if re.search(r"\b(weather|temperature|raining|forecast)\b", low):
            m = re.search(r"\b(?:in|at|for)\s+([a-zA-Z .'-]+?)\s*[?.!]*$", t, re.I)
            city = m.group(1) if m else ""
            city = re.sub(r"\b(today|now|tonight|please|currently)\b", "", city, flags=re.I).strip()
            city = city or self.mem.get("city")
            if not city:
                return ("Which city? Say 'weather in Chennai', or save it once: "
                        "remember that my city is Chennai")
            return get_weather(city)
        bare = low.strip(" ?.!")
        if bare == "time" or re.search(
                r"\b(what('s| is)( the)? time|what time|current time|time now|tell me the time)\b", low):
            return datetime.now().strftime("It is %I:%M %p.")
        if bare in ("date", "today") or re.search(
                r"\b(today'?s date|what('s| is)( the)? date|current date|what day|which day)\b", low):
            return datetime.now().strftime("Today is %A, %d %B %Y.")

        m = re.match(r"(?:calculate|calc|what is)?\s*([\d\s.+\-*/%^()]+)$", low)
        if m and re.search(r"\d", m.group(1)):
            try:
                return f"{m.group(1).strip()} = {safe_math(m.group(1))}"
            except Exception:
                pass

        m = re.match(r"remember (?:that )?(.+?) (?:is|=) (.+)", t, re.I)
        if m:
            key = re.sub(r"^my\s+", "", m[1].strip(), flags=re.I)
            return self.need_owner(is_owner) or (self.mem.set(key, m[2]) or f"Saved: {key} is {m[2]}.")
        m = re.match(r"(?:what is|what's) my (.+?)\??$", t, re.I)
        if m:
            v = self.mem.get(m[1])
            return f"Your {m[1]} is {v}." if v else f"I don't know your {m[1]} yet."
        m = re.match(r"teach:\s*(.+?)\s*=>\s*(.+)", t, re.I)
        if m:
            return self.need_owner(is_owner) or (self.mem.teach(m[1], m[2]) or "Learned. Thank you.")

        m = re.match(r"(?:speak|language|talk in)\s+(\w+)", low)
        if m and m[1] in NAME_TO_CODE:
            self.lang = NAME_TO_CODE[m[1]]
            self.mem.set("language", self.lang)
            return f"Language set to {m[1]}."
        m = re.match(r"translate (.+) to (\w+)", t, re.I)
        if m and m[2].lower() in NAME_TO_CODE:
            r = translate(m[1], detect_lang(m[1]), NAME_TO_CODE[m[2].lower()])
            return r or "Install a language pack: pip install argostranslate"

        if low.startswith("list files"):
            return ", ".join(p.name for p in FILES.iterdir()) or "No files yet."
        m = re.match(r"read file (\S+)", t, re.I)
        if m:
            if (d := self.need_owner(is_owner)): return d
            try: return safe_path(m[1]).read_text(encoding="utf-8")[:2000]
            except Exception as e: return f"Cannot read: {e}"
        m = re.match(r"write file (\S+) (.+)", t, re.I | re.S)
        if m:
            if (d := self.need_owner(is_owner)): return d
            try:
                safe_path(m[1]).write_text(m[2], encoding="utf-8")
                return f"Written to {m[1]}."
            except Exception as e: return f"Cannot write: {e}"
        return None

    def ask_local_llm(self, text):
        """Local model through Ollama. No API key, no internet."""
        ctx = "\n".join(f"{r}: {x}" for r, x in self.mem.recent(6))
        body = json.dumps({"model": OLLAMA_MODEL, "stream": False,
                           "prompt": f"You are ULTRAN, a helpful personal AI.\n{ctx}\nuser: {text}\nultran:"}).encode()
        try:
            req = urllib.request.Request(OLLAMA_URL, body, {"Content-Type": "application/json"})
            return json.load(urllib.request.urlopen(req, timeout=60))["response"].strip()
        except Exception:
            return None


# ---------------------------------------------------------------- SPEECH
class Voice:
    def __init__(self):
        try:
            import pyttsx3
            self.tts = pyttsx3.init()
        except Exception:
            self.tts = None

    def speak(self, text, lang="en"):
        print("ULTRAN:", text)
        if not self.tts:
            return
        for v in self.tts.getProperty("voices"):
            blob = (v.name + " " + " ".join(map(str, getattr(v, "languages", [])))).lower()
            if lang in blob or LANG_NAMES.get(lang, "?") in blob:
                self.tts.setProperty("voice", v.id)
                break
        self.tts.say(text)
        self.tts.runAndWait()

    def listen(self, lang="en"):
        try:
            import sounddevice as sd
            from vosk import KaldiRecognizer, Model
        except ImportError:
            return input("YOU (voice libs missing): ")
        path = VOSK_DIR / lang
        if not path.exists():
            return input(f"YOU (put a Vosk model in {path}): ")
        rec = KaldiRecognizer(Model(str(path)), 16000)
        with sd.RawInputStream(samplerate=16000, blocksize=8000, dtype="int16", channels=1) as s:
            print("Listening...")
            while True:
                data, _ = s.read(4000)
                if rec.AcceptWaveform(bytes(data)):
                    text = json.loads(rec.Result()).get("text", "")
                    if text:
                        print("YOU:", text)
                        return text


# ------------------------------------------------------------------ MODES
def setup_owner(brain):
    if brain.owner.enrolled:
        return
    print("First run: create your owner profile.")
    import getpass
    brain.owner.enroll(input("Your name: "), getpass.getpass("Secret passphrase: "))


def login(brain):
    import getpass
    for _ in range(3):
        if brain.owner.login(getpass.getpass("Passphrase (blank = guest): ") or "\0"):
            face = brain.owner.verify_face()
            if face is False:
                print("Face did not match.")
                continue
            return True
        else:
            break
    return False


def run_chat(voice_mode=False):
    brain, voice = Brain(), Voice()
    setup_owner(brain)
    owner = login(brain)
    voice.speak(f"Welcome {brain.mem.get('owner_name')}." if owner else "Guest mode.", brain.lang)
    while True:
        text = voice.listen(brain.lang) if voice_mode else input("YOU: ")
        if text.lower() in ("exit", "quit", "bye"):
            voice.speak("Goodbye.", brain.lang)
            break
        voice.speak(brain.think(text, owner), brain.lang) if voice_mode else print("ULTRAN:", brain.think(text, owner))


def run_server():
    from flask import Flask, abort, jsonify, request, send_from_directory
    app, brain = Flask(__name__), Brain()

    @app.after_request
    def cors(r):
        r.headers["Access-Control-Allow-Origin"] = "https://ajhemanthkumar.github.io"
        r.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Token"
        r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        r.headers["Access-Control-Allow-Private-Network"] = "true"
        return r

    @app.route("/api/setup", methods=["POST"])
    def setup():
        d = request.get_json(force=True)
        if brain.owner.enrolled:
            return jsonify(error="Owner already set"), 403
        brain.owner.enroll(d["name"], d["passphrase"])
        return jsonify(ok=True)

    @app.route("/api/login", methods=["POST"])
    def do_login():
        t = brain.owner.login(request.get_json(force=True).get("passphrase", ""))
        return (jsonify(token=t), 200) if t else (jsonify(error="Wrong passphrase"), 401)

    @app.route("/api/command", methods=["POST", "OPTIONS"])
    def command():
        if request.method == "OPTIONS":
            return "", 204
        text = request.get_json(force=True).get("text", "")
        is_owner = request.headers.get("X-Token", "") in brain.owner.tokens
        return jsonify(reply=brain.think(text, is_owner), thoughts=brain.thoughts)

    @app.route("/api/file/<path:name>")
    def get_file(name):
        if request.args.get("token", "") not in brain.owner.tokens:
            abort(403)
        return send_from_directory(FILES, name)

    @app.route("/api/status")
    def status():
        return jsonify(core="online", owner_enrolled=brain.owner.enrolled, language=brain.lang)

    app.run(host="0.0.0.0", port=5000)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "chat"
    {"chat": run_chat, "voice": lambda: run_chat(True), "serve": run_server}.get(mode, run_chat)()
