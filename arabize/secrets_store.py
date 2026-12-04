"""API keys kept encrypted for this Windows user (DPAPI), never in clear text in the settings file or the log.

On Windows a key is stored as "dpapi:<base64>", readable only by the same Windows account on the same PC.
Elsewhere (tests, development on Linux) it is stored as "plain:<base64>" and the settings page says so.
"""
from __future__ import annotations

import base64
import ctypes
import sys

IS_WIN = sys.platform == "win32"


class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> _BLOB:
    buf = ctypes.create_string_buffer(data, len(data))
    return _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _dpapi(data: bytes, protect: bool) -> bytes:  # pragma: no cover - Windows only
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    src, out = _blob(data), _BLOB()
    entropy = _blob(b"ArabizeGame-keys-v1")
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if protect:
        ok = fn(ctypes.byref(src), "ArabizeGame", ctypes.byref(entropy), None, None, 0x01, ctypes.byref(out))
    else:
        ok = fn(ctypes.byref(src), None, ctypes.byref(entropy), None, None, 0x01, ctypes.byref(out))
    if not ok:
        raise OSError("DPAPI failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def protect(value: str) -> str:
    if not value:
        return ""
    raw = value.encode("utf-8")
    if IS_WIN:
        try:
            return "dpapi:" + base64.b64encode(_dpapi(raw, True)).decode()
        except Exception:
            pass
    return "plain:" + base64.b64encode(raw).decode()


def reveal(stored: str) -> str:
    if not stored:
        return ""
    try:
        if stored.startswith("dpapi:"):
            return _dpapi(base64.b64decode(stored[6:]), False).decode("utf-8") if IS_WIN else ""
        if stored.startswith("plain:"):
            return base64.b64decode(stored[6:]).decode("utf-8")
    except Exception:
        return ""
    return stored          # an old clear-text value: still usable; it is re-saved encrypted on next change


def is_encrypted(stored: str) -> bool:
    return stored.startswith("dpapi:")


def masked(stored: str) -> str:
    v = reveal(stored)
    return "" if not v else ("•" * 8 + v[-4:] if len(v) > 8 else "•" * len(v))
