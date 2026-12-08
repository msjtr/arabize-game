"""2.0.x fixes: ping is network-only, the on-PC translation time has its own row, fast lines and text size."""
from arabize import network
from arabize.hud import hud_rows

CFG = {"fps": True, "cpu_temp": True, "cpu": True, "gpu_temp": True, "ram": True, "ping": True}
SENSORS = {"cpu": 10.0, "cpu_temp": 50.0, "gpu_temp": None, "gpu_load": None, "ram_used_gb": 4.0, "ram_total_gb": 16.0,
           "ram_pct": 25}


def test_on_pc_translation_time_is_not_recorded_as_ping():
    network.LATENCY.clear(); network.LOCAL_MS.clear()
    network.note_local_ms(950.0)
    assert "local" not in network.LATENCY          # the 1000 ms the user saw was this, not the connection
    assert network.LOCAL_MS["local"] == 950.0


def test_hud_shows_network_ping_and_translation_time_separately():
    rows = {r[0]: r for r in hud_rows(CFG, SENSORS, 60, "running", {"microsoft": 120}, local_ms=900)}
    assert rows["PING"][1] == "120 ms"             # only the connection
    assert rows["TRANS"][1] == "900 ms"            # the model's own time, with its own label


def test_hud_says_no_network_when_only_the_on_pc_model_is_used():
    rows = {r[0]: r for r in hud_rows(CFG, SENSORS, 60, "running", {}, local_ms=900)}
    assert rows["PING"][1] == "بدون شبكة"
    assert rows["TRANS"][1] == "900 ms"


def test_hud_has_no_ping_or_trans_before_anything_was_translated():
    rows = {r[0]: r for r in hud_rows(CFG, SENSORS, 60, "running", {})}
    assert "PING" not in rows and "TRANS" not in rows


def test_arabic_is_never_bigger_than_the_english_line_it_replaces():
    from arabize.overlay import fit_font
    for lh in (8, 10, 12, 16, 24, 40, 90):
        assert fit_font(lh) <= lh * 0.95 + 1e-9, lh      # a small English line gets a smaller Arabic line, not a bigger one


def test_the_size_is_kept_while_ocr_only_jitters_and_changes_for_a_real_change():
    from arabize.overlay import fit_font
    steady = fit_font(30, 1.0, previous=24.0)           # OCR read the same line a few pixels taller
    assert steady == 24.0
    assert abs(fit_font(60, 1.0, previous=24.0) - 48.0) < 1e-9   # a real change of size takes effect
    assert fit_font(10, 1.0, previous=24.0) <= 10 * 0.95         # but never above the (now smaller) source line


def test_place_items_uses_the_hinted_size_for_the_same_line():
    from arabize.overlay import place_items
    it = {"abs": (100, 100, 300, 30), "line_h": 30, "key": "k1", "src": "Hello"}
    meas = lambda item, font, width: font * 1.4
    (_, _, _, _, font, _), = place_items([it], (0, 0, 1920, 1080), (0, 0), 1.0, "cover", meas, 1.0, None, {"k1": 24.0})
    assert font == 24.0


class _FakeLoopback:
    """Sound from the PC: 1 s of quiet, 1.6 s of speech, 1 s of quiet, then nothing more."""
    name = "fake output"

    def __init__(self, rate=16000):
        import numpy as np
        self.np = np
        self.chunks = []
        quiet, talk, tail = np.zeros(rate), 0.3 * np.sin(np.linspace(0, 300 * np.pi, int(1.6 * rate))), np.zeros(rate)
        x = np.concatenate([quiet, talk, tail]).astype(np.float32)
        self.chunks = [x[i:i + 800] for i in range(0, len(x), 800)]     # 50 ms pieces, as the sound card hands them over

    def read(self):
        return self.chunks.pop(0) if self.chunks else None

    def close(self):
        pass


class _FakeWhisper:
    device, note = "cpu", ""

    def __call__(self, audio, lang):
        return "Hurry, they are coming!"


