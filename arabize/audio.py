"""What is said out loud: game or video sound -> speech detection -> Whisper (on this computer) -> translation.

- Sound: the Windows output device itself (WASAPI loopback), so anything that plays is heard, without a microphone.
- Speech detection: Silero VAD (bundled with faster-whisper) separates speech from music and effects; a sentence is
  sent once the speaker pauses, or every MAX_SPEECH_S during long speech.
- Speech to text: faster-whisper (Whisper on CTranslate2), model downloaded once; Large-v3-Turbo for strong PCs,
  small/base for lighter ones. Processing "auto" uses an NVIDIA card when there is one, else the processor.
- Nothing is recorded or kept: samples live in memory only until the sentence is written down.
- If speech recognition fails, text translation from the screen (OCR) keeps working: the two never share a thread.
- Lines Whisper is unsure of (music, noise) are dropped, never shown as words nobody said.
"""
from __future__ import annotations

import re
import threading
import time

import numpy as np
from PySide6.QtCore import QThread, Signal

from . import models
from .logs import log

SR = 16000

# phrases Whisper is known to invent over music or silence
_HALLUCINATIONS = re.compile(
    r"^(thank(s| you)( so much)? for watching|please subscribe|subtitles? (by|from)|translated by|"
    r"\[?(music|applause|laughter|silence|inaudible)\]?|you|bye\.?|amara\.org)[.! ]*$", re.I)


class AudioError(RuntimeError):
    pass


def to_mono_16k(x: np.ndarray, rate: int, channels: int) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    if channels > 1:
        x = x.reshape(-1, channels).mean(axis=1)
    if rate == SR or not len(x):
        return x
    if rate % SR == 0:                      # 48 kHz -> 16 kHz: averaging each 3 samples also filters the highs
        k = rate // SR
        n = len(x) // k * k
        return x[:n].reshape(-1, k).mean(axis=1)
    n_out = int(round(len(x) * SR / rate))
    return np.interp(np.linspace(0, len(x) - 1, n_out), np.arange(len(x)), x).astype(np.float32)


def silero_vad(audio: np.ndarray) -> list[dict]:
    from faster_whisper.vad import VadOptions, get_speech_timestamps  # type: ignore
    return get_speech_timestamps(audio, VadOptions(threshold=0.5, min_speech_duration_ms=250,
                                                   min_silence_duration_ms=300, speech_pad_ms=120))


class Segmenter:
    """Cuts a stream of 16 kHz samples into sentences. vad(audio) -> [{"start": i, "end": j}, ...] (samples)."""

    def __init__(self, vad=None, min_silence_s: float = 0.45, max_speech_s: float = 7.0, keep_s: float = 1.0,
                 step_s: float = 0.3, pad_s: float = 0.15):
        self.vad = vad or silero_vad
        self.min_silence = int(min_silence_s * SR)
        self.max_speech = int(max_speech_s * SR)
        self.keep = int(keep_s * SR)
        self.step = int(step_s * SR)
        self.pad = int(pad_s * SR)
        self.buf = np.zeros(0, np.float32)
        self._since = 0

    def feed(self, x: np.ndarray) -> list[np.ndarray]:
        self.buf = np.concatenate([self.buf, np.asarray(x, np.float32)])
        self._since += len(x)
        if self._since < self.step:
            return []
        self._since = 0
        ts = self.vad(self.buf)
        if not ts:
            if len(self.buf) > self.keep:
                self.buf = self.buf[-self.keep:]
            return []
        start, end = int(ts[0]["start"]), int(ts[-1]["end"])
        if len(self.buf) - end >= self.min_silence or end - start >= self.max_speech:
            seg = self.buf[max(0, start - self.pad): min(len(self.buf), end + self.pad)].copy()
            self.buf = self.buf[end:]
            return [seg] if len(seg) >= int(0.3 * SR) else []
        if start > self.pad + self.keep:          # silence before the speech is not needed
            self.buf = self.buf[start - self.pad:]
        return []


def clean_transcript(segments) -> str:
    """Keep only what Whisper is sure was said."""
    out = []
    for s in segments:
        text = (getattr(s, "text", "") or "").strip()
        if not text or getattr(s, "no_speech_prob", 0.0) > 0.6 or getattr(s, "avg_logprob", 0.0) < -1.0:
            continue
        if getattr(s, "compression_ratio", 1.0) > 2.4 or _HALLUCINATIONS.match(text):
            continue
        out.append(text)
    return " ".join(out).strip()


