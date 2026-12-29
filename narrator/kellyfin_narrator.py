#!/usr/bin/env python3
"""Kellyfin narration worker (thuyết minh).

Runs in the film-sub compose next to Whisper, Argos and VieNeu, and polls Kellyfin for jobs. The original sound
comes from Kellyfin. Each job carries a pipeline graph (Kellyfin's pipeline.rs) run in four stages:
  1. subtitles: the video's own, Whisper ("auto": Argos detects the language), or OCR of burned-in subtitles;
  2. translation (Argos) into the languages the graph asks for, unless the video has them;
  3. voices on the subtitle timeline: VieNeu (Vietnamese) or edge-tts (any language, needs Internet);
  4. mux — on the Kellyfin server: the worker uploads each voice alone (FLAC) and takes the next video at once,
     while Kellyfin mixes the voice over the ducked original sound from the video file.
Subtitles and tracks go back to Kellyfin, which offers them as extra subtitle / audio tracks. Every step that needs a
service checks it first and fails the job with a clear message when it does not answer.

It reaches Kellyfin itself (Kellyfin never calls it or the services) and reports, with every poll, whether the
services answer; Settings -> Narration shows that report.

Environment: KELLYFIN_URL, KELLYFIN_NARRATOR_TOKEN (Settings -> Narration), FILMSUB_URL (http://nginx: the film-sub
compose's nginx), WORKER_NAME, POLL_SECONDS (15), WORK_DIR, TRANSLATE_WORKERS (6), EDGE_TTS_PARALLEL (12).
"""
import asyncio
import base64
import contextlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from difflib import SequenceMatcher

import numpy as np
import requests

SERVER = os.environ["KELLYFIN_URL"].rstrip("/")
TOKEN = os.environ["KELLYFIN_NARRATOR_TOKEN"]
NAME = os.environ.get("WORKER_NAME") or socket.gethostname()
POLL = int(os.environ.get("POLL_SECONDS", "15"))
FILMSUB = (os.environ.get("FILMSUB_URL") or "http://nginx").rstrip("/")
WORK = os.environ.get("WORK_DIR") or tempfile.gettempdir()
TRANSLATE_WORKERS = int(os.environ.get("TRANSLATE_WORKERS", "6"))
EDGE_PARALLEL = int(os.environ.get("EDGE_TTS_PARALLEL", "12"))
WHISPER_MODEL = os.environ.get("WHISPER_MODEL") or "medium"  # baked into the Whisper image: tiny, small, medium
WHISPER_TIMEOUT = int(os.environ.get("WHISPER_TIMEOUT") or 4 * 3600)  # seconds per video (a CPU takes long)
EDGE_RETRIES = int(os.environ.get("EDGE_TTS_RETRIES") or 3)  # more rounds over the lines edge-tts failed on, after the first pass
EDGE_TIMEOUT = int(os.environ.get("EDGE_TTS_TIMEOUT") or 20)  # seconds per line; a line Microsoft holds open forever is failed, not hung
WORKER_JOBS = int(os.environ.get("WORKER_JOBS") or 3)  # hard cap on videos worked on at once; Kellyfin's Settings → Narration sets the actual limit (default: one at a time)
SR = 48000

# Google Translate TTS (client=tw-ob, 200 chars a request): the stand-in when Microsoft throttles or drops edge-tts.
GOOGLE_TTS = "https://translate.google.com/translate_tts"
GOOGLE_MAX = 200
GOOGLE_TL = {"vi": "vi", "zh": "zh-CN", "en": "en", "ja": "ja", "ko": "ko", "de": "de", "fr": "fr", "es": "es", "it": "it", "pt": "pt", "ru": "ru", "th": "th", "id": "id", "ms": "ms"}
GOOGLE_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


def synth_google(text, tl, out):
    """One line via Google Translate TTS, in pieces of at most 200 chars joined onto one mp3. Raises JobError on failure."""
    pieces = [text]
    if len(text) > GOOGLE_MAX:
        pieces, cur = [], ""
        for word in text.split(" "):
            piece = f"{cur} {word}".strip()
            if len(piece) > GOOGLE_MAX:
                pieces.append(cur)
                cur = word
            else:
                cur = piece
        pieces.append(cur)
    with open(out, "wb") as f:
        for piece in pieces:
            for attempt in (1, 2, 3):
                r = requests.get(GOOGLE_TTS, params={"ie": "UTF-8", "client": "tw-ob", "tl": GOOGLE_TL.get(tl, tl), "q": piece},
                                 headers={"User-Agent": GOOGLE_UA}, timeout=30)
                if r.status_code == 200 and r.content:
                    f.write(r.content)
                    break
                time.sleep([1, 4, 10][attempt - 1])
            else:
                raise JobError(f"google-tts failed on: {piece[:40]}")
    if os.path.getsize(out) == 0:
        raise JobError("google-tts gave no audio")

# One video at a time in each of these (they are heavy), so while one video is read aloud (edge-tts, mostly waiting
# for the Internet) the next can already be in OCR, Whisper or translation.
RES = {name: threading.Lock() for name in ("whisper", "ocr", "translate", "vieneu", "zerotts")}
# edge-tts lines in flight, over every video and voice at once: Microsoft refuses a flood of connections.
EDGE_SLOTS = threading.Semaphore(EDGE_PARALLEL)


def log(*a):
    print(time.strftime("%F %T"), *a, flush=True)


class JobError(Exception):
    """A failure worth showing in Settings as is."""


class JobCancelled(Exception):
    """The job was deleted or paused in Settings: stop, leave nothing behind, report nothing."""


# ---------- Kellyfin ----------

kf = requests.Session()
kf.headers["X-Narrator-Token"] = TOKEN


def kf_url(path):
    return f"{SERVER}/api{path}"


def retried(fn):
    """Kellyfin may restart (an update) while a job runs: try again for about a minute before giving up."""
    def run(*a, **kw):
        for attempt in range(6):
            try:
                return fn(*a, **kw)
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt == 5:
                    raise JobError(f"Kellyfin does not answer: {e}") from e
                time.sleep(10)
    return run


@retried
def kf_json(method, path, body=None):
    r = kf.request(method, kf_url(path), json=body, timeout=60)
    r.raise_for_status()
    return r.json() if r.content else None


@retried
def kf_download(path, dest):
    with kf.get(kf_url(path), stream=True, timeout=(30, 600)) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)


@retried
def kf_upload(jid, name, src):
    with open(src, "rb") as f:
        kf.put(kf_url(f"/narrator/jobs/{jid}/files/{name}"), data=f, timeout=(30, 1800)).raise_for_status()


# ---------- subtitles ----------

TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def parse_srt(text):
    """[(start, end, text)] in seconds."""
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "").strip()):
        lines = block.splitlines()
        i = next((k for k, l in enumerate(lines) if "-->" in l), None)
        m = TIME.search(lines[i]) if i is not None else None
        body = " ".join(l.strip() for l in lines[i + 1:] if l.strip()) if m else ""
        if not body:
            continue
        g = [int(x) for x in m.groups()]
        cues.append((g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000, g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000, body))
    return cues


def stamp(t):
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def write_srt(cues, path):
    with open(path, "w", encoding="utf-8") as f:
        for n, (s, e, t) in enumerate(cues, 1):
            f.write(f"{n}\n{stamp(s)} --> {stamp(e)}\n{t}\n\n")


# ---------- film-sub services (each checked before use) ----------

def need(base, path, what):
    try:
        r = requests.get(f"{base}{path}", timeout=15)
        r.raise_for_status()
        return r
    except Exception as e:
        raise JobError(f"{what} at {base}{path} does not answer: {e}") from e


WHISPER_RETRY = (502, 503, 504)  # nginx answers these while the service restarts (an update) or is too busy to answer