def test_speech_loop_turns_sound_into_a_translated_line(qapp, env, monkeypatch):
    """The part of the speech path that needs no sound card: sound -> sentence -> text -> translation -> a line."""
    import time as _t
    from arabize import audio as A
    s, st, m = env
    monkeypatch.setattr(A, "LoopbackSource", _FakeLoopback)
    monkeypatch.setattr(A, "Transcriber", lambda *a, **k: _FakeWhisper())
    import functools
    import numpy as np

    def loud_part_is_speech(x):                      # a stand-in for Silero VAD: loud samples are speech
        idx = np.nonzero(np.abs(x) > 0.1)[0]
        return [{"start": int(idx[0]), "end": int(idx[-1])}] if idx.size else []
    monkeypatch.setattr(A, "Segmenter", functools.partial(A.Segmenter, vad=loud_part_is_speech))
    s.data["audio"]["on"] = True
    a = A.AudioTranslator(s, m)
    lines, stages = [], []
    a.line.connect(lines.append)
    a.stage.connect(lambda *x: stages.append(x))
    a.start()
    end = _t.time() + 8
    while _t.time() < end and not lines:
        qapp.processEvents(); _t.sleep(0.05)
    a.stop(); a.wait(4000)
    assert lines, f"no line from the speech path; stages: {stages[-5:]}"
    assert lines[0]["src"] == "Hurry, they are coming!" and lines[0]["tr"]


def test_voice_clip_is_converted_to_the_device_rate_without_changing_its_length_in_seconds():
    import numpy as np
    from arabize.tts import resample
    clip = np.sin(np.linspace(0, 40 * np.pi, 16000)).astype(np.float32)      # 1 s at 16 kHz
    out = resample(clip, 16000, 48000)
    assert abs(len(out) - 48000) <= 1                                       # still 1 s, now at the device's 48 kHz
    assert resample(clip, 16000, 16000) is clip


def _alpha_in(img, x, y, w, h):
    """How much of a rectangle of a picture is painted (count of non-transparent pixels)."""
    n = 0
    for yy in range(max(0, y), min(img.height(), y + h), 4):
        for xx in range(max(0, x), min(img.width(), x + w), 4):
            if img.pixelColor(xx, yy).alpha() > 0:
                n += 1
    return n


def test_in_place_picture_paints_only_where_the_english_line_is(qapp):
    from arabize.overlay import in_place_image
    style = {"font_size": 26, "box": "card", "bg": "#0A0E1F", "bg_opacity": 100, "text_fx": "shadow", "bold": True,
             "color": "#FFFFFF", "font_family": "Cairo"}
    it = {"abs": (700, 880, 520, 36), "line_h": 36, "src": "The bridge is out.", "tr": "الجسر مقطوع", "label": "",
          "kind": "dialogue", "key": "k"}
    img = in_place_image([it], (0, 0, 1920, 1080), style)
    assert (img.width(), img.height()) == (1920, 1080)          # the game screen's size: 1 picture pixel = 1 screen pixel
    assert _alpha_in(img, 700, 860, 600, 120) > 0                # painted over the English line
    assert _alpha_in(img, 0, 0, 600, 300) == 0                   # nothing where there is no line
    assert _alpha_in(img, 1500, 0, 400, 300) == 0


def test_in_place_needs_a_screen_and_a_place_otherwise_the_panel_is_used(qapp):
    from arabize.vr import LOCK_H, PANEL_W, VRSubtitle
    it = {"abs": (700, 880, 520, 36), "line_h": 36, "src": "Go", "tr": "اذهب", "label": "", "kind": "dialogue"}
    vs = VRSubtitle()
    vs.style = {"in_place": True, "font_size": 44, "size_lock": True, "box": "card", "bg": "#0A0E1F", "bg_opacity": 80,
                "text_fx": "shadow", "color": "#FFFFFF", "font_family": "Cairo", "bold": True}
    vs.screen_rect = (0, 0, 1920, 1080)
    img = vs.frame([it])
    assert (img.width(), img.height()) == (1920, 1080)           # over the game screen
    assert vs.frame([{"label": "", "tr": "speech", "src": "x", "kind": "speech"}]).width() == PANEL_W   # no place: panel
    vs.style["in_place"] = False
    assert vs.frame([it]).height() == LOCK_H                     # the usual panel, unchanged