def _cuda_count() -> int:
    try:
        import ctranslate2  # type: ignore
        return ctranslate2.get_cuda_device_count()
    except Exception:
        return 0


class Transcriber:
    def __init__(self, model_id: str, threads: int = 2, device: str = "cpu"):
        if not models.installed(model_id):
            raise AudioError("نزّل نموذج تحويل الكلام أولاً من صفحة «النماذج»")
        try:
            from faster_whisper import WhisperModel  # type: ignore
        except Exception as e:  # pragma: no cover - packaging problem
            raise AudioError(f"مكتبة تحويل الكلام غير متاحة: {e}")
        self.device, self.note = "cpu", ""
        if device in ("auto", "gpu", "cuda"):
            try:
                if _cuda_count() < 1:
                    raise RuntimeError("لا يوجد كرت NVIDIA متوافق مع CUDA")
                self.model = WhisperModel(str(models.path(model_id)), device="cuda", compute_type="int8_float16")
                self.device = "cuda"
            except Exception as e:
                if device in ("gpu", "cuda"):
                    raise AudioError(f"تعذّر تشغيل تحويل الكلام على كرت الشاشة: {e}")
                self.note = f"يعمل على المعالج: {e}"[:160]
        if self.device == "cpu":
            self.model = WhisperModel(str(models.path(model_id)), device="cpu", compute_type="int8", cpu_threads=threads)

    def __call__(self, audio: np.ndarray, lang: str | None) -> str:
        segs, _info = self.model.transcribe(audio, language=lang, beam_size=1, best_of=1, temperature=0.0,
                                            condition_on_previous_text=False, without_timestamps=True,
                                            vad_filter=False, no_speech_threshold=0.6)
        return clean_transcript(list(segs))


class LoopbackSource:  # pragma: no cover - needs Windows sound hardware
    """Everything the default Windows output device plays (WASAPI loopback, through PyAudioWPatch)."""

    def __init__(self):
        try:
            import pyaudiowpatch as pyaudio  # type: ignore
        except Exception as e:
            raise AudioError(f"التقاط الصوت متاح على ويندوز فقط ({e})")
        self.pa = pyaudio.PyAudio()
        try:
            wasapi = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            dev = self.pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
            if not dev.get("isLoopbackDevice"):
                for lb in self.pa.get_loopback_device_info_generator():
                    if dev["name"] in lb["name"]:
                        dev = lb
                        break
                else:
                    raise AudioError("لم يُعثر على مخرج صوت يمكن الاستماع إليه")
        except AudioError:
            self.pa.terminate(); raise
        except Exception as e:
            self.pa.terminate()
            raise AudioError(f"تعذّر فتح صوت الجهاز: {e}")
        self.name = dev["name"]
        self.channels = max(1, int(dev["maxInputChannels"]))
        self.rate = int(dev["defaultSampleRate"])
        self.chunk = int(self.rate * 0.05)
        self.stream = self.pa.open(format=pyaudio.paFloat32, channels=self.channels, rate=self.rate, input=True,
                                   input_device_index=dev["index"], frames_per_buffer=self.chunk)

    def read(self) -> np.ndarray | None:
        """New samples as 16 kHz mono, or None when nothing is playing (Windows sends nothing then)."""
        n = self.stream.get_read_available()
        if n <= 0:
            return None
        data = self.stream.read(n, exception_on_overflow=False)
        return to_mono_16k(np.frombuffer(data, np.float32), self.rate, self.channels)

    def close(self):
        try:
            self.stream.stop_stream(); self.stream.close()
        finally:
            self.pa.terminate()


WHISPER_LANG = {"zh-CN": "zh", "zh-TW": "zh"}


def asr_model(settings) -> str:
    """The speech model to use: the one chosen, else the one for the performance preset that is installed."""
    a = settings.data.get("audio", {})
    if a.get("model") and models.installed(a["model"]):
        return a["model"]
    preset = settings.data.get("performance", {}).get("preset", "balanced")
    want = models.DEFAULT_ASR.get(preset, "whisper-small")
    if models.installed(want):
        return want
    for m in ("whisper-large-v3-turbo", "whisper-small", "whisper-base"):
        if models.installed(m):
            return m
    return a.get("model") or want


