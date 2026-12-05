"""The local translation engine: M2M100-418M or Opus-MT run by CTranslate2 on this computer — no internet, no key.

CTranslate2 is only the runtime; the model is M2M100 (or Opus-MT). Text goes through the model once.
Processing mode (requirements 10): "auto" tries the NVIDIA card (CUDA) and falls back to the processor, saying why;
"gpu" uses the card or reports the error; "cpu" always uses the processor.
"""
from __future__ import annotations

import json
import os
import threading
import time

from . import models, quality
from .engines import Engine, EngineError, note_latency

# app language -> M2M100 language token
M2M = {c: f"__{c}__" for c in ("ar", "en", "fr", "es", "de", "it", "pt", "tr", "ru", "uk", "ja", "ko", "pl", "id",
                                 "fa", "ur", "hi", "nl", "vi", "th")}
M2M.update({"zh-CN": "__zh__", "zh-TW": "__zh__"})
OPUS_OTHER_SCRIPT = ("ar", "fa", "ur", "ru", "uk", "ja", "ko", "zh-CN", "zh-TW", "hi", "th")

STATUS = {"model": "", "device": "", "error": "", "loaded": False}
_loaded: dict[tuple, "_Model"] = {}
_load_lock = threading.Lock()


class _Model:
    def __init__(self, model_id: str, device: str):
        try:
            import ctranslate2  # type: ignore
            import sentencepiece as spm  # type: ignore
        except Exception as e:  # pragma: no cover - packaging problem
            raise EngineError(f"مكتبة الترجمة المحلية غير متاحة: {e}", retryable=False)
        p = models.path(model_id)
        self.kind = models.CATALOG[model_id]["kind"]
        threads = max(1, min(4, (os.cpu_count() or 4) // 2))
        self.device, err = "cpu", ""
        if device in ("auto", "gpu", "cuda"):
            try:
                if ctranslate2.get_cuda_device_count() < 1:
                    raise RuntimeError("لا يوجد كرت NVIDIA متوافق مع CUDA")
                self.tr = ctranslate2.Translator(str(p), device="cuda", compute_type="int8_float16")
                self.tr.translate_batch([["▁a", "</s>"]] if self.kind == "marian" else [["__en__", "▁a", "</s>"]],
                                        target_prefix=None if self.kind == "marian" else [["__ar__"]], max_decoding_length=4)
                self.device = "cuda"
            except Exception as e:
                if device in ("gpu", "cuda"):     # the user asked for the card: say it failed, do not hide it
                    raise EngineError(f"تعذّر تشغيل الترجمة على كرت الشاشة: {e}", retryable=False)
                err = f"يعمل على المعالج لأن كرت الشاشة غير متاح: {e}"[:200]
        if self.device == "cpu":
            self.tr = ctranslate2.Translator(str(p), device="cpu", compute_type="int8", inter_threads=1,
                                             intra_threads=threads)
        STATUS.update(model=model_id, device=self.device, error=err, loaded=True, loaded_at=time.time())
        if self.kind == "m2m100":
            self.sp_src = self.sp_tgt = spm.SentencePieceProcessor(model_file=str(p / "sentencepiece.bpe.model"))
            self.prefix = None
        else:
            self.sp_src = spm.SentencePieceProcessor(model_file=str(p / "source.spm"))
            self.sp_tgt = spm.SentencePieceProcessor(model_file=str(p / "target.spm"))
            self.prefix = ">>ara<<" if _in_vocab(p, ">>ara<<") else None
        self.used = time.monotonic()

    def translate(self, lines: list[str], src: str, tgt: str) -> list[str]:
        self.used = time.monotonic()
        batch, prefix = [], []
        for line in lines:
            toks = self.sp_src.encode(line, out_type=str)[:400]
            lang = src if src != "auto" else quality.detect(line)
            if self.kind == "m2m100":
                if lang not in M2M or tgt not in M2M:
                    raise EngineError(f"اللغة غير مدعومة في المحرك المحلي: {lang}", retryable=False)
                batch.append([M2M[lang]] + toks + ["</s>"])
                prefix.append([M2M[tgt]])
            else:
                # a short English line can look French or Spanish to the guesser: only another alphabet is refused
                if tgt != "ar" or (src != "auto" and src != "en") or lang in OPUS_OTHER_SCRIPT:
                    raise EngineError("نموذج Opus-MT يترجم من الإنجليزية إلى العربية فقط", retryable=False)
                batch.append(([self.prefix] if self.prefix else []) + toks + ["</s>"])
        longest = max((len(b) for b in batch), default=8)
        kw = dict(beam_size=2, max_batch_size=16, max_decoding_length=min(512, int(longest * 2.2) + 16),
                  repetition_penalty=1.15, no_repeat_ngram_size=4)
        res = self.tr.translate_batch(batch, target_prefix=prefix or None, **kw)
        out = []
        for r in res:
            hyp = r.hypotheses[0]
            if self.kind == "m2m100" and hyp and hyp[0] in M2M.values():
                hyp = hyp[1:]
            out.append(self.sp_tgt.decode(hyp).strip())
        return out


def _in_vocab(p, token: str) -> bool:
    import json
    for name in ("shared_vocabulary.json", "source_vocabulary.json"):
        f = p / name
        if f.is_file():
            try:
                return token in json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                return False
    for name in ("shared_vocabulary.txt", "source_vocabulary.txt"):
        f = p / name
        if f.is_file():
            return token in f.read_text(encoding="utf-8").split("\n")
    return False


def get_model(model_id: str, device: str = "cpu") -> _Model:
    key = (model_id, device)
    with _load_lock:
        m = _loaded.get(key)
        if m is None:
            try:
                m = _loaded[key] = _Model(model_id, device)
            except EngineError as e:
                STATUS.update(model=model_id, error=str(e), loaded=False)
                raise
            except Exception as e:
                STATUS.update(model=model_id, error=str(e)[:300], loaded=False)
                raise EngineError(f"تعذّر تشغيل النموذج المحلي: {e}", retryable=False)
        return m


def unload() -> None:
    with _load_lock:
        _loaded.clear()
    STATUS.update(loaded=False)


def unload_idle(idle_s: float = 600.0) -> bool:
    """Free the model's memory when it was not used for a while (it reloads on the next line)."""
    with _load_lock:
        idle = [k for k, m in _loaded.items() if time.monotonic() - m.used > idle_s]
        for k in idle:
            del _loaded[k]
    if idle:
        STATUS.update(loaded=False)
    return bool(idle)


class LocalEngine(Engine):
    id = "local"
    name = "المحرك المحلي"
    local = True
    online_service = False

    def model_id(self) -> str:
        m = self.cfg.get("local_model") or models.DEFAULT_MT
        return m if m in models.CATALOG and models.CATALOG[m]["kind"] in ("m2m100", "marian") else models.DEFAULT_MT

    def available(self) -> bool:
        return models.installed(self.model_id())

    def version(self) -> str:
        return f"{self.model_id()}:{models.fingerprint(self.model_id())[:12]}"

    def _for(self, src: str, tgt: str) -> str:
        """The model for this language pair: the chosen one, or M2M100 when Opus-MT (English only) cannot do it."""
        mid = self.model_id()
        if models.CATALOG[mid]["kind"] == "marian" and not (tgt == "ar" and src in ("auto", "en")) \
                and models.installed("m2m100-418m"):
            return "m2m100-418m"
        return mid

    def supports(self, src: str, tgt: str) -> bool:
        mid = self._for(src, tgt)
        if models.CATALOG[mid]["kind"] == "marian":
            return tgt == "ar" and src in ("auto", "en")
        return tgt in M2M and (src == "auto" or src in M2M)

    def warmup(self) -> None:
        get_model(self.model_id(), self.cfg.get("local_device", "auto"))

    def translate(self, r):
        if not self.available():
            raise EngineError("نزّل نموذج الترجمة المحلي من صفحة المحركات", retryable=False)
        mid = self._for(r.src, r.tgt)
        if not models.installed(mid):
            raise EngineError("نزّل نموذج الترجمة المحلي من صفحة «النماذج»", retryable=False)
        m = get_model(mid, self.cfg.get("local_device", "auto"))
        lines = r.text.split("\n")
        idx = [i for i, l in enumerate(lines) if l.strip()]
        t0 = time.perf_counter()
        try:
            got = m.translate([lines[i].strip() for i in idx], r.src, r.tgt)
        except EngineError:
            raise
        except Exception as e:
            raise EngineError(f"خطأ في المحرك المحلي: {e}", retryable=False)
        note_latency("local", (time.perf_counter() - t0) * 1000)
        for i, g in zip(idx, got):
            lines[i] = g
        return "\n".join(lines), (r.src if r.src != "auto" else None)


def _register() -> None:
    from . import engines
    engines.ENGINES = {"local": LocalEngine, **{k: v for k, v in engines.ENGINES.items() if k != "local"}}


_register()
