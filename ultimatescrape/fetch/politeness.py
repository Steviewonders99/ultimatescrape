"""Per-host concurrency, delay, and robots.txt — the layer nothing in the fleet had.

The existing fetchers only ever ran against six search results per request, so
they never needed this. A swarm that issues thousands of fetches does: without
per-host limits the first popular domain in the frontier gets hammered by every
worker at once, which is both how you get blocked and how you become the problem.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from ..config import settings

log = logging.getLogger("uscrape.politeness")


def host_of(url: str) -> str:
    return (urlparse(url).netloc or "").lower()


#: Salary, job-board and freelance sites that never get a headless, undetected or
#: Crawl4AI browser (DP-111, Steven's rule). They are read only through public pages
#: the research engine reaches by search and its robots-respecting HTTP fetch; a
#: blocked page is recorded as not reachable, never worked around.
NO_BROWSER_HOSTS: frozenset[str] = frozenset({
    "glassdoor.com", "indeed.com", "linkedin.com", "ziprecruiter.com", "salary.com",
    "payscale.com", "levels.fyi", "upwork.com", "fiverr.com",
})

#: Brands blocked on any domain whose labels contain them (glassdoor.com.pe, indeed.com.pk,
#: upwork.co.il, uk.indeed.com). "salary" and "levels" are ordinary words, so only their
#: exact registrable domains are blocked.
_NO_BROWSER_BRANDS = frozenset(h.split(".")[0] for h in NO_BROWSER_HOSTS) - {"salary", "levels"}

#: Two-label public suffixes, enough to find a registrable domain without a
#: public-suffix-list dependency.
_TWO_LABEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "com.au", "co.in", "com.br", "com.mx", "co.jp", "co.nz", "com.sg",
    "co.za", "com.tr", "com.ar", "co.kr", "com.hk", "com.my", "com.ph", "co.id", "com.co",
    "com.pe", "com.pk", "co.il",
})

#: Opaque link shorteners: the target is unknown without following them, so they are
#: blocked wherever a salary-host rule applies.
REDIRECTOR_HOSTS: frozenset[str] = frozenset({
    "t.co", "bit.ly", "lnkd.in", "goo.gl", "tinyurl.com", "ow.ly", "buff.ly", "rebrand.ly",
})


def registrable_domain(host: str) -> str:
    """``uk.indeed.com`` -> ``indeed.com``; ``www.glassdoor.co.uk`` -> ``glassdoor.co.uk``."""
    labels = host.lower().split(":", 1)[0].strip(".").split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in _TWO_LABEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def unwrap_redirect(url: str, _depth: int = 0) -> str | None:
    """The URL a redirector points at, read without a request.

    A URL whose query carries another URL (``google.com/url?q=...``, tracking links)
    resolves to that URL, recursively. An opaque shortener (t.co, bit.ly, lnkd.in)
    returns None: its target cannot be known safely. Anything else returns itself.
    """
    if _depth > 5:
        return None
    host = host_of(url).split(":", 1)[0].removeprefix("www.")
    if host in REDIRECTOR_HOSTS:
        return None
    for _key, value in parse_qsl(urlparse(url).query, keep_blank_values=False):
        if value.startswith(("http://", "https://")):
            return unwrap_redirect(value, _depth + 1)
    return url


def is_salary_host(url: str) -> bool:
    """True when the URL's host is a salary, job-board or freelance site (any country)."""
    host = host_of(url).split(":", 1)[0]
    domain = registrable_domain(host)
    labels = set(host.split("."))
    return domain in NO_BROWSER_HOSTS or bool(labels & _NO_BROWSER_BRANDS)


def browser_allowed(url: str) -> bool:
    """False for a salary host, a redirector into one, or an opaque shortener; True elsewhere.

    HTTP fetching is unaffected; this gates the headless, undetected and Crawl4AI tiers.
    """
    target = unwrap_redirect(url)
    return target is not None and not is_salary_host(target)


