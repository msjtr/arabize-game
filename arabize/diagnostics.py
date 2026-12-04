"""First-run and on-demand checks, memory use, clearing data, and a report to copy (requirements 10, 12, 14).

Every check returns {"id", "name", "state": "ok" | "warn" | "fail" | "skip", "detail"} — "skip" means the check
cannot be done on this computer (for example SteamVR when it is not installed), never that it passed.
"""
from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path

from .config import APP_VERSION, data_dir

IS_WIN = sys.platform == "win32"


def _row(cid, name, state, detail=""):
    return {"id": cid, "name": name, "state": state, "detail": detail}


def check_system() -> dict:
    from . import hwinfo
    os_name = hwinfo.windows_version()
    if not IS_WIN:
        return _row("os", "نظام التشغيل", "warn", f"{os_name} — البرنامج مصمم لويندوز 10/11 (64-بت)")
    build = 0
    try:
        build = int((os_name.split("build ")[-1]).rstrip(")"))
    except Exception:
        pass
    ok = build >= 17763 or build == 0
    return _row("os", "نظام التشغيل", "ok" if ok else "warn",
                os_name + ("" if ok else " — يُفضَّل Windows 10 1809 أو أحدث"))


def check_memory() -> dict:
    try:
        import psutil
        vm = psutil.virtual_memory()
        tot, avail = vm.total / 1024 ** 3, vm.available / 1024 ** 3
    except Exception as e:
        return _row("ram", "الذاكرة (RAM)", "skip", str(e))
    state = "ok" if tot >= 8 else "warn"
    return _row("ram", "الذاكرة (RAM)", state, f"{tot:.1f} GB، المتاح الآن {avail:.1f} GB"
                + ("" if state == "ok" else " — استخدم وضع «خفيف»"))


def check_gpu() -> dict:
    from . import hwinfo
    gs = hwinfo.gpus()
    cuda = 0
    try:
        import ctranslate2  # type: ignore
        cuda = ctranslate2.get_cuda_device_count()
    except Exception:
        pass
    names = "، ".join(g["name"] + (f" ({g['vram_gb']:g} GB)" if g.get("vram_gb") else "") for g in gs) or "غير معروف"
    if cuda:
        return _row("gpu", "كرت الشاشة", "ok", f"{names} — CUDA متاح للترجمة وتحويل الكلام")
    return _row("gpu", "كرت الشاشة", "warn" if not gs else "ok",
                f"{names} — لا يوجد CUDA؛ تعمل النماذج على المعالج")


def check_disk() -> dict:
    free = shutil.disk_usage(data_dir()).free / 1024 ** 3
    return _row("disk", "مساحة التخزين", "ok" if free >= 4 else ("warn" if free >= 1 else "fail"),
                f"{free:.1f} GB متاحة في مجلد البيانات" + ("" if free >= 4 else " — النماذج تحتاج 0.5 إلى 2 GB"))


def check_internet(net=None) -> dict:
    from .network import NET
    n = net or NET
    on = n.online(force=True)
    return _row("net", "الاتصال بالإنترنت", "ok" if on else "warn",
                "متصل" if on else "غير متصل — الترجمة المحلية تعمل، والتنزيل والمحركات السحابية تنتظر الاتصال")


def check_models(settings) -> list[dict]:
    from . import models
    out = []
    mt = settings.data["engines"].get("local_model", models.DEFAULT_MT)
    st = models.state(mt)
    out.append(_row("mt", "نموذج الترجمة المحلي", "ok" if st["state"] == "ready" else "fail",
                    f"{models.CATALOG[mt]['name']} — " + {"ready": "جاهز", "not_installed": "غير منزَّل",
                                                         "downloading": "يُنزَّل", "verifying": "يُتحقق منه",
                                                         "failed": "فشل: " + st.get("error", "")}.get(st["state"], st["state"])))
    asr = [m for m, i in models.CATALOG.items() if i["task"] == "asr" and models.installed(m)]
    out.append(_row("asr", "نموذج تحويل الكلام", "ok" if asr else "warn",
                    "، ".join(models.CATALOG[m]["name"] for m in asr) or "غير منزَّل (مطلوب فقط لترجمة الكلام المسموع)"))
    return out


def check_ocr() -> dict:
    try:
        from .ocr import create_ocr
        o = create_ocr("auto", "en")
        return _row("ocr", "قراءة النص من الشاشة (OCR)", "ok", f"المحرك: {o.name}")
    except Exception as e:
        return _row("ocr", "قراءة النص من الشاشة (OCR)", "fail", str(e)[:200])


def check_audio() -> dict:
    if not IS_WIN:
        return _row("audio", "التقاط صوت الجهاز", "skip", "يعمل على ويندوز فقط (WASAPI)")
    try:  # pragma: no cover - Windows only
        from .audio import LoopbackSource
        src = LoopbackSource()
        name = src.name
        src.close()
        return _row("audio", "التقاط صوت الجهاز", "ok", f"المخرج: {name}")
    except Exception as e:  # pragma: no cover
        return _row("audio", "التقاط صوت الجهاز", "fail", str(e)[:200])


