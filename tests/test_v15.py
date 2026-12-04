"""1.5: new text on a still screen is seen, partial reads, screen zones, per-line memory, translation checks,
the local engine's place in the chain, speech segmentation, offline model downloads."""
import hashlib
import io
import json
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from conftest import Fake, fake_ar


# ------------------------------------------------------------------ change detection
def _scene(text=None, y=950, size=28, seed=1):
    rng = np.random.default_rng(seed)
    bg = Image.fromarray(rng.integers(40, 120, (1080, 1920, 3)).astype(np.uint8)).resize((1920, 1080))
    from PIL import ImageFilter
    bg = bg.filter(ImageFilter.GaussianBlur(3))
    if text:
        d = ImageDraw.Draw(bg)
        try:
            f = ImageFont.truetype("arabize/assets/fonts/Cairo-Bold.ttf", size)
        except OSError:
            f = ImageFont.load_default()
        d.text((560, y), text, fill=(255, 255, 255), font=f)
    return np.array(bg)


@pytest.mark.parametrize("size", [18, 28, 44])
def test_new_subtitle_on_a_still_screen_is_read(size):
    """The old whole-picture average was 0.2 for this change against a threshold of 3: the line was never read."""
    from arabize.capture import ChangeDetector
    a, b = _scene("Where did you hide the key, old man?", size=size), _scene("I told you already, it is in the tower.", size=size)
    cd = ChangeDetector(3.0, 150, 280, idle_s=0)
    t = 0.0
    cd.update(a, t)
    fired = []
    for _ in range(12):
        t += 0.05
        fired.append(cd.update(b, t))
    assert fired.count(True) == 1
    y0, y1 = cd.band                                    # only the rows that changed are read
    assert y0 <= 950 and y1 >= 950 + size and (y1 - y0) < 300


def test_text_appearing_on_an_empty_still_screen_is_read():
    from arabize.capture import ChangeDetector
    cd = ChangeDetector(3.0, 150, 280, idle_s=0)
    cd.update(_scene(None), 0.0)
    assert any(cd.update(_scene("Quest updated", y=80), 0.05 * i) for i in range(1, 10))


def test_safety_read_when_nothing_changes_for_long():
    from arabize.capture import ChangeDetector
    cd = ChangeDetector(3.0, 150, 280, idle_s=1.5)
    img = _scene("Hello there")
    cd.update(img, 0.0)
    assert not cd.update(img, 1.0)
    assert cd.update(img, 1.6) and cd.band is None       # whole picture


def test_reading_slows_down_when_reading_is_slow():
    from arabize.capture import ChangeDetector
    cd = ChangeDetector(3.0, 120, 250, idle_s=0)
    cd.min_gap_ms = 900                                   # one read takes 600 ms on this machine
    rng = np.random.default_rng(2)
    t, fires = 0.0, 0
    cd.update(np.zeros((200, 600, 3), np.uint8), t)
    for _ in range(60):                                   # 3 s of a moving picture
        t += 0.05
        fires += cd.update(rng.integers(0, 255, (200, 600, 3), dtype=np.uint8), t)
    assert 2 <= fires <= 4


def test_capture_method_is_retried_after_a_failure(monkeypatch):
    from arabize import capture
    now = [100.0]
    monkeypatch.setattr(capture.time, "monotonic", lambda: now[0])
    c = capture.Capturer("auto")
    c._fail("dxgi", RuntimeError("access lost"))
    assert not c._ok("dxgi")
    now[0] += 3.5
    assert c._ok("dxgi")                                  # tried again, not given up for good
    c._fail("dxgi", RuntimeError("again")); now[0] += 3.5
    assert not c._ok("dxgi")                              # backs off a little longer
    now[0] += 5
    assert c._ok("dxgi")


def test_hdr_frame_is_not_too_dark():
    from arabize.capture import hdr_to_bgr
    f = np.zeros((2, 2, 4), np.float16)
    f[0, 0, :3] = 1.0; f[0, 1, :3] = 0.18; f[1, 0, :3] = 4.0
    out = hdr_to_bgr(f)
    assert out[0, 0, 0] == 255 and 110 <= out[0, 1, 0] <= 125 and out[1, 0, 0] == 255


