"""Translation engines and the manager that chooses between them.

Fixed order (requirements, section 2):
  1. the local engine (M2M100-418M or Opus-MT on CTranslate2) — no key, no subscription, works offline;
  2. Microsoft Translator, 3. Google Cloud Translation (official API), 4. Amazon Translate, 5. LibreTranslate —
     optional; each is used only when the user added its key/address, and only when the engines before it failed.

There is no unofficial Google endpoint any more. An engine is never asked for a language pair it does not support.
A slow request is not abandoned while it is still running; a failed one is retried by the network layer, then the
next engine is tried. Every answer passes quality.check() before it is shown or remembered.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as _dt
import hashlib
import hmac
import json
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, replace

from . import quality, secrets_store
from .cache import Store
from .network import LATENCY, LOCAL_MS, NET, NetError, note_latency, note_local_ms, open_connections, redact  # noqa: F401


class EngineError(RuntimeError):
    def __init__(self, msg: str, retryable: bool = True, network: bool = False, retry_after: float | None = None):
        super().__init__(redact(msg))
        self.retryable = retryable
        self.network = network
        self.retry_after = retry_after


def _net(e: NetError) -> EngineError:
    return EngineError(str(e), retryable=e.retryable, network=e.network, retry_after=e.retry_after)


def internet_reachable(timeout: float = 1.5) -> bool | None:
    return NET.online(force=True)


@dataclass
class Request:
    text: str
    src: str            # "auto" or a code
    tgt: str
    style: str = "gaming"
    context: tuple[str, ...] = ()
    glossary: tuple[tuple[str, str], ...] = ()


# ------------------------------------------------------------------ game dictionary
def _term_re(src: str):
    return re.compile(rf"(?<!\w){re.escape(src)}(?!\w)", re.I)


def terms_in(text: str, glossary) -> tuple[tuple[str, str], ...]:
    pairs = {}
    for src, tr in glossary or ():
        src, tr = (src or "").strip(), (tr or "").strip()
        if src and tr and src.lower() in text.lower():
            pairs.setdefault(src, tr)
    found, rest = [], text
    for src, tr in sorted(pairs.items(), key=lambda kv: -len(kv[0])):
        rx = _term_re(src)
        if rx.search(rest):
            found.append((src, tr))
            rest = rx.sub(" ", rest)
    return tuple(found)


def protect(text: str, terms) -> tuple[str, dict[str, str]]:
    mapping = {}
    for src, tr in terms:
        tok = f"QXZ{len(mapping)}"
        new = _term_re(src).sub(tok, text)
        if new != text:
            mapping[tok] = tr
            text = new
    return text, mapping


def restore(text: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return text
    return re.sub(r"Q\s*X\s*Z\s*(\d+)", lambda m: mapping.get(f"QXZ{m.group(1)}", m.group(0)), text, flags=re.I)


# ------------------------------------------------------------------ engines
# languages of the app (config.LANGUAGES) -> code each service uses; a missing entry = not supported
_COMMON = ["ar", "en", "fr", "es", "de", "it", "pt", "tr", "ru", "ja", "ko", "zh-CN", "zh-TW", "pl", "id"]


class Engine:
    id = "base"
    name = ""
    local = False
    smart = False
    online_service = True
    codes: dict[str, str] = {c: c for c in _COMMON}

    _override: str | None = None             # tests point an engine at a local server

    def __init__(self, cfg: dict, net=None):
        self.cfg = cfg
        self.net = net or NET

    def default_endpoint(self) -> str:
        return ""

    @property
    def endpoint(self) -> str:
        return self._override or self.default_endpoint()

    def secret(self, key: str) -> str:
        return secrets_store.reveal(self.cfg.get(key, ""))

    def available(self) -> bool:
        return True

    def version(self) -> str:
        return "1"

    def supports(self, src: str, tgt: str) -> bool:
        return tgt in self.codes and (src == "auto" or src in self.codes)

    def timeout(self) -> float:
        return float(self.cfg.get("timeout_s", 8))

    def translate(self, r: Request) -> tuple[str, str | None]:
        raise NotImplementedError

    def _call(self, method, url, data=None, headers=None) -> bytes:
        try:
            return self.net.request(method, url, data, headers, timeout=self.timeout())
        except NetError as e:
            raise _net(e)


def _lines(text: str) -> list[str]:
    return text.split("\n")


class MicrosoftTranslator(Engine):
    id = "microsoft"
    name = "Microsoft Translator"
    def default_endpoint(self):
        return "https://api.cognitive.microsofttranslator.com"

    codes = {**{c: c for c in _COMMON}, "zh-CN": "zh-Hans", "zh-TW": "zh-Hant", "pt": "pt"}

    def available(self) -> bool:
        return bool(self.secret("microsoft_key"))

    def version(self) -> str:
        return "v3.0"

    def translate(self, r: Request):
        q = {"api-version": "3.0", "to": self.codes[r.tgt]}
        if r.src != "auto":
            q["from"] = self.codes[r.src]
        hdr = {"Ocp-Apim-Subscription-Key": self.secret("microsoft_key"), "Content-Type": "application/json"}
        if self.cfg.get("microsoft_region"):
            hdr["Ocp-Apim-Subscription-Region"] = self.cfg["microsoft_region"]
        lines = _lines(r.text)
        raw = self._call("POST", f"{self.endpoint}/translate?{urllib.parse.urlencode(q)}",
                         json.dumps([{"Text": t} for t in lines]).encode("utf-8"), hdr)
        try:
            data = json.loads(raw.decode("utf-8"))
            out = [d["translations"][0]["text"] for d in data]
            det = (data[0].get("detectedLanguage") or {}).get("language")
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise EngineError(f"رد غير مفهوم من Microsoft: {e}", retryable=False)
        return "\n".join(out), det


class GoogleCloud(Engine):
    id = "gcloud"
    name = "Google Cloud Translation"
    def default_endpoint(self):
        return "https://translation.googleapis.com/language/translate/v2"

    def available(self) -> bool:
        return bool(self.secret("gcloud_key"))

    def version(self) -> str:
        return "v2"

    def translate(self, r: Request):
        body = {"q": _lines(r.text), "target": self.codes[r.tgt], "format": "text"}
        if r.src != "auto":
            body["source"] = self.codes[r.src]
        raw = self._call("POST", self.endpoint, json.dumps(body).encode("utf-8"),
                         {"X-goog-api-key": self.secret("gcloud_key"), "Content-Type": "application/json"})
        try:
            tr = json.loads(raw.decode("utf-8"))["data"]["translations"]
            out = [t["translatedText"] for t in tr]
            det = tr[0].get("detectedSourceLanguage")
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise EngineError(f"رد غير مفهوم من Google Cloud: {e}", retryable=False)
        import html
        return "\n".join(html.unescape(t) for t in out), det


def _sigv4(method, host, region, service, target, body: bytes, access, secret, now=None) -> dict:
    """AWS Signature Version 4 for a JSON POST to '/'."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    amz_date, date = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    ctype = "application/x-amz-json-1.1"
    payload = hashlib.sha256(body).hexdigest()
    canon_headers = f"content-type:{ctype}\nhost:{host}\nx-amz-date:{amz_date}\nx-amz-target:{target}\n"
    signed = "content-type;host;x-amz-date;x-amz-target"
    canon = f"{method}\n/\n\n{canon_headers}\n{signed}\n{payload}"
    scope = f"{date}/{region}/{service}/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canon.encode()).hexdigest()}"

    def h(k, m):
        return hmac.new(k, m.encode(), hashlib.sha256).digest()
    k = h(h(h(h(("AWS4" + secret).encode(), date), region), service), "aws4_request")
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return {"Content-Type": ctype, "X-Amz-Date": amz_date, "X-Amz-Target": target,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={access}/{scope}, SignedHeaders={signed}, Signature={sig}"}


class AmazonTranslate(Engine):
    id = "amazon"
    name = "Amazon Translate"
    codes = {**{c: c for c in _COMMON}, "zh-CN": "zh", "zh-TW": "zh-TW"}

    def available(self) -> bool:
        return bool(self.secret("amazon_access") and self.secret("amazon_secret"))

    def version(self) -> str:
        return "20170701"

    def default_endpoint(self):
        return f"https://translate.{self.cfg.get('amazon_region') or 'us-east-1'}.amazonaws.com/"

    def translate(self, r: Request):
        region = self.cfg.get("amazon_region") or "us-east-1"
        host = urllib.parse.urlsplit(self.endpoint).netloc
        out, det = [], None
        for line in _lines(r.text):          # Amazon takes one text per call
            if not line.strip():
                out.append(line); continue
            body = json.dumps({"Text": line, "SourceLanguageCode": "auto" if r.src == "auto" else self.codes[r.src],
                               "TargetLanguageCode": self.codes[r.tgt]}).encode("utf-8")
            hdr = _sigv4("POST", host, region, "translate", "AWSShineFrontendService_20170701.TranslateText", body,
                         self.secret("amazon_access"), self.secret("amazon_secret"))
            raw = self._call("POST", self.endpoint, body, hdr)
            try:
                d = json.loads(raw.decode("utf-8"))
                out.append(d["TranslatedText"]); det = det or d.get("SourceLanguageCode")
            except (ValueError, KeyError) as e:
                raise EngineError(f"رد غير مفهوم من Amazon: {e}", retryable=False)
        return "\n".join(out), det


class LibreTranslate(Engine):
    id = "libre"
    name = "LibreTranslate"
    codes = {**{c: c for c in _COMMON}, "zh-CN": "zh", "zh-TW": "zt"}

    def available(self) -> bool:
        return bool((self.cfg.get("libre_url") or "").strip())

    def default_endpoint(self):
        return (self.cfg.get("libre_url") or "").rstrip("/") + "/translate"

    def translate(self, r: Request):
        body = {"q": _lines(r.text), "source": "auto" if r.src == "auto" else self.codes[r.src],
                "target": self.codes[r.tgt], "format": "text"}
        if self.secret("libre_key"):
            body["api_key"] = self.secret("libre_key")
        raw = self._call("POST", self.endpoint, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
        try:
            d = json.loads(raw.decode("utf-8"))
            tr = d["translatedText"]
            out = tr if isinstance(tr, list) else [tr]
            dl = d.get("detectedLanguage")
            det = (dl[0] if isinstance(dl, list) else dl or {}).get("language") if dl else None
        except (ValueError, KeyError, TypeError) as e:
            raise EngineError(f"رد غير مفهوم من LibreTranslate: {e}", retryable=False)
        return "\n".join(out), det


CLOUD = (MicrosoftTranslator, GoogleCloud, AmazonTranslate, LibreTranslate)
ENGINES: dict[str, type] = {c.id: c for c in CLOUD}
ORDER = ["local", "microsoft", "gcloud", "amazon", "libre"]


@dataclass
class Result:
    text: str
    engine: str
    source: str          # "engine", "cache:<engine>", "manual"
    detected: str | None
    ms: float
    local: bool = False


class AllEnginesFailed(RuntimeError):
    def __init__(self, errors: dict[str, str], network: bool):
        super().__init__("؛ ".join(f"{k}: {v}" for k, v in errors.items()) or "لا يوجد محرك ترجمة جاهز")
        self.errors = errors
        self.network = network


class Manager:
    """Memory -> manual corrections -> engines in the fixed order, with a rest for engines that keep failing."""

    TRIP_AFTER = 3
    REST_S = 45

    def __init__(self, settings, store: Store, sleep=time.sleep, net=None):
        self.settings = settings
        self.store = store
        self.sleep = sleep
        self.net = net or NET
        self._fails: dict[str, int] = {}
        self._rest_until: dict[str, float] = {}
        self._lock = threading.Lock()
        self.overrides_endpoint: dict[str, str] = {}   # tests point engines at a local server
        self._pool = cf.ThreadPoolExecutor(max_workers=6, thread_name_prefix="engine")
        self.last_errors: dict[str, str] = {}

    def _make(self, eid: str):
        cfg = self.settings.data["engines"]
        cls = ENGINES.get(eid)
        if cls is None:
            return None
        e = cls(cfg, self.net)
        if eid in self.overrides_endpoint:
            e._override = self.overrides_endpoint[eid]
        return e

    def _engines(self, src: str = "auto", tgt: str = "ar") -> list[Engine]:
        """Ready engines in the fixed order that support this language pair; cloud ones only while online."""
        cfg = self.settings.data["engines"]
        out = []
        for eid in ORDER:
            if not cfg.get("enabled", {}).get(eid, eid == "local"):
                continue
            e = self._make(eid)
            if e is None or not e.available() or not e.supports(src, tgt):
                continue
            out.append(e)
        if any(not e.local for e in out) and not self.net.online():
            out = [e for e in out if e.local]
        return out

    # ---------- status ----------
    def warmup(self) -> None:
        def run():
            for e in self._engines()[:1]:
                if e.local:
                    try:
                        e.warmup()
                    except Exception:
                        pass
        threading.Thread(target=run, daemon=True, name="engine-warmup").start()

    def keep_warm(self) -> None:
        return None

    def ping(self) -> dict[str, int]:
        out = {}
        for e in self._engines():
            host = "local" if e.local else urllib.parse.urlsplit(getattr(e, "endpoint", "") or "").netloc
            ms = LATENCY.get(host)
            if ms is not None:
                out[e.id] = int(round(ms))
        return out

    def local_ms(self) -> int | None:
        """How long the last on-PC translation took (ms), or None before the first one."""
        v = LOCAL_MS.get("local")
        return int(round(v)) if v is not None else None

    def engine_state(self) -> dict[str, str]:
        now = time.time()
        return {eid: ("rest" if self._rest_until.get(eid, 0) > now else "ok") for eid in ORDER}

    # ---------- memory ----------
    @staticmethod
    def _mem_style(style: str, terms, eng: Engine | None = None) -> str:
        tag = f"{style}|{eng.id}@{eng.version()}" if eng else style
        return tag + ("|g:" + hashlib.md5(repr(terms).encode("utf-8")).hexdigest()[:10] if terms else "")

    def lookup(self, req: Request) -> Result | None:
        """A translation remembered from one of the engines in use (by engine and model version) or a manual fix."""
        terms = terms_in(req.text, req.glossary)
        manual = self.store.lookup(req.text, req.src, req.tgt, "\x00manual-only")
        if manual and manual[1] == "manual":
            return Result(manual[0], "manual", "manual", None, 0.0)
        for e in self._engines(req.src, req.tgt):
            hit = self.store.lookup(req.text, req.src, req.tgt, self._mem_style(req.style, terms, e))
            if hit:
                return Result(hit[0], e.id, "cache:" + e.id, None, 0.0, e.local)
        return None

    # ---------- translation ----------
    def translate(self, req: Request, use_memory: bool = True, remember: bool = True) -> Result:
        t0 = time.perf_counter()
        terms = terms_in(req.text, req.glossary)
        req = replace(req, glossary=terms)
        if use_memory:
            hit = self.lookup(req)
            if hit:
                hit.ms = (time.perf_counter() - t0) * 1000
                return hit
        errors: dict[str, str] = {}
        network = []
        engines = self._engines(req.src, req.tgt)
        now = time.time()
        ready = [e for e in engines if self._rest_until.get(e.id, 0) <= now] or engines[:1]
        if not ready and not engines:
            raise AllEnginesFailed({"-": "لا يوجد محرك ترجمة جاهز لهذه اللغة. نزّل النموذج المحلي من «المحركات واللغة»."},
                                   network=False)
        for eng in ready:                       # one at a time: a slow engine is waited for, not abandoned
            try:
                out, det = self._attempt(eng, req, terms)
            except EngineError as e:
                errors[eng.id] = str(e)
                network.append(e.network)
                self._failed(eng.id, e.retry_after)
                continue
            with self._lock:
                self._fails[eng.id] = 0
            if remember:
                self.store.put(req.text, req.src, req.tgt, self._mem_style(req.style, terms, eng), eng.id, out)
            return Result(out, eng.id, "engine", det, (time.perf_counter() - t0) * 1000, eng.local)
        self.last_errors = dict(errors)
        raise AllEnginesFailed(errors, network=bool(errors) and all(network))

    def translate_lines(self, texts: list[str], src: str, tgt: str, style: str = "gaming",
                        context: tuple = (), glossary: tuple = ()) -> list[Result | None]:
        """Several lines: each has its own memory entry; new lines go in one request and are split back; a line
        no engine translated well comes back as None (it is not shown)."""
        out: list[Result | None] = [None] * len(texts)
        todo = []
        for i, t in enumerate(texts):
            hit = self.lookup(Request(t, src, tgt, style, context, glossary)) if t.strip() else None
            if hit:
                out[i] = hit
            elif t.strip():
                todo.append(i)
        if not todo:
            return out
        last_err = None
        if len(todo) > 1 and all("\n" not in texts[i] for i in todo):
            try:
                res = self.translate(Request("\n".join(texts[i] for i in todo), src, tgt, style, context, glossary),
                                     use_memory=False, remember=False)
                parts = res.text.split("\n")
            except AllEnginesFailed as e:
                parts, res, last_err = [], None, e
            if res is not None and len(parts) == len(todo):
                bad = []
                eng = self._make(res.engine) if res.engine in ENGINES else None
                for i, p in zip(todo, parts):
                    p = p.strip()
                    if p and quality.check(texts[i], p, tgt) is None:
                        terms = terms_in(texts[i], glossary)
                        if eng is not None:
                            self.store.put(texts[i], src, tgt, self._mem_style(style, terms, eng), res.engine, p)
                        out[i] = Result(p, res.engine, res.source, res.detected, res.ms, res.local)
                    else:
                        bad.append(i)
                todo = bad
            elif last_err is not None and last_err.network:
                if all(o is None for o in out):
                    raise last_err
                return out
        for i in todo:
            try:
                out[i] = self.translate(Request(texts[i], src, tgt, style, context, glossary))
            except AllEnginesFailed as e:
                last_err = e
        if (last_err is not None and last_err.network and all(out[i] is None for i in todo)
                and len(todo) == len(texts)):
            raise last_err
        return out

    def _attempt(self, eng: Engine, req: Request, terms) -> tuple[str, str | None]:
        if not eng.supports(req.src, req.tgt):
            raise EngineError(f"{eng.name or eng.id} لا يدعم هذه اللغة", retryable=False)
        masked, keep = quality.mask_keep(req.text)
        mapping = {}
        if terms:
            masked, mapping = protect(masked, terms)
        out, det = eng.translate(replace(req, text=masked))
        out = quality.unmask(restore(out, mapping), keep)
        bad = quality.check(req.text, out, req.tgt) if "\n" not in req.text else None
        if "\n" in req.text and len(out.split("\n")) != len(req.text.split("\n")):
            bad = "lines_changed"
        if bad:
            raise EngineError(f"ترجمة غير سليمة ({bad})", retryable=False)
        return out, det

    def _failed(self, eid: str, retry_after: float | None = None):
        with self._lock:
            self._fails[eid] = self._fails.get(eid, 0) + 1
            if retry_after:                    # the service said when to come back
                self._rest_until[eid] = time.time() + min(600.0, retry_after)
            elif self._fails[eid] >= self.TRIP_AFTER:
                self._rest_until[eid] = time.time() + self.REST_S
                self._fails[eid] = 0

    def test_engines(self, sample: str = "Press any button to continue your adventure.", tgt: str = "ar") -> list[dict]:
        rows = []
        for eid in ORDER:
            e = self._make(eid)
            if e is None:
                continue
            row = {"id": eid, "name": e.name or eid, "local": e.local,
                   "enabled": bool(self.settings.data["engines"].get("enabled", {}).get(eid, eid == "local")),
                   "ok": False, "ms": None, "text": "", "error": ""}
            if not e.available():
                row["error"] = "غير مثبت" if e.local else "يحتاج مفتاح/عنوان الخدمة"
            elif not e.local and not self.net.online():
                row["error"] = "لا يوجد اتصال بالإنترنت"
            else:
                t = time.perf_counter()
                try:
                    row["text"], _ = self._attempt(e, Request(sample, "en", tgt), ())
                    row["ok"] = True
                except EngineError as ex:
                    row["error"] = str(ex)
                except Exception as ex:
                    row["error"] = redact(str(ex))
                row["ms"] = round((time.perf_counter() - t) * 1000)
            rows.append(row)
        return rows


from . import local_mt  # noqa: E402,F401  registers the local engine