def check_voices() -> dict:
    from . import tts
    if not IS_WIN:
        return _row("tts", "صوت عربي للدبلجة", "skip", "أصوات ويندوز متاحة على ويندوز فقط")
    v = tts.windows_voices("ar")  # pragma: no cover - Windows only
    return (_row("tts", "صوت عربي للدبلجة", "ok", "، ".join(x["name"] for x in v)) if v
            else _row("tts", "صوت عربي للدبلجة", "warn", tts.NO_ARABIC_VOICE))


def check_vr() -> dict:
    try:
        import openvr  # type: ignore
    except Exception:
        return _row("vr", "الواقع الافتراضي (SteamVR)", "skip", "مكتبة OpenVR غير موجودة")
    try:
        inst = openvr.isRuntimeInstalled()
    except Exception:
        inst = False
    return _row("vr", "الواقع الافتراضي (SteamVR)", "ok" if inst else "skip",
                "SteamVR مثبت" if inst else "SteamVR غير مثبت — مطلوب فقط لوضع الواقع الافتراضي")


def run_all(settings, net=None, slow: bool = True) -> list[dict]:
    """All checks. slow=False skips the ones that open devices (OCR, sound) — for the first-run wizard on weak PCs."""
    rows = [check_system(), check_memory(), check_gpu(), check_disk(), check_internet(net)]
    rows += check_models(settings)
    if slow:
        rows += [check_ocr(), check_audio()]
    rows += [check_voices(), check_vr()]
    return rows


# ------------------------------------------------------------------ memory use (RAM / VRAM) and freeing it
def usage() -> dict:
    """This program's memory now, and which models are loaded."""
    from . import local_mt
    out = {"ram_mb": None, "vram_mb": None, "models": []}
    try:
        import psutil
        out["ram_mb"] = round(psutil.Process().memory_info().rss / 1e6)
    except Exception:
        pass
    try:
        import ctranslate2  # type: ignore
        if ctranslate2.get_cuda_device_count() and hasattr(ctranslate2, "get_cuda_memory_usage"):
            out["vram_mb"] = round(ctranslate2.get_cuda_memory_usage() / 1e6)    # pragma: no cover
    except Exception:
        pass
    st = local_mt.STATUS
    if st.get("loaded"):
        out["models"].append(f"{st['model']} على {'كرت الشاشة' if st.get('device') == 'cuda' else 'المعالج'}")
    return out


def free_idle(settings) -> bool:
    """Unload the translation model when it was idle longer than the setting (minutes)."""
    from . import local_mt
    mins = float(settings.data.get("performance", {}).get("unload_idle_min", 10) or 0)
    return local_mt.unload_idle(mins * 60) if mins > 0 else False


# ------------------------------------------------------------------ clearing data
def clear_translation_cache(store) -> int:
    return store.clear_memory()


def clear_logs() -> int:
    from .logs import log_dir
    n = 0
    for f in log_dir().glob("arabize.log*"):
        try:
            if f.name == "arabize.log":
                f.write_text("", encoding="utf-8")       # the open log file is emptied, not deleted
            else:
                f.unlink()
            n += 1
        except OSError:
            pass
    return n


def clear_downloads() -> int:
    """Half-downloaded model and update files."""
    n = 0
    for d in (data_dir() / "models", data_dir() / "update"):
        if d.is_dir():
            for f in d.glob("*.part"):
                f.unlink(missing_ok=True); n += 1
            for f in d.glob("staging-*"):
                shutil.rmtree(f, ignore_errors=True); n += 1
    return n


# ------------------------------------------------------------------ report
def report(settings, rows: list[dict] | None = None) -> str:
    """A text to copy into a bug report: version, checks, settings that matter, end of the log. No keys, no texts."""
    from . import logs
    from .network import redact
    rows = rows if rows is not None else run_all(settings, slow=False)
    e = settings.data.get("engines", {})
    lines = [f"Arabize Game {APP_VERSION} — {time.strftime('%Y-%m-%d %H:%M')}", ""]
    for r in rows:
        lines.append(f"[{r['state']:>4}] {r['name']}: {r['detail']}")
    lines += ["", "engines enabled: " + ", ".join(k for k, v in e.get("enabled", {}).items() if v),
              "local model: " + str(e.get("local_model")) + " / processing: " + str(e.get("local_device")),
              "cloud keys set: " + (", ".join(k for k in ("microsoft_key", "gcloud_key", "amazon_access", "libre_url")
                                              if e.get(k)) or "none"),
              "performance: " + str(settings.data.get("performance")), "audio: " + str(settings.data.get("audio")),
              "", logs.report(150)]
    return redact("\n".join(lines))
