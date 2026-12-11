"""Minimal, robust WorldQuant BRAIN API client.

Plain `requests`, thread-safe enough for a handful of worker threads.
Handles: login + transparent re-login, 429/5xx backoff, Retry-After polling
for simulations, checks and submissions.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

import requests

API = "https://api.worldquantbrain.com"
log = logging.getLogger("factory.brain")


class BrainError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    region: str = "USA"
    universe: str = "TOP3000"
    delay: int = 1
    decay: int = 4
    neutralization: str = "SUBINDUSTRY"
    truncation: float = 0.08

    def payload(self, expression: str) -> Dict[str, Any]:
        return {
            "type": "REGULAR",
            "settings": {
                "instrumentType": "EQUITY",
                "region": self.region,
                "universe": self.universe,
                "delay": self.delay,
                "decay": self.decay,
                "neutralization": self.neutralization,
                "truncation": self.truncation,
                "pasteurization": "ON",
                "unitHandling": "VERIFY",
                "nanHandling": "OFF",
                "language": "FASTEXPR",
                "visualization": False,
            },
            "regular": expression,
        }


@dataclass
class SimResult:
    alpha_id: Optional[str] = None
    sharpe: float = 0.0
    fitness: float = 0.0
    turnover: float = 0.0
    returns: float = 0.0
    margin: float = 0.0
    drawdown: float = 0.0
    long_count: int = 0
    short_count: int = 0
    checks: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def book_balance(self) -> float:
        """min/max of long vs short names; 1.0 = balanced, 1.0 too when unknown."""
        lo, hi = sorted((self.long_count, self.short_count))
        return 1.0 if hi == 0 else lo / hi

    @property
    def ok(self) -> bool:
        return self.error is None and self.alpha_id is not None

    @property
    def failed_checks(self) -> List[str]:
        return [c.get("name", "?") for c in self.checks if c.get("result") in ("FAIL", "ERROR")]

    @classmethod
    def from_alpha(cls, alpha: Dict[str, Any]) -> "SimResult":
        s = alpha.get("is") or {}
        f = lambda k: float(s.get(k) or 0.0)  # noqa: E731
        return cls(
            alpha_id=alpha.get("id"),
            sharpe=f("sharpe"),
            fitness=f("fitness"),
            turnover=f("turnover"),
            returns=f("returns"),
            margin=f("margin"),
            drawdown=f("drawdown"),
            long_count=int(s.get("longCount") or 0),
            short_count=int(s.get("shortCount") or 0),
            checks=list(s.get("checks") or []),
        )


def checks_verdict(checks: List[Dict[str, Any]]) -> tuple[bool, List[str], List[str]]:
    """Return (passed, failures, pending) for a BRAIN check list."""
    failures = [f"{c.get('name')}" for c in checks if c.get("result") in ("FAIL", "ERROR")]
    pending = [f"{c.get('name')}" for c in checks if c.get("result") == "PENDING"]
    return (bool(checks) and not failures and not pending), failures, pending


def _retry_after(r: requests.Response) -> float:
    try:
        return float(r.headers.get("Retry-After", 0) or 0)
    except ValueError:
        return 0.0


class Brain:
    RELOGIN_EVERY = 3.0 * 3600  # BRAIN tokens last ~4h

    def __init__(self, username: str, password: str, session: Optional[requests.Session] = None,
                 sleep=time.sleep):
        if not username or not password:
            raise BrainError("BRAIN_USERNAME / BRAIN_PASSWORD not set")
        self._auth = (username, password)
        self.s = session or requests.Session()
        self._lock = threading.Lock()
        self._authed_at = 0.0
        self._sleep = sleep

    # ------------------------------------------------------------------ auth
    def login(self, force: bool = False) -> None:
        with self._lock:
            if not force and time.time() - self._authed_at < 60:
                return  # another thread just did it
            for attempt in range(6):
                r = self.s.post(f"{API}/authentication", auth=self._auth, timeout=30)
                if r.status_code in (200, 201):
                    self._authed_at = time.time()
                    log.info("Authenticated with BRAIN")
                    return
                if r.status_code == 401:
                    raise BrainError(f"BRAIN rejected credentials: {r.text[:200]}")
                wait = _retry_after(r) or 10 * (attempt + 1)
                log.warning("Auth HTTP %s, retrying in %.0fs", r.status_code, wait)
                self._sleep(wait)
            raise BrainError("Could not authenticate with BRAIN")

    def _req(self, method: str, path: str, **kw) -> requests.Response:
        url = path if path.startswith("http") else API + path
        kw.setdefault("timeout", 60)
        if time.time() - self._authed_at > self.RELOGIN_EVERY:
            self.login(force=True)
        last: Optional[requests.Response] = None
        for attempt in range(8):
            try:
                r = self.s.request(method, url, **kw)
            except requests.RequestException as e:
                log.warning("%s %s failed (%s), retry %d", method, url, e, attempt + 1)
                self._sleep(min(60, 5 * (attempt + 1)))
                continue
            last = r
            if r.status_code == 401:
                self.login(force=True)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                self._sleep(_retry_after(r) or min(60, 5 * (attempt + 1)))
                continue
            return r
        if last is None:
            raise BrainError(f"{method} {url}: no response")
        return last

    def _poll(self, url: str, deadline_s: float) -> Optional[requests.Response]:
        """GET `url` until it stops sending Retry-After (or deadline)."""
        end = time.time() + deadline_s
        while time.time() < end:
            r = self._req("GET", url)
            wait = _retry_after(r)
            if wait > 0 or (r.status_code == 200 and not r.text.strip()):
                self._sleep(max(wait, 3.0))
                continue
            return r
        return None

    # ----------------------------------------------------------- simulation
    def simulate(self, expression: str, settings: Settings, deadline_s: float = 1800) -> SimResult:
        payload = settings.payload(expression)
        r = None
        for attempt in range(30):
            r = self._req("POST", "/simulations", json=payload)
            if r.status_code == 201:
                break
            if "CONCURRENT_SIMULATION_LIMIT" in r.text or r.status_code == 429:
                self._sleep(15)
                continue
            return SimResult(error=f"submit HTTP {r.status_code}: {r.text[:300]}")
        else:
            return SimResult(error="concurrent simulation limit never cleared")

        loc = r.headers.get("Location")
        if not loc:
            return SimResult(error="no Location header on simulation")
        done = self._poll(loc, deadline_s)
        if done is None:
            return SimResult(error="simulation timed out")
        try:
            data = done.json()
        except ValueError:
            return SimResult(error=f"bad simulation body: {done.text[:200]}")
        status = str(data.get("status", "")).upper()
        alpha_id = data.get("alpha")
        if status not in ("COMPLETE", "WARNING") or not alpha_id:
            return SimResult(error=f"{status}: {data.get('message') or data}"[:400])
        alpha = self.get_alpha(alpha_id)
        return SimResult.from_alpha(alpha) if alpha else SimResult(alpha_id=alpha_id, error="alpha fetch failed")

    def get_alpha(self, alpha_id: str) -> Optional[Dict[str, Any]]:
        r = self._poll(f"{API}/alphas/{alpha_id}", 120)
        if r is None or r.status_code != 200:
            return None
        return r.json()

    # ---------------------------------------------------------------- checks
    def check(self, alpha_id: str, deadline_s: float = 900) -> List[Dict[str, Any]]:
        """Full submission checklist incl. SELF_CORRELATION / PROD_CORRELATION."""
        end = time.time() + deadline_s
        while time.time() < end:
            r = self._poll(f"{API}/alphas/{alpha_id}/check", max(30.0, end - time.time()))
            if r is None or r.status_code != 200:
                return []
            checks = (r.json().get("is") or {}).get("checks") or []
            if any(c.get("result") == "PENDING" for c in checks):
                self._sleep(10)
                continue
            return checks
        return []

    # ---------------------------------------------------------------- submit
    def submit(self, alpha_id: str, deadline_s: float = 900) -> tuple[bool, str]:
        url = f"{API}/alphas/{alpha_id}/submit"
        r = self._req("POST", url)
        if r.status_code not in (200, 201):
            return False, f"HTTP {r.status_code}: {r.text[:300]}"
        done = self._poll(url, deadline_s)
        if done is not None and done.status_code == 403:
            return False, f"rejected: {done.text[:300]}"
        status = "?"
        for _ in range(6):
            status = (self.get_alpha(alpha_id) or {}).get("status", "?")
            if status != "UNSUBMITTED":
                break
            self._sleep(10)
        return status not in ("UNSUBMITTED", "?"), status

    def set_properties(self, alpha_id: str, name: str, tags: List[str]) -> None:
        try:
            self._req("PATCH", f"/alphas/{alpha_id}", json={"name": name[:100], "tags": tags})
        except BrainError:
            pass

    # ---------------------------------------------------------------- lists
    def _paged(self, path: str, params: Dict[str, Any], max_items: int = 100_000) -> Iterator[Dict[str, Any]]:
        offset, limit, seen = 0, 50, 0
        while seen < max_items:
            r = self._req("GET", path, params={**params, "limit": limit, "offset": offset})
            if r.status_code != 200:
                log.warning("GET %s HTTP %s: %s", path, r.status_code, r.text[:200])
                return
            body = r.json()
            rows = body.get("results") or []
            for row in rows:
                yield row
                seen += 1
            offset += limit
            if not rows or offset >= int(body.get("count") or 0):
                return

    def datasets(self, region: str, universe: str, delay: int = 1) -> List[Dict[str, Any]]:
        p = {"instrumentType": "EQUITY", "region": region, "delay": delay, "universe": universe}
        return list(self._paged("/data-sets", p))

    def fields(self, dataset_id: str, region: str, universe: str, delay: int = 1) -> List[Dict[str, Any]]:
        p = {"instrumentType": "EQUITY", "region": region, "delay": delay,
             "universe": universe, "dataset.id": dataset_id}
        return list(self._paged("/data-fields", p))

    def my_alphas(self, max_items: int = 5000, **filters) -> Iterator[Dict[str, Any]]:
        return self._paged("/users/self/alphas", filters, max_items=max_items)
