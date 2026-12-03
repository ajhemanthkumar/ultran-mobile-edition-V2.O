// ===== 1. BACKEND SETTINGS =====
// Python "serve" mode run aagura URL inga podunga (https venum)
const BACKEND = "https://YOUR-HOST";   // test on computer: "http://localhost:5000"

const chat = document.getElementById('chat');
const input = document.getElementById('msg');
const micBtn = document.getElementById('mic-btn');

// ===== 2. OWNER LOGIN (passphrase) =====
let token = localStorage.getItem('ultran_token') || "";

async function ownerLogin() {
  const pass = prompt('Owner passphrase (Cancel = guest):');
  if (!pass) return;
  try {
    const res = await fetch(BACKEND + "/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ passphrase: pass })
    });
    const data = await res.json();
    if (data.token) {
      token = data.token;
      localStorage.setItem('ultran_token', token);
      add('ULTRAN: Owner verified. Welcome boss.', 'ai');
    } else {
      add('ULTRAN: Wrong passphrase. Guest mode.', 'ai');
    }
  } catch (e) {
    add('ULTRAN: Backend not reachable.', 'ai');
  }
}
if (!token) ownerLogin();

// ===== 3. PYTHON BRAIN (no API key) =====
async function callBrain(text) {
  const res = await fetch(BACKEND + "/api/command", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Token": token },
    body: JSON.stringify({ text })
  });
  const data = await res.json();
  return data.reply;
}

async function askBrain(p) {
  add('ULTRAN: Thinking...', 'ai');
  try {
    const reply = await callBrain(p);
    chat.lastChild.innerText = 'ULTRAN: ' + reply;
    speak(reply);
  } catch (e) {
    chat.lastChild.innerText = 'ULTRAN: ERROR - backend not connected';
  }
}

// ===== 4. SPEECH RECOGNITION =====
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
const rec = new SR();
rec.lang = 'en-US'; // Telugu: 'te-IN', Tamil: 'ta-IN', Hindi: 'hi-IN'
rec.onresult = (e) => {
  const t = e.results[0][0].transcript;
  add('YOU: ' + t, 'user');
  askBrain(t);
};
micBtn.onclick = () => {
  rec.start();
  micBtn.innerText = 'LISTENING...';
};
rec.onend = () => {
  micBtn.innerText = '🎙️';
};

// ===== 5. TEXT-TO-SPEECH =====
let voices = [];
function loadVoices() {
  voices = speechSynthesis.getVoices();
}
loadVoices();
speechSynthesis.onvoiceschanged = loadVoices;

function speak(t) {
  const u = new SpeechSynthesisUtterance(t);
  u.rate = 1.05;
  u.pitch = 0.85;
  const v = voices.find(v => v.lang.startsWith('en'));
  if (v) u.voice = v;
  speechSynthesis.speak(u);
}

// ===== 6. TEXT SEND BUTTON =====
document.getElementById('send').onclick = () => {
  const t = input.value.trim();
  if (!t) return;
  add('YOU: ' + t, 'user');
  input.value = '';
  askBrain(t);
};

function add(t, w) {
  const d = document.createElement('div');
  d.className = 'msg ' + w;
  d.innerText = t;
  chat.appendChild(d);
  chat.scrollTop = chat.scrollHeight;
}
