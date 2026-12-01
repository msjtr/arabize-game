"""The local translation engine: NLLB-200 or Opus-MT run by CTranslate2 on this computer, no internet, no key.

CTranslate2 is only the runtime; the model is NLLB (or Opus-MT). Text goes through the model once.
"""
from __future__ import annotations

import os
import threading
import time

from . import models, quality
from .engines import Engine, EngineError, note_latency

FLORES = {
    "ar": "arb_Arab", "en": "eng_Latn", "fr": "fra_Latn", "es": "spa_Latn", "de": "deu_Latn", "it": "ita_Latn",
    "pt": "por_Latn", "tr": "tur_Latn", "ru": "rus_Cyrl", "uk": "ukr_Cyrl", "ja": "jpn_Jpan", "ko": "kor_Hang",
    "zh-CN": "zho_Hans", "zh-TW": "zho_Hant", "pl": "pol_Latn", "id": "ind_Latn", "fa": "pes_Arab", "ur": "urd_Arab",
    "hi": "hin_Deva", "nl": "nld_Latn", "vi": "vie_Latn", "th": "tha_Thai",
}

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
        want_gpu = device in ("auto", "cuda")
        self.device = "cpu"
        err = ""
        if want_gpu:
            try:
                if ctranslate2.get_cuda_device_count() > 0:
                    self.tr = ctranslate2.Translator(str(p), device="cuda", compute_type="int8_float16")
                    self.device = "cuda"
            except Exception as e:     # no usable NVIDIA runtime: the processor does it, and we say why
                err = f"كرت الشاشة غير متاح للترجمة: {e}"[:200]
        if self.device == "cpu":
            self.tr = ctranslate2.Translator(str(p), device="cpu", compute_type="int8", inter_threads=1,
                                             intra_threads=threads)
        STATUS.update(model=model_id, device=self.device, error=err, loaded=True)
        if self.kind == "nllb":
            self.sp_src = self.sp_tgt = spm.SentencePieceProcessor(model_file=str(p / "sentencepiece.bpe.model"))
            self.prefix = None
        else:
            self.sp_src = spm.SentencePieceProcessor(model_file=str(p / "source.spm"))
            self.sp_tgt = spm.SentencePieceProcessor(model_file=str(p / "target.spm"))
            self.prefix = ">>ara<<" if _in_vocab(p, ">>ara<<") else None

    def translate(self, lines: list[str], src: str, tgt: str) -> list[str]:
        batch, prefix = [], []
        for line in lines:
            toks = self.sp_src.encode(line, out_type=str)[:400]
            if self.kind == "nllb":
                lang = src if src != "auto" else quality.detect(line)
                if lang not in FLORES or tgt not in FLORES:
                    raise EngineError(f"اللغة غير مدعومة في المحرك المحلي: {lang}", retryable=False)
                batch.append([FLORES[lang]] + toks + ["</s>"])
                prefix.append([FLORES[tgt]])
            else:
                # a short English line can look French or Spanish to the guesser: only another alphabet is refused
                lang = src if src != "auto" else quality.detect(line)
                other_script = lang in ("ar", "fa", "ur", "ru", "uk", "ja", "ko", "zh-CN", "zh-TW", "hi", "th")
                if tgt != "ar" or (src != "auto" and src != "en") or other_script:
                    raise EngineError("نموذج Opus-MT يترجم من الإنجليزية إلى العربية فقط", retryable=False)
                batch.append(([self.prefix] if self.prefix else []) + toks + ["</s>"])
        longest = max((len(b) for b in batch), default=8)
        kw = dict(beam_size=2, max_batch_size=16, max_decoding_length=min(512, int(longest * 2.2) + 16),
                  repetition_penalty=1.15, no_repeat_ngram_size=4)
        res = self.tr.translate_batch(batch, target_prefix=prefix or None, **kw)
        out = []
        for r in res:
            hyp = r.hypotheses[0]
            if self.kind == "nllb" and hyp and hyp[0] in FLORES.values():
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


class LocalEngine(Engine):
    id = "local"
    local = True
    hedgeable = False

    def model_id(self) -> str:
        m = self.cfg.get("local_model") or "opus-en-ar"
        return m if m in models.CATALOG and models.CATALOG[m]["kind"] in ("nllb", "marian") else "opus-en-ar"

    def available(self) -> bool:
        return models.installed(self.model_id())

    def warmup(self) -> None:
        get_model(self.model_id(), self.cfg.get("local_device", "cpu"))

    def translate(self, r):
        if not self.available():
            raise EngineError("نزّل نموذج الترجمة المحلي من صفحة المحركات", retryable=False)
        m = get_model(self.model_id(), self.cfg.get("local_device", "cpu"))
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