def whisper(base, audio, lang, tmp, alive=lambda: None):
    for attempt in range(1, 9):
        try:
            requests.get(f"{base}/whisper/health", timeout=15).raise_for_status()
            break
        except requests.Timeout:
            # A service that has not been fixed (see whisper/server.py) answers nothing while it transcribes, e.g. a run an
            # earlier, deleted job left behind: the request below queues behind it. Failing the job here would only lose its place.
            log("Whisper does not answer /health: it is busy with another run, waiting for it")
            break
        except (requests.ConnectionError, requests.HTTPError) as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code is not None and code not in WHISPER_RETRY:
                raise JobError(f"Whisper at {base}/whisper/health does not answer: {e}") from e
            if attempt == 8:  # ~2 minutes: not an update, it is down
                raise JobError(f"Whisper at {base}/whisper/health does not answer: {e}") from e
            log(f"Whisper is restarting or unreachable ({code or 'no connection'}), waiting ({attempt}/8)")
            time.sleep(15)
            alive()
        except Exception as e:
            raise JobError(f"Whisper at {base}/whisper/health does not answer: {e}") from e
    wav = os.path.join(tmp, "speech.wav")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", audio, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav],
                   check=True)

    def post(rid):
        with open(wav, "rb") as f:  # rid lets us stop this run in the service (whisper/server.py)
            return requests.post(f"{base}/whisper/v1/transcribe", headers={"X-Request-Id": rid},
                                 files={"file": ("speech.wav", f, "audio/wav")},
                                 data={"model": WHISPER_MODEL, "language": lang}, timeout=WHISPER_TIMEOUT)

    def stop(rid):
        try:  # a run nobody wants must not keep the CPU (a service without /v1/cancel answers 404: nothing to do)
            requests.post(f"{base}/whisper/v1/cancel/{rid}", timeout=10)
        except requests.RequestException:
            pass

    ex = ThreadPoolExecutor(1)
    rid = None
    try:
        for attempt in (1, 2, 3):
            rid = uuid.uuid4().hex
            fut = ex.submit(post, rid)
            r, err = None, None
            while True:
                try:
                    r = fut.result(timeout=15)
                    break
                except FutureTimeout:
                    alive()  # raises JobCancelled when the job was deleted or paused
                except requests.ConnectionError as e:  # nginx or the service restarted under the request
                    err = e
                    break
            if err is None and r.status_code not in WHISPER_RETRY:
                break
            if attempt == 3:
                break
            log(f"Whisper {'connection lost' if err else f'answered {r.status_code}'}, asking again in 30 s ({attempt}/3)")
            stop(rid)  # if the service still has the first one, it must not run twice
            for _ in range(2):
                time.sleep(15)
                alive()
        if err is not None:
            raise JobError(f"Whisper connection lost: {err}") from err
    except JobCancelled:
        if rid:
            stop(rid)
        raise
    finally:
        ex.shutdown(wait=False)
    r.raise_for_status()
    cues = dedupe(parse_srt(r.text))
    if not cues:
        raise JobError("Whisper found no speech in this video")
    return cues


def dedupe(cues, similar=0.6, window=3, gap=10.0):
    """Whisper often hears one line two or three times in a row with a character or two changed. A line more than
    60 % like one of the last few kept (and close in time) is dropped; the kept one stays on screen until it ends."""
    out = []
    for s, e, t in cues:
        key = re.sub(r"\W+", " ", t.lower()).strip()
        for k in range(len(out) - 1, max(-1, len(out) - 1 - window), -1):
            ps, pe, pt = out[k]
            if s - pe <= gap and SequenceMatcher(None, re.sub(r"\W+", " ", pt.lower()).strip(), key).ratio() > similar:
                out[k] = (ps, max(pe, e), pt)
                break
        else:
            out.append((s, e, t))
    return out


def levenshtein(a, b):
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


REPEAT_SIMILAR = 0.7  # "Alex" / "Aiex": 1 - 1/4 = 0.75
REPEAT_GAP = 1.0  # seconds between the two lines at most
PART_GAP = 0.5  # a two-line caption read half first: the half, then the whole line, back to back
PART_MIN = 6  # characters of the half at least


def merge_repeats(cues):
    """The "dedup" node: OCR reads one caption a little differently from frame to frame, so a line comes out two or
    three times in a row. Neighbours whose text (lowercased, punctuation dropped) has a Levenshtein similarity
    1 - dist / max(len) >= REPEAT_SIMILAR and that are at most REPEAT_GAP apart become one line spanning both, with
    the longer text; so do neighbours at most PART_GAP apart where one text holds the other (a two-line caption OCR
    first read one line of)."""
    def norm(t):
        return " ".join(re.sub(r"[^\w\s]", " ", t.lower()).split())

    out = []
    for s, e, t in cues:
        if out:
            ps, pe, pt = out[-1]
            a, b = norm(pt), norm(t)
            alike = s - pe <= REPEAT_GAP and a and b and 1 - levenshtein(a, b) / max(len(a), len(b)) >= REPEAT_SIMILAR
            part = s - pe <= PART_GAP and min(len(a), len(b)) >= PART_MIN and (a in b or b in a)
            if alike or part:
                out[-1] = (ps, max(pe, e), t if len(b) > len(a) else pt)
                continue
        out.append((s, e, t))
    return out


def argos_code(base, lang):
    """Argos' code for a language ("zh" is "zh-Hans" there); a clear error when no model is loaded for it."""
    codes = [l["code"] for l in need(base, "/translate/languages", "Argos").json()]
    code = lang if lang in codes else next((c for c in codes if c.split("-")[0] == lang), None)
    if not code:
        raise JobError(f"Argos has no {lang} model (it offers {', '.join(codes)}; add it to LT_LOAD_ONLY in film-sub)")
    return code


def detect(base, cues):
    """Spoken language of Whisper's text (it does not say which one it heard)."""
    need(base, "/translate/languages", "Argos")
    sample = " ".join(c[2] for c in cues[: min(len(cues), 40)])[:2000]
    r = requests.post(f"{base}/translate/detect", json={"q": sample}, timeout=60)
    r.raise_for_status()
    found = r.json()
    if not found:
        raise JobError("Argos could not tell the spoken language; set it when queueing")
    return found[0]["language"].split("-")[0]


def translate(base, cues, source, lang, on_progress):
    if not cues:
        raise JobError(f"the {source} subtitles are empty — no lines to translate")
    src, target = argos_code(base, source), argos_code(base, lang)
    s = requests.Session()
    done = [0]

    def one(cue):
        r = s.post(f"{base}/translate/translate", json={"q": cue[2], "source": src, "target": target, "format": "text"},
                   timeout=120)
        r.raise_for_status()
        done[0] += 1
        if done[0] % 25 == 0:
            on_progress(done[0] / len(cues))
        return (cue[0], cue[1], (r.json().get("translatedText") or "").strip() or cue[2])

    ex = ThreadPoolExecutor(TRANSLATE_WORKERS)
    try:
        out = list(ex.map(one, cues))
    finally:
        ex.shutdown(wait=True, cancel_futures=True)  # a stopped job does not send the rest
    if all(a[2] == b[2] for a, b in zip(out, cues)):
        raise JobError(f"Argos returned the {source} text unchanged for {lang}")
    return out


class VieNeu:
    """Gradio HTTP API of VieNeu-TTS; nginx balances two instances, so one session keeps the sticky cookie."""

    def __init__(self, base):
        self.base = f"{base}/gradio_api"
        self.s = requests.Session()

    def run(self, endpoint, data, on_progress=None):
        r = self.s.post(f"{self.base}/call{endpoint}", json={"data": data}, timeout=60)
        r.raise_for_status()
        eid = r.json()["event_id"]
        event = None
        with self.s.get(f"{self.base}/call{endpoint}/{eid}", stream=True, timeout=(60, 900)) as st:
            st.raise_for_status()
            for raw in st.iter_lines(decode_unicode=True):
                line = (raw or "").strip()
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    try:
                        payload = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        payload = line[5:].strip()
                    if event == "complete":
                        return payload if isinstance(payload, list) else [payload]
                    if event == "error":
                        raise JobError(f"VieNeu: {payload}")
                    if event == "generating" and on_progress and isinstance(payload, list) and len(payload) > 1:
                        m = re.search(r"(\d+)\s*/\s*(\d+)", str(payload[1]))
                        if m and int(m.group(2)):
                            on_progress(int(m.group(1)) / int(m.group(2)))
        raise JobError("VieNeu ended without a result")

    def voices(self):
        out = self.run("/_srt_voices", [])
        return [c[1] if isinstance(c, list) else c for c in (out[0] or {}).get("choices") or []]

    def speak(self, srt, voice, dest, on_progress):
        with open(srt, "rb") as f:
            r = self.s.post(f"{self.base}/upload", params={"upload_id": uuid.uuid4().hex},
                            files={"files": ("narration.srt", f, "application/x-subrip")}, timeout=60)
        r.raise_for_status()
        file_arg = {"path": r.json()[0], "orig_name": "narration.srt", "meta": {"_type": "gradio.FileData"}}
        out = self.run("/wrapper_2", [file_arg, voice, True, "wav", True, 32], on_progress)
        audio = out[0] if out else None
        if not isinstance(audio, dict):
            raise JobError(f"VieNeu returned no audio: {out[1] if len(out) > 1 else out}")
        url = audio.get("url") or f"{self.base}/file={audio['path']}"
        with self.s.get(url, stream=True, timeout=(60, 600)) as d:
            d.raise_for_status()
            with open(dest, "wb") as f:
                for chunk in d.iter_content(1 << 20):
                    f.write(chunk)


