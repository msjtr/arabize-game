"""2.0: signed updates with rollback, dubbing clip manager, output modes, diagnostics, VR size lock, key safety."""
import base64
import hashlib
import io
import json
import logging
import threading
import time
import wave
import zipfile
from pathlib import Path

import numpy as np
import pytest


# ------------------------------------------------------------------ Ed25519 (RFC 8032 vectors + cryptography)
RFC = [
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
]


@pytest.mark.parametrize("seed,pub,msg,sig", RFC)
def test_ed25519_rfc8032_vectors(seed, pub, msg, sig):
    from arabize import ed25519
    assert ed25519.public_from_seed(bytes.fromhex(seed)).hex() == pub
    assert ed25519.sign(bytes.fromhex(seed), bytes.fromhex(msg)).hex() == sig
    assert ed25519.verify(bytes.fromhex(pub), bytes.fromhex(msg), bytes.fromhex(sig))
    assert not ed25519.verify(bytes.fromhex(pub), bytes.fromhex(msg) + b"x", bytes.fromhex(sig))
    bad = bytearray(bytes.fromhex(sig)); bad[5] ^= 1
    assert not ed25519.verify(bytes.fromhex(pub), bytes.fromhex(msg), bytes(bad))


def test_ed25519_matches_the_cryptography_package():
    crypto = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    from cryptography.hazmat.primitives import serialization
    from arabize import ed25519
    k = crypto.Ed25519PrivateKey.generate()
    seed = k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    pub = k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    msg = b'{"version": "2.0.1"}'
    assert ed25519.public_from_seed(seed) == pub
    assert ed25519.verify(pub, msg, k.sign(msg))
    assert ed25519.sign(seed, msg) == k.sign(msg)


# ------------------------------------------------------------------ updater
SEED = bytes(range(1, 33))


def _manifest(zip_bytes: bytes, version="9.9.9"):
    from arabize import ed25519
    m = {"version": version, "file": "ArabizeGame-Windows.zip", "size": len(zip_bytes),
         "sha256": hashlib.sha256(zip_bytes).hexdigest(), "url": "https://example.invalid/ArabizeGame-Windows.zip"}
    raw = json.dumps(m).encode()
    return raw, base64.b64encode(ed25519.sign(SEED, raw)), ed25519.public_from_seed(SEED)


def _zip_with_exe() -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("ArabizeGame/ArabizeGame.exe", b"MZ new")
        z.writestr("ArabizeGame/_internal/x.txt", b"new")
    return b.getvalue()


def test_update_check_states():
    from arabize import updater
    raw, sig, pub = _manifest(b"zip")
    files = {"update.json": raw, "update.json.sig": sig}
    get = lambda url: files[url.rsplit("/", 1)[1]]
    assert updater.check(get, key=None)["state"] == "not_configured"
    r = updater.check(get, key=pub, current="2.0.0")
    assert r["state"] == "available" and r["version"] == "9.9.9"
    assert updater.check(get, key=pub, current="9.9.9")["state"] == "none"
    # someone changes the manifest (e.g. points to another file): the signature no longer matches
    files["update.json"] = raw.replace(b"9.9.9", b"9.9.8")
    r = updater.check(get, key=pub, current="2.0.0")
    assert r["state"] == "error" and "توقيع" in r["message"]
    # a manifest signed by another key
    from arabize import ed25519
    files["update.json"] = raw
    files["update.json.sig"] = base64.b64encode(ed25519.sign(bytes(32), raw))
    assert updater.check(get, key=pub, current="2.0.0")["state"] == "error"


def test_version_order():
    from arabize.updater import parse_version
    assert parse_version("v2.0.10") > parse_version("2.0.9") > parse_version("2.0") == (2, 0, 0)