def test_not_games_are_never_captured_as_the_game():
    from arabize.platform_utils import is_game_exe
    assert is_game_exe("eldenring.exe") and not is_game_exe("Discord.exe") and not is_game_exe("chrome.exe")
    assert not is_game_exe(None)


# ------------------------------------------------------------------ pipeline: partial reads and zones
def _lt(env_ctrl):
    from arabize.pipeline import LiveTranslator
    return LiveTranslator(env_ctrl.settings, env_ctrl.store, env_ctrl.manager)


def test_partial_read_keeps_lines_outside_the_band(env_ctrl):
    from arabize.textproc import Line
    lt = _lt(env_ctrl)
    lt._submit = lambda items, prof: None
    prof = env_ctrl.settings.profile
    img = np.zeros((1080, 1920, 3), np.uint8)
    box = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    lt._ocr_read = lambda im, p: [Line("Quest: Reach the old lighthouse", 0.99, 100, 80, 600, 30),
                                  Line("We leave at dawn, bring your sword.", 0.99, 500, 950, 800, 30)]
    lt._read(img, box, prof, time.monotonic())
    assert len(lt._seen) == 2
    calls = []

    def band_only(im, p):
        calls.append(im.shape)
        return [Line("The storm is coming, take cover now.", 0.99, 500, 950 - 900, 800, 30)]
    lt._ocr_read = band_only
    lt._read(img, box, prof, time.monotonic(), band=(900, 1050))
    assert calls[0][0] == 150                             # only the band was read
    srcs = {s["item"]["src"] for k, s in lt._seen.items() if s["last"] >= lt._read_t - 1e-6}
    assert "Quest: Reach the old lighthouse" in " ".join(srcs) or any("lighthouse" in x for x in srcs)
    assert any("storm" in x for x in srcs) and not any("dawn" in x for x in srcs)


def test_zones_force_the_kind_and_ignore_zones_hide_text(env_ctrl):
    from arabize.textproc import Line
    s = env_ctrl.settings
    s.update_profile("capture.zones", [{"rect": [0, 0, 1920, 200], "kind": "quest"},
                                       {"rect": [0, 880, 1920, 200], "kind": "dialogue"},
                                       {"rect": [1700, 0, 220, 200], "kind": "ignore"}])
    lt = _lt(env_ctrl)
    sent = []
    lt._submit = lambda items, prof: sent.extend(items)
    img = np.zeros((1080, 1920, 3), np.uint8)
    box = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    crops = []

    def read(im, p):
        crops.append(im.shape[:2])
        if im.shape[0] == 200 and len(crops) == 1:
            return [Line("Find the lost sword of the king", 0.99, 100, 50, 600, 30),
                    Line("Ammo 30 of 120", 0.99, 1750, 50, 150, 30)]
        return [Line("Stay close and keep quiet", 0.99, 400, 60, 700, 30)]
    lt._ocr_read = read
    lt._read(img, box, s.profile, time.monotonic(), origin=(0, 0))
    assert crops == [(200, 1920), (200, 1920)]           # the zones, not the whole screen
    kinds = {it["src"]: it["kind"] for it in sent}
    assert kinds.get("Find the lost sword of the king") == "quest"
    assert kinds.get("Stay close and keep quiet") == "dialogue"
    assert not any("Ammo" in k for k in kinds)            # ignored zone


# ------------------------------------------------------------------ translation: per-line memory and checks
def test_each_line_has_its_own_memory(env):
    s, st, m = env
    from arabize.engines import Request  # noqa: F401
    res = m.translate_lines(["Open the gate", "Follow me"], "en", "ar")
    assert [r.engine for r in res] == ["microsoft", "microsoft"]
    n = Fake.calls["microsoft"]
    res = m.translate_lines(["Follow me", "The tower is close"], "en", "ar")
    assert res[0].source.startswith("cache") and res[1].source == "engine"
    assert Fake.calls["microsoft"] == n + 1                  # only the new line went out


