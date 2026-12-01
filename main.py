"""عرب لعبتك | Arabize Game — entry point.

Usage:
  python main.py              start normally
  python main.py --minimized  start in the system tray
  python main.py --tutorial   show the tutorial again
  python main.py --selftest out.txt   check that every bundled part loads (used by the build), then exit
"""
from __future__ import annotations

import os
import sys


def selftest(path: str) -> int:
    """Import every part the offline features need. The build runs this on the packed exe."""
    lines, ok = [], True
    for mod in ("ctranslate2", "sentencepiece", "faster_whisper", "faster_whisper.vad", "onnxruntime",
                "rapidocr_onnxruntime", "numpy", "arabize.local_mt", "arabize.audio", "arabize.quality") + (
            ("pyaudiowpatch", "windows_capture") if sys.platform == "win32" else ()):
        try:
            __import__(mod)
            lines.append(f"OK   {mod}")
        except Exception as e:  # pragma: no cover - packaging problem
            ok = False
            lines.append(f"FAIL {mod}: {e!r}")
    try:
        import numpy as np
        from faster_whisper.vad import get_speech_timestamps
        get_speech_timestamps(np.zeros(16000, np.float32))
        lines.append("OK   silero vad runs")
    except Exception as e:
        ok = False
        lines.append(f"FAIL silero vad: {e!r}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 0 if ok else 3


def main() -> int:
    if "--selftest" in sys.argv:
        i = sys.argv.index("--selftest")
        return selftest(sys.argv[i + 1] if i + 1 < len(sys.argv) else "selftest.txt")
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    from PySide6.QtCore import QLockFile, QDir
    from PySide6.QtWidgets import QApplication, QMessageBox

    from arabize.app import Controller
    from arabize.config import APP_NAME_EN, data_dir
    from arabize.ui import theme
    from arabize.ui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME_EN)
    app.setOrganizationName("ArabizeGame")
    app.setQuitOnLastWindowClosed(False)
    theme.apply(app)

    lock = QLockFile(str(data_dir() / "running.lock"))
    if not lock.tryLock(100):
        QMessageBox.information(None, "عرب لعبتك", "البرنامج يعمل بالفعل — تجده بجانب الساعة في شريط المهام.")
        return 0

    from arabize import logs
    logs.setup()
    ctrl = Controller()
    win = MainWindow(ctrl)
    ctrl.window = win
    ctrl.setup_tray()
    bad = ctrl.apply_hotkeys()
    if bad and len(bad) < 5:
        ctrl.toast("بعض الاختصارات لم تُفعّل — راجع صفحة الاختصارات", err=True)
    if "--minimized" not in sys.argv:
        win.show()
    if ctrl.settings.data.get("first_run") or "--tutorial" in sys.argv:
        ctrl.show_tutorial()
    app.aboutToQuit.connect(lambda: (ctrl.quit() if not ctrl.quitting else None))
    if not ctrl.tray_available():
        app.setQuitOnLastWindowClosed(True)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
