import json
import re
import os
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("ARABIZE_HOME", tempfile.mkdtemp(prefix="arabize-test-"))

_AR = str.maketrans("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
                    "ابتثجحخدذرزسشصضطظعغفقكلمنه" * 2)


def fake_ar(text: str) -> str:
    """A stand-in "translation": the same text in Arabic letters (numbers, [E], {0}, tokens like QXZ0 kept)."""
    return re.sub(r"QXZ\d+|\[[^\]]*\]|\{[^}]*\}|%[sd]|[A-Za-z]+",
                  lambda m: m.group(0) if m.group(0)[:1] in "[{%" or m.group(0).startswith("QXZ") else m.group(0).translate(_AR),
                  text)


FAKE_AR = {"Press any button to continue your adventure.": "اضغط أي زر لمتابعة مغامرتك.",
           "Halt! Who goes there?": "قف! من هناك؟"}


class Fake(BaseHTTPRequestHandler):
    """Mimics the real response formats of Microsoft Translator, Google Cloud Translation v2, LibreTranslate and
    Amazon Translate."""
    mode = {"microsoft": "ok", "gcloud": "ok", "libre": "ok", "amazon": "ok"}
    calls = {"microsoft": 0, "gcloud": 0, "libre": 0, "amazon": 0}
    last_headers: dict = {}
    delay_s = 0.35                      # "slow" mode: how long one request takes

    def log_message(self, *a):
        pass

    def _send(self, code, obj, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, eng):
        m = Fake.mode[eng]
        if m == "500":
            self._send(500, {"error": "boom"}); return True
        if m == "401":
            self._send(401, {"error": "bad key"}); return True
        if m == "flaky":
            Fake.mode[eng] = "ok"; self._send(503, {"error": "busy"}); return True
        if m == "429":
            Fake.mode[eng] = "ok"; self._send(429, {"error": "too many"}, {"Retry-After": "0.2"}); return True
        if m == "429long":
            self._send(429, {"error": "too many"}, {"Retry-After": "120"}); return True
        if m == "drop":
            self.connection.close(); return True
        if m == "slow":                     # a real server across the internet (Fake.delay_s seconds per request)
            import time
            time.sleep(Fake.delay_s)
        return False

    @staticmethod
    def _tr(prefix, t):
        return FAKE_AR.get(t, prefix + fake_ar(t)) if t.strip() else t

    def do_POST(self):
        n = int(self.headers.get("content-length", 0))
        body = self.rfile.read(n)
        Fake.last_headers = dict(self.headers)
        u = urllib.parse.urlparse(self.path)
        eng = u.path.strip("/").split("/")[0]
        if eng not in Fake.calls:
            self._send(404, {}); return
        Fake.calls[eng] += 1
        if self._fail(eng):
            return
        req = json.loads(body or b"{}")
        if eng == "microsoft":
            assert self.headers.get("Ocp-Apim-Subscription-Key")
            self._send(200, [{"detectedLanguage": {"language": "en", "score": 1.0},
                              "translations": [{"text": self._tr("ع:", d["Text"]), "to": "ar"}]} for d in req])
        elif eng == "gcloud":
            assert self.headers.get("X-goog-api-key")
            self._send(200, {"data": {"translations": [{"translatedText": self._tr("م:", q), "detectedSourceLanguage": "en"}
                                                       for q in req["q"]]}})
        elif eng == "libre":
            q = req["q"]
            out = [self._tr("ل:", x) for x in q] if isinstance(q, list) else self._tr("ل:", q)
            self._send(200, {"translatedText": out, "detectedLanguage": {"language": "en", "confidence": 90}})
        elif eng == "amazon":
            assert self.headers.get("Authorization", "").startswith("AWS4-HMAC-SHA256 Credential=")
            self._send(200, {"TranslatedText": self._tr("أ:", req["Text"]), "SourceLanguageCode": "en",
                             "TargetLanguageCode": "ar"})


@pytest.fixture(scope="session")
def fake_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield base
    srv.shutdown()


@pytest.fixture
def env(tmp_path, fake_server):
    from arabize.config import Settings
    from arabize.cache import Store
    from arabize.engines import Manager
    for k in Fake.mode:
        Fake.mode[k] = "ok"; Fake.calls[k] = 0
    s = Settings(tmp_path / "s.json")
    st = Store(tmp_path / "m.sqlite3")
    from arabize import secrets_store
    from arabize.network import Network
    e = s.data["engines"]
    e.update(microsoft_key=secrets_store.protect("ms-test-key"), gcloud_key=secrets_store.protect("g-test-key"),
             amazon_access="", amazon_secret="", libre_url="")
    net = Network(sleep=lambda x: None)
    net.probe = lambda *a: True
    m = Manager(s, st, sleep=lambda x: None, net=net)
    m.overrides_endpoint = {e: f"{fake_server}/{e}" for e in ("microsoft", "gcloud", "libre", "amazon")}
    return s, st, m


@pytest.fixture
def env_ctrl(tmp_path):
    """A real controller on throw-away settings (no live translation started)."""
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from arabize.app import Controller
    from arabize.cache import Store
    from arabize.config import Settings
    c = Controller(Settings(tmp_path / "s.json"), Store(tmp_path / "m.sqlite3"))
    yield c
    c.game_timer.stop()
    c.overlay.clear(animate=False)


@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])
