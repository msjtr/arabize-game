"""One layer for every call to an online service.

- a time limit for each request;
- kept-alive connections (no TLS handshake per line), idle ones are dropped before they go stale;
- 429 / 503: Retry-After is respected; other temporary errors are retried with a growing delay, a few times only;
- permanent errors (bad key, bad request, unsupported language) are never retried;
- the same request asked twice at the same moment is sent once and both callers get the answer;
- the internet being down is noticed, cloud services are then skipped instead of being tried endlessly, and the
  connection is checked again every RECHECK_S seconds;
- nothing that identifies a key is ever written to the log.
"""
from __future__ import annotations

import concurrent.futures as cf
import http.client
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "ArabizeGame/2.0 (+https://msjtr.github.io/arabize-game/)"

PERMANENT = {400, 401, 403, 404, 405, 413, 415, 422}
TEMPORARY = {408, 425, 429, 500, 502, 503, 504, 529}


class NetError(RuntimeError):
    """A failed call. retryable: trying again later may work. network: the PC could not reach the service."""

    def __init__(self, msg: str, retryable: bool = True, network: bool = False, status: int = 0,
                 retry_after: float | None = None):
        super().__init__(msg)
        self.retryable = retryable
        self.network = network
        self.status = status
        self.retry_after = retry_after


_SECRET = re.compile(r"(?i)(key|token|secret|signature|authorization|subscription-key|api_key|credential)([\"'=: ]+)([^\s\"'&,}]+)")


def redact(text: str) -> str:
    """Hide anything that looks like a key before it reaches a log or a message."""
    return _SECRET.sub(lambda m: m.group(1) + m.group(2) + "***", str(text or ""))


# ------------------------------------------------------------------ connection pool
_IDLE: dict[tuple[str, str], list] = {}
_IDLE_LOCK = threading.Lock()
_IDLE_MAX = 4
IDLE_MAX_S = 25.0
LATENCY: dict[str, float] = {}     # network round trip per host (cloud services only)
LOCAL_MS: dict[str, float] = {}    # how long the on-PC translation took (no network involved)
_LAT_LOCK = threading.Lock()


def note_latency(host: str, ms: float) -> None:
    with _LAT_LOCK:
        old = LATENCY.get(host)
        LATENCY[host] = ms if old is None else old * 0.7 + ms * 0.3


def note_local_ms(ms: float) -> None:
    """Time the local model needed for one request. Shown as "translation time", never as ping."""
    with _LAT_LOCK:
        old = LOCAL_MS.get("local")
        LOCAL_MS["local"] = ms if old is None else old * 0.7 + ms * 0.3


def _close(c) -> None:
    try:
        c.close()
    except Exception:
        pass


def _take(scheme: str, host: str, timeout: float):
    c = None
    with _IDLE_LOCK:
        lst = _IDLE.get((scheme, host)) or []
        while lst and c is None:
            cand, t = lst.pop()
            if time.monotonic() - t < IDLE_MAX_S:
                c = cand
            else:
                _close(cand)
    if c is None:
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        c = cls(host, timeout=timeout)
    c.timeout = timeout
    if c.sock is not None:
        try:
            c.sock.settimeout(timeout)
        except OSError:
            pass
    return c


def _give(scheme: str, host: str, c) -> None:
    with _IDLE_LOCK:
        lst = _IDLE.setdefault((scheme, host), [])
        if len(lst) < _IDLE_MAX:
            lst.append((c, time.monotonic()))
            return
    _close(c)


def _drop(scheme: str, host: str) -> None:
    with _IDLE_LOCK:
        lst = _IDLE.pop((scheme, host), [])
    for c, _t in lst:
        _close(c)


def open_connections(url: str, n: int = 2, timeout: float = 4.0) -> int:
    u = urllib.parse.urlsplit(url)
    if urllib.request.getproxies().get(u.scheme):
        return 0
    opened = 0
    for _ in range(n):
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        c = cls(u.netloc, timeout=timeout)
        try:
            t = time.perf_counter()
            c.connect()
            note_latency(u.netloc, (time.perf_counter() - t) * 1000)
        except (OSError, http.client.HTTPException):
            _close(c)
            break
        _give(u.scheme, u.netloc, c)
        opened += 1
    return opened


def _parse_retry_after(v) -> float | None:
    if not v:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime
            return max(0.0, parsedate_to_datetime(v).timestamp() - time.time())
        except Exception:
            return None


def _status_error(code: int, body: bytes, headers=None) -> NetError:
    text = redact(body[:200].decode("utf-8", "replace"))
    ra = _parse_retry_after((headers or {}).get("Retry-After") if headers else None)
    if code in (401, 403):
        return NetError(f"المفتاح مرفوض أو منتهي (HTTP {code})", retryable=False, status=code)
    if code == 429:
        return NetError("تجاوز حد الطلبات لدى الخدمة (429)", retryable=True, status=code, retry_after=ra)
    return NetError(f"HTTP {code}: {text}", retryable=code in TEMPORARY, status=code, retry_after=ra)


