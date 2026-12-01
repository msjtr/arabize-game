"""Screen capture (multi-monitor, region) and cheap change detection."""
from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass

import numpy as np

try:
    import mss  # type: ignore
except Exception:  # pragma: no cover
    mss = None


@dataclass
class Monitor:
    index: int        # 1-based, matches the settings file
    left: int
    top: int
    width: int
    height: int
    primary: bool = False

    @property
    def label(self) -> str:
        tag = " (الرئيسية)" if self.primary else ""
        return f"الشاشة {self.index}{tag} — {self.width}×{self.height}"


METHODS = [
    ("auto", "تلقائي (الأفضل)", "يستخدم DXGI، ويرجع لطريقة النظام القديمة إن لم يعمل"),
    ("window", "نافذة اللعبة فقط (مثل OBS)", "يلتقط نافذة اللعبة نفسها حتى لو غطّتها نوافذ أخرى أو كانت على شاشة ثانية"),
    ("dxgi", "الشاشة عبر DXGI", "سريع، ويعمل مع ألعاب ملء الشاشة"),
    ("gdi", "طريقة النظام القديمة", "للأجهزة القديمة فقط؛ قد تظهر بعض الألعاب سوداء"),
]


class CaptureError(RuntimeError):
    pass


class _GdiSource:
    """mss (GDI BitBlt). Works everywhere, but DirectX games in fullscreen can come out black."""
    name = "gdi"

    def __init__(self):
        if mss is None:
            raise CaptureError("مكتبة التقاط الشاشة mss غير مثبتة")
        self.sct = mss.MSS() if hasattr(mss, "MSS") else mss.mss()

    def monitors(self) -> list[dict]:
        return list(self.sct.monitors[1:])

    def grab(self, box: dict) -> np.ndarray:
        return np.ascontiguousarray(np.asarray(self.sct.grab(box))[:, :, :3])

    def close(self):
        try:
            self.sct.close()
        except Exception:
            pass


class _DxgiSource:  # pragma: no cover - Windows only, exercised by tests/test_windows.py on real Windows
    """DXGI Desktop Duplication: reads what the GPU shows on a monitor, fullscreen games included.
    Returns the previous frame when nothing changed on screen, which costs almost nothing."""
    name = "dxgi"

    def __init__(self, mon: Monitor, count: int):
        try:
            from windows_capture import DxgiDuplicationSession  # type: ignore
        except Exception as e:
            raise CaptureError(f"DXGI غير متاح: {e}")
        self.mon = mon
        self.session = None
        # the library numbers monitors in the same order as Windows; confirm by size, then try the others
        order = [mon.index] + [i for i in range(1, count + 1) if i != mon.index]
        for i in order:
            try:
                sess = DxgiDuplicationSession(i)
                fr = None
                for _ in range(6):
                    fr = sess.acquire_frame(timeout_ms=50)
                    if fr is not None:
                        break
                if fr is not None and (fr.width, fr.height) == (mon.width, mon.height):
                    self.session, self.last = sess, _bgr(fr)
                    break
            except Exception:
                continue
        if self.session is None:
            raise CaptureError("تعذّر بدء DXGI لهذه الشاشة")

    def grab(self, box: dict) -> np.ndarray:
        try:
            fr = self.session.acquire_frame(timeout_ms=0)
        except Exception:
            self.session.recreate()      # display mode changed, game switched to fullscreen, etc.
            fr = None
        if fr is not None:
            self.last = _bgr(fr)
        x, y = box["left"] - self.mon.left, box["top"] - self.mon.top
        return np.ascontiguousarray(self.last[y:y + box["height"], x:x + box["width"]])

    def close(self):
        self.session = None


def hdr_to_bgr(rgba: np.ndarray) -> np.ndarray:
    """An HDR frame (linear light, 1.0 = SDR white) as an ordinary 8-bit picture: clip, then the sRGB curve.
    Without the curve the picture comes out far too dark and the text reader misses light-on-dark text."""
    lin = np.clip(np.asarray(rgba[..., :3], dtype=np.float32), 0.0, 1.0)
    srgb = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * np.power(lin, 1 / 2.4) - 0.055)
    return np.ascontiguousarray((srgb[..., ::-1] * 255.0 + 0.5).astype(np.uint8))   # RGB -> BGR