class AudioTranslator(QThread):
    """Listens, writes down what is said, translates it, and emits one subtitle item per sentence.

    stage(name, state, message): name is "asr" or "translate"; each stage reports on its own, so the page can show
    exactly where something failed."""
    line = Signal(dict)
    status = Signal(str, str)
    stage = Signal(str, str, str)

    def __init__(self, settings, manager, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.manager = manager
        self._stop = threading.Event()
        self.stats = {"asr_ms": 0.0, "tr_ms": 0.0, "lines": 0}

    def stop(self):
        self._stop.set()

    def _lang(self) -> str | None:
        a = self.settings.data.get("audio", {})
        lang = a.get("lang") or "auto"
        if lang == "auto":
            lang = self.settings.profile["lang"]["src"]
        return None if lang in ("auto", "", None) else WHISPER_LANG.get(lang, lang.split("-")[0])

    def run(self):  # pragma: no cover - needs sound hardware; the parts are tested one by one
        a = self.settings.data.get("audio", {})
        threads = 4 if self.settings.data.get("performance", {}).get("preset") == "high" else 2
        try:
            asr = Transcriber(asr_model(self.settings), threads, a.get("device", "auto"))
            src = LoopbackSource()
        except AudioError as e:
            self.stage.emit("asr", "error", str(e))
            self.status.emit("error", str(e))
            return
        except Exception as e:
            log.exception("audio start failed")
            self.stage.emit("asr", "error", f"تعذّر التشغيل: {e}")
            self.status.emit("error", f"تعذّر تشغيل ترجمة الصوت: {e}")
            return
        seg = Segmenter()
        dev = "كرت الشاشة" if asr.device == "cuda" else "المعالج"
        self.stage.emit("asr", "ok", f"يستمع إلى: {src.name} — على {dev}" + (f" ({asr.note})" if asr.note else ""))
        self.status.emit("running", f"يستمع إلى: {src.name}")
        last = ""
        try:
            while not self._stop.is_set():
                x = src.read()
                if x is None:
                    time.sleep(0.03)
                    continue
                for audio in seg.feed(x):
                    heard = time.monotonic()
                    t0 = time.perf_counter()
                    try:
                        text = asr(audio, self._lang())
                    except Exception as e:
                        log.warning("speech recognition failed: %s", e)
                        self.stage.emit("asr", "error", f"تعذّر تحويل جملة إلى نص: {e}")
                        continue
                    self.stats["asr_ms"] = (time.perf_counter() - t0) * 1000
                    if not text or text == last:
                        continue
                    last = text
                    self.stage.emit("asr", "ok", f"آخر جملة: {round(self.stats['asr_ms'])} ms")
                    self._translate(text, heard)
        except Exception as e:
            log.exception("audio loop failed")
            self.status.emit("error", f"توقفت ترجمة الصوت: {e}")
        finally:
            src.close()
            self.status.emit("stopped", "متوقف")

    def _translate(self, text: str, heard: float | None = None):
        prof = self.settings.profile
        gl = tuple((g.get("src", ""), g.get("tr", "")) for g in prof.get("glossary", []) if g.get("src") and g.get("tr"))
        t0 = time.perf_counter()
        try:
            res = self.manager.translate_lines([text], prof["lang"]["src"], prof["lang"]["tgt"],
                                               prof["translate"]["style"], (), gl)[0]
        except Exception as e:
            log.warning("speech translation failed: %s", e)
            self.stage.emit("translate", "error", f"تعذّرت الترجمة: {e}"[:200])
            return
        self.stats["tr_ms"] = (time.perf_counter() - t0) * 1000
        if res is None:
            self.stage.emit("translate", "error", "لم تجتز الترجمة الفحص، فلم تُعرض")
            return
        where = "محلياً" if res.local or res.engine == "local" else f"عبر {res.engine}"
        self.stage.emit("translate", "ok", f"{where} — {round(self.stats['tr_ms'])} ms")
        self.stats["lines"] += 1
        self.line.emit({"kind": "speech", "label": "", "label_tr": "", "src": text, "tr": res.text,
                        "engine": res.engine, "source": res.source, "key": "speech:" + text[:60],
                        "t": time.monotonic(), "heard_at": heard or time.monotonic(),
                        "ms": {"asr": round(self.stats["asr_ms"]), "tr": round(self.stats["tr_ms"])}})