def test_english_echo_is_never_shown_as_a_translation(env, monkeypatch):
    from arabize.engines import MicrosoftTranslator
    s, st, m = env
    monkeypatch.setattr(MicrosoftTranslator, "translate", lambda self, r: (r.text, "en"))
    s.data["engines"]["enabled"]["gcloud"] = False
    res = m.translate_lines(["Where did you hide the key, old man?"], "en", "ar")
    assert res == [None]


def test_buttons_and_numbers_survive_translation(env):
    s, st, m = env
    r = m.translate_lines(["Press [E] to open the 3 doors"], "en", "ar")[0]
    assert "[E]" in r.text and "3" in r.text


def test_local_engine_alone_once_installed(env, monkeypatch):
    from arabize import local_mt, models
    s, st, m = env
    assert "local" not in [e.id for e in m._engines()]    # not downloaded yet: the optional cloud engines step in
    monkeypatch.setattr(models, "installed", lambda mid: True)
    monkeypatch.setattr(models, "fingerprint", lambda mid: "abc")
    monkeypatch.setattr(local_mt.LocalEngine, "translate", lambda self, r: ("\n".join(fake_ar(x) for x in r.text.split("\n")), None))
    assert [e.id for e in m._engines()] == ["local", "microsoft", "gcloud"]     # the fixed order
    res = m.translate_lines(["Open the old gate", "Follow me"], "en", "ar")
    assert all(r.engine == "local" and r.local for r in res) and Fake.calls["microsoft"] == 0
    s.data["engines"].update(microsoft_key="", gcloud_key="")
    assert [e.id for e in m._engines()] == ["local"]      # no key, no cloud engine: the program still works


def test_quality_check_and_language_guess():
    from arabize.quality import check, detect
    assert check("You have 250 gold.", "لديك 25 ذهبًا.", "ar") == "number_lost"
    assert check("You have 250 gold.", "لديك ٢٥٠ قطعة ذهبية.", "ar") is None
    assert check("Go now", "اذهب اذهب اذهب اذهب اذهب", "ar") == "repeats"
    assert check("Mara", "Mara", "ar") is None            # a name may stay as it is
    assert detect("Où est la clé ? Je ne sais pas.") == "fr" and detect("Wo ist der Schlüssel?") == "de"


def test_old_settings_move_to_the_fixed_engine_order(tmp_path):
    from arabize.config import Settings
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"engines": {"order": ["google", "mymemory"], "enabled": {"google": True, "mymemory": True},
                                         "claude_key": "sk-old"}}))
    s = Settings(p)
    assert s.data["engines"]["order"] == ["local", "microsoft", "gcloud", "amazon", "libre"]
    assert "google" not in s.data["engines"]["enabled"] and "claude_key" not in s.data["engines"]


# ------------------------------------------------------------------ speech
def _energy_vad(audio):
    """Stand-in for Silero: 20 ms frames louder than 0.05 are speech."""
    f = 320
    n = len(audio) // f
    loud = np.abs(audio[:n * f]).reshape(n, f).mean(axis=1) > 0.05
    out, start = [], None
    for i, l in enumerate(loud):
        if l and start is None:
            start = i
        if not l and start is not None:
            if i - start > 5:
                out.append({"start": start * f, "end": i * f})
            start = None
    if start is not None:
        out.append({"start": start * f, "end": n * f})
    return out