class _Resp(io.BytesIO):
    def __init__(self, data, status=200):
        super().__init__(data); self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def test_update_download_resumes_and_checks_the_fingerprint(monkeypatch, tmp_path):
    from arabize import updater
    monkeypatch.setattr(updater, "updates_dir", lambda: tmp_path)
    data = _zip_with_exe()
    raw, _sig, _pub = _manifest(data)
    m = json.loads(raw)
    (tmp_path / "ArabizeGame-Windows.zip.part").write_bytes(data[:100])        # an earlier, cut download
    seen = {}

    def opener(req, timeout):
        seen["range"] = req.headers.get("Range")
        return _Resp(data[100:], 206)
    z = updater.download(m, opener=opener)
    assert seen["range"] == "bytes=100-" and z.read_bytes() == data
    # a file that does not match the signed fingerprint is deleted and never unpacked
    z.unlink()
    m2 = {**m, "sha256": "0" * 64}
    with pytest.raises(updater.UpdateError):
        updater.download(m2, opener=lambda req, timeout: _Resp(data))
    assert not (tmp_path / "ArabizeGame-Windows.zip").exists() and not (tmp_path / "ArabizeGame-Windows.zip.part").exists()


def test_update_unpack_refuses_paths_outside(monkeypatch, tmp_path):
    from arabize import updater
    monkeypatch.setattr(updater, "updates_dir", lambda: tmp_path)
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("../evil.exe", b"x")
    with pytest.raises(updater.UpdateError):
        updater.unpack(bad)
    good = tmp_path / "good.zip"; good.write_bytes(_zip_with_exe())
    assert (updater.unpack(good) / "ArabizeGame.exe").read_bytes() == b"MZ new"


def _install(tmp_path):
    target = tmp_path / "ArabizeGame"; target.mkdir()
    (target / "ArabizeGame.exe").write_bytes(b"MZ old")
    staging = tmp_path / "staging"; staging.mkdir()
    (staging / "ArabizeGame.exe").write_bytes(b"MZ new")
    return target, staging


def test_apply_update_swaps_checks_and_keeps_the_previous(monkeypatch, tmp_path):
    from arabize import updater
    monkeypatch.setattr(updater, "updates_dir", lambda: tmp_path / "u")
    (tmp_path / "u").mkdir()
    target, staging = _install(tmp_path)
    started = []
    res = updater.apply_update(target, staging, check=lambda d: (d / "ArabizeGame.exe").read_bytes() == b"MZ new",
                               start=started.append)
    assert res["state"] == "updated" and (target / "ArabizeGame.exe").read_bytes() == b"MZ new"
    assert (updater.previous_dir(target) / "ArabizeGame.exe").read_bytes() == b"MZ old"
    assert started == [target] and updater.last_result()["state"] == "updated"
    # back to the previous version from the diagnostics page: the copy installs itself the same way
    rb = updater.prepare_rollback(target)
    res = updater.apply_update(target, rb, check=lambda d: True)
    assert (target / "ArabizeGame.exe").read_bytes() == b"MZ old"
    assert (updater.previous_dir(target) / "ArabizeGame.exe").read_bytes() == b"MZ new"


def test_apply_update_rolls_back_when_the_new_version_fails_its_check(monkeypatch, tmp_path):
    from arabize import updater
    monkeypatch.setattr(updater, "updates_dir", lambda: tmp_path / "u")
    (tmp_path / "u").mkdir()
    target, staging = _install(tmp_path)
    res = updater.apply_update(target, staging, check=lambda d: False)
    assert res["state"] == "rolled_back"
    assert (target / "ArabizeGame.exe").read_bytes() == b"MZ old"
    assert not updater.previous_dir(target).exists()


def test_apply_update_waits_for_the_old_program(monkeypatch, tmp_path):
    from arabize import updater
    monkeypatch.setattr(updater, "updates_dir", lambda: tmp_path / "u")
    (tmp_path / "u").mkdir()
    target, staging = _install(tmp_path)
    monkeypatch.setattr(updater, "_pid_alive", lambda pid: True)
    res = updater.apply_update(target, staging, wait_pid=123, wait_s=0.05, sleep=lambda s: time.sleep(0.01))
    assert res["state"] == "failed" and (target / "ArabizeGame.exe").read_bytes() == b"MZ old"


