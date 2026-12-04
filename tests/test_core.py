import pytest
import time

import numpy as np

from arabize.capture import ChangeDetector
from arabize.config import Settings
from arabize.engines import AllEnginesFailed, Request
from arabize.textproc import Line, TextTracker, group_lines, is_noise, normalize_key, similarity
from conftest import Fake, fake_ar


# ---------- text ----------
def test_normalize_and_similarity():
    assert normalize_key("  “Halt!”  Who goes   there? ") == normalize_key('"halt" who goes there')
    assert similarity("Halt! Who goes there?", "Halt! Who goes there") > 0.95
    assert similarity("Open the gate", "Close the door") < 0.7


def test_noise_filter():
    assert is_noise("12") and is_noise("--") and is_noise("") and is_noise("|||")
    assert not is_noise("Go")


def test_group_lines_paragraph_and_separate_menu():
    lines = [Line("The guard looks at you", .9, 100, 500, 400, 30),
             Line("with suspicion.", .9, 100, 534, 200, 30),
             Line("Inventory", .9, 1500, 80, 160, 26)]
    blocks = group_lines(lines)
    texts = sorted(b.text for b in blocks)
    assert texts == ["Inventory", "The guard looks at you with suspicion."]


def test_tracker_skips_repeats_and_ocr_jitter():
    t = TextTracker()
    assert t.is_new(["Halt! Who goes there?"])
    assert not t.is_new(["Halt! Who goes there?"])
    assert not t.is_new(["Halt! Who goes there"])          # OCR jitter
    assert t.is_new(["You may pass, traveler."])
    assert not t.is_new([])


# ---------- change detection ----------
def test_change_detector_fires_once_after_text_settles():
    cd = ChangeDetector(sensitivity=3, stable_ms=200, idle_s=0)   # no safety re-read in this test
    blank = np.zeros((200, 600, 3), np.uint8)
    text = blank.copy(); text[80:120, 50:500] = 255
    t = 0.0
    fired = []
    for img in [blank, blank, blank]:          # first frame forced read
        fired.append(cd.update(img, t)); t += .1
    assert fired.count(True) == 1
    fired = [cd.update(text, t)]; t += .1     # change starts
    for _ in range(4):
        fired.append(cd.update(text, t)); t += .1
    assert fired.count(True) == 1 and fired[0] is False  # only after it settled
    assert not any(cd.update(text, t + i) for i in range(3))  # no repeat while still


# ---------- settings & profiles ----------
def test_profiles_roundtrip(tmp_path):
    s = Settings(tmp_path / "s.json")
    pid = s.add_profile("Elden Ring", "eldenring.exe")
    s.set_active(pid)
    s.update_profile("display.screen.font_size", 34)
    s2 = Settings(tmp_path / "s.json")
    assert s2.profile_id == pid and s2.profile["display"]["screen"]["font_size"] == 34
    assert s2.profile_for_exe("EldenRing.exe") == pid
    assert s2.data["profiles"]["default"]["display"]["screen"]["font_size"] == 26
    assert s2.delete_profile(pid) and s2.profile_id == "default"
    assert not s2.delete_profile("default")


def test_broken_settings_file_recovers(tmp_path):
    p = tmp_path / "s.json"; p.write_text("{not json", encoding="utf-8")
    s = Settings(p)
    assert s.profile["lang"]["tgt"] == "ar"


# ---------- engines: the official APIs and their real response formats ----------
def test_microsoft_format(env):
    s, st, m = env
    r = m.translate(Request("Halt! Who goes there?", "auto", "ar"))
    assert r.text == "قف! من هناك؟" and r.engine == "microsoft" and r.detected == "en"
    assert Fake.last_headers.get("Ocp-Apim-Subscription-Key") == "ms-test-key"


def test_memory_prevents_second_request(env):
    s, st, m = env
    m.translate(Request("Halt! Who goes there?", "auto", "ar"))
    r = m.translate(Request("  halt!  who goes there? ", "auto", "ar"))
    assert r.source.startswith("cache") and Fake.calls["microsoft"] == 1


def test_retry_then_success(env):
    s, st, m = env
    Fake.mode["microsoft"] = "flaky"
    r = m.translate(Request("Open the gate", "auto", "ar"))
    assert r.engine == "microsoft" and Fake.calls["microsoft"] == 2


def test_429_retry_after_is_respected(env):
    s, st, m = env
    waits = []
    m.net.sleep = waits.append
    Fake.mode["microsoft"] = "429"
    r = m.translate(Request("Open the gate", "auto", "ar"))
    assert r.engine == "microsoft" and Fake.calls["microsoft"] == 2 and 0.2 <= waits[0] < 0.4


def test_long_429_rests_the_engine_and_uses_the_next(env):
    s, st, m = env
    Fake.mode["microsoft"] = "429long"
    r = m.translate(Request("Open the gate", "auto", "ar"))
    assert r.engine == "gcloud" and Fake.calls["microsoft"] == 1     # Retry-After 120 s: not waited for, not hammered
    assert m.engine_state()["microsoft"] == "rest"
    m.translate(Request("Another line here", "auto", "ar"))
    assert Fake.calls["microsoft"] == 1


def test_fallback_to_next_engine(env):
    s, st, m = env
    Fake.mode["microsoft"] = "500"
    r = m.translate(Request("Open the gate", "auto", "ar"))
    assert r.engine == "gcloud" and r.text == "م:" + fake_ar("Open the gate")
    assert Fake.calls["microsoft"] == 3   # 1 try + 2 retries


