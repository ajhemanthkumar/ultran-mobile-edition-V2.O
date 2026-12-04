"""
ULTRAN media module - generate images, audio, music and video OFFLINE.
No API key. Models download once from Hugging Face (free), then run locally.

Install:
  pip install torch diffusers transformers accelerate scipy pyttsx3 moviepy
  (a NVIDIA GPU with 6GB+ VRAM makes this fast; CPU works but is slow)

Chat commands (owner only):
  generate image of a red dragon over mountains
  generate audio hello this is ULTRAN        (speech)
  generate music calm piano melody
  generate video of a sunrise over the sea   (slideshow + narration)
"""
import re
import time
from pathlib import Path

OUT = Path(__file__).parent / "ultran_files" / "media"
OUT.mkdir(parents=True, exist_ok=True)

_pipes = {}


def _path(prefix, ext):
    return OUT / f"{prefix}_{int(time.time())}.{ext}"


def _rel(p):
    return f"media/{p.name}"


# ---------------------------------------------------------------- IMAGE
def gen_image(prompt, save_to=None):
    try:
        import torch
        from diffusers import AutoPipelineForText2Image
    except ImportError:
        return None, "Install: pip install torch diffusers transformers accelerate"
    if "img" not in _pipes:
        gpu = torch.cuda.is_available()
        pipe = AutoPipelineForText2Image.from_pretrained(
            "stabilityai/sd-turbo",
            torch_dtype=torch.float16 if gpu else torch.float32)
        _pipes["img"] = pipe.to("cuda" if gpu else "cpu")
    image = _pipes["img"](prompt, num_inference_steps=2, guidance_scale=0.0).images[0]
    p = save_to or _path("image", "png")
    image.save(p)
    return p, None


# ---------------------------------------------------------------- AUDIO
def gen_speech(text, save_to=None):
    try:
        import pyttsx3
    except ImportError:
        return None, "Install: pip install pyttsx3"
    p = save_to or _path("speech", "wav")
    engine = pyttsx3.init()
    engine.save_to_file(text, str(p))
    engine.runAndWait()
    return p, None


def gen_music(prompt):
    try:
        import scipy.io.wavfile as wavfile
        import torch
        from transformers import AutoProcessor, MusicgenForConditionalGeneration
    except ImportError:
        return None, "Install: pip install torch transformers scipy"
    if "music" not in _pipes:
        proc = AutoProcessor.from_pretrained("facebook/musicgen-small")
        model = MusicgenForConditionalGeneration.from_pretrained("facebook/musicgen-small")
        _pipes["music"] = (proc, model)
    proc, model = _pipes["music"]
    inputs = proc(text=[prompt], padding=True, return_tensors="pt")
    audio = model.generate(**inputs, max_new_tokens=512)   # about 10 seconds
    rate = model.config.audio_encoder.sampling_rate
    p = _path("music", "wav")
    wavfile.write(str(p), rate, audio[0, 0].cpu().numpy())
    return p, None


# ---------------------------------------------------------------- VIDEO
def gen_video(prompt):
    """Slideshow video: 4 generated images + spoken narration.
    (True text-to-video models need a big GPU; this works on modest hardware.)"""
    try:
        try:
            from moviepy import AudioFileClip, ImageClip, concatenate_videoclips
        except ImportError:
            from moviepy.editor import AudioFileClip, ImageClip, concatenate_videoclips
    except ImportError:
        return None, "Install: pip install moviepy"

    styles = ["wide shot", "close up", "cinematic lighting", "dramatic sky"]
    frames = []
    for s in styles:
        img, err = gen_image(f"{prompt}, {s}")
        if err:
            return None, err
        frames.append(str(img))

    voice, _ = gen_speech(prompt)
    clips = [ImageClip(f, duration=3) for f in frames]
    video = concatenate_videoclips(clips)
    if voice and Path(voice).exists():
        audio = AudioFileClip(str(voice))
        video = (video.with_audio(audio) if hasattr(video, "with_audio")
                 else video.set_audio(audio))
    p = _path("video", "mp4")
    video.write_videofile(str(p), fps=12, codec="libx264", audio_codec="aac", logger=None)
    return p, None


# ------------------------------------------------------------- DISPATCH
PATTERNS = [
    ("image", r"(?:generate|create|make|draw)\s+(?:an?\s+)?(?:image|picture|photo)\s*(?:of\s+)?(.+)"),
    ("video", r"(?:generate|create|make)\s+(?:an?\s+)?video\s*(?:of\s+)?(.+)"),
    ("music", r"(?:generate|create|make|compose)\s+(?:some\s+)?(?:music|song|melody)\s*(?:of\s+)?(.+)"),
    ("audio", r"(?:generate|create|make)\s+(?:an?\s+)?(?:audio|voice|speech)\s*(?:of\s+)?(.+)"),
]


def parse(text):
    """Return (kind, prompt) if the text is a media request, else None."""
    for kind, pat in PATTERNS:
        m = re.match(pat, text.strip(), re.I)
        if m:
            return kind, m.group(1).strip()
    return None


def run(kind, prompt, lang="en"):
    fn = {"image": gen_image, "video": gen_video,
          "music": gen_music, "audio": gen_speech}[kind]
    try:
        path, err = fn(prompt)
    except Exception as e:                      # model/GPU problems
        return f"Could not generate {kind}: {e}"
    if err:
        return err
    return f"{kind.capitalize()} ready. FILE: {_rel(Path(path))}"