VIENEU_CHUNK = 32  # lines per VieNeu call: one GPU batch


def write_wav(path, a):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(a.tobytes())


VIENEU3_PARALLEL = 16  # the PC's VieNeu lite has 16 seats


def vieneu3_has(base, voice):
    """The PC's VieNeu v3 Turbo lite (film-sub nginx /vieneu3/) is up and has this voice."""
    try:
        return voice in requests.get(f"{base}/vieneu3/v1/voices", timeout=5).json()["voices"]
    except Exception:
        return False


def vieneu3_pcm(base, text, voice):
    """One line from VieNeu lite, as 48 kHz mono int16 samples."""
    r = requests.post(f"{base}/vieneu3/v1/audio/speech", json={"input": text, "voice": voice, "response_format": "pcm"},
                      timeout=600)
    r.raise_for_status()
    return np.frombuffer(r.content[: len(r.content) // 2 * 2], dtype=np.int16)


def vieneu3_lines(base, todo, voice, voice_dir, on_progress):
    """Every line its own request, 16 at once (one per seat)."""
    def one(item):
        i, text = item
        try:
            write_wav(os.path.join(voice_dir, f"{i:05}.wav"), vieneu3_pcm(base, text, voice))
        except Exception as e:
            return text, e

    failed = []
    with ThreadPoolExecutor(VIENEU3_PARALLEL) as ex:
        for n, err in enumerate(ex.map(one, todo), 1):
            if err:
                failed.append(err)
            if n % 16 == 0:
                on_progress(n / len(todo))
    if len(failed) > max(3, len(todo) // 10):
        raise JobError(f"VieNeu lite failed on {len(failed)} of {len(todo)} lines, e.g. {failed[0][0][:40]!r}: {failed[0][1]}")
    if failed:
        log(f"VieNeu lite skipped {len(failed)} lines: {[t[:30] for t, _ in failed]}")


def vieneu_lines(base, cues, voice, voice_dir, on_progress):
    """VieNeu reads every line into its own clip (<voice_dir>/<i>.wav): the PC's lite server when it is up, otherwise
    the Gradio one (mini CPU). Neither Gradio VieNeu backend fits a line to its slot
    (the GPU one pushes the next lines later, the CPU one lays them over each other), so the lines go in on a padded
    timeline, a slot far longer than the line can take, and are cut back out; place_lines() fits them."""
    todo = [(i, c[2]) for i, c in enumerate(cues) if speakable(c[2])]
    if vieneu3_has(base, voice):
        return vieneu3_lines(base, todo, voice, voice_dir, on_progress)
    try:
        vn = VieNeu(base)
        voices = vn.voices()
    except JobError:
        raise
    except Exception as e:
        raise JobError(f"VieNeu at {base} does not answer: {e}") from e
    if not voices:
        raise JobError("VieNeu has no model loaded (load it in its web UI)")
    if voice not in voices:
        raise JobError(f"VieNeu has no voice {voice!r}; it offers: {', '.join(voices)}")
    srt, wav = os.path.join(voice_dir, "chunk.srt"), os.path.join(voice_dir, "chunk.wav")
    for k in range(0, len(todo), VIENEU_CHUNK):
        part = todo[k:k + VIENEU_CHUNK]
        at, t = [], 0.0
        for _, text in part:
            at.append(t)
            t += max(8.0, 0.3 * len(text))  # VieNeu reads ~15 characters a second: room for 3x that
        write_srt([(a, a + 1, text) for a, (_, text) in zip(at, part)], srt)
        vn.speak(srt, voice, wav, lambda f, k=k, m=len(part): on_progress((k + f * m) / len(todo)))
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", wav, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
                           capture_output=True, check=True)
        x = np.frombuffer(r.stdout[: len(r.stdout) // 2 * 2], dtype=np.int16)
        for (i, _), a, b in zip(part, at, at[1:] + [t]):
            clip = x[int(a * SR): int(b * SR)]
            loud = np.flatnonzero(np.abs(clip.astype(np.int32)) > 64)
            if len(loud):  # the slot's silent tail cut off, 50 ms of the voice's own decay kept
                write_wav(os.path.join(voice_dir, f"{i:05}.wav"), clip[: loud[-1] + 1 + SR // 20])
        on_progress(min(k + VIENEU_CHUNK, len(todo)) / len(todo))


VIFAST_VOICE = "Ngọc Huyền"  # ViFast's only voice; VieNeu reads ViFast's English words in the same one
VIFAST_PARALLEL = 4


def vieneu_say(base, text):
    """One short piece read by VieNeu (lite on the PC, else Gradio), as wav bytes."""
    if vieneu3_has(base, VIFAST_VOICE):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes(vieneu3_pcm(base, text, VIFAST_VOICE).tobytes())
        return buf.getvalue()
    with tempfile.TemporaryDirectory() as d:
        srt, wav = os.path.join(d, "en.srt"), os.path.join(d, "en.wav")
        write_srt([(0.0, 1.0, text)], srt)
        VieNeu(base).speak(srt, VIFAST_VOICE, wav, lambda f: None)
        with open(wav, "rb") as f:
            return f.read()


def vifast_line(base, text, out):
    """One line with ViFast; English words it cannot read go to VieNeu in the same voice and are joined back seamlessly
    (NextKloud's TTS does the same). The split or VieNeu failing: ViFast reads the whole line."""
    def call(path, body):
        r = requests.post(f"{base}/vifast{path}", json=body, timeout=600)
        r.raise_for_status()
        return r

    wav = None
    try:
        runs = call("/split", {"text": text}).json()["runs"]
        if any(k == "en" for k, _ in runs):
            parts = [{"wav": base64.b64encode(vieneu_say(base, t) if k == "en" else call("/synthesize", {"text": t}).content).decode(),
                      "text": t, "kind": k} for k, t in runs]
            wav = call("/join", {"parts": parts}).content
    except Exception:
        wav = None
    with open(out, "wb") as f:
        f.write(wav or call("/synthesize", {"text": text}).content)


ZEROTTS_VOICE = "maichi"  # Mai Chi


def zerotts_lines(base, cues, voice_dir, on_progress):
    """ZeroTTS (Mai Chi; only on the PC's GPU, film-sub's nginx has no other machine for it) reads every line into its
    own clip (<voice_dir>/<i>.wav), one after the other: the server reads one piece at a time anyway."""
    try:
        requests.get(f"{base}/zerotts/health", timeout=8).raise_for_status()
    except Exception as e:
        raise JobError(f"ZeroTTS (the PC's GPU) does not answer: {e}") from e
    todo = [(i, c[2]) for i, c in enumerate(cues) if speakable(c[2])]
    failed = []
    for n, (i, text) in enumerate(todo, 1):
        try:
            r = requests.post(f"{base}/zerotts/synthesize", json={"text": text, "voice": ZEROTTS_VOICE}, timeout=900)
            r.raise_for_status()
            with open(os.path.join(voice_dir, f"{i:05}.wav"), "wb") as f:
                f.write(r.content)
        except Exception as e:
            failed.append((text, e))
        if n % 10 == 0:
            on_progress(n / len(todo))
    if len(failed) > max(3, len(todo) // 10):
        raise JobError(f"ZeroTTS failed on {len(failed)} of {len(todo)} lines, e.g. {failed[0][0][:40]!r}: {failed[0][1]}")
    if failed:
        log(f"ZeroTTS skipped {len(failed)} lines: {[t[:30] for t, _ in failed]}")


def vifast_lines(base, cues, voice_dir, on_progress):
    """ViFast reads every line into its own clip (<voice_dir>/<i>.wav), a few at once."""
    todo = [(i, c[2]) for i, c in enumerate(cues) if speakable(c[2])]
    done, failed = [0], []

    def one(i, text):
        try:
            vifast_line(base, text, os.path.join(voice_dir, f"{i:05}.wav"))
        except Exception as e:
            failed.append((text, e))
        done[0] += 1
        if done[0] % 20 == 0:
            on_progress(done[0] / len(todo))

    with ThreadPoolExecutor(VIFAST_PARALLEL) as pool:
        list(pool.map(lambda p: one(*p), todo))
    if len(failed) > max(3, len(todo) // 10):
        raise JobError(f"ViFast failed on {len(failed)} of {len(todo)} lines, e.g. {failed[0][0][:40]!r}: {failed[0][1]}")
    if failed:
        log(f"ViFast skipped {len(failed)} lines: {[t[:30] for t, _ in failed]}")


def speakable(text):
    """Whether a line has anything to read: translation can leave lines of punctuation only (".", "…")."""
    return any(ch.isalnum() for ch in text)


# edge-tts voice per language when a voice node names none (Chinese: the one set in Kellyfin).
EDGE_VOICES = {
    "vi": "vi-VN-HoaiMyNeural", "en": "en-US-AriaNeural", "ja": "ja-JP-NanamiNeural", "ko": "ko-KR-SunHiNeural",
    "de": "de-DE-KatjaNeural", "fr": "fr-FR-DeniseNeural", "es": "es-ES-ElviraNeural", "it": "it-IT-ElsaNeural",
    "pt": "pt-BR-FranciscaNeural", "ru": "ru-RU-SvetlanaNeural", "th": "th-TH-PremwadeeNeural",
    "id": "id-ID-GadisNeural", "ms": "ms-MY-YasminNeural", "zh": "zh-CN-XiaoxiaoNeural",
}


PODCAST_GAP = 0.45  # seconds of silence between two lines of an audio lesson


def sentences(cues, limit=350):
    """Subtitle cues joined into sentences (a cue often ends mid-sentence): read and translated whole, they sound right."""
    out, cur = [], None
    for s, e, t in cues:
        cur = (cur[0], e, f"{cur[2]} {t}") if cur else (s, e, t)
        if re.search(r"[.!?…:;]['\"”’)\]]*$", t.strip()) or len(cur[2]) >= limit:
            out.append(cur)
            cur = None
    if cur:
        out.append(cur)
    return out


def tts_edge(cues, voice, duration, dest, tmp, on_progress, sequential=False, tl="vi"):
    """edge-tts per line, each placed at its start on one timeline; `sequential`: one line after the other (an audio
    lesson has no picture to keep time with), so a line is never cut or laid over the next. A line whose audio is
    longer than its slot (next start - this start) is sped up with atempo to fit, never slowed down. A line edge-tts cannot make
    (Microsoft throttles/drops connections) is read with Google Translate TTS instead; if the edge-tts probe itself does
    not answer, the whole job is read with Google TTS rather than failed."""
    import edge_tts

    google = [False]  # the probe failed: read every line with Google TTS
    google_n = [0]

    async def synth(text, out, fallback=True):
        if google[0]:
            await asyncio.to_thread(synth_google, text, tl, out)
            google_n[0] += 1
            return
        for attempt in (1, 2, 3):
            try:
                await asyncio.wait_for(edge_tts.Communicate(text, voice).save(out), EDGE_TIMEOUT)
                return
            except Exception:
                await asyncio.sleep(3 * attempt)
        # A failed save can leave a partial file behind: it must not reach the timeline.
        try:
            os.unlink(out)
        except OSError:
            pass
        # edge-tts could not make this line (throttled or dropped): read it with Google TTS instead.
        if fallback:
            try:
                synth_google(text, tl, out)
                google_n[0] += 1
                return
            except JobError:
                pass
        raise JobError(f"edge-tts failed on: {text[:40]}")

    probe = os.path.join(tmp, "probe.mp3")
    try:
        asyncio.run(synth("1", probe, fallback=False))
    except Exception as e:
        log(f"edge-tts does not answer ({e}); reading the whole job with Google TTS")
        google[0] = True
    voice_dir = os.path.join(tmp, f"voice-{uuid.uuid4().hex[:8]}")
    os.makedirs(voice_dir, exist_ok=True)
    done, failed = [0], []
    todo = [(i, c[2]) for i, c in enumerate(cues) if speakable(c[2])]

    async def lines(items, width):
        """Makes these lines (at most `width` at once, and EDGE_SLOTS over the whole worker); returns those that failed."""
        gate, bad = asyncio.Semaphore(width), []

        async def one(i, text):
            async with gate:
                while not EDGE_SLOTS.acquire(blocking=False):
                    await asyncio.sleep(0.05)
                try:
                    await synth(text, os.path.join(voice_dir, f"{i:05}.mp3"))
                    done[0] += 1
                    if done[0] % 20 == 0:
                        on_progress(done[0] / len(todo))
                except JobError:
                    bad.append((i, text))
                finally:
                    EDGE_SLOTS.release()

        await asyncio.gather(*(one(i, t) for i, t in items))
        return sorted(bad)

    async def all_cues():
        left = await lines(todo, EDGE_PARALLEL)
        # Lines that failed (a throttled or dropped connection) are tried again, gently: fewer at a time, after a pause.
        for rnd in range(1, EDGE_RETRIES + 1):
            if not left:
                break
            log(f"edge-tts: {len(left)} of {len(todo)} lines failed, again in {10 * 3 ** (rnd - 1)} s (round {rnd}/{EDGE_RETRIES})")
            await asyncio.sleep(10 * 3 ** (rnd - 1))
            on_progress(done[0] / len(todo))
            left = await lines(left, 4)
        failed.extend(t for _, t in left)  # one odd line stays silent rather than failing the video

    asyncio.run(all_cues())
    if google_n[0]:
        log(f"edge-tts: {google_n[0]} of {len(todo)} lines read by Google TTS")
    if len(failed) > max(3, len(todo) // 10):
        raise JobError(f"edge-tts failed on {len(failed)} of {len(todo)} lines, e.g. {failed[0][:40]!r}")
    if failed:
        log(f"edge-tts skipped {len(failed)} lines: {[t[:30] for t in failed]}")
    # A truncated mp3 (the stream broke off) is made again once; still bad, the line stays silent.
    redo = [(i, c[2]) for i, c in enumerate(cues) if os.path.isfile(os.path.join(voice_dir, f"{i:05}.mp3"))
            and not decode_pcm(os.path.join(voice_dir, f"{i:05}.mp3"))]
    if redo:
        log(f"edge-tts: {len(redo)} truncated lines, making them again")

        async def again():
            await asyncio.gather(*(synth(t, os.path.join(voice_dir, f"{i:05}.mp3")) for i, t in redo), return_exceptions=True)

        asyncio.run(again())
    unreadable = place_lines(cues, lambda i: os.path.join(voice_dir, f"{i:05}.mp3"), duration, dest, sequential)
    if unreadable and len(failed) + len(unreadable) > max(3, len(todo) // 10):
        raise JobError(f"edge-tts gave no usable audio for {len(failed) + len(unreadable)} of {len(todo)} lines")


def decode_pcm(path, speed=1.0):
    """48 kHz stereo s16 of an audio file, sped up `speed` times with atempo; b"" when ffmpeg cannot read it."""
    af = []
    if speed != 1.0:
        parts = []
        while speed > 2.0:
            parts.append("atempo=2.0")
            speed /= 2.0
        parts.append(f"atempo={speed:.3f}")
        af = ["-filter:a", ",".join(parts)]
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, *af, "-f", "s16le", "-ac", "2", "-ar", str(SR), "-"],
                       capture_output=True)
    return r.stdout if r.returncode == 0 else b""


def place_lines(cues, clip, duration, dest, sequential=False, who="edge-tts"):
    """Every line's clip (`clip(i)`, its audio file) at the line's start on one 48 kHz stereo timeline as long as the
    video; `sequential`: one line after the other (an audio lesson has no picture to keep time with). A clip longer than
    its slot (next start - this start) is sped up with atempo to fit, never slowed down. Returns the lines left silent
    because their clip could not be read. The timeline is streamed to ffmpeg: an 11-hour video does not fit in RAM."""
    unreadable, cursor = [], 0
    sped_n, sped_max = 0, 1.0
    mp3 = ["-ac", "1", "-b:a", "80k"] if dest.endswith(".mp3") else []
    wav = ["-rf64", "auto"] if dest.endswith(".wav") else []  # a wav past 4 GB needs RF64
    ff = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ac", "2", "-ar", str(SR), "-i", "-", *mp3, *wav, dest],
                          stdin=subprocess.PIPE)
    pos, pend = 0, np.zeros(0, dtype=np.int32)  # samples written so far; the not yet written tail, from pos

    def write(upto):
        """Writes the timeline up to sample `upto` (silence where no line is)."""
        nonlocal pos, pend
        if upto <= pos:
            return
        out = np.zeros(upto - pos, dtype=np.int32)
        n = min(len(pend), len(out))
        out[:n] = pend[:n]
        pend = pend[n:]
        for i in range(0, len(out), SR * 2 * 60):  # a minute at a time
            ff.stdin.write(np.clip(out[i: i + SR * 2 * 60], -32767, 32767).astype(np.int16).tobytes())
        pos = upto

    def add(off, a):
        nonlocal pend
        write(off)  # lines come in time order: what is before this one is final
        a = a[max(0, pos - off):]
        if len(pend) < len(a):
            pend = np.concatenate([pend, np.zeros(len(a) - len(pend), dtype=np.int32)])
        pend[: len(a)] += a

    try:
        for i, (start, _, text) in enumerate(cues):
            path = clip(i)
            if not os.path.isfile(path):
                continue
            pcm = decode_pcm(path)
            if not pcm:
                unreadable.append(text)
                continue
            a = np.frombuffer(pcm[: len(pcm) // 4 * 4], dtype=np.int16).astype(np.int32)
            if sequential:
                add(cursor, a)
                cursor += len(a) + int(PODCAST_GAP * SR) * 2
            else:
                nxt = cues[i + 1][0] if i + 1 < len(cues) else duration
                window = nxt - start - (0.10 if i + 1 >= len(cues) else 0.15)
                if window < 0.3:
                    window = 0.3
                dur = len(a) / 2 / SR
                if dur > window > 0:
                    speed = dur / window
                    fast = decode_pcm(path, speed)
                    if fast:
                        fa = np.frombuffer(fast[: len(fast) // 4 * 4], dtype=np.int16).astype(np.int32)
                        maxn = int(window * SR) * 2
                        if len(fa) > maxn:
                            fa = fa[:maxn]
                        a = fa
                        sped_n += 1
                        sped_max = max(sped_max, speed)
                end = int((duration + 1) * SR) * 2
                off = int(start * SR) * 2
                add(off, a[: max(0, end - off)])
        write(cursor if sequential else int((duration + 1) * SR) * 2)
        ff.stdin.close()
    except BaseException:
        ff.kill()
        raise
    finally:
        ff.wait()
    if ff.returncode != 0:
        raise subprocess.CalledProcessError(ff.returncode, "ffmpeg")
    if sped_n and not sequential:
        log(f"{who}: {sped_n} of {len(cues)} lines sped up to fit their slot (max {sped_max:.2f}x)")
    if unreadable:
        log(f"{who} audio unreadable for {len(unreadable)} lines (left silent): {[t[:30] for t in unreadable]}")
    return unreadable


def to_flac(voice, dest):
    """The voice alone, lossless (mostly silence, so small); Kellyfin mixes it in."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", voice, "-ac", "2", "-ar", str(SR), "-c:a", "flac", dest], check=True)


# ---------- one job ----------

# ---------- OCR of burned-in subtitles ----------

# Watermarks and site captions that OCR picks up and a voice must not read.
OCR_JUNK = re.compile(r"sohu|iqiyi|youku|\bqq\b|bilibili|tencent|mgtv|https?:|www\.|\.com|1905", re.I)

OPENROUTER_BATCH = 4  # frames per request, per the owner's chosen cap

OPENROUTER_PROMPT = ("You are OCR. These images are frames from a video, in chronological order, each showing the same band of the frame where the subtitle "
                     "appears. For each image, read ONLY the burned-in subtitle text (Vietnamese). Return ONLY a JSON array of {\"i\": <1-based image index>, "
                     "\"text\": <string>|null}. null if the image has no subtitle. Keep diacritics and punctuation exactly. Do not output anything else.")


def openrouter_ocr_batch(items, key, primary, fallback):
    """One OpenRouter request with up to OPENROUTER_BATCH frames (the model and its fallback are tried once each).
    items: [(t, jpeg_bytes), ...] in order; returns [text|None, ...] per item.
    Raises JobError when both models are unavailable / failed / rate-limited into the ground."""
    images = [base64.b64encode(b).decode() for _, b in items]
    body = {
        "messages": [{"role": "user", "content": None}],  # filled per model retry below
        "reasoning": {"enabled": False},
    }
    for model in (primary, fallback):
        body["model"] = model
        content = [{"type": "text", "text": OPENROUTER_PROMPT}]
        for i, b64 in enumerate(images, 1):
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
        body["messages"] = [{"role": "user", "content": content}]
        for attempt in (1, 2):
            try:
                r = requests.post("https://openrouter.ai/api/v1/chat/completions",
                                  headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                                  json=body, timeout=240)
            except requests.RequestException as e:
                log(f"OpenRouter request failed ({model}): {e}")
                break
            if r.status_code == 429:
                log(f"OpenRouter rate limit on {model} (the free daily allowance is shared across all free models)")
                break
            try:
                r.raise_for_status()
            except requests.HTTPError:
                log(f"OpenRouter HTTP {r.status_code} from {model}: {r.text[:300]}")
                break
            text = r.json().get("choices", [{}])[0].get("message", {}).get("content") or ""
            s, e = text.find("["), text.rfind("]")
            try:
                arr = json.loads(text[s:e + 1]) if s != -1 and e != -1 else json.loads(text)
            except json.JSONDecodeError:
                log(f"OpenRouter unparseable answer from {model}: {text[:200]}")
                break
            out = [None] * len(items)
            if isinstance(arr, list):
                for item in arr:
                    if not isinstance(item, dict):
                        continue
                    i = item.get("i")
                    try:
                        i = int(i)
                    except (TypeError, ValueError):
                        continue
                    if 1 <= i <= len(items):
                        t = item.get("text")
                        out[i - 1] = str(t).strip() if t else None
            return out
    raise JobError(f"OpenRouter OCR failed for {primary} and {fallback}. The most likely cause is that the key's free-model allowance for today is used up (1000 free requests/day, shared across all free models) — wait for the daily reset or add credits to the OpenRouter account.")

DIFF_HI = 4.0      # mean change (0-255) of the subtitle band, at 320 px wide, that means "new text"
DIFF_CELL = 12.0   # ...or this mean change in any 48 x 8 px cell (a short caption over a still picture)
RECHECK = 10       # frames (5 s at 2 fps) after which a shown line is looked at again anyway
OCR_WIDTH = 1920   # px: the band is read at the video's own size up to this (captions are small in a wide frame)
CENTER = 0.15      # burned-in subtitles are centred: a line's middle may stray this share of the width
STILL_SPAN = 10.0  # seconds: a line shown this long, in one place, is page text, not a subtitle
STILL_GAP = 20.0   # a caption box may hide the line this long without it counting as a new line
STILL_SHARE = 0.35 # ...but it must be visible at least this share of the span


def ocr(base, video, langs, crop, duration, on_progress, engine="", key=None, primary=None, fallback=None):
    """Lines from the bottom `crop` of the frame, sampled twice a second; a frame is read only when the band
    changed, once per language in `langs` (overlapping boxes keep the surer reading). Lines over 60 % alike are one
    line; shorter than 0.7 s dropped; the same text within 2 s merged. Text behind the picture (a lecture's slides,
    a status bar, a list) is dropped: lines that stay in one place for 10 s+, and captions
    that are not centred (skipped when that leaves nothing)."""
    use_openrouter = engine == "openrouter"
    if use_openrouter:
        if not key:
            raise JobError("OpenRouter OCR: the user who queued this job has no API key set (Settings → Profile → OpenRouter OCR)")
        if not primary or not fallback:
            raise JobError("OpenRouter OCR: a primary and a fallback model must be set (Settings → Profile → OpenRouter OCR)")
    lang = langs[0]
    if not use_openrouter:
        need(base, "/ocr/health", "EasyOCR")
    import io
    from PIL import Image

    w, h = (int(x) for x in subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", video],
        capture_output=True, text=True, check=True).stdout.strip().split(",")[:2])
    band = max(16, int(h * (crop or 0.35)) // 2 * 2)
    ow = min(OCR_WIDTH, w) // 2 * 2
    oh = max(16, int(band * ow / w) // 2 * 2)
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-i", video, "-vf",
                          f"fps=2,crop=iw:{band}:0:ih-{band},scale={ow}:{oh}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                         stdout=subprocess.PIPE)
    size, step = ow * oh * 3, max(1, ow // 320)
    cols = ow // step
    s = requests.Session()

    def overlap(a, b):
        ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
        iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
        small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])) or 1
        return ix * iy / small

    def read(frame):
        buf = io.BytesIO()
        Image.frombytes("RGB", (ow, oh), frame).save(buf, "JPEG", quality=92)
        found = []
        for l in langs:
            r = s.post(f"{base}/ocr/ocr", files={"file": ("f.jpg", buf.getvalue(), "image/jpeg")},
                       data={"lang": l, "min_conf": "0.4"}, timeout=120)
            r.raise_for_status()
            for x in r.json().get("results") or []:
                same = next((k for k, y in enumerate(found) if overlap(x["bbox"], y["bbox"]) > 0.5), None)
                if same is None:
                    found.append(x)
                elif x.get("conf", 0) > found[same].get("conf", 0):
                    found[same] = x
        found.sort(key=lambda x: (x["bbox"][1] // 20, x["bbox"][0]))
        for x in found:
            x["text"] = x["text"].strip()
        return [x for x in found if re.search(r"\w", x["text"]) and not OCR_JUNK.search(x["text"])]

    def alike(a, b):
        return SequenceMatcher(None, a.lower(), b.lower()).ratio() > 0.6

    def same_line(a, b):
        a, b = a.lower(), b.lower()
        return SequenceMatcher(None, a, b).ratio() > 0.8 or (min(len(a), len(b)) >= 8 and (a in b or b in a))

    def mark_still(reads, end):
        """Flags (`x["c"]["still"]`) the lines that stay put for long: text of the page behind the subtitles. A line
        the caption box covers now and then is still the same line."""
        live, every = [], []
        for n, (t, boxes) in enumerate(reads):
            dt = (reads[n + 1][0] if n + 1 < len(reads) else end) - t
            live = [c for c in live if t - c["end"] <= STILL_GAP]
            for x in boxes:
                c = next((c for c in live if overlap(c["bbox"], x["bbox"]) > 0.5 and same_line(c["text"], x["text"])), None)
                if c is None:
                    c = {"bbox": x["bbox"], "text": x["text"], "t0": t, "end": t, "on": 0.0, "still": False}
                    live.append(c)
                    every.append(c)
                if len(x["text"]) > len(c["text"]):
                    c["text"], c["bbox"] = x["text"], x["bbox"]  # the whole line, seen while no caption covered it
                c["end"], c["on"] = t + dt, c["on"] + dt
                c["still"] = c["end"] - c["t0"] >= STILL_SPAN and c["on"] >= STILL_SHARE * (c["end"] - c["t0"])
                x["c"] = c
        return [c for c in every if c["still"]]

    def lines(boxes):
        """Boxes of one row that nearly touch are one line (OCR splits a long line in pieces)."""
        out = []
        for x in sorted(boxes, key=lambda x: x["bbox"][0]):
            x0, y0, x1, y1 = x["bbox"]
            l = next((l for l in out if min(y1, l["y1"]) - max(y0, l["y0"]) > 0.5 * min(y1 - y0, l["y1"] - l["y0"])
                      and x0 - l["x1"] <= 2.5 * (y1 - y0)), None)
            if l:
                l.update(text=l["text"] + " " + x["text"], x1=max(l["x1"], x1), y0=min(l["y0"], y0), y1=max(l["y1"], y1))
            else:
                out.append({"text": x["text"], "x0": x0, "x1": x1, "y0": y0, "y1": y1})
        return sorted(out, key=lambda l: l["y0"])

    def blocks(ls):
        """Lines one under the other, overlapping sideways (a caption of 2-3 lines, left- or centre-aligned in its
        box), form a block."""
        out = []
        for l in ls:
            prev = out[-1][-1] if out else None
            if prev and l["y0"] - prev["y1"] <= 0.8 * (l["y1"] - l["y0"]) \
                    and min(l["x1"], prev["x1"]) - max(l["x0"], prev["x0"]) >= 0.5 * min(l["x1"] - l["x0"], prev["x1"] - prev["x0"]):
                out[-1].append(l)
            else:
                out.append([l])
        return out

    def strip_still(text, pages):
        """Cuts a start or end that only continues page text the caption box hides (a prefix or suffix of it);
        the rest of a word it broke goes too."""
        low = text.lower()
        for s in pages:
            k = len(os.path.commonprefix([low, s]))
            if 3 <= k < len(text) and (k >= 8 or text[k].isspace()):
                return strip_still(re.sub(r"^\S*\s*", "", text[k:]) if not text[k].isspace() else text[k:].strip(), pages)
            j = len(os.path.commonprefix([low[::-1], s[::-1]]))
            if 3 <= j < len(text) and (j >= 8 or text[-j - 1].isspace()):
                cut = text[:-j]
                return strip_still(re.sub(r"\s*\S*$", "", cut) if not cut[-1:].isspace() else cut.strip(), pages)
        return text

    def trim(x, pages):
        """The box without a scrap of page text at its start or end; the box shrinks with the text."""
        text = strip_still(x["text"], pages)
        if text == x["text"] or not text:
            return x if text else None
        x0, y0, x1, y1 = x["bbox"]
        i = x["text"].find(text)
        i = max(i, 0)
        w = (x1 - x0) / len(x["text"])
        return {**x, "text": text, "bbox": [x0 + w * i, y0, x0 + w * (i + len(text)), y1]}

    def build(reads, end, stills, strict):
        cues, cur = [], None
        for t, boxes in reads:
            parts = []
            # Page text, or a scrap of it left visible beside the caption box.
            page = [c for c in stills if c["t0"] <= t <= c["end"] + STILL_GAP]
            bits = []
            for x in boxes:
                if x["c"]["still"] or any(overlap(x["bbox"], c["bbox"]) > 0.8 and x["text"].lower() in c["text"].lower() for c in page):
                    continue
                x = trim(x, [c["text"].lower() for c in page if min(x["bbox"][3], c["bbox"][3]) - max(x["bbox"][1], c["bbox"][1]) > 0])
                if x:
                    bits.append(x)
            for blk in blocks(lines(bits)):
                if strict and abs((min(l["x0"] for l in blk) + max(l["x1"] for l in blk)) / 2 - ow / 2) > ow * CENTER:
                    continue
                parts += [l["text"] for l in blk]
            text = " ".join(p for p in parts if p)
            if cur and text and alike(text, cur[1]):
                if len(text) > len(cur[1]):
                    cur = (cur[0], text)  # the fuller reading of the same line
                continue
            if cur:
                cues.append((cur[0], t, cur[1]))
            cur = (t, text) if text else None
        if cur:
            cues.append((cur[0], end, cur[1]))
        merged = []
        for c in (c for c in cues if c[1] - c[0] >= 0.7):
            if merged and c[0] - merged[-1][1] <= 2.0 and alike(c[2], merged[-1][2]):
                merged[-1] = (merged[-1][0], c[1], merged[-1][2])
            else:
                merged.append(c)
        return merged

    if engine == "openrouter":
        pending = []

        def _flush_openrouter():
            if not pending:
                return
            texts = openrouter_ocr_batch(pending, key, primary, fallback)
            for (t, _), text in zip(pending, texts):
                boxes = [{"bbox": [0.0, 0.0, float(ow), float(oh)], "text": text, "conf": 1.0}] if text else []
                reads.append((t, boxes))
            pending.clear()
    else:
        def _flush_openrouter():
            return
    reads, last, since, i = [], None, 0, 0
    total = max(1, int(duration * 2))
    reported = time.time()
    try:
        while True:
            frame = p.stdout.read(size)
            if len(frame) < size:
                break
            t = i / 2
            i += 1
            if time.time() - reported >= 8:  # on_progress also tells us the job was deleted or paused (it raises)
                on_progress(min(1.0, i / total))
                reported = time.time()
            g = np.frombuffer(frame, np.uint8).reshape(oh, ow, 3)[:, :cols * step].reshape(oh, cols, step, 3).mean(axis=(2, 3))
            since += 1
            if last is not None and since < RECHECK:
                d = np.abs(g - last)
                # A small caption over a still picture moves the mean little but one cell a lot.
                r, c = oh // 8, cols // 8
                if d.mean() < DIFF_HI and d[:r * 8, :c * 8].reshape(r, 8, c, 8).mean(axis=(1, 3)).max() < DIFF_CELL:
                    continue
            last, since = g, 0
            if engine == "openrouter":
                buf = io.BytesIO()
                Image.frombytes("RGB", (ow, oh), frame).save(buf, "JPEG", quality=90)
                pending.append((t, buf.getvalue()))
                if len(pending) >= OPENROUTER_BATCH:
                    _flush_openrouter()
            else:
                reads.append((t, read(frame)))
    finally:
        if engine == "openrouter":
            _flush_openrouter()
        if p.poll() is None:
            p.kill()  # a stopped job must not leave the decoder running
    p.wait()
    stills = mark_still(reads, i / 2)
    # Left-aligned subtitles are rare: fall back to any position when nothing is centred.
    merged = build(reads, i / 2, stills, True) or build(reads, i / 2, stills, False)
    if not merged:
        raise JobError(f"OCR found no {lang} subtitles in the bottom {int((crop or 0.35) * 100)} % of the picture")
    return merged


# ---------- one job: run its pipeline graph ----------

STAGE = {"whisper": 1, "ocr": 1, "subtitle": 1, "translate": 2, "voice": 3}


def process(job):
    jid = job["job_id"]
    base = FILMSUB
    subs, duration = job.get("subs") or {}, job.get("duration") or 0
    audio_only = bool(job.get("audio_only"))
    g = job["pipeline"]
    nodes = {n["id"]: n for n in g["nodes"]}
    feeds = {}
    for a, b in g["edges"]:
        feeds.setdefault(b, []).append(a)
    order, seen = [], set()

    def visit(nid):
        if nid not in seen:
            seen.add(nid)
            for a in feeds.get(nid, []):
                visit(a)
            order.append(nid)

    for nid in nodes:
        visit(nid)
    # A "subtitle" source the video lacks drops its branch (translations, voices); the others still run.
    dead = {nid for nid, n in nodes.items() if n["type"] == "subtitle" and (n.get("lang") or "") not in subs}
    for nid in order:
        if nodes[nid]["type"] != "mux" and any(a in dead for a in feeds.get(nid, [])):
            dead.add(nid)
    if all(nid in dead for nid, n in nodes.items() if n["type"] in ("whisper", "ocr", "subtitle")):
        raise JobError("the video has none of the subtitles the pipeline reads")
    if dead:
        log(f"job {jid}: no {', '.join(sorted({nodes[d]['lang'] for d in dead if nodes[d]['type'] == 'subtitle'}))} subtitles, skipping {len(dead)} nodes")
    tmp = tempfile.mkdtemp(prefix=f"narration-{jid}-", dir=WORK)
    # Progress bar: 1 subtitles 0-30 %, 2 translation 30-50 %, 3 voices 50-90 % (4, the mux, is Kellyfin's).
    span = {1: (0.0, 0.3), 2: (0.3, 0.2), 3: (0.5, 0.4)}
    reused = set()  # languages read from the video's own subtitles (a "subtitle" node asked for them)
    count = {k: sum(1 for nid, n in nodes.items() if STAGE.get(n["type"]) == k and nid not in dead) for k in span}
    done = {k: 0 for k in span}

    def step(stage, label, frac=0.0):
        if stage == 3 and reused:  # the later stages would otherwise hide why the first two took no time
            label = f"{label} · subtitles reused: {', '.join(sorted(reused))}"
        a, w = span[stage]
        part = (done[stage] + frac) / max(1, count[stage])
        try:
            kf_json("POST", f"/narrator/jobs/{jid}/progress", {"stage": stage, "step": label, "progress": a + w * min(1, part)})
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 410:
                raise JobCancelled() from e
        except Exception:
            pass

    @contextlib.contextmanager
    def exclusive(name, stage, waiting):
        """Holds one of the heavy services alone; while another video has it, this one says so (and reports, which
        keeps the job alive on the server and lets a deletion reach it)."""
        lock = RES[name]
        if not lock.acquire(blocking=False):
            step(stage, waiting)
            while not lock.acquire(timeout=20):
                step(stage, waiting)
        try:
            yield
        finally:
            lock.release()

    @retried
    def existing(lang):
        r = kf.get(kf_url(f"/narrator/jobs/{jid}/subtitle/{subs[lang]}"), timeout=300)
        r.raise_for_status()
        reused.add(lang)
        log(f"job {jid}: {lang} subtitles reused from the video's folder")
        return parse_srt(r.text)

    uploaded = set()

    def keep(lang, cues, again=False):
        """Subtitles made here go next to the video, replacing the ones already there (`again`: a dedup node's cleaned
        lines replace what an earlier node uploaded)."""
        if again or lang not in uploaded:
            path = os.path.join(tmp, f"{lang}.srt")
            write_srt(cues, path)
            kf_upload(jid, f"{lang}.srt", path)
            uploaded.add(lang)

    files = {}

    def fetch(kind):
        if kind not in files:
            files[kind] = os.path.join(tmp, "original.mka" if kind == "audio" else "video")
            step(1, "Fetching the original sound" if kind == "audio" else "Fetching the video (for OCR)")
            kf_download(f"/narrator/jobs/{jid}/{kind}", files[kind])
        return files[kind]

    texts = {}  # node id -> (lang, cues), made on demand: a source no output needs is never run

    def produce(nid):
        if nid in texts:
            return texts[nid]
        n, kind = nodes[nid], nodes[nid]["type"]
        lang = n.get("lang") or ""
        if kind == "subtitle":
            if lang not in subs:
                raise JobError(f"the video has no {lang} subtitles")
            step(1, f"Using the video's {lang} subtitles")
            texts[nid] = (lang, existing(lang))
            if audio_only:
                texts[nid] = (lang, sentences(texts[nid][1]))
        elif kind == "whisper":
            audio = fetch("audio")
            step(1, f"Transcribing {'the spoken language' if lang == 'auto' else lang} (Whisper)")
            with exclusive("whisper", 1, "Waiting for Whisper (another video is being transcribed)"):
                label = f"Transcribing {'the spoken language' if lang == 'auto' else lang} (Whisper)"
                step(1, label)
                cues = whisper(base, audio, lang, tmp, alive=lambda: step(1, label))
            if lang == "auto":
                lang = detect(base, cues)
                log(f"job {jid}: spoken language {lang}")
            texts[nid] = (lang, cues)
            keep(lang, cues)
        elif kind == "ocr":
            video = fetch("video")
            langs = [lang] + [l for l in n.get("also") or [] if l != lang]
            label = f"Reading the burned-in {'+'.join(langs)} subtitles (OCR)"
            step(1, label)
            with exclusive("ocr", 1, "Waiting for OCR (another video is being read)"):
                step(1, label)
                cues = ocr(base, video, langs, n.get("crop") or 0.35, duration, lambda f, label=label: step(1, label, f),
                           engine=n.get("engine") or "easyocr", key=job.get("openrouter_key"),
                           primary=job.get("openrouter_primary"), fallback=job.get("openrouter_fallback"))
            log(f"job {jid}: OCR found {len(cues)} {lang} lines")
            texts[nid] = (lang, cues)
            keep(lang, cues)
        elif kind == "dedup":
            src, cues = produce(feeds[nid][0])
            texts[nid] = (src, merge_repeats(cues))
            log(f"job {jid}: {len(cues) - len(texts[nid][1])} repeated {src} lines merged")
            keep(src, texts[nid][1], again=True)
        elif kind == "translate":
            src, cues = produce(feeds[nid][0])
            if lang == src:
                texts[nid] = (lang, cues)
            else:
                label = f"Translating {src} → {lang} (Argos)"
                step(2, label)
                with exclusive("translate", 2, "Waiting for translation (another video is being translated)"):
                    step(2, label)
                    texts[nid] = (lang, translate(base, cues, src, lang, lambda f, label=label: step(2, label, f)))
                keep(lang, texts[nid][1])
        if kind in STAGE:
            done[STAGE[kind]] += 1
        return texts[nid]

    try:
        log(f"job {jid}: {job['title']} -> pipeline of {len(nodes)} nodes via {base}")
        # Outputs: every translation and every source wired to nothing (a subtitle file); voices pull what they read.
        used = {a for a, _ in g["edges"]}
        for nid in order:
            if nid in dead:
                continue
            if nodes[nid]["type"] == "translate" or (nodes[nid]["type"] in ("whisper", "ocr", "dedup") and nid not in used):
                produce(nid)
        # The voices (say Vietnamese and Chinese) are read aloud at the same time.
        plan = []
        for nid in order:
            n = nodes[nid]
            if n["type"] != "voice" or nid in dead:
                continue
            lang, cues = produce(feeds[nid][0])
            cues = [c for c in cues if speakable(c[2])]
            if not cues:
                raise JobError(f"no {lang} lines to read out")
            if not duration:  # unprobed video: the timeline ends with the last line
                duration = max(c[1] for c in cues) + 1
            plan.append((n, lang, cues))
        if audio_only and len(plan) > 1:
            log(f"job {jid}: an audio lesson has one voice, reading {plan[0][1]} only")
            plan = plan[:1]

        def speak(n, lang, cues):
            wav = os.path.join(tmp, f"{lang}.voice.wav")
            if audio_only:
                if n.get("engine") in ("vieneu", "vifast", "zerotts"):
                    raise JobError("an audio lesson is read by edge-tts: set the voice node to edge-tts")
                voice = n.get("voice") or (job["voice_zh"] if lang == "zh" else EDGE_VOICES.get(lang))
                if not voice:
                    raise JobError(f"no edge-tts voice for {lang}: set one on the voice node")
                label = f"Reading {lang} aloud as audio (edge-tts {voice})"
                step(3, label)
                mp3 = os.path.join(tmp, f"{lang}.podcast.mp3")
                tts_edge(cues, voice, duration, mp3, tmp, lambda f, label=label: step(3, label, f), sequential=True, tl=lang)
                kf_upload(jid, f"{lang}.podcast.mp3", mp3)
                log(f"job {jid}: {lang} audio uploaded ({os.path.getsize(mp3) >> 20} MB)")
                done[3] += 1
                return
            if n.get("engine") in ("vieneu", "vifast", "zerotts"):
                lines_dir = os.path.join(tmp, f"{lang}.lines")
                os.makedirs(lines_dir, exist_ok=True)
                if n["engine"] == "vieneu":
                    label = "Reading vi aloud (VieNeu)"
                    with exclusive("vieneu", 3, "Waiting for VieNeu (another video is being read)"):
                        step(3, label)
                        vieneu_lines(base, cues, n.get("voice") or job["voice_vi"], lines_dir, lambda f, label=label: step(3, label, f))
                elif n["engine"] == "zerotts":
                    label = "Reading vi aloud (ZeroTTS Mai Chi, PC GPU)"
                    with exclusive("zerotts", 3, "Waiting for ZeroTTS (another video is being read)"):
                        step(3, label)
                        zerotts_lines(base, cues, lines_dir, lambda f, label=label: step(3, label, f))
                else:
                    label = "Reading vi aloud (ViFast, English words by VieNeu)"
                    step(3, label)
                    vifast_lines(base, cues, lines_dir, lambda f, label=label: step(3, label, f))
                place_lines(cues, lambda i: os.path.join(lines_dir, f"{i:05}.wav"), duration, wav, who=n["engine"])
            else:
                voice = n.get("voice") or (job["voice_zh"] if lang == "zh" else EDGE_VOICES.get(lang))
                if not voice:
                    raise JobError(f"no edge-tts voice for {lang}: set one on the voice node")
                label = f"Reading {lang} aloud (edge-tts {voice})"
                step(3, label)
                tts_edge(cues, voice, duration, wav, tmp, lambda f, label=label: step(3, label, f), tl=lang)
            flac = os.path.join(tmp, f"{lang}.voice.flac")
            to_flac(wav, flac)
            kf_upload(jid, f"{lang}.voice.flac", flac)
            log(f"job {jid}: {lang} voice uploaded ({os.path.getsize(flac) >> 20} MB)")
            done[3] += 1

        with ThreadPoolExecutor(max(1, len(plan))) as pool:
            for f in [pool.submit(speak, *p) for p in plan]:
                f.result()
        kf_json("POST", f"/narrator/jobs/{jid}/done")
        log(f"job {jid}: handed to Kellyfin for the mux")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- service report sent with every poll ----------

_report = {"at": 0.0, "edge_at": 0.0, "checks": [], "voices": [], "edge": None, "edge_voices": []}


def health(busy=False):
    """Whisper, Argos, VieNeu about once a minute and edge-tts every five, for Settings -> Narration. `busy` (videos in
    work): a service that answered keeps its last check (a probe could time out behind a job), one that did not is asked again."""
    now = time.time()
    if now - _report["at"] < 60:
        return _report["checks"], _report["voices"]

    def probe(name, fn):
        try:
            ok, detail = fn()
        except Exception as e:
            ok, detail = False, f"{type(e).__name__}: {e}"
        return {"name": name, "ok": ok, "detail": str(detail)[:300]}

    def whisper_ok():
        # Whisper answers nothing while it transcribes (e.g. another job's request): busy, not down.
        try:
            r = requests.get(f"{FILMSUB}/whisper/health", timeout=20)
        except requests.ReadTimeout:
            return True, "busy (transcribing), reachable"
        r.raise_for_status()
        return True, r.text.strip()

    def argos_ok():
        r = requests.get(f"{FILMSUB}/translate/languages", timeout=10)
        r.raise_for_status()
        codes = [l["code"] for l in r.json()]
        need = all(any(c.split("-")[0] == x for c in codes) for x in ("en", "vi", "zh"))
        return need, ", ".join(codes)

    def ocr_ok():
        r = requests.get(f"{FILMSUB}/ocr/health", timeout=10)
        r.raise_for_status()
        return True, r.text.strip()

    def openrouter_ok():  # the OpenRouter OCR engine talks to openrouter.ai directly, not via film-sub
        r = requests.get("https://openrouter.ai/api/v1/models", timeout=15)
        r.raise_for_status()
        return True, f"{len(r.json().get('data', []))} models"

    voices = []

    def vieneu_ok():
        requests.get(f"{FILMSUB}/tts/", timeout=8).raise_for_status()  # not installed: answer in seconds, not minutes
        voices.extend(VieNeu(FILMSUB).voices())
        return bool(voices), f"{len(voices)} voices" if voices else "no model loaded"

    def vifast_ok():
        requests.post(f"{FILMSUB}/vifast/split", json={"text": "xin chào"}, timeout=8).raise_for_status()
        return True, VIFAST_VOICE

    def zerotts_ok():
        j = requests.get(f"{FILMSUB}/zerotts/health", timeout=8).json()
        return True, f"Mai Chi on {j.get('provider', '?')}"

    def edge_ok():
        if now - _report["edge_at"] >= 300 or _report["edge"] is None:
            import edge_tts

            async def go():
                # Read the whole (short) stream: leaving it early leaks the connection.
                got = False
                async for chunk in edge_tts.Communicate("测试", "zh-CN-XiaoxiaoNeural").stream():
                    got = got or chunk["type"] == "audio"
                return got

            _report["edge"] = asyncio.run(asyncio.wait_for(go(), 20))
            _report["edge_at"] = now
            try:
                _report["edge_voices"] = sorted(v["ShortName"] for v in asyncio.run(asyncio.wait_for(edge_tts.list_voices(), 20)))
            except Exception:
                pass
        return _report["edge"], "Microsoft speech service reachable" if _report["edge"] else "no audio"

    last = {c["name"]: c for c in _report["checks"]} if busy else {}
    keep = lambda name: name in last and last[name]["ok"]
    checks = [last[name] if keep(name) else probe(name, fn) for name, fn in [
        ("Whisper (subtitles)", whisper_ok), ("EasyOCR (burned-in subtitles)", ocr_ok), ("Argos (translation)", argos_ok),
        ("VieNeu (Vietnamese voice)", vieneu_ok), ("ViFast (Vietnamese voice)", vifast_ok),
        ("ZeroTTS (Vietnamese voice, PC GPU)", zerotts_ok), ("edge-tts (Chinese voice, Internet)", edge_ok),
        ("OpenRouter (free vision OCR)", openrouter_ok)]]
    if keep("VieNeu (Vietnamese voice)"):
        voices = _report["voices"]
    _report.update(at=now, checks=checks, voices=voices)
    return checks, voices


# Server-configured limit on videos at once (Settings -> Narration), clamped to WORKER_JOBS. 1 = one at a time, the default.
JOBS = [1]


def limit():
    return max(1, min(WORKER_JOBS, JOBS[0]))


def run_job(job):
    try:
        process(job)
    except JobCancelled:
        log(f"job {job['job_id']}: deleted or paused in Settings, stopped")
    except Exception as e:
        msg = str(e) if isinstance(e, JobError) else f"{type(e).__name__}: {e}"
        log(f"job {job['job_id']}: failed: {msg}")
        try:
            kf_json("POST", f"/narrator/jobs/{job['job_id']}/fail", {"error": msg})
        except Exception:
            pass


def main():
    log(f"worker {NAME} -> {SERVER}, film-sub {FILMSUB}, up to {WORKER_JOBS} videos at once (Kellyfin sets how many)")
    running = {}  # job id -> thread
    while True:
        running = {i: t for i, t in running.items() if t.is_alive()}
        checks, voices = health(busy=bool(running))
        try:
            r = kf.post(kf_url("/narrator/claim"), json={"worker": NAME, "checks": checks, "voices": voices,
                                                         "edge_voices": _report["edge_voices"], "active": list(running),
                                                         "take": len(running) < limit()}, timeout=60)
            if r.status_code in (401, 403):
                log("server refused the token (KELLYFIN_NARRATOR_TOKEN, Settings -> Narration)")
                time.sleep(POLL * 4)
                continue
            r.raise_for_status()
        except Exception as e:
            log(f"server unreachable: {e}")
            time.sleep(POLL)
            continue
        if r.status_code != 200:
            time.sleep(5 if running else POLL)
            continue
        job = r.json()
        try:
            JOBS[0] = int(job.get("jobs") or 1)
        except (TypeError, ValueError):
            JOBS[0] = 1
        t = threading.Thread(target=run_job, args=(job,), daemon=True)
        t.start()
        running[job["job_id"]] = t  # and the next one straight away, until every slot is taken


if __name__ == "__main__":
    main()
