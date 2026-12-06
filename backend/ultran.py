"""
ULTRAN Mobile - one Python file that runs directly on your phone (Termux).
No server, no website link, no API key, no pip installs (standard library only).

Run:    python ultran_mobile.py
Voice:  optional. Install the Termux:API app, then in Termux: pkg install termux-api
        After that, type  mic  to talk and ULTRAN will speak its replies.
"""
import ast, difflib, hashlib, hmac, json, operator, os, re, secrets, shutil
import sqlite3, subprocess, urllib.parse, urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(os.environ.get("ULTRAN_HOME") or Path(__file__).resolve().parent)
DB_PATH = BASE / "ultran_brain.db"          # same memory file as ultran.py
FILES = BASE / "ultran_files"
FILES.mkdir(exist_ok=True)

LANGS = {"english": "en", "hindi": "hi", "telugu": "te", "tamil": "ta", "kannada": "kn",
         "malayalam": "ml", "spanish": "es", "french": "fr", "german": "de", "arabic": "ar"}
WMO = {0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog",
       51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain",
       65: "heavy rain", 71: "light snow", 73: "snow", 75: "heavy snow", 80: "rain showers",
       81: "rain showers", 82: "heavy rain showers", 95: "thunderstorm",
       96: "thunderstorm with hail", 99: "thunderstorm with hail"}
VOICE_ON = True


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

    def log(self, role, text):
        self.db.execute("INSERT INTO history VALUES(?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"), role, text, "en"))
        self.db.commit()

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM history").fetchone()[0]

    def teach(self, q, a):
        self.db.execute("REPLACE INTO knowledge VALUES(?,?)", (q.lower().strip(), a.strip()))
        self.db.commit()

    def recall(self, q, cutoff=0.6):
        words = lambda s: set(re.sub(r"[^\w ]", "", s.lower()).split())
        a, best, score = words(q), None, 0
        for k, v in self.db.execute("SELECT q,a FROM knowledge").fetchall():
            b = words(k)
            s = len(a & b) / len(a | b) if (a | b) else 0
            if s > score:
                best, score = v, s
        return best if score >= cutoff else None


# ----------------------------------------------------------------- OWNER
class Owner:
    def __init__(self, mem):
        self.mem = mem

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
            return False
        salt = bytes.fromhex(self.mem.get("owner_salt"))
        h = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, 200_000).hex()
        return hmac.compare_digest(h, self.mem.get("owner_hash"))


# ------------------------------------------------- INTERNET SKILLS (free, no key)
def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "ULTRAN-Personal/1.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def weather(city):
    try:
        g = get_json("https://geocoding-api.open-meteo.com/v1/search?count=1&name="
                     + urllib.parse.quote(city))
        if not g.get("results"):
            return f"I could not find a city called {city}."
        p = g["results"][0]
        w = get_json("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
                     "&current=temperature_2m,apparent_temperature,relative_humidity_2m,"
                     "weather_code,wind_speed_10m&timezone=auto" % (p["latitude"], p["longitude"]))["current"]
        return (f"{p['name']}: {WMO.get(w['weather_code'], 'unsettled')}, {w['temperature_2m']} C "
                f"(feels like {w['apparent_temperature']} C), humidity {w['relative_humidity_2m']}%, "
                f"wind {w['wind_speed_10m']} km/h.")
    except Exception:
        return "I could not reach the weather service. Check your internet."