def _bgr(fr) -> np.ndarray:  # pragma: no cover - Windows only
    if getattr(fr, "color_format", "") == "rgba16f":
        return hdr_to_bgr(fr.to_numpy())
    return np.ascontiguousarray(fr.to_bgr())


class _WindowSource:  # pragma: no cover - Windows only
    """Windows Graphics Capture of one window (the same API OBS uses for window capture). It sees the game
    even when other windows are on top of it. Frames arrive on the library's thread; we keep the latest."""
    name = "window"

    def __init__(self, hwnd: int):
        try:
            from windows_capture import WindowsCapture  # type: ignore
        except Exception as e:
            raise CaptureError(f"التقاط النافذة غير متاح: {e}")
        self.hwnd = hwnd
        self._lock = threading.Lock()
        self._frame: np.ndarray | None = None
        self._closed = False
        cap = WindowsCapture(cursor_capture=False, draw_border=False, window_hwnd=int(hwnd), minimum_update_interval=66)

        @cap.event
        def on_frame_arrived(frame, control):
            if self._closed:
                control.stop(); return
            img = np.ascontiguousarray(frame.frame_buffer[:, :, :3])
            with self._lock:
                self._frame = img

        @cap.event
        def on_closed():
            self._closed = True

        self.control = cap.start_free_threaded()
        t0 = time.monotonic()
        while self._frame is None and time.monotonic() - t0 < 2.0 and not self._closed:
            time.sleep(0.02)
        if self._frame is None:
            self.close()
            raise CaptureError("لم تصل صورة من نافذة اللعبة")

    @property
    def alive(self) -> bool:
        return not self._closed

    def grab(self, box: dict) -> np.ndarray:
        with self._lock:
            img = self._frame
        x, y = box.get("wx", 0), box.get("wy", 0)
        return np.ascontiguousarray(img[y:y + box["height"], x:x + box["width"]])

    def size(self) -> tuple[int, int]:
        with self._lock:
            h, w = self._frame.shape[:2]
        return w, h

    def close(self):
        self._closed = True
        try:
            self.control.stop()
        except Exception:
            pass


