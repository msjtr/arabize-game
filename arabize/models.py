"""Offline models (translation and speech): one download, checked, then used without internet.

The files are published by this project on GitHub (release "models-v1", built by .github/workflows/models.yml from the
official Meta / Helsinki-NLP / OpenAI-Whisper weights). Each download is checked against the SHA-256 in models.json of
the same release before it is unpacked; a file that does not match is deleted and never used.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import threading
import urllib.request
import zipfile
from pathlib import Path

from .config import data_dir

RELEASE = "https://github.com/msjtr/arabize-game/releases/download/models-v1/"
USER_AGENT = "ArabizeGame-models/1.5"

CATALOG = {
    # translation (CTranslate2, int8)
    "nllb-600m": {"file": "nllb-200-distilled-600M-int8.zip", "kind": "nllb", "approx_mb": 640,
                  "name": "NLLB-200 من Meta — لكل لغات البرنامج (فرنسي، ياباني...)، أبطأ",
                  "license": "CC-BY-NC 4.0 (استخدام غير تجاري)"},
    "opus-en-ar": {"file": "opus-mt-en-ar-int8.zip", "kind": "marian", "approx_mb": 80,
                   "name": "Opus-MT إنجليزي ← عربي — الأسرع والأخف (مُوصى به للألعاب الإنجليزية)",
                   "license": "CC-BY 4.0"},
    # speech to text (faster-whisper / CTranslate2)
    "whisper-base": {"file": "faster-whisper-base.zip", "kind": "whisper", "approx_mb": 145,
                     "name": "Whisper base — خفيف وسريع", "license": "MIT"},
    "whisper-small": {"file": "faster-whisper-small.zip", "kind": "whisper", "approx_mb": 470,
                      "name": "Whisper small — أدق، يحتاج جهازاً أقوى", "license": "MIT"},
}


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


_manifest: dict | None = None
_lock = threading.Lock()
_busy: set[str] = set()


def manifest(timeout: float = 15) -> dict:
    """{file name: {"sha256": ..., "size": ...}} published next to the models."""
    global _manifest
    if _manifest is None:
        req = urllib.request.Request(RELEASE + "models.json", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            _manifest = json.loads(r.read().decode("utf-8"))
    return _manifest


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    root = dest.resolve()
    for m in zf.infolist():
        target = (dest / m.filename).resolve()
        if root != target and root not in target.parents:
            raise ModelError("ملف النموذج غير سليم")
    zf.extractall(dest)


def download(model_id: str, progress=None, cancel=None) -> Path:
    """Download, check and unpack one model. progress(done_bytes, total_bytes); cancel() -> True stops it."""
    info = CATALOG.get(model_id)
    if not info:
        raise ModelError(f"نموذج غير معروف: {model_id}")
    with _lock:
        if model_id in _busy:
            raise ModelError("التنزيل يجري الآن")
        _busy.add(model_id)
    part = models_dir() / (info["file"] + ".part")
    try:
        if installed(model_id):
            return path(model_id)
        try:
            want = manifest()[info["file"]]
        except Exception as e:
            raise ModelError(f"تعذّر الوصول إلى قائمة النماذج: {e}")
        total = int(want.get("size") or 0)
        h = hashlib.sha256()
        done = 0
        req = urllib.request.Request(RELEASE + info["file"], headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as r, open(part, "wb") as f:
                total = total or int(r.headers.get("Content-Length") or 0)
                while True:
                    if cancel and cancel():
                        raise ModelError("أُلغي التنزيل")
                    buf = r.read(1 << 20)
                    if not buf:
                        break
                    f.write(buf); h.update(buf); done += len(buf)
                    if progress:
                        progress(done, total)
        except ModelError:
            raise
        except Exception as e:
            raise ModelError(f"انقطع التنزيل: {e}")
        if h.hexdigest().lower() != str(want.get("sha256", "")).lower():
            raise ModelError("الملف المنزَّل لا يطابق البصمة المنشورة، فلم يُستخدم")
        dest = path(model_id)
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True)
        with zipfile.ZipFile(part) as zf:
            _safe_extract(zf, dest)
        (dest / "ok.json").write_text(json.dumps({"file": info["file"], "sha256": h.hexdigest()}), encoding="utf-8")
        return dest
    finally:
        try:
            part.unlink()
        except OSError:
            pass
        with _lock:
            _busy.discard(model_id)


def remove(model_id: str) -> None:
    shutil.rmtree(path(model_id), ignore_errors=True)


def size_on_disk(model_id: str) -> int:
    p = path(model_id)
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0
