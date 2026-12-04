"""Safe updates (requirements 13): signed manifest -> SHA-256 -> temporary download -> swap -> health check -> rollback.

1. update.json (version, file, size, SHA-256) is published with each release together with update.json.sig, an
   Ed25519 signature made in the build by the project's private key (a GitHub secret, never in the program).
   The program carries only the public key (arabize/update_key.txt, written by the build). Without that key in a
   build, the program says the automatic update is not set up and only offers the releases page.
2. The zip is downloaded to a temporary ".part" file (resumed if cut), and its SHA-256 must match the signed
   manifest; otherwise it is deleted and nothing is installed.
3. It is unpacked next to the app's data, then the NEW program applies itself: it waits for the old one to close,
   keeps the old folder as "<folder>.previous", copies itself in, and runs "--selftest" on the result.
   If the check fails, the previous folder is put back (rollback) and that is reported on the next start.
4. "Back to the previous version" is available from the diagnostics page while "<folder>.previous" exists.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

from . import ed25519
from .config import APP_VERSION, data_dir

REPO = "msjtr/arabize-game"
LATEST = f"https://github.com/{REPO}/releases/latest/download/"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
USER_AGENT = f"ArabizeGame-updater/{APP_VERSION}"
EXE_NAME = "ArabizeGame.exe"


class UpdateError(RuntimeError):
    pass


def key_file() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    for p in (base / "arabize" / "update_key.txt", Path(__file__).with_name("update_key.txt")):
        if p.is_file():
            return p
    return Path(__file__).with_name("update_key.txt")


def public_key() -> bytes | None:
    try:
        k = bytes.fromhex(key_file().read_text(encoding="ascii").strip())
        return k if len(k) == 32 else None
    except Exception:
        return None


def parse_version(v: str) -> tuple[int, ...]:
    v = (v or "").strip().lstrip("vV")
    out = []
    for part in v.split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out + [0] * (3 - len(out)))


def _get(url: str, timeout: float = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def verify_manifest(raw: bytes, sig_b64: bytes, key: bytes | None) -> dict:
    """The manifest as a dict, only when its signature is valid for the built-in key."""
    if key is None:
        raise UpdateError("التحديث التلقائي غير مهيأ في هذه النسخة (لا يوجد مفتاح تحقق)")
    try:
        sig = base64.b64decode(sig_b64.strip(), validate=True)
    except Exception:
        raise UpdateError("توقيع التحديث تالف")
    if not ed25519.verify(key, raw, sig):
        raise UpdateError("توقيع التحديث غير صحيح — لم يُثبَّت شيء")
    try:
        m = json.loads(raw.decode("utf-8"))
    except Exception:
        raise UpdateError("ملف التحديث غير مفهوم")
    for k in ("version", "file", "sha256", "size"):
        if k not in m:
            raise UpdateError(f"ملف التحديث ناقص ({k})")
    return m


def check(get=_get, key: bytes | None = ..., current: str = APP_VERSION) -> dict:
    """{"state": "none" | "available" | "not_configured" | "error", "version", "notes", "message", ...}."""
    key = public_key() if key is ... else key
    if key is None:
        return {"state": "not_configured", "message": "التحديث التلقائي غير مهيأ في هذه النسخة — "
                                                      "تجد الإصدارات الجديدة في صفحة الإصدارات", "url": RELEASES_PAGE}
    try:
        raw = get(LATEST + "update.json")
        sig = get(LATEST + "update.json.sig")
        m = verify_manifest(raw, sig, key)
    except UpdateError as e:
        return {"state": "error", "message": str(e)}
    except Exception as e:
        return {"state": "error", "message": f"تعذّر التحقق من وجود تحديث: {e}"}
    if parse_version(m["version"]) <= parse_version(current):
        return {"state": "none", "message": f"لديك أحدث إصدار ({current})", **m}
    return {"state": "available", "message": f"يتوفر الإصدار {m['version']}", **m}


def updates_dir() -> Path:
    p = data_dir() / "update"
    p.mkdir(parents=True, exist_ok=True)
    return p


def download(m: dict, progress=None, cancel=None, opener=urllib.request.urlopen) -> Path:
    """Download the zip named in a verified manifest to a temporary file and check its SHA-256."""
    name = Path(m["file"]).name
    part = updates_dir() / (name + ".part")
    final = updates_dir() / name
    total = int(m["size"])
    have = part.stat().st_size if part.exists() else 0
    if have > total:
        part.unlink(); have = 0
    h = hashlib.sha256()
    if have:
        with open(part, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
    if have < total:
        hdr = {"User-Agent": USER_AGENT}
        if have:
            hdr["Range"] = f"bytes={have}-"
        req = urllib.request.Request(m.get("url") or LATEST + name, headers=hdr)
        try:
            with opener(req, timeout=30) as r:
                if have and getattr(r, "status", 200) != 206:
                    have = 0; h = hashlib.sha256(); mode = "wb"
                else:
                    mode = "ab" if have else "wb"
                done = have
                with open(part, mode) as f:
                    while True:
                        if cancel and cancel():
                            raise UpdateError("أُوقف التنزيل؛ يُستكمل لاحقاً من نفس النقطة")
                        b = r.read(1 << 20)
                        if not b:
                            break
                        f.write(b); h.update(b); done += len(b)
                        if progress:
                            progress(done, total)
        except UpdateError:
            raise
        except Exception as e:
            raise UpdateError(f"انقطع تنزيل التحديث؛ يُستكمل عند المحاولة ({e})")
    if h.hexdigest().lower() != str(m["sha256"]).lower():
        part.unlink(missing_ok=True)
        raise UpdateError("ملف التحديث لا يطابق البصمة الموقّعة، فحُذف ولم يُثبَّت")
    if final.exists():
        final.unlink()
    part.rename(final)
    return final


def unpack(zip_path: Path) -> Path:
    """Unpack to a fresh folder and return the folder that holds the program."""
    dest = updates_dir() / ("staging-" + zip_path.stem)
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    root = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for mem in zf.infolist():
            t = (dest / mem.filename).resolve()
            if root != t and root not in t.parents:
                raise UpdateError("ملف التحديث غير سليم")
        zf.extractall(dest)
    for p in [dest] + sorted(dest.iterdir()):
        if (p / EXE_NAME).is_file():
            return p
    raise UpdateError("لم يُعثر على البرنامج داخل ملف التحديث")


def install_dir() -> Path | None:
    """The folder of the running program (only for the packed program)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return None


