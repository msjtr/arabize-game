"""Integration: the offline models load and work through the app's own code (run by .github/workflows/models.yml).

Skipped unless ARABIZE_MODELS_DIST points to the folder with the model zips and models.json.
"""
import json
import os
import time
import zipfile
from pathlib import Path

import numpy as np
import pytest

DIST = os.environ.get("ARABIZE_MODELS_DIST")
pytestmark = pytest.mark.skipif(not DIST, reason="ARABIZE_MODELS_DIST not set (models are tested in the models workflow)")

GAME_LINES = [
    "Where did you hide the key, old man?",
    "We leave at dawn. Bring your sword.",
    "Press [E] to open the door.",
    "You found 250 gold coins.",
    "Quest updated: Reach the old lighthouse.",
    "I told you already, it is in the tower.",
    "Don't trust the merchant. He works for the king.",
    "Your health is low. Drink a potion!",
    "The bridge is out. We need another way across.",
    "Thank you, stranger. You saved my village.",
    "Talk to the blacksmith in the market square.",
    "Not today.",
    "Load game",
    "Settings",
    "Are you sure you want to quit? Unsaved progress will be lost.",
    "Collect 5 wolf pelts for the hunter.",
    "Stay close to me and keep your voice down.",
    "The storm will reach the harbour before sunset.",
    "Level up! You reached level 12.",
    "Hold [Space] to sprint.",
]


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    os.environ["ARABIZE_HOME"] = str(home)
    from arabize import models
    man = json.loads((Path(DIST) / "models.json").read_text())
    for mid, info in models.CATALOG.items():
        f = Path(DIST) / info["file"]
        assert info["file"] in man, f"{info['file']} missing from models.json"
        dest = models.path(mid); dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(f) as zf:
            models._safe_extract(zf, dest)
        (dest / "ok.json").write_text("{}")
    return models


def _run(model_id, installed):
    from arabize import local_mt, quality
    from arabize.engines import Request
    local_mt.unload()
    e = local_mt.LocalEngine({"local_model": model_id, "local_device": "cpu"})
    assert e.available()
    t = time.perf_counter(); e.warmup(); load_ms = (time.perf_counter() - t) * 1000
    good, times = 0, []
    print(f"\n=== {model_id} (load {load_ms:.0f} ms, device {local_mt.STATUS['device']}) ===")
    for line in GAME_LINES:
        t = time.perf_counter()
        out, _ = e.translate(Request(line, "en", "ar"))
        times.append((time.perf_counter() - t) * 1000)
        bad = quality.check(line, out, "ar")
        good += bad is None
        print(f"{times[-1]:6.0f} ms  {'OK ' if bad is None else bad:>16}  {line}  ->  {out}")
    t = time.perf_counter()
    out, _ = e.translate(Request("\n".join(GAME_LINES[:8]), "en", "ar"))
    batch_ms = (time.perf_counter() - t) * 1000
    assert len(out.split("\n")) == 8                 # a batch comes back line for line
    print(f"median {sorted(times)[len(times) // 2]:.0f} ms per line, batch of 8: {batch_ms:.0f} ms, checks passed {good}/{len(GAME_LINES)}")
    return good


def test_nllb_translates_game_text_to_arabic(installed):
    assert _run("nllb-600m", installed) >= int(len(GAME_LINES) * 0.8)


def test_opus_translates_game_text_to_arabic(installed):
    assert _run("opus-en-ar", installed) >= int(len(GAME_LINES) * 0.6)


def test_manager_uses_the_local_engine_alone(installed, tmp_path):
    from arabize.cache import Store
    from arabize.config import Settings
    from arabize.engines import Manager
    s = Settings(tmp_path / "s.json"); st = Store(tmp_path / "m.db")
    m = Manager(s, st)
    assert [e.id for e in m._engines()] == ["local"]            # nothing goes online once the model is installed
    res = m.translate_lines(["Open the gate.", "Follow me."], "en", "ar")
    assert all(r is not None and r.engine == "local" for r in res)


@pytest.mark.parametrize("model_id", ["whisper-base", "whisper-small"])
def test_whisper_writes_down_speech(installed, model_id):
    wav = os.environ.get("ARABIZE_SPEECH_WAV")
    if not wav:
        pytest.skip("no speech sample")
    import wave
    from arabize.audio import SR, Segmenter, Transcriber, to_mono_16k
    with wave.open(wav) as w:
        rate, ch = w.getframerate(), w.getnchannels()
        pcm = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    audio = to_mono_16k(pcm, rate, ch)
    audio = np.concatenate([np.zeros(SR // 2, np.float32), audio, np.zeros(SR, np.float32)])
    seg = Segmenter()
    pieces = []
    for i in range(0, len(audio), 1600):                         # 100 ms at a time, like the live sound
        pieces += seg.feed(audio[i:i + 1600])
    assert pieces, "the speech detector found no sentence"
    asr = Transcriber(model_id)
    t = time.perf_counter()
    text = " ".join(asr(p, "en") for p in pieces)
    print(f"\n{model_id}: {text!r} in {(time.perf_counter() - t) * 1000:.0f} ms")
    assert "gate" in text.lower() and "tower" in text.lower()