def test_speech_is_cut_into_sentences_at_pauses():
    from arabize.audio import SR, Segmenter
    seg = Segmenter(vad=_energy_vad)
    t = np.arange(int(1.2 * SR)) / SR
    speech = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    stream = np.concatenate([np.zeros(SR // 2), speech, np.zeros(SR), speech, np.zeros(SR)]).astype(np.float32)
    got = []
    for i in range(0, len(stream), 1600):
        got += seg.feed(stream[i:i + 1600])
    assert len(got) == 2 and all(1.1 * SR < len(g) < 1.7 * SR for g in got)


def test_long_speech_is_sent_every_few_seconds():
    from arabize.audio import SR, Segmenter
    seg = Segmenter(vad=_energy_vad, max_speech_s=4.0)
    t = np.arange(int(9 * SR)) / SR
    stream = (0.3 * np.sin(2 * np.pi * 200 * t)).astype(np.float32)
    got = []
    for i in range(0, len(stream), 1600):
        got += seg.feed(stream[i:i + 1600])
    assert len(got) >= 2


def test_whisper_lines_it_is_unsure_of_are_dropped():
    from arabize.audio import clean_transcript
    S = type("S", (), {})

    def s(text, nsp=0.1, lp=-0.3, cr=1.2):
        x = S(); x.text, x.no_speech_prob, x.avg_logprob, x.compression_ratio = text, nsp, lp, cr
        return x
    assert clean_transcript([s(" Open the gate."), s(" Thanks for watching!"), s("la la", nsp=0.9),
                             s("...", lp=-1.5), s(" Follow me.")]) == "Open the gate. Follow me."


def test_sound_is_turned_into_16k_mono():
    from arabize.audio import to_mono_16k
    x = np.zeros(48000 * 2, np.float32)                   # 1 s of stereo 48 kHz
    assert to_mono_16k(x, 48000, 2).shape == (16000,)
    assert to_mono_16k(np.zeros(44100, np.float32), 44100, 1).shape == (16000,)


def test_speech_layer_shows_next_to_the_dialogue(env_ctrl, qapp):
    c = env_ctrl
    c.speech_items = [{"kind": "speech", "label": "", "src": "Get down!", "tr": "انبطح!", "until": time.monotonic() + 9}]
    c._show([{"kind": "dialogue", "label": "", "src": "We leave at dawn", "tr": "سننطلق فجراً"}])
    for _ in range(20):
        qapp.processEvents(); time.sleep(0.01)
    assert c.overlay.layers["speech"].isVisible() and c.overlay.layers["dialogue"].isVisible()
    c._on_cleared()                                       # the game text went away; what was said stays a moment
    qapp.processEvents()
    assert c.overlay.layers["speech"].isVisible()
    c.speech_items[0]["until"] = 0
    c._prune_speech()
    for _ in range(40):
        qapp.processEvents(); time.sleep(0.01)
    c.overlay.clear(animate=False)


def test_speech_already_on_screen_is_not_shown_twice(env_ctrl):
    c = env_ctrl
    c.last_items = [{"kind": "dialogue", "src": "We leave at dawn. Bring your sword.", "tr": "x"}]
    c._on_speech({"kind": "speech", "src": "We leave at dawn, bring your sword", "tr": "سننطلق فجراً", "label": ""})
    assert c.speech_items == []


# ------------------------------------------------------------------ offline models: download and checks
def _zip_bytes(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


@pytest.fixture
def model_server(monkeypatch, tmp_path):
    from arabize import models
    monkeypatch.setenv("ARABIZE_HOME", str(tmp_path))
    good = _zip_bytes({"model.bin": b"x" * 5000, "config.json": "{}"})
    files = {"faster-whisper-base.zip": good, "faster-whisper-small.zip": good,
             "opus-mt-en-ar-int8.zip": _zip_bytes({"../evil.txt": "x"})}
    man = {k: {"sha256": hashlib.sha256(v).hexdigest(), "size": len(v)} for k, v in files.items()}
    man["faster-whisper-small.zip"]["sha256"] = "0" * 64           # published fingerprint does not match
    files["models.json"] = json.dumps(man).encode()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = files.get(self.path.rsplit("/", 1)[-1])
            if body is None:
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header("content-length", str(len(body))); self.end_headers()
            self.wfile.write(body)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(models, "RELEASE", f"http://127.0.0.1:{srv.server_address[1]}/")
    monkeypatch.setattr(models, "_manifest", None)
    yield models
    srv.shutdown()


def test_model_download_is_checked_before_use(model_server):
    models = model_server
    seen = []
    models.download("whisper-base", progress=lambda d, t: seen.append((d, t)))
    assert models.installed("whisper-base") and (models.path("whisper-base") / "model.bin").is_file()
    assert seen and seen[-1][0] == seen[-1][1]
    with pytest.raises(models.ModelError):
        models.download("whisper-small")                   # fingerprint mismatch: refused
    assert not models.installed("whisper-small")
    with pytest.raises(models.ModelError):
        models.download("opus-en-ar")                      # a path outside the model folder: refused
    assert not models.installed("opus-en-ar")