def wiki(q):
    try:
        s = get_json("https://en.wikipedia.org/w/api.php?action=opensearch&limit=1&format=json&search="
                     + urllib.parse.quote(q))
        if not s[1]:
            return None
        r = get_json("https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(s[1][0]))
        text = r.get("extract")
        return (". ".join(text.split(". ")[:2]).rstrip(".") + ". (Wikipedia)") if text else None
    except Exception:
        return None


def translate(text, code):
    try:
        r = get_json("https://api.mymemory.translated.net/get?q=" + urllib.parse.quote(text)
                     + "&langpair=en|" + code)
        return r["responseData"]["translatedText"]
    except Exception:
        return "I could not reach the translation service."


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
    if FILES.resolve() not in p.parents:
        raise PermissionError("Outside safe folder")
    return p


# ---------------------------------------------------------------- VOICE
def speak(text, lang="en"):
    if VOICE_ON and shutil.which("termux-tts-speak"):
        try:
            subprocess.run(["termux-tts-speak", "-l", lang, text], timeout=60)
        except Exception:
            pass


def listen():
    if not shutil.which("termux-speech-to-text"):
        print("ULTRAN: Voice needs the Termux:API app and: pkg install termux-api")
        return ""
    try:
        out = subprocess.run(["termux-speech-to-text"], capture_output=True, text=True, timeout=40)
        return out.stdout.strip()
    except Exception:
        return ""


# ----------------------------------------------------------------- BRAIN
class Brain:
    def __init__(self):
        self.mem = Memory()
        self.owner = Owner(self.mem)
        self.is_owner = False
        self.lang = self.mem.get("language") or "en"

    def denied(self):
        return None if self.is_owner else 'Access denied. Only my owner can do that. Type "login".'

    def think(self, text):
        self.mem.log("user", text)
        reply = (self.act(text.strip()) or self.mem.recall(text) or self.ask_wiki(text)
                 or "I do not know that yet. Teach me:  teach: <question> => <answer>")
        self.mem.log("ultran", reply)
        return reply

    def ask_wiki(self, text):
        bare = text.lower().strip(" ?.!")
        if re.search(r"\b(you|your|my|me|i)\b", bare) or len(bare.split()) > 8:
            return None
        topic = re.sub(r"^(who is|who was|what is|what are|what was|tell me about|define|explain)\s+(an?\s+|the\s+)?",
                       "", bare)
        return wiki(topic)

    def act(self, t):
        low = t.lower().replace("\u2019", "'")
        bare = low.strip(" ?.!")
        name = self.mem.get("owner_name") or "boss"

        if re.match(r"(hello|hi|hey|namaste)\b", low) and len(bare.split()) <= 4:
            return f"Hello {name if self.is_owner else 'there'}! ULTRAN is online."
        if re.search(r"your name|who are you|what are you", low):
            return "I am ULTRAN, your personal AI system. I run fully on this phone."
        if re.search(r"who am i|who is your owner|do you know me", low):
            return (f"You are {name}, my owner." if self.is_owner
                    else f"My owner is {name}. I cannot confirm you are them until you log in.")
        if re.search(r"\bstatus\b", low):
            return (f"Core online. Memory holds {self.mem.count()} messages. "
                    f"Language: {self.lang}. Owner: {'verified' if self.is_owner else 'guest'}.")

        if re.search(r"\b(weather|temperature|raining|forecast)\b", low):
            m = re.search(r"\b(?:in|at|for)\s+([a-zA-Z .'-]+?)\s*[?.!]*$", t, re.I)
            city = re.sub(r"\b(today|now|tonight|please|currently)\b", "", m.group(1) if m else "",
                          flags=re.I).strip() or self.mem.get("city")
            return weather(city) if city else (
                'Which city? Say "weather in Chennai", or save it once: remember that my city is Chennai')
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
            return self.denied() or (self.mem.set(key, m[2]) or f"Saved: {key.lower()} is {m[2]}.")
        m = re.match(r"(?:what is|what's) my (.+?)\??$", low)
        if m:
            v = self.mem.get(m[1])
            return f"Your {m[1]} is {v}." if v else f"I do not know your {m[1]} yet."
        m = re.match(r"teach:\s*(.+?)\s*=>\s*(.+)", t, re.I)
        if m:
            return self.denied() or (self.mem.teach(m[1], m[2]) or "Learned. Thank you.")

        m = re.match(r"(?:speak|language|talk in)\s+(\w+)", low)
        if m and m[1] in LANGS:
            self.lang = LANGS[m[1]]
            self.mem.set("language", self.lang)
            return f"Language set to {m[1]}. Spoken replies use it."
        m = re.match(r"translate (.+) to (\w+)$", t, re.I)
        if m and m[2].lower() in LANGS:
            return translate(m[1], LANGS[m[2].lower()])

        m = re.match(r"(?:generate|create|make|draw|compose)\s+(?:an?\s+|some\s+)?"
                     r"(image|picture|photo|video|music|song|melody|audio|voice|speech)\s*(?:of\s+)?(.*)$", t, re.I)
        if m:
            if re.match(r"audio|voice|speech", m[1], re.I) and m[2]:
                speak(m[2], self.lang)
                return "Speaking it now."
            return ("Images, video and music need a big AI model and a GPU computer. "
                    "A phone cannot run them. Use ultran_media.py on a PC.")

        if bare == "list files":
            return ", ".join(p.name for p in FILES.iterdir()) or "No files yet."
        m = re.match(r"read file (\S+)", t, re.I)
        if m:
            if self.denied():
                return self.denied()
            try:
                return safe_path(m[1]).read_text(encoding="utf-8")[:2000]
            except Exception as e:
                return f"Cannot read: {e}"
        m = re.match(r"write file (\S+) (.+)", t, re.I | re.S)
        if m:
            if self.denied():
                return self.denied()
            try:
                safe_path(m[1]).write_text(m[2], encoding="utf-8")
                return f"Written to {m[1]}."
            except Exception as e:
                return f"Cannot write: {e}"
        return None


# ------------------------------------------------------------------ APP
def ask_login(b):
    if not b.owner.enrolled:
        return False
    for _ in range(3):
        pw = input("Passphrase (blank = guest): ").strip()
        if not pw:
            return False
        if b.owner.login(pw):
            return True
        print("ULTRAN: Wrong passphrase.")
    return False


def main():
    global VOICE_ON
    b = Brain()
    if not b.owner.enrolled:
        print("First run: create your owner profile. (Typing is visible on this phone.)")
        name = input("Your name: ").strip()
        pw = input("Secret passphrase: ").strip()
        if name and pw:
            b.owner.enroll(name, pw)
    b.is_owner = ask_login(b)
    greeting = (f"Welcome {b.mem.get('owner_name')}. ULTRAN is online." if b.is_owner
                else "Guest mode. Type login to unlock owner features.")
    print("ULTRAN:", greeting)
    speak(greeting, b.lang)
    print("Commands: mic, voice on/off, login, logout, exit")
    while True:
        try:
            text = input("YOU: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        low = text.lower()
        if not text:
            continue
        if low in ("exit", "quit", "bye"):
            break
        if low == "login":
            b.is_owner = ask_login(b)
            print("ULTRAN:", "Owner verified." if b.is_owner else "Still in guest mode.")
            continue
        if low == "logout":
            b.is_owner = False
            print("ULTRAN: Logged out. Guest mode.")
            continue
        if low in ("voice on", "voice off"):
            VOICE_ON = low.endswith("on")
            print("ULTRAN: Spoken replies are", "on." if VOICE_ON else "off.")
            continue
        if low == "mic":
            text = listen()
            if not text:
                print("ULTRAN: I did not hear anything.")
                continue
            print("YOU:", text)
        reply = b.think(text)
        print("ULTRAN:", reply)
        speak(reply, b.lang)
    print("ULTRAN: Goodbye.")


if __name__ == "__main__":
    main()