class Capturer:
    """Grabs a monitor, a region of it, or the game window. One instance per thread.

    method: "auto" (DXGI, falling back to GDI), "dxgi", "gdi", or "window" (the game window via Windows Graphics
    Capture, falling back to auto). self.active tells which one is really in use."""

    def __init__(self, method: str = "auto"):
        self.method = method
        self._gdi: _GdiSource | None = None
        self._dxgi: dict[int, _DxgiSource] = {}
        self._win: _WindowSource | None = None
        self._retry_at: dict[str, float] = {}     # method -> when to try it again after a failure
        self._fails: dict[str, int] = {}
        self.active = "gdi"
        self.note = ""

    RETRY_S = (3.0, 8.0, 20.0, 45.0)

    def _ok(self, m: str) -> bool:
        return time.monotonic() >= self._retry_at.get(m, 0.0)

    def _fail(self, m: str, err) -> None:
        """A failure (alt-tab, resolution change, a UAC prompt...) rests the method for a while, then it is tried again.
        Giving up for good sent fullscreen games to the old method, which shows them black."""
        n = self._fails.get(m, 0)
        self._fails[m] = n + 1
        self._retry_at[m] = time.monotonic() + self.RETRY_S[min(n, len(self.RETRY_S) - 1)]
        self.note = str(err)

    def _good(self, m: str) -> None:
        self._fails.pop(m, None); self._retry_at.pop(m, None)

    # ---------- monitors ----------
    def _gdi_src(self) -> _GdiSource:
        if self._gdi is None:
            self._gdi = _GdiSource()
        return self._gdi

    def monitors(self) -> list[Monitor]:
        mons = self._gdi_src().monitors()
        out = []
        for i, m in enumerate(mons, 1):
            out.append(Monitor(i, m["left"], m["top"], m["width"], m["height"], primary=(m["left"] == 0 and m["top"] == 0)))
        if out and not any(m.primary for m in out):
            out[0].primary = True
        return out

    def monitor(self, index: int) -> Monitor:
        mons = self.monitors()
        if not mons:
            raise RuntimeError("لم يُعثر على أي شاشة")
        return mons[index - 1] if 1 <= index <= len(mons) else mons[0]

    # ---------- grabbing ----------
    def grab(self, monitor_index: int, region: list[int] | None = None, game: tuple[int, str] | None = None
             ) -> tuple[np.ndarray, dict]:
        """Returns (BGR image, absolute bbox dict). region is relative to the monitor.
        game=(hwnd, exe) is used by the "window" method."""
        if self.method == "window" and not region and self._ok("window"):
            got = self._grab_window(game)
            if got is not None:
                return got
        mon = self.monitor(monitor_index)
        if region:
            x, y, w, h = [int(v) for v in region]
            x = max(0, min(x, mon.width - 1)); y = max(0, min(y, mon.height - 1))
            w = max(8, min(w, mon.width - x)); h = max(8, min(h, mon.height - y))
            box = {"left": mon.left + x, "top": mon.top + y, "width": w, "height": h}
        else:
            box = {"left": mon.left, "top": mon.top, "width": mon.width, "height": mon.height}
        if self.method in ("auto", "dxgi", "window") and self._ok("dxgi") and sys.platform == "win32":
            try:
                src = self._dxgi.get(mon.index)
                if src is None or (src.mon.width, src.mon.height, src.mon.left, src.mon.top) != (mon.width, mon.height, mon.left, mon.top):
                    src = self._dxgi[mon.index] = _DxgiSource(mon, len(self.monitors()))
                img = src.grab(box)
                if img.size:
                    self.active = "dxgi"
                    self._good("dxgi")
                    return img, box
            except Exception as e:
                self._dxgi.pop(mon.index, None)
                self._fail("dxgi", e)
        self.active = "gdi"
        return self._gdi_src().grab(box), box

    def _grab_window(self, game):
        from .platform_utils import window_rect
        if not game:
            return None
        hwnd = game[0]
        try:
            if self._win is None or self._win.hwnd != hwnd or not self._win.alive:
                if self._win is not None:
                    self._win.close()
                self._win = _WindowSource(hwnd)
            rect = window_rect(hwnd)
            if not rect:
                return None
            fw, fh = self._win.size()
            # the captured frame is the window as drawn; place it on the screen rectangle of the window
            box = {"left": rect[0], "top": rect[1], "width": min(fw, rect[2]), "height": min(fh, rect[3]), "wx": 0, "wy": 0}
            img = self._win.grab(box)
            if not img.size:
                return None
            self.active = "window"
            self._good("window")
            return img, {k: box[k] for k in ("left", "top", "width", "height")}
        except Exception as e:
            if self._win is not None:
                self._win.close(); self._win = None
            self._fail("window", e)
            return None

    def close(self):
        for s in list(self._dxgi.values()):
            s.close()
        self._dxgi.clear()
        if self._win is not None:
            self._win.close()
        if self._gdi is not None:
            self._gdi.close()


