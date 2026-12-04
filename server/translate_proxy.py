"""Translation server for the website — keeps the key on the server, never in the page.

The website (site/index.html) sends POST /translate {"q", "source", "target", "format"} — the LibreTranslate
format — and gets {"translatedText", "detectedLanguage": {"language"}, "engine"}. Behind it, one backend:

  BACKEND=libre      a LibreTranslate server you host yourself (open source, AGPL):  LIBRE_URL, LIBRE_KEY (optional)
  BACKEND=microsoft  Microsoft Translator (official API v3):                         MS_KEY, MS_REGION

Settings come from environment variables only. Python 3.10+, standard library only:

  ALLOWED_ORIGIN=https://msjtr.github.io BACKEND=libre LIBRE_URL=http://127.0.0.1:5000 \
      python server/translate_proxy.py --port 8080

Put it behind HTTPS (a reverse proxy such as Caddy or nginx), then set the repository variable TRANSLATE_URL to its
public https address; the website workflow writes it into site/config.json.

Protection: only the allowed origin (CORS), a size limit per request, a per-address rate limit, no texts in the
log, keys never sent to the browser, upstream errors turned into short codes (429 passed on with Retry-After).
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_CHARS = int(os.environ.get("MAX_CHARS", "2000"))
RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "60"))
LANGS = {"auto", "ar", "en", "fr", "de", "es", "it", "pt", "tr", "ru", "uk", "ja", "ko", "zh", "zh-CN", "zh-TW", "pl",
         "id", "fa", "ur", "hi", "nl", "vi", "th"}


class Upstream(Exception):
    def __init__(self, status: int, retry_after: str | None = None):
        super().__init__(status)
        self.status, self.retry_after = status, retry_after


def _post(url: str, body: dict | list, headers: dict, timeout: float = 15) -> object:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"content-type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise Upstream(e.code, e.headers.get("Retry-After"))
    except Exception:
        raise Upstream(502)


def backend_libre(q: str, src: str, tgt: str) -> dict:
    url = os.environ["LIBRE_URL"].rstrip("/") + "/translate"
    body = {"q": q, "source": src, "target": "zh" if tgt.startswith("zh") else tgt, "format": "text"}
    if os.environ.get("LIBRE_KEY"):
        body["api_key"] = os.environ["LIBRE_KEY"]
    d = _post(url, body, {})
    return {"translatedText": d.get("translatedText", ""), "detectedLanguage": d.get("detectedLanguage") or {},
            "engine": "LibreTranslate"}


def backend_microsoft(q: str, src: str, tgt: str) -> dict:
    url = "https://api.cognitive.microsofttranslator.com/translate?api-version=3.0&to=" + \
          {"zh-CN": "zh-Hans", "zh-TW": "zh-Hant"}.get(tgt, tgt)
    if src != "auto":
        url += "&from=" + {"zh-CN": "zh-Hans", "zh-TW": "zh-Hant"}.get(src, src)
    h = {"Ocp-Apim-Subscription-Key": os.environ["MS_KEY"]}
    if os.environ.get("MS_REGION"):
        h["Ocp-Apim-Subscription-Region"] = os.environ["MS_REGION"]
    d = _post(url, [{"Text": q}], h)
    item = d[0]
    det = item.get("detectedLanguage") or {}
    return {"translatedText": item["translations"][0]["text"], "detectedLanguage": {"language": det.get("language")},
            "engine": "Microsoft Translator"}


BACKENDS = {"libre": backend_libre, "microsoft": backend_microsoft}


class Limiter:
    def __init__(self, per_min: int):
        self.per_min, self.hits, self.lock = per_min, {}, threading.Lock()

    def allow(self, who: str) -> bool:
        now = time.time()
        with self.lock:
            q = [t for t in self.hits.get(who, []) if now - t < 60]
            if len(q) >= self.per_min:
                self.hits[who] = q
                return False
            q.append(now)
            self.hits[who] = q
            return True


def make_handler(backend, origin: str, limiter: Limiter):
    class H(BaseHTTPRequestHandler):
        server_version = "ArabizeTranslate/1.0"

        def log_message(self, fmt, *args):          # status lines only; never the texts
            pass

        def _cors(self):
            if origin and self.headers.get("Origin") == origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "content-type")

        def _json(self, code: int, obj: dict, extra: dict | None = None):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self._cors()
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self.send_response(204); self._cors(); self.end_headers()

        def do_GET(self):
            if self.path.rstrip("/") == "/health":
                return self._json(200, {"ok": True})
            self._json(404, {"error": "not_found"})

        def do_POST(self):
            if self.path.rstrip("/") != "/translate":
                return self._json(404, {"error": "not_found"})
            if origin and self.headers.get("Origin") not in (origin, None):
                return self._json(403, {"error": "origin"})
            who = self.client_address[0]
            if os.environ.get("TRUST_PROXY") == "1" and self.headers.get("X-Forwarded-For"):
                who = self.headers["X-Forwarded-For"].split(",")[0].strip()     # behind Caddy/nginx on this machine
            if not limiter.allow(who):
                return self._json(429, {"error": "rate_limited"}, {"Retry-After": "60"})
            n = int(self.headers.get("content-length") or 0)
            if n <= 0 or n > MAX_CHARS * 4 + 512:
                return self._json(413, {"error": "too_large"})
            try:
                d = json.loads(self.rfile.read(n).decode("utf-8"))
                q, src, tgt = str(d["q"]), str(d.get("source") or "auto"), str(d["target"])
            except Exception:
                return self._json(400, {"error": "bad_request"})
            if not q.strip() or len(q) > MAX_CHARS:
                return self._json(413 if q.strip() else 400, {"error": "too_large" if q.strip() else "empty"})
            if src not in LANGS or tgt not in LANGS or tgt == "auto":
                return self._json(400, {"error": "language"})
            try:
                out = backend(q, src, tgt)
            except Upstream as e:
                if e.status == 429:
                    return self._json(429, {"error": "rate_limited"}, {"Retry-After": e.retry_after or "30"})
                return self._json(502, {"error": "upstream_error"})
            except KeyError:
                return self._json(500, {"error": "not_configured"})
            if not str(out.get("translatedText", "")).strip():
                return self._json(502, {"error": "empty"})
            return self._json(200, out)
    return H


def serve(port: int, backend_name: str, origin: str, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    backend = BACKENDS[backend_name]
    httpd = ThreadingHTTPServer((host, port), make_handler(backend, origin, Limiter(RATE_PER_MIN)))
    return httpd


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    a = ap.parse_args()
    name = os.environ.get("BACKEND", "libre")
    need = {"libre": ["LIBRE_URL"], "microsoft": ["MS_KEY"]}[name]
    missing = [k for k in need if not os.environ.get(k)]
    if missing:
        raise SystemExit(f"missing environment variables: {', '.join(missing)}")
    httpd = serve(a.port, name, os.environ.get("ALLOWED_ORIGIN", "https://msjtr.github.io"), a.host)
    print(f"translation server ({name}) on {a.host}:{a.port}, origin {os.environ.get('ALLOWED_ORIGIN', 'https://msjtr.github.io')}")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
