"""Model manager: offline models (translation and speech) — download once, check, then use without internet.

The files are published by this project on GitHub (release "models-v2", built by .github/workflows/models.yml from
the official Facebook / Helsinki-NLP / OpenAI-Whisper weights). Each file:
  - is downloaded only after the user agreed to its size;
  - resumes where it stopped if the connection drops (HTTP Range);
  - is checked against the SHA-256 in models.json of the same release before it is unpacked;
  - is never reported "ready" before that check passed.
States: not_installed -> downloading -> verifying -> ready, or failed (with the reason).
"""
from __future__ import annotations

import hashlib
import json
import shutil
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from .config import data_dir

RELEASE = "https://github.com/msjtr/arabize-game/releases/download/models-v2/"
USER_AGENT = "ArabizeGame-models/2.0"

CATALOG = {
    # translation (CTranslate2, int8)
    "m2m100-418m": {"file": "m2m100-418M-int8.zip", "kind": "m2m100", "approx_mb": 480, "task": "mt",
                    "name": "M2M100-418M — للألعاب بغير الإنجليزية", "license": "MIT",
                    "source": "https://huggingface.co/facebook/m2m100_418M"},
    "opus-en-ar": {"file": "opus-mt-en-ar-int8.zip", "kind": "marian", "approx_mb": 64, "task": "mt",
                   "name": "Opus-MT إنجليزي ← عربي — الموصى به (الأدق والأسرع في القياس)", "license": "CC-BY 4.0",
                   "source": "https://huggingface.co/Helsinki-NLP/opus-mt-en-ar"},
    # speech to text (faster-whisper / CTranslate2)
    "whisper-base": {"file": "faster-whisper-base.zip", "kind": "whisper", "approx_mb": 127, "task": "asr",
                     "name": "Whisper base — خفيف", "license": "MIT",
                     "source": "https://huggingface.co/Systran/faster-whisper-base"},
    "whisper-small": {"file": "faster-whisper-small.zip", "kind": "whisper", "approx_mb": 425, "task": "asr",
                      "name": "Whisper small — متوازن", "license": "MIT",
                      "source": "https://huggingface.co/Systran/faster-whisper-small"},
    "whisper-large-v3-turbo": {"file": "faster-whisper-large-v3-turbo.zip", "kind": "whisper", "approx_mb": 1500,
                               "task": "asr", "name": "Whisper Large-v3-Turbo — الأدق، لكرت الشاشة",
                               "license": "MIT",
                               "source": "https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo"},
}
# The default translation model, from the measured comparison on the same 20 game sentences (models-v2,
# docs/BENCHMARK.md): Opus-MT passed 20/20 checks at 56 ms per line; M2M100-418M passed 18/20 at 512 ms.
# Opus-MT translates English only: for a game in another language the local engine uses M2M100 when it is installed.
DEFAULT_MT = "opus-en-ar"
DEFAULT_ASR = {"light": "whisper-base", "balanced": "whisper-small", "high": "whisper-large-v3-turbo"}


class ModelError(RuntimeError):
    pass


def models_dir() -> Path:
    p = data_dir() / "models"
    p.mkdir(parents=True, exist_ok=True)
    return p


def path(model_id: str) -> Path:
    return models_dir() / model_id


def installed(model_id: str) -> bool:
    return (path(model_id) / "ok.json").is_file()


def fingerprint(model_id: str) -> str:
    try:
        return json.loads((path(model_id) / "ok.json").read_text(encoding="utf-8")).get("sha256", "")
    except Exception:
        return ""


STATES: dict[str, dict] = {}            # model_id -> {"state": ..., "done": bytes, "total": bytes, "error": str}
_lock = threading.Lock()


def state(model_id: str) -> dict:
    with _lock:
        s = dict(STATES.get(model_id) or {})
    if not s or s.get("state") in ("ready", "not_installed"):
        s["state"] = "ready" if installed(model_id) else "not_installed"
    return s


def _set(model_id: str, **kw):
    with _lock:
        STATES[model_id] = {**STATES.get(model_id, {}), **kw}


_manifest: dict | None = None