def previous_dir(target: Path) -> Path:
    return target.with_name(target.name + ".previous")


def _record(result: dict) -> None:
    (updates_dir() / "last.json").write_text(json.dumps({**result, "t": time.time()}, ensure_ascii=False), encoding="utf-8")


def last_result() -> dict | None:
    try:
        return json.loads((updates_dir() / "last.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def clear_last_result() -> None:
    (updates_dir() / "last.json").unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":  # pragma: no cover - Windows only
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x100000, False, pid)       # SYNCHRONIZE
        if not h:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(h, 0) == 0x102   # WAIT_TIMEOUT: still running
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def health_check(folder: Path) -> bool:  # pragma: no cover - runs the packed exe
    out = updates_dir() / "selftest.txt"
    try:
        r = subprocess.run([str(folder / EXE_NAME), "--selftest", str(out)], timeout=180)
        return r.returncode == 0
    except Exception:
        return False


def apply_update(target: Path, staging: Path, wait_pid: int = 0, check=health_check, start=None,
                 wait_s: float = 60.0, sleep=time.sleep) -> dict:
    """Run by the NEW program from the staging folder. Swaps folders, checks the result, rolls back on failure."""
    end = time.time() + wait_s
    while wait_pid and _pid_alive(wait_pid) and time.time() < end:
        sleep(0.25)
    if wait_pid and _pid_alive(wait_pid):
        res = {"state": "failed", "message": "لم يُغلق البرنامج القديم، فلم يُثبَّت التحديث"}
        _record(res)
        return res
    prev = previous_dir(target)
    shutil.rmtree(prev, ignore_errors=True)
    os.replace(target, prev)
    try:
        shutil.copytree(staging, target)
        ok = check(target)
    except Exception:
        ok = False
    if ok:
        res = {"state": "updated", "message": "اكتمل التحديث ونجح فحص التشغيل. النسخة السابقة محفوظة للرجوع إليها."}
    else:
        shutil.rmtree(target, ignore_errors=True)
        os.replace(prev, target)
        res = {"state": "rolled_back", "message": "فشل فحص الإصدار الجديد، فأُعيد الإصدار السابق كما كان"}
    _record(res)
    if start:
        start(target)
    return res


def rollback(target: Path) -> dict:
    """Swap the current folder with "<folder>.previous" (the version before the last update)."""
    prev = previous_dir(target)
    if not prev.is_dir():
        return {"state": "failed", "message": "لا توجد نسخة سابقة محفوظة"}
    tmp = target.with_name(target.name + ".swap")
    shutil.rmtree(tmp, ignore_errors=True)
    os.replace(target, tmp)
    os.replace(prev, target)
    os.replace(tmp, prev)
    res = {"state": "rolled_back", "message": "أُعيد الإصدار السابق"}
    _record(res)
    return res


def prepare_rollback(target: Path) -> Path:
    """Copy "<folder>.previous" to a staging folder; that copy then installs itself like an update (and the
    current version becomes the new "<folder>.previous"). The running program cannot swap its own folder."""
    prev = previous_dir(target)
    if not (prev / EXE_NAME).is_file():
        raise UpdateError("لا توجد نسخة سابقة محفوظة")
    dest = updates_dir() / "staging-rollback"
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(prev, dest)
    return dest


def launch_apply(staging: Path) -> None:  # pragma: no cover - Windows, packed program
    """Start the new program to apply itself, then the caller quits."""
    target = install_dir()
    if target is None:
        raise UpdateError("التحديث يعمل في النسخة المثبتة (EXE) فقط")
    subprocess.Popen([str(staging / EXE_NAME), "--apply-update", str(target), str(os.getpid())],
                     close_fds=True, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))


def start_program(folder: Path) -> None:  # pragma: no cover
    subprocess.Popen([str(folder / EXE_NAME)], close_fds=True, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
