import os
# -*- mode: python ; coding: utf-8 -*-
# Build:  pyinstaller --noconfirm ArabizeGame.spec   ->  dist/ArabizeGame/ArabizeGame.exe
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules

datas = [("arabize/assets", "arabize/assets")]
if os.path.isfile("arabize/update_key.txt"):          # public key for checking signed updates (written by the build)
    datas.append(("arabize/update_key.txt", "arabize"))
binaries, hidden = [], []
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs
# 1.5: offline translation and speech (ctranslate2 runtime, sentencepiece, faster-whisper with its Silero VAD model,
# PyAV and tokenizers that faster-whisper imports, PyAudioWPatch for the PC sound)
for pkg in ("rapidocr_onnxruntime", "openvr", "ctranslate2", "sentencepiece", "faster_whisper", "av", "tokenizers") + (
        ("windows_capture", "pyaudiowpatch") if sys.platform == "win32" else ()):
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hidden += h
# Wheels repaired by delvewheel keep their DLLs in a sibling "<package>.libs" folder that collect_all() misses
# (sentencepiece: "DLL load failed" in the packed exe). Bring those folders along at the same relative place.
import glob
import importlib.util
import os


def _delvewheel_libs(pkg):
    try:
        spec = importlib.util.find_spec(pkg)
    except Exception:
        return []
    if not spec or not spec.origin:
        return []
    libs = os.path.join(os.path.dirname(os.path.dirname(spec.origin)), f"{pkg}.libs")
    return [(f, f"{pkg}.libs") for f in glob.glob(os.path.join(libs, "*")) if os.path.isfile(f)]


for pkg in ("sentencepiece", "ctranslate2", "av", "tokenizers", "pyaudiowpatch", "onnxruntime", "numpy"):
    binaries += _delvewheel_libs(pkg)
# PresentMon (Intel, MIT) for the FPS readout, when the build fetched it (see the CI workflow / build_windows.bat)
import os
if os.path.isfile("vendor/PresentMon.exe"):
    binaries.append(("vendor/PresentMon.exe", "presentmon"))
# onnxruntime: only the runtime itself, not its model-conversion tools (which drag in scipy/pandas/sympy)
binaries += collect_dynamic_libs("onnxruntime")
hidden += collect_submodules("onnxruntime.capi")
if sys.platform == "win32":
    hidden += ["pynput.keyboard._win32", "pynput.mouse._win32"]
    try:
        hidden += collect_submodules("winrt")
    except Exception:
        pass
else:
    hidden += ["pynput.keyboard._xorg", "pynput.mouse._xorg"]

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    excludes=["tkinter", "matplotlib", "IPython", "pytest", "scipy", "pandas", "sympy", "cryptography", "lxml",
              "onnxruntime.tools", "onnxruntime.transformers", "onnxruntime.quantization", "torch", "tensorflow",
              "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.Qt3DCore", "PySide6.QtQuick",
              "PySide6.QtQml", "PySide6.QtMultimedia", "PySide6.QtCharts", "PySide6.QtDataVisualization", "PySide6.QtPdf"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="ArabizeGame", console=False,
          icon="arabize/assets/app.ico", upx=False)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="ArabizeGame")