def test_sign_tool_writes_a_manifest_the_program_accepts(tmp_path, monkeypatch):
    import subprocess
    import sys
    from arabize import ed25519, updater
    z = tmp_path / "ArabizeGame-Windows.zip"; z.write_bytes(_zip_with_exe())
    env = {**__import__("os").environ, "UPDATE_SIGNING_KEY": SEED.hex()}
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, str(root / "tools/sign_update.py"), "--manifest", str(z), "v2.0.1"], env=env,
                   check=True, capture_output=True)
    m = updater.verify_manifest((tmp_path / "update.json").read_bytes(), (tmp_path / "update.json.sig").read_bytes(),
                                ed25519.public_from_seed(SEED))
    assert m["version"] == "2.0.1" and m["sha256"] == hashlib.sha256(z.read_bytes()).hexdigest()
    out = subprocess.run([sys.executable, str(root / "tools/sign_update.py"), "--public"], env=env,
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == ed25519.public_from_seed(SEED).hex()


# ------------------------------------------------------------------ dubbing clip manager
def _wav(seconds=0.2, rate=16000, ch=1):
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(ch); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes((np.sin(np.arange(int(seconds * rate) * ch) / 5) * 12000).astype(np.int16).tobytes())
    return b.getvalue()


def test_decode_wav():
    from arabize.tts import decode_wav
    x, rate = decode_wav(_wav(0.5, 22050, 2))
    assert rate == 22050 and len(x) == int(0.5 * 22050) and x.dtype == np.float32 and np.abs(x).max() <= 1


class FakeOut:
    def __init__(self, secs=0.05):
        self.secs, self.played, self.spans, self.cut = secs, [], [], 0
        self.lock = threading.Lock()

    def play(self, pcm, rate, stop):
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.secs:
            if stop.is_set():
                self.cut += 1
                return False
            time.sleep(0.005)
        with self.lock:
            self.played.append((pcm, rate)); self.spans.append((t0, time.monotonic()))
        return True


def _dubber(out, cfg=None, synth=None, **kw):
    from arabize.tts import Dubber
    cfg = cfg or {"volume": 50, "delay_ms": 0, "max_age_s": 6.0}
    stages = []
    d = Dubber(synth or (lambda text: (np.full(800, 0.8, np.float32), 16000)), out, lambda: cfg,
               lambda st, m: stages.append((st, m)), **kw)
    return d, stages


def _wait(cond, secs=3):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_dubbing_plays_in_turn_without_overlap_and_at_its_own_volume():
    from arabize.tts import Line
    out = FakeOut(0.05)
    d, stages = _dubber(out)
    d.submit(Line("أ", time.monotonic()))
    assert _wait(lambda: len(out.played) == 1)
    d.submit(Line("ب", time.monotonic()))
    assert _wait(lambda: len(out.played) == 2)
    d.stop()
    (a0, a1), (b0, b1) = out.spans
    assert b0 >= a1                                    # never two clips at once
    assert abs(float(out.played[0][0].max()) - 0.4) < 1e-6      # 80% signal at 50% volume
    assert ("playing", "أ") in stages and d.stats["played"] == 2


def test_dubbing_newest_first_and_old_lines_dropped():
    from arabize.tts import Line
    out = FakeOut(0.15)
    d, stages = _dubber(out)
    now = time.monotonic()
    d.submit(Line("1", now))
    assert _wait(lambda: d._playing is not None)
    for t in ("2", "3", "4"):                           # three lines while the first one plays: only the newest stays
        d.submit(Line(t, time.monotonic()))
    assert _wait(lambda: len(out.played) >= 2)
    time.sleep(0.25)
    d.stop()
    texts = [s[1] for s in stages if s[0] == "playing"]
    assert texts == ["1", "4"] and d.stats["dropped"] >= 2


def test_dubbing_skips_a_line_too_old_for_the_scene_and_cuts_a_stale_clip():
    from arabize.tts import Line
    out = FakeOut(1.0)
    d, stages = _dubber(out, {"volume": 100, "delay_ms": 0, "max_age_s": 0.3})
    d.submit(Line("قديم جداً", time.monotonic() - 5))
    assert _wait(lambda: any(s[0] == "dropped" for s in stages))
    assert out.played == []
    d.submit(Line("طويل", time.monotonic()))
    assert _wait(lambda: d._playing is not None)
    time.sleep(0.4)                                      # it is now older than max_age...
    d.submit(Line("جديد", time.monotonic()))             # ...and a newer line arrives: the old clip stops
    assert _wait(lambda: out.cut >= 1)
    d.stop()


def test_dubbing_delay_and_voice_failure_do_not_stop_it():
    from arabize.tts import Line
    out = FakeOut(0.01)
    calls = []

    def synth(text):
        calls.append(time.monotonic())
        if text == "bad":
            raise RuntimeError("voice error")
        return np.zeros(160, np.float32), 16000
    d, stages = _dubber(out, {"volume": 80, "delay_ms": 300, "max_age_s": 6.0}, synth)
    t = time.monotonic()
    d.submit(Line("bad", t))
    assert _wait(lambda: any(s[0] == "error" for s in stages))
    assert calls[0] - t >= 0.29                          # waited for the delay
    d.submit(Line("good", time.monotonic()))
    assert _wait(lambda: len(out.played) == 1)
    d.stop()
    assert d.stats["errors"] == 1


# ------------------------------------------------------------------ output modes in the controller
class FakeDubber:
    def __init__(self):
        self.lines = []
        self.stats = {"tts_ms": 0, "played": 0, "dropped": 0, "last_total_ms": 0}

    def submit(self, line):
        self.lines.append(line)

    def stop(self):
        pass


def _speech(text="Open the gate."):
    return {"kind": "speech", "label": "", "label_tr": "", "src": text, "tr": "افتح البوابة.", "engine": "local",
            "source": "engine", "key": "speech:x", "t": time.monotonic(), "heard_at": time.monotonic(), "ms": {}}


def test_output_modes_subtitles_dubbing_both(env_ctrl):
    c = env_ctrl
    c.audio = object()                                   # pretend the listening runs
    fake = FakeDubber(); fake.out_dev = type("O", (), {"close": lambda self: None})()
    c._sync_dubber = lambda: None
    c.set_speech_output("subtitles")
    c._on_speech(_speech("one"))
    assert len(c.speech_items) == 1
    c.dubber = fake
    c.set_speech_output("dubbing")
    assert c.speech_items == []                         # switched live: the subtitle goes away
    c._on_speech(_speech("two"))
    assert c.speech_items == [] and [l.text for l in fake.lines] == ["افتح البوابة."]
    c.set_speech_output("both")
    c._on_speech(_speech("three"))
    assert len(c.speech_items) == 1 and len(fake.lines) == 2
    c.audio = None


def test_dubbing_failure_keeps_subtitles(env_ctrl):
    """Off Windows there is no Windows voice: the voice stage reports the error, subtitles keep working."""
    c = env_ctrl
    stages = []
    c.speech_stage.connect(lambda n, st, m: stages.append((n, st, m)))
    c.audio = object()
    c.set_speech_output("both")
    assert c.dubber is None and stages and stages[-1][0] == "tts" and stages[-1][1] == "error"
    c._on_speech(_speech("four"))
    assert len(c.speech_items) == 1
    c.audio = None
    assert c.settings.data["dubbing"]["volume"] == 85 and c.settings.data["audio"]["on"] is False


def test_dubbing_is_off_and_nothing_is_loaded_by_default(env_ctrl):
    c = env_ctrl
    assert c.speech_output() == "subtitles" and c.dubber is None and c.audio is None
    import sys
    c.start_audio()                                     # audio.on is False by default: nothing starts
    assert c.audio is None


def test_asr_model_follows_the_preset_and_what_is_installed(tmp_path, monkeypatch):
    from arabize import audio, models
    from arabize.config import Settings
    s = Settings(tmp_path / "s.json")
    have = {"whisper-small"}
    monkeypatch.setattr(models, "installed", lambda m: m in have)
    s.set("performance.preset", "high")
    assert audio.asr_model(s) == "whisper-small"         # turbo not installed: the installed one is used
    have.add("whisper-large-v3-turbo")
    assert audio.asr_model(s) == "whisper-large-v3-turbo"
    s.set("audio.model", "whisper-small")
    assert audio.asr_model(s) == "whisper-small"         # the user's choice wins


# ------------------------------------------------------------------ diagnostics, logs, keys
def test_diagnostics_rows_and_report_without_keys(tmp_path):
    from arabize import diagnostics, secrets_store
    from arabize.config import Settings
    from arabize.network import Network
    s = Settings(tmp_path / "s.json")
    s.set("engines.microsoft_key", secrets_store.protect("SUPERSECRETKEY123"))
    net = Network(sleep=lambda x: None); net.probe = lambda *a: False
    rows = diagnostics.run_all(s, net=net, slow=False)
    ids = {r["id"] for r in rows}
    assert {"os", "ram", "gpu", "disk", "net", "mt", "asr", "tts", "vr"} <= ids
    assert all(r["state"] in ("ok", "warn", "fail", "skip") for r in rows)
    assert next(r for r in rows if r["id"] == "net")["state"] == "warn"
    assert next(r for r in rows if r["id"] == "mt")["state"] == "fail"        # model not downloaded: said plainly
    rep = diagnostics.report(s, rows)
    assert "SUPERSECRETKEY123" not in rep and "microsoft_key" in rep


def test_log_never_contains_a_key(tmp_path, monkeypatch):
    from arabize import logs
    h = logging.FileHandler(tmp_path / "t.log", encoding="utf-8")
    h.addFilter(logs.RedactKeys())
    lg = logging.getLogger("arabize.test.redact"); lg.addHandler(h); lg.setLevel(logging.INFO)
    lg.warning("request failed: Ocp-Apim-Subscription-Key: abcd1234efgh, api_key=zzz999")
    try:
        raise RuntimeError("X-goog-api-key: AIzaSECRET")
    except RuntimeError:
        lg.exception("boom")
    h.close()
    text = (tmp_path / "t.log").read_text(encoding="utf-8")
    assert "abcd1234efgh" not in text and "zzz999" not in text and "AIzaSECRET" not in text and "***" in text


def test_clear_logs_and_downloads(tmp_path, monkeypatch):
    from arabize import diagnostics, logs
    monkeypatch.setattr(logs, "log_dir", lambda: tmp_path)
    (tmp_path / "arabize.log").write_text("x"); (tmp_path / "arabize.log.1").write_text("y")
    assert diagnostics.clear_logs() == 2
    assert (tmp_path / "arabize.log").read_text() == "" and not (tmp_path / "arabize.log.1").exists()
    from arabize.config import data_dir
    (data_dir() / "models").mkdir(exist_ok=True)
    (data_dir() / "models" / "x.zip.part").write_bytes(b"1")
    assert diagnostics.clear_downloads() >= 1 and not (data_dir() / "models" / "x.zip.part").exists()


def test_keys_saved_from_the_page_are_never_in_clear_text(env_ctrl, tmp_path):
    from arabize.ui.pages import EnginesPage
    from arabize import secrets_store
    p = EnginesPage(env_ctrl)
    w = p.key_edits["microsoft_key"]
    w.setText("my-azure-key-0001"); p._save_key("microsoft_key", w, True)
    stored = env_ctrl.settings.data["engines"]["microsoft_key"]
    assert stored != "my-azure-key-0001" and secrets_store.reveal(stored) == "my-azure-key-0001"
    assert "my-azure-key-0001" not in Path(env_ctrl.settings.path).read_text(encoding="utf-8")
    assert w.text() == "" and w.placeholderText().endswith("0001") and "•" in w.placeholderText()
    assert env_ctrl.settings.data["engines"]["enabled"]["microsoft"] is True
    # an empty box keeps the saved key
    p._save_key("microsoft_key", w, True)
    assert secrets_store.reveal(env_ctrl.settings.data["engines"]["microsoft_key"]) == "my-azure-key-0001"


def test_no_unofficial_engine_is_left():
    import re
    root = Path(__file__).resolve().parents[1]
    code = "\n".join(p.read_text(encoding="utf-8") for p in (root / "arabize").rglob("*.py"))
    assert "translate.googleapis.com/translate_a" not in code and "mymemory.translated.net" not in code
    site = (root / "site" / "index.html").read_text(encoding="utf-8")
    assert "translate_a/single" not in site and "mymemory" not in site.lower()
    assert not re.search(r"(api[_-]?key|subscription-key)\s*[:=]\s*['\"][A-Za-z0-9]{12,}", site, re.I)


# ------------------------------------------------------------------ VR size lock
def test_vr_size_lock_keeps_one_panel_size(qapp):
    from arabize import styles
    from arabize.config import DEFAULT_PROFILE
    from arabize.vr import LOCK_H, PANEL_W, locked_frame
    st = {**DEFAULT_PROFILE["display"]["vr"], "rtl": True, "layers": styles.DEFAULT_LAYERS}
    short = [{"kind": "dialogue", "label": "", "label_tr": "", "src": "Hi", "tr": "مرحباً"}]
    long_ = [{"kind": "dialogue", "label": "", "label_tr": "", "src": "x" * 10,
              "tr": "هذه جملة طويلة جداً تمتد على عدة أسطر في اللوحة داخل النظارة " * 4}]
    a, b = locked_frame(short, st), locked_frame(long_, st)
    assert (a.width(), a.height()) == (b.width(), b.height()) == (PANEL_W, LOCK_H)
    st2 = {**st, "size_lock": False}
    assert locked_frame(short, st2).height() != locked_frame(long_, st2).height()
    assert DEFAULT_PROFILE["display"]["vr"]["size_lock"] is True


# ------------------------------------------------------------------ new pages build and work
def test_new_pages_and_wizard_build(env_ctrl):
    from arabize.ui.pages2 import DiagnosticsPage, ModelsPage, SpeechPage
    from arabize.ui.wizard import FirstRunWizard, suggest_preset
    sp = SpeechPage(env_ctrl)
    assert sp.listen.text().strip() == "ابدأ الاستماع" and not sp.try_btn.isEnabled()   # no Windows voice here
    sp.out.buttons["both"].click()
    assert env_ctrl.settings.data["audio"]["output"] == "both"
    mp = ModelsPage(env_ctrl)
    assert len(mp.boxes) == 5
    dp = DiagnosticsPage(env_ctrl)
    rows = [{"id": "os", "name": "n", "state": "ok", "detail": "d"}]
    dp._show_rows(rows)
    assert dp.table.rowCount() == 1
    dp._show_upd({"state": "not_configured", "message": "غير مهيأ", "url": "https://x"})
    assert not dp.inst.isVisible()
    w = FirstRunWizard(env_ctrl)
    w._checked([{"id": "gpu", "name": "g", "state": "ok", "detail": "X — CUDA متاح"}])
    assert env_ctrl.settings.data["performance"]["preset"] in ("light", "balanced", "high")
    for _ in range(5):
        w._go(1)
    assert env_ctrl.settings.data.get("wizard_done") is True
    assert suggest_preset([{"id": "ram", "detail": "16.0 GB، المتاح"}]) == "balanced"
    assert suggest_preset([{"id": "ram", "detail": "8.0 GB، المتاح"}]) == "light"


# ------------------------------------------------------------------ the website's translation server
def _proxy(monkeypatch, fake_server, origin="https://msjtr.github.io", per_min=60):
    import importlib.util
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("translate_proxy", root / "server" / "translate_proxy.py")
    tp = importlib.util.module_from_spec(spec); spec.loader.exec_module(tp)
    monkeypatch.setenv("LIBRE_URL", fake_server + "/libre")
    monkeypatch.setenv("LIBRE_KEY", "server-side-key-123")
    httpd = tp.ThreadingHTTPServer(("127.0.0.1", 0), tp.make_handler(tp.backend_libre, origin, tp.Limiter(per_min)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return tp, httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _post(url, body, origin="https://msjtr.github.io"):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"content-type": "application/json", "Origin": origin})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read() or b"{}")