def manifest(timeout: float = 15) -> dict:
    """{file name: {"sha256": ..., "size": ...}} published next to the models."""
    global _manifest
    if _manifest is None:
        req = urllib.request.Request(RELEASE + "models.json", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            _manifest = json.loads(r.read().decode("utf-8"))
    return _manifest


def recommended_mt() -> tuple[str, dict]:
    """(model id, measured results) from the published comparison; (DEFAULT_MT, {}) when it cannot be read."""
    try:
        m = manifest()
        rec = m.get("_recommended_mt")
        if rec in CATALOG:
            return rec, m.get("_benchmark") or {}
    except Exception:
        pass
    return DEFAULT_MT, {}


def size_of(model_id: str) -> int:
    """Download size in bytes from models.json (0 if unknown)."""
    try:
        return int(manifest()[CATALOG[model_id]["file"]].get("size") or 0)
    except Exception:
        return 0


def free_space() -> int:
    return shutil.disk_usage(models_dir()).free


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    root = dest.resolve()
    for m in zf.infolist():
        target = (dest / m.filename).resolve()
        if root != target and root not in target.parents:
            raise ModelError("ملف النموذج غير سليم")
    zf.extractall(dest)


def download(model_id: str, progress=None, cancel=None) -> Path:
    """Download (resuming a part already there), check and unpack one model. progress(done, total)."""
    info = CATALOG.get(model_id)
    if not info:
        raise ModelError(f"نموذج غير معروف: {model_id}")
    if installed(model_id):
        _set(model_id, state="ready", error="")
        return path(model_id)
    with _lock:
        if (STATES.get(model_id) or {}).get("state") in ("downloading", "verifying"):
            raise ModelError("التنزيل يجري الآن")
        STATES[model_id] = {"state": "downloading", "done": 0, "total": 0, "error": ""}
    part = models_dir() / (info["file"] + ".part")
    try:
        try:
            want = manifest()[info["file"]]
        except Exception as e:
            raise ModelError(f"تعذّر الوصول إلى قائمة النماذج: {e}")
        total = int(want.get("size") or 0)
        have = part.stat().st_size if part.exists() else 0
        need = (total - have) + total * 1.3          # the rest of the zip + the unpacked model
        if total and free_space() < need:
            raise ModelError(f"المساحة غير كافية: يلزم {need / 1e9:.1f} جيجابايت تقريباً")
        h = hashlib.sha256()
        if have:
            if total and have > total:
                part.unlink(); have = 0
            else:
                with open(part, "rb") as f:             # the bytes already there count in the fingerprint
                    for b in iter(lambda: f.read(1 << 20), b""):
                        h.update(b)
        done = have
        hdr = {"User-Agent": USER_AGENT}
        if have and (not total or have < total):
            hdr["Range"] = f"bytes={have}-"
        if not total or have < total:
            req = urllib.request.Request(RELEASE + info["file"], headers=hdr)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    if have and r.status != 206:         # the server sent the whole file again
                        have = done = 0; h = hashlib.sha256()
                        mode = "wb"
                    else:
                        mode = "ab" if have else "wb"
                    total = total or int(r.headers.get("Content-Length") or 0) + have
                    with open(part, mode) as f:
                        while True:
                            if cancel and cancel():
                                raise ModelError("أُوقف التنزيل؛ يُستكمل من نفس النقطة لاحقاً")
                            buf = r.read(1 << 20)
                            if not buf:
                                break
                            f.write(buf); h.update(buf); done += len(buf)
                            _set(model_id, done=done, total=total)
                            if progress:
                                progress(done, total)
            except ModelError:
                raise
            except urllib.error.HTTPError as e:
                if e.code == 416:                        # nothing left to send: the part is complete
                    pass
                else:
                    raise ModelError(f"انقطع التنزيل ({e.code})؛ يُستكمل من نفس النقطة عند المحاولة")
            except Exception as e:
                raise ModelError(f"انقطع التنزيل؛ يُستكمل من نفس النقطة عند المحاولة ({e})")
        _set(model_id, state="verifying")
        if h.hexdigest().lower() != str(want.get("sha256", "")).lower():
            part.unlink(missing_ok=True)
            raise ModelError("الملف المنزَّل لا يطابق البصمة المنشورة، فحُذف ولم يُستخدم")
        dest = path(model_id)
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True)
        try:
            with zipfile.ZipFile(part) as zf:
                _safe_extract(zf, dest)
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        (dest / "ok.json").write_text(json.dumps({"file": info["file"], "sha256": h.hexdigest(),
                                                  "size": total}), encoding="utf-8")
        part.unlink(missing_ok=True)
        _set(model_id, state="ready", error="")
        return dest
    except ModelError as e:
        _set(model_id, state="failed", error=str(e))
        raise
    except Exception as e:
        _set(model_id, state="failed", error=str(e))
        raise ModelError(str(e))


def remove(model_id: str) -> None:
    shutil.rmtree(path(model_id), ignore_errors=True)
    _set(model_id, state="not_installed", error="")


def size_on_disk(model_id: str) -> int:
    p = path(model_id)
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0