def _once(method: str, url: str, data: bytes | None, headers: dict, timeout: float) -> bytes:
    """One request (one quick reconnect if a kept-alive socket was dead)."""
    hdrs = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity", **headers}
    u = urllib.parse.urlsplit(url)
    if urllib.request.getproxies().get(u.scheme):           # a system proxy: let urllib route through it
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise _status_error(e.code, e.read(), e.headers)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
            raise NetError(f"تعذّر الاتصال: {getattr(e, 'reason', e)}", retryable=True, network=True)
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    for attempt in (0, 1):
        c = _take(u.scheme, u.netloc, timeout)
        reused = c.sock is not None
        t0 = time.perf_counter()
        try:
            c.request(method, path, body=data, headers=hdrs)
            r = c.getresponse()
            body = r.read()
        except (http.client.RemoteDisconnected, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError,
                http.client.CannotSendRequest, http.client.ResponseNotReady, socket.timeout, TimeoutError, OSError) as e:
            _close(c)
            if attempt == 0 and reused:
                _drop(u.scheme, u.netloc)
                continue
            raise NetError(f"تعذّر الاتصال: {e}", retryable=True, network=True)
        note_latency(u.netloc, (time.perf_counter() - t0) * 1000)
        if r.will_close:
            _close(c)
        else:
            _give(u.scheme, u.netloc, c)
        if r.status >= 400:
            raise _status_error(r.status, body, dict(r.getheaders()))
        return body
    raise NetError("تعذّر الاتصال", retryable=True, network=True)


class Network:
    """Shared by every cloud engine."""

    RETRIES = 2                 # attempts after the first one
    BACKOFF_S = 0.5             # 0.5 s, 1 s, 2 s (+ a little random)
    MAX_WAIT_S = 20.0           # a Retry-After longer than this is not waited for: the engine is rested instead
    RECHECK_S = 15.0

    def __init__(self, sleep=time.sleep):
        self.sleep = sleep
        self._online: bool | None = None
        self._checked = 0.0
        self._lock = threading.Lock()
        self._inflight: dict[tuple, cf.Future] = {}
        self.listeners: list = []           # callables(online: bool) told when the connection goes down / comes back
        self.probe = self._probe            # replaceable in tests

    # ---------- is the internet there? ----------
    @staticmethod
    def _probe(timeout: float = 1.5) -> bool:
        for host, port in (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443)):
            try:
                socket.create_connection((host, port), timeout=timeout).close()
                return True
            except OSError:
                continue
        return False

    def online(self, force: bool = False) -> bool:
        now = time.monotonic()
        if force or self._online is None or (not self._online and now - self._checked >= self.RECHECK_S):
            self._set(self.probe())
            self._checked = now
        return bool(self._online)

    def _set(self, state: bool):
        old, self._online = self._online, state
        if old is not None and old != state:
            for fn in list(self.listeners):
                try:
                    fn(state)
                except Exception:
                    pass

    def mark_offline(self):
        self._checked = time.monotonic()
        self._set(False)

    # ---------- requests ----------
    def request(self, method: str, url: str, data: bytes | None = None, headers: dict | None = None,
                timeout: float = 8.0) -> bytes:
        """Send one request with the retry policy. Identical requests in flight at the same time share one call."""
        key = (method, url, data, tuple(sorted((headers or {}).items())))
        with self._lock:
            fut = self._inflight.get(key)
            owner = fut is None
            if owner:
                fut = cf.Future()
                self._inflight[key] = fut
        if not owner:
            return fut.result()
        try:
            body = self._with_retries(method, url, data, headers or {}, timeout)
            fut.set_result(body)
            return body
        except BaseException as e:
            fut.set_exception(e)
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)

    def _with_retries(self, method, url, data, headers, timeout) -> bytes:
        last = None
        for attempt in range(self.RETRIES + 1):
            try:
                body = _once(method, url, data, headers, timeout)
                if self._online is False:
                    self._set(True)
                return body
            except NetError as e:
                last = e
                if e.network and not self.probe(1.0):
                    self.mark_offline()
                    raise NetError("لا يوجد اتصال بالإنترنت", retryable=True, network=True)
                if not e.retryable or attempt == self.RETRIES:
                    raise
                wait = e.retry_after if e.retry_after is not None else self.BACKOFF_S * (2 ** attempt)
                if wait > self.MAX_WAIT_S:
                    raise                     # the caller rests this engine for e.retry_after
                self.sleep(wait + random.uniform(0, 0.15))
        raise last  # type: ignore[misc]


NET = Network()