def test_translation_server_contract_and_protection(monkeypatch, fake_server):
    from conftest import Fake
    Fake.mode["libre"] = "ok"
    tp, httpd, base = _proxy(monkeypatch, fake_server, per_min=4)
    try:
        code, h, d = _post(base + "/translate", {"q": "Open the gate.", "source": "en", "target": "ar", "format": "text"})
        assert code == 200 and d["translatedText"].startswith("ل:") and d["engine"] == "LibreTranslate"
        assert h.get("Access-Control-Allow-Origin") == "https://msjtr.github.io"
        assert "server-side-key-123" not in json.dumps(d) and "server-side-key-123" not in json.dumps(h)
        assert _post(base + "/translate", {"q": "x", "target": "ar"}, origin="https://evil.example")[0] == 403
        assert _post(base + "/translate", {"q": "x" * 5000, "target": "ar"})[0] == 413
        assert _post(base + "/translate", {"q": "x", "target": "klingon"})[0] == 400
        Fake.mode["libre"] = "429long"
        code, h, d = _post(base + "/translate", {"q": "busy", "target": "ar"})
        assert code == 429 and h.get("Retry-After") == "120"
        Fake.mode["libre"] = "ok"
        code, h, d = _post(base + "/translate", {"q": "too many", "target": "ar"})
        assert code == 429 and d["error"] == "rate_limited"           # 5th accepted request in a minute from one address
    finally:
        httpd.shutdown(); Fake.mode["libre"] = "ok"