def thumb(img: np.ndarray, width: int = 320) -> np.ndarray:
    """Small grayscale copy, area-averaged: every pixel of the picture counts, so thin letters are not skipped
    (sampling one pixel in ten, as before, missed most of the strokes of a subtitle)."""
    h, w = img.shape[:2]
    tw = max(8, min(width, w)); th = max(4, round(h * tw / w))
    try:
        import cv2  # shipped with rapidocr
        small = cv2.resize(img, (tw, th), interpolation=cv2.INTER_AREA)
    except Exception:  # pragma: no cover - numpy fallback
        fy, fx = max(1, h // th), max(1, w // tw)
        small = img[:th * fy, :tw * fx].reshape(th, fy, tw, fx, -1).mean(axis=(1, 3))
    small = np.asarray(small, dtype=np.float32)
    return small[..., 0] * 0.114 + small[..., 1] * 0.587 + small[..., 2] * 0.299


def cell_diff(a: np.ndarray, b: np.ndarray, cell: int) -> np.ndarray:
    """Mean absolute change in each cell x cell square of two thumbnails."""
    h, w = a.shape
    gh, gw = max(1, h // cell), max(1, w // cell)
    d = np.abs(a[:gh * cell, :gw * cell] - b[:gh * cell, :gw * cell])
    return d.reshape(gh, cell, gw, cell).mean(axis=(1, 3))


class ChangeDetector:
    """Says when to read the screen, and which part of it.

    The picture is cut into small squares and each square is compared on its own. A new subtitle on a still background
    changes a few squares a lot, which the old whole-picture average (0.2 for a new line on a 1080p screen, against a
    threshold of 3) never noticed.

    - New text on a still picture: read once it stops changing (stable_ms), only the band of rows that changed.
    - A moving picture (camera, water, particles): read every max_wait_ms anyway, and never more often than min_gap_ms
      (the pipeline raises it when reading is slow, so the reader never eats the game's processor).
    - Changes are measured against the picture of the last read, so text that fades in slowly is caught too.
    - Nothing seen for idle_s: one safety read of the whole picture.
    """

    CELL = 10            # thumbnail pixels per square (about 60 screen pixels on a 1080p screen)
    MOVE_FRAC = 0.30     # this share of squares changing = the whole scene moves

    def __init__(self, sensitivity: float = 3.0, stable_ms: int = 120, max_wait_ms: int = 250, idle_s: float = 1.5):
        self.sensitivity = sensitivity
        self.stable_ms = stable_ms
        self.max_wait_ms = max_wait_ms
        self.min_gap_ms = 0.0
        self.idle_s = idle_s
        self.prev: np.ndarray | None = None
        self.ref: np.ndarray | None = None
        self.changing = False
        self.still_since = 0.0
        self.change_start = 0.0
        self.last_fire = -1e9
        self.force = True  # first frame is always read
        self.band: tuple[int, int] | None = None   # rows (in image pixels) to read on this fire; None = all

    @property
    def threshold(self) -> float:
        # the old setting was a whole-picture average; one square needs a larger change to count
        return max(6.0, float(self.sensitivity) * 2.5)

    def _fire(self, now: float, t: np.ndarray, mask: np.ndarray | None, img_h: int) -> bool:
        self.last_fire = now
        self.ref = t
        self.changing = False
        self.band = None
        if mask is not None and mask.any() and mask.mean() < self.MOVE_FRAC:
            rows = np.nonzero(mask.any(axis=1))[0]
            scale = img_h / t.shape[0]
            y0 = max(0, int((rows.min() - 1) * self.CELL * scale))
            y1 = min(img_h, int((rows.max() + 2) * self.CELL * scale))
            if (y1 - y0) < img_h * 0.6:
                self.band = (y0, y1)
        return True

    def update(self, img: np.ndarray, now: float) -> bool:
        t = thumb(img)
        h = img.shape[0]
        first = self.ref is None or self.ref.shape != t.shape or self.prev is None or self.prev.shape != t.shape
        prev, self.prev = self.prev, t
        if first or self.force:
            self.force = False
            return self._fire(now, t, None, h)
        thr = self.threshold
        since_ref = cell_diff(t, self.ref, self.CELL) >= thr
        if not since_ref.any():
            self.changing = False
            if self.idle_s and now - self.last_fire >= self.idle_s:
                return self._fire(now, t, None, h)       # safety read: nothing must stay unread for long
            return False
        if not self.changing:
            self.changing, self.change_start, self.still_since = True, now, now
        gap_ok = (now - self.last_fire) * 1000 >= max(self.min_gap_ms, 0)
        moving = bool((cell_diff(t, prev, self.CELL) >= thr).any())
        if moving:
            self.still_since = now
            wait = self.max_wait_ms / 1000
            if self.max_wait_ms and now - self.change_start >= wait and now - self.last_fire >= wait and gap_ok:
                return self._fire(now, t, since_ref, h)       # keeps moving: read anyway
            return False
        if (now - self.still_since) * 1000 >= self.stable_ms and gap_ok:
            return self._fire(now, t, since_ref, h)
        return False

    def trigger(self) -> None:
        self.force = True