@dataclass
class _HostState:
    sem: asyncio.Semaphore
    next_allowed: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    crawl_delay: float | None = None


class HostGate:
    """Bounds in-flight requests per host and spaces them out.

    ``crawl-delay`` from robots.txt wins over the configured default when it is
    larger — a site asking for 10s gets 10s.
    """

    def __init__(
        self,
        per_host: int | None = None,
        delay_s: float | None = None,
    ) -> None:
        self.per_host = per_host or settings.per_host_concurrency
        self.delay_s = settings.per_host_delay_s if delay_s is None else delay_s
        self._hosts: dict[str, _HostState] = {}
        self._lock = asyncio.Lock()

    async def _state(self, host: str) -> _HostState:
        async with self._lock:
            if host not in self._hosts:
                self._hosts[host] = _HostState(sem=asyncio.Semaphore(self.per_host))
            return self._hosts[host]

    def set_crawl_delay(self, host: str, delay: float | None) -> None:
        state = self._hosts.get(host)
        if state and delay:
            state.crawl_delay = delay

    class _Slot:
        def __init__(self, gate: HostGate, host: str) -> None:
            self.gate, self.host = gate, host
            self.state: _HostState | None = None

        async def __aenter__(self) -> None:
            self.state = await self.gate._state(self.host)
            await self.state.sem.acquire()
            async with self.state.lock:
                delay = max(self.gate.delay_s, self.state.crawl_delay or 0.0)
                wait = self.state.next_allowed - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self.state.next_allowed = time.monotonic() + delay

        async def __aexit__(self, *exc: object) -> None:
            if self.state:
                self.state.sem.release()

    def slot(self, url: str) -> _Slot:
        return HostGate._Slot(self, host_of(url))


class RobotsCache:
    """robots.txt fetched once per host and cached for the process lifetime.

    Fails open: an unreachable or malformed robots.txt means crawl. That matches
    every major crawler's behaviour, and a 500 on robots.txt is not consent
    withdrawal. A 401/403 on robots.txt, though, is treated as a full disallow —
    that is the RFC 9309 recommendation.
    """

    def __init__(self, user_agent: str | None = None) -> None:
        self.user_agent = user_agent or settings.user_agent
        self._cache: dict[str, RobotFileParser | None] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._global = asyncio.Lock()

    async def _lock_for(self, host: str) -> asyncio.Lock:
        async with self._global:
            return self._locks.setdefault(host, asyncio.Lock())

    async def _load(self, client: httpx.AsyncClient, url: str) -> RobotFileParser | None:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if host in self._cache:
            return self._cache[host]

        async with await self._lock_for(host):
            if host in self._cache:
                return self._cache[host]
            robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
            parser: RobotFileParser | None = None
            try:
                r = await client.get(robots_url, timeout=10.0, follow_redirects=True)
                if r.status_code in (401, 403):
                    parser = RobotFileParser()
                    parser.disallow_all = True
                elif r.status_code == 200:
                    parser = RobotFileParser()
                    parser.parse(r.text.splitlines())
                # 404 and 5xx → None → allow.
            except Exception as exc:  # noqa: BLE001
                log.debug("robots.txt unreachable for %s (%s); allowing", host, exc)
            self._cache[host] = parser
            return parser

    async def allowed(
        self, client: httpx.AsyncClient, url: str, *, force: bool = False
    ) -> tuple[bool, float | None]:
        """Returns ``(allowed, crawl_delay_seconds)``. ``force`` checks robots.txt even when
        ``respect_robots`` is off (public-only salary runs always honour it)."""
        if not settings.respect_robots and not force:
            return True, None
        parser = await self._load(client, url)
        if parser is None:
            return True, None
        try:
            ok = parser.can_fetch(self.user_agent, url)
            delay = parser.crawl_delay(self.user_agent)
            return ok, float(delay) if delay else None
        except Exception:  # noqa: BLE001
            return True, None