def test_memory_is_per_engine_and_model_version(env, monkeypatch):
    """A new model version (or another engine) never reuses a translation remembered from the old one."""
    from conftest import Fake
    from arabize import engines
    s, st, m = env
    m.translate_lines(["Open the gate."], "en", "ar")
    n = Fake.calls["microsoft"]
    m.translate_lines(["Open the gate."], "en", "ar")
    assert Fake.calls["microsoft"] == n                         # remembered
    monkeypatch.setattr(engines.MicrosoftTranslator, "version", lambda self: "v3.1")
    m.translate_lines(["Open the gate."], "en", "ar")
    assert Fake.calls["microsoft"] == n + 1                     # new version: asked again


def test_local_engine_uses_m2m100_for_other_languages(monkeypatch):
    """Opus-MT (the measured winner) for English; M2M100 for other languages when it is installed."""
    from arabize import local_mt, models
    have = {"opus-en-ar"}
    monkeypatch.setattr(models, "installed", lambda m: m in have)
    e = local_mt.LocalEngine({"local_model": "opus-en-ar"})
    assert models.DEFAULT_MT == "opus-en-ar"
    assert e._for("en", "ar") == "opus-en-ar" and e.supports("en", "ar")
    assert not e.supports("fr", "ar")                  # M2M100 not installed: French is not claimed
    have.add("m2m100-418m")
    assert e._for("fr", "ar") == "m2m100-418m" and e.supports("fr", "ar")
    assert e._for("auto", "ar") == "opus-en-ar"
