"""Arabic dubbing (optional, off by default): the translated speech is read aloud by a Windows Arabic voice.

- Voice: the Arabic voices that come with Windows (Windows.Media.SpeechSynthesis — e.g. "Microsoft Naayf" / "Hoda"),
  used under the Windows licence; nothing is downloaded and no other voice model is bundled (see docs/LICENSES.md:
  Piper and other models are not added until their weights, voices and training data are cleared for distribution).
- The voice is a generated voice, not the actors' voices; the page says so.
- Nothing here is created or loaded while dubbing is off.
- Clip manager (requirements 5, "مزامنة الصوت"): a small bounded queue, the newest line first, lines that are too
  old for the scene are dropped (and a clip that became too old stops), clips never overlap, an optional delay,
  its own volume and output device, and the time of each stage (speech->text, translation, voice) is measured.
- The game's own volume is NOT changed: listening to the game's sound does not mean controlling it, and lowering it
  has not been built and tested, so the program does not claim it.
"""
from __future__ import annotations

import collections
import io
import sys
import threading
import time
import wave
from dataclasses import dataclass, field

import numpy as np

from .logs import log


class TtsError(RuntimeError):
    pass


def decode_wav(data: bytes) -> tuple[np.ndarray, int]:
    """WAV bytes (16-bit PCM, any channels) -> mono float32 in [-1, 1], sample rate."""
    with wave.open(io.BytesIO(data)) as w:
        ch, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
        raw = w.readframes(w.getnframes())
    if width == 2:
        x = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    elif width == 1:
        x = (np.frombuffer(raw, np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 4:
        x = np.frombuffer(raw, np.int32).astype(np.float32) / 2147483648.0
    else:
        raise TtsError(f"صيغة صوت غير مدعومة ({width * 8} بت)")
    if ch > 1:
        x = x[: len(x) // ch * ch].reshape(-1, ch).mean(axis=1)
    return x.astype(np.float32), rate


# ----------------------------------------------------------------------------------------------- Windows voices
def _winrt():  # pragma: no cover - Windows only
    import importlib
    import types
    for root in ("winrt", "winsdk"):
        try:
            return types.SimpleNamespace(
                speech=importlib.import_module(f"{root}.windows.media.speechsynthesis"),
                streams=importlib.import_module(f"{root}.windows.storage.streams"))
        except ImportError:
            continue
    raise ImportError("winrt Windows.Media.SpeechSynthesis not installed")


def windows_voices(lang_prefix: str = "ar") -> list[dict]:
    """Installed Windows voices for a language: [{"id", "name", "lang", "gender"}]. Empty off Windows."""
    if sys.platform != "win32":
        return []
    try:  # pragma: no cover - Windows only
        ns = _winrt()
        out = []
        for v in ns.speech.SpeechSynthesizer.all_voices:
            if (v.language or "").lower().startswith(lang_prefix.lower()):
                out.append({"id": v.id, "name": v.display_name, "lang": v.language,
                            "gender": "female" if int(v.gender) == 1 else "male"})
        return out
    except Exception as e:  # pragma: no cover
        log.warning("windows voices: %s", e)
        return []


NO_ARABIC_VOICE = ("لا يوجد صوت عربي مثبت في ويندوز. أضِفه من: الإعدادات ← الوقت واللغة ← الكلام ← "
                   "إضافة أصوات ← العربية، ثم أعد فتح هذه الصفحة.")


class WindowsVoice:  # pragma: no cover - needs Windows voices; the clip manager is tested with a fake voice
    """One Windows voice. synth(text) -> (mono float32 samples, rate)."""

    def __init__(self, voice_id: str = "", rate: float = 1.0):
        if sys.platform != "win32":
            raise TtsError("أصوات ويندوز متاحة على ويندوز فقط")
        try:
            self.ns = _winrt()
        except Exception as e:
            raise TtsError(f"مكتبة أصوات ويندوز غير متاحة: {e}")
        voices = [v for v in self.ns.speech.SpeechSynthesizer.all_voices if (v.language or "").lower().startswith("ar")]
        if not voices:
            raise TtsError(NO_ARABIC_VOICE)
        pick = next((v for v in voices if v.id == voice_id), voices[0])
        self.synth_ = self.ns.speech.SpeechSynthesizer()
        self.synth_.voice = pick
        self.name = pick.display_name
        try:
            self.synth_.options.speaking_rate = max(0.5, min(2.0, float(rate)))
        except Exception:
            pass                                 # older Windows 10 builds: default rate

    def synth(self, text: str) -> tuple[np.ndarray, int]:
        import asyncio

        async def run():
            stream = await self.synth_.synthesize_text_to_stream_async(text)
            size = int(stream.size)
            reader = self.ns.streams.DataReader(stream.get_input_stream_at(0))
            await reader.load_async(size)
            buf = bytearray(size)
            reader.read_bytes(buf)
            return bytes(buf)
        return decode_wav(asyncio.run(run()))


# ----------------------------------------------------------------------------------------------- output device
def output_devices() -> list[dict]:
    """Sound outputs for the dubbing: [{"index", "name"}]. Empty off Windows."""
    if sys.platform != "win32":
        return []
    try:  # pragma: no cover - Windows only
        import pyaudiowpatch as pyaudio  # type: ignore
        pa = pyaudio.PyAudio()
        try:
            wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]
            out = []
            for i in range(pa.get_device_count()):
                d = pa.get_device_info_by_index(i)
                if d.get("hostApi") == wasapi and d.get("maxOutputChannels", 0) > 0 and not d.get("isLoopbackDevice"):
                    out.append({"index": i, "name": d["name"]})
            return out
        finally:
            pa.terminate()
    except Exception as e:  # pragma: no cover
        log.warning("output devices: %s", e)
        return []


def resample(x: np.ndarray, rate_in: int, rate_out: int) -> np.ndarray:
    """Mono float32 samples at rate_in -> rate_out (linear; a voice is speech, so this is clean enough)."""
    x = np.asarray(x, dtype=np.float32)
    if rate_in == rate_out or not len(x):
        return x
    n_out = int(round(len(x) * rate_out / rate_in))
    return np.interp(np.linspace(0, len(x) - 1, n_out), np.arange(len(x)), x).astype(np.float32)


class SoundOut:  # pragma: no cover - needs Windows sound hardware
    """Plays float32 mono clips on one output device, in small pieces so a clip can be stopped at once.

    The clip is converted to the device's own sample rate first: Windows' shared-mode sound (WASAPI) refuses a stream
    at another rate, and a voice's rate (16 or 22 kHz) is rarely the one the device runs at (44.1 or 48 kHz)."""

    def __init__(self, device_name: str = ""):
        try:
            import pyaudiowpatch as pyaudio  # type: ignore
        except Exception as e:
            raise TtsError(f"تشغيل الصوت متاح على ويندوز فقط ({e})")
        self.pyaudio = pyaudio
        self.pa = pyaudio.PyAudio()
        self.index = None
        for d in output_devices():
            if device_name and d["name"] == device_name:
                self.index = d["index"]
        info = self.pa.get_device_info_by_index(self.index) if self.index is not None else self.pa.get_default_output_device_info()
        self.device_rate = int(info["defaultSampleRate"])
        self.name = device_name or "مخرج الصوت الافتراضي"

    def play(self, pcm: np.ndarray, rate: int, stop: threading.Event) -> bool:
        """True when the clip played to the end, False when it was stopped."""
        pcm = resample(pcm, int(rate), self.device_rate)
        rate = self.device_rate
        s = self.pa.open(format=self.pyaudio.paFloat32, channels=1, rate=int(rate), output=True,
                         output_device_index=self.index, frames_per_buffer=int(rate * 0.05))
        try:
            step = int(rate * 0.05)
            for i in range(0, len(pcm), step):
                if stop.is_set():
                    return False
                s.write(pcm[i:i + step].astype(np.float32).tobytes())
            return True
        finally:
            s.stop_stream(); s.close()

    def close(self):
        self.pa.terminate()


# ----------------------------------------------------------------------------------------------- clip manager
@dataclass
class Line:
    text: str
    heard_at: float                        # time.monotonic() when the sentence ended in the game
    ms: dict = field(default_factory=dict)  # {"asr": .., "tr": ..}


class Dubber:
    """Turns translated lines into voice, one at a time, newest first, never playing a line too old for the scene.

    synth(text) -> (pcm, rate); out.play(pcm, rate, stop_event) -> bool. cfg() returns the "dubbing" settings.
    on_stage(state, message) reports the voice stage: "ready" | "generating" | "playing" | "dropped" | "error".
    """

    def __init__(self, synth, out, cfg, on_stage=None, max_queue: int = 2, clock=time.monotonic, sleep=time.sleep):
        self.synth, self.out, self.cfg = synth, out, cfg
        self.on_stage = on_stage or (lambda s, m: None)
        self.q: collections.deque[Line] = collections.deque(maxlen=max_queue)   # full -> the oldest falls out
        self.clock, self.sleep = clock, sleep
        self._cv = threading.Condition()
        self._stop = threading.Event()             # the whole dubber
        self._cut = threading.Event()              # the clip playing now
        self._playing: Line | None = None
        self.stats = {"played": 0, "dropped": 0, "tts_ms": 0.0, "errors": 0, "last_total_ms": 0.0}
        self._t = threading.Thread(target=self._run, daemon=True, name="dubbing")
        self._t.start()
        self.on_stage("ready", "الدبلجة جاهزة")

    # called from the app (any thread)
    def submit(self, line: Line) -> None:
        with self._cv:
            if len(self.q) == self.q.maxlen:
                self.stats["dropped"] += 1
            self.q.append(line)
            playing = self._playing
            self._cv.notify()
        # a newer line is waiting and the one playing is already too old for the scene: stop it
        if playing is not None and self._age(playing) > self._max_age():
            self._cut.set()

    def stop(self) -> None:
        self._stop.set(); self._cut.set()
        with self._cv:
            self.q.clear(); self._cv.notify()
        self._t.join(timeout=3)

    def _max_age(self) -> float:
        return float(self.cfg().get("max_age_s", 6.0))

    def _age(self, line: Line) -> float:
        return self.clock() - line.heard_at

    def _take(self) -> Line | None:
        with self._cv:
            while not self.q and not self._stop.is_set():
                self._cv.wait(0.25)
            if self._stop.is_set():
                return None
            line = self.q.pop()                    # newest first
            old = list(self.q); self.q.clear()     # anything older than the newest is no longer the scene
            self.stats["dropped"] += len(old)
            return line

    def _run(self):
        while not self._stop.is_set():
            line = self._take()
            if line is None:
                return
            c = self.cfg()
            delay = max(0, int(c.get("delay_ms", 0))) / 1000.0
            wait = line.heard_at + delay - self.clock()
            if wait > 0:
                self.sleep(wait)
            if self._age(line) > self._max_age():
                self.stats["dropped"] += 1
                self.on_stage("dropped", "تُجوهِل مقطع قديم لم يعد مناسباً للمشهد")
                continue
            self.on_stage("generating", "يولّد الصوت…")
            t0 = time.perf_counter()
            try:
                pcm, rate = self.synth(line.text)
            except Exception as e:
                self.stats["errors"] += 1
                log.warning("dubbing voice failed: %s", e)
                self.on_stage("error", f"تعذّر توليد الصوت: {e}")
                continue
            self.stats["tts_ms"] = (time.perf_counter() - t0) * 1000
            if self._age(line) > self._max_age():   # it took too long: the scene moved on
                self.stats["dropped"] += 1
                self.on_stage("dropped", "تُجوهِل مقطع تأخر توليده")
                continue
            vol = max(0, min(100, int(c.get("volume", 85)))) / 100.0
            pcm = np.clip(np.asarray(pcm, np.float32) * vol, -1.0, 1.0)
            self._cut.clear()
            with self._cv:
                self._playing = line
            self.on_stage("playing", line.text)
            try:
                done = self.out.play(pcm, rate, self._cut)
            except Exception as e:
                self.stats["errors"] += 1
                log.warning("dubbing playback failed: %s", e)
                self.on_stage("error", f"تعذّر تشغيل الصوت: {e}")
                done = False
            finally:
                with self._cv:
                    self._playing = None
            if done:
                self.stats["played"] += 1
                self.stats["last_total_ms"] = (self.clock() - line.heard_at) * 1000
            else:
                self.stats["dropped"] += 1
            self.on_stage("ready", "الدبلجة جاهزة")