def test_circuit_breaker_rests_failing_engine(env):
    s, st, m = env
    Fake.mode["microsoft"] = "500"
    for i in range(3):
        m.translate(Request(f"line {i} text", "auto", "ar"))
    before = Fake.calls["microsoft"]
    m.translate(Request("another line text", "auto", "ar"))
    assert Fake.calls["microsoft"] == before
    assert m.engine_state()["microsoft"] == "rest"


def test_all_fail_reports_network(env):
    s, st, m = env
    Fake.mode["microsoft"] = "drop"; Fake.mode["gcloud"] = "drop"
    try:
        m.translate(Request("Open the gate", "auto", "ar"))
        assert False
    except AllEnginesFailed as e:
        assert e.network and set(e.errors) == {"microsoft", "gcloud"}


def test_permanent_error_is_not_retried(env):
    s, st, m = env
    Fake.mode["microsoft"] = "401"
    r = m.translate(Request("New text here", "auto", "ar"))
    assert r.engine == "gcloud" and Fake.calls["microsoft"] == 1


def test_libre_and_amazon_formats(env):
    from arabize import secrets_store
    s, st, m = env
    s.data["engines"].update(microsoft_key="", gcloud_key="", libre_url="http://x", amazon_access=secrets_store.protect("AKIDEXAMPLE"),
                             amazon_secret=secrets_store.protect("wJalrXUtnFEMI/K7MDENG"))
    r = m.translate(Request("Open the old gate", "auto", "ar"))
    assert r.engine == "amazon" and r.text == "أ:" + fake_ar("Open the old gate")
    s.data["engines"]["enabled"]["amazon"] = False
    r = m.translate(Request("Close the old gate", "auto", "ar"))
    assert r.engine == "libre" and r.text == "ل:" + fake_ar("Close the old gate")


def test_offline_skips_cloud_engines(env):
    s, st, m = env
    m.net.probe = lambda *a: False
    m.net.online(force=True)
    with pytest.raises(AllEnginesFailed):
        m.translate(Request("Open the gate", "auto", "ar"))
    assert Fake.calls["microsoft"] == 0
    m.net.probe = lambda *a: True
    m.net._checked = 0
    assert m.translate(Request("Open the gate", "auto", "ar")).engine == "microsoft"   # back online


def test_identical_requests_in_flight_are_sent_once(env):
    import threading
    s, st, m = env
    Fake.mode["microsoft"] = "slow"
    out = []
    ts = [threading.Thread(target=lambda: out.append(m.translate(Request("Same line twice", "en", "ar"), use_memory=False)))
          for _ in range(3)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len(out) == 3 and Fake.calls["microsoft"] == 1


def test_manual_override_wins(env):
    s, st, m = env
    hid = st.add_history("default", "Halt! Who goes there?", "قف! من هناك؟", "microsoft", "en", "ar")
    st.edit_history(hid, "توقف! من القادم؟")
    r = m.translate(Request("Halt! Who goes there?", "auto", "ar"))
    assert r.text == "توقف! من القادم؟" and r.source == "manual"


def test_diagnostics(env):
    s, st, m = env
    rows = {r["id"]: r for r in m.test_engines()}
    assert rows["microsoft"]["ok"] and rows["microsoft"]["text"] == "اضغط أي زر لمتابعة مغامرتك."
    assert rows["gcloud"]["ok"] and not rows["local"]["ok"] and rows["local"]["error"]
    assert not rows["amazon"]["ok"] and rows["amazon"]["error"]


def test_keys_never_reach_the_log_or_messages():
    from arabize.network import redact
    assert "abc123" not in redact("Ocp-Apim-Subscription-Key: abc123 failed")
    assert "SECRET" not in redact('{"api_key": "SECRET"}')


# ---------- hotkeys / VR / render ----------
def test_hotkey_conversion():
    from arabize.hotkeys import to_pynput
    assert to_pynput("Ctrl+Shift+T") == "<ctrl>+<shift>+t"
    assert to_pynput("Alt+F8") == "<alt>+<f8>"
    assert to_pynput("") is None and to_pynput("Ctrl+") is None


def test_vr_reports_missing_steamvr_cleanly():
    from arabize.vr import VRError, VRSubtitle
    v = VRSubtitle()
    try:
        v.start({"distance_m": 1.4})
        v.stop()
    except VRError as e:
        assert "SteamVR" in str(e) or "OpenVR" in str(e)
    assert not v.active


# ---------- engine speed ----------
def test_slow_engine_is_waited_for_not_abandoned(env):
    s, st, m = env
    Fake.mode["microsoft"] = "slow"                       # 350 ms
    r = m.translate(Request("Open the old gate", "en", "ar"), use_memory=False)
    assert r.engine == "microsoft" and Fake.calls["gcloud"] == 0


def test_kept_alive_connection_is_reused(env):
    import time as _t
    from arabize.engines import Request
    s, st, m = env
    m.translate(Request("warm up", "en", "ar"), use_memory=False)
    t = _t.perf_counter()
    for i in range(20):
        m.translate(Request(f"line number {i}", "en", "ar"), use_memory=False)
    assert (_t.perf_counter() - t) / 20 < 0.05


def test_change_detector_reads_text_over_a_moving_picture():
    cd = ChangeDetector(sensitivity=3, stable_ms=120, max_wait_ms=250)
    rng = np.random.default_rng(1)
    t, fires = 0.0, 0
    cd.update(np.zeros((200, 600, 3), np.uint8), t)
    for _ in range(30):                     # 1.5 s of a picture that never settles
        t += 0.05
        fires += cd.update(rng.integers(0, 255, (200, 600, 3), dtype=np.uint8), t)
    assert 4 <= fires <= 7                  # read about every 250 ms instead of never
