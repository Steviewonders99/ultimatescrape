"""The HTTP fetch tier.

Design notes worth keeping in view, all of them scars from the existing fleet:

* Timeouts use httpx's native cancellation, not ``asyncio.wait_for`` around a
  ``Promise.race`` equivalent. The TS fetchers leaked a live socket and an
  uncancelled timer on every timeout.
* Retries exist. None of the four prior fetchers retried at all — one attempt,
  then ``null``. 429 and 503 get exponential backoff and honour ``Retry-After``.
* Responses are size-capped *while streaming*, so a 400 MB file cannot be pulled
  into memory before anyone checks.
* Content type is checked before parsing. Prior code ran a regex HTML extractor
  over PDFs and JSON.
* Partial results survive a deadline. When the run clock expires mid-batch, what
  completed is returned; the prior pipeline threw away every finished article
  and reported all URLs as failed.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

import httpx

from ..config import settings
from .extract import Extracted, extract, now_iso
from .politeness import HostGate, RobotsCache, browser_allowed, host_of, unwrap_redirect

log = logging.getLogger("uscrape.fetch")

_RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
#: Liveness answers that mean "this client may not read it", not "it is gone".
_BLOCKED_STATUS = {401, 403, 429}
#: The only liveness answers that say a page is gone (with an invalid URL). A timeout, a network error (DNS,
#: refused or reset connection), a 5xx or any other 4xx is ``unchecked``: retried once, then verified through
#: search. Big batch P5/P6 (28 Nov 2026) lost 149 of 247 and 72 of 164 findings to timeouts read as dead.
_DEAD_STATUS = {404, 410}


async def _backoff(seconds: float) -> None:
    await asyncio.sleep(seconds)
_HTML_TYPES = ("text/html", "application/xhtml", "application/xml", "text/xml")
_TEXTUAL = _HTML_TYPES + ("text/plain", "application/json", "text/markdown")


@dataclass
class FetchResult:
    url: str
    ok: bool
    status: int | None = None
    final_url: str | None = None
    content_type: str | None = None
    elapsed_ms: int = 0
    attempts: int = 0
    error: str | None = None
    fetched_at: str = field(default_factory=now_iso)
    doc: Extracted | None = None
    raw: str | None = None

    def as_dict(self, include_raw: bool = False) -> dict:
        d = {
            "url": self.url,
            "ok": self.ok,
            "status": self.status,
            "final_url": self.final_url,
            "content_type": self.content_type,
            "elapsed_ms": self.elapsed_ms,
            "attempts": self.attempts,
            "error": self.error,
            "fetched_at": self.fetched_at,
            "doc": self.doc.as_dict() if self.doc else None,
        }
        if include_raw:
            d["raw"] = self.raw
        return d


class Fetcher:
    """Polite, retrying, size-capped HTTP fetcher with markdown extraction."""

    def __init__(
        self,
        *,
        concurrency: int | None = None,
        gate: HostGate | None = None,
        respect_robots: bool | None = None,
        proxy: str | None = None,
        keep_raw: bool = False,
    ) -> None:
        self.keep_raw = keep_raw
        self.respect_robots = settings.respect_robots if respect_robots is None else respect_robots
        self._sem = asyncio.Semaphore(concurrency or settings.fetch_concurrency)
        self._gate = gate or HostGate()
        self._robots = RobotsCache()
        #: The last ``check_urls`` call's counts: checked, retried, recovered, unchecked.
        self.url_check_counts: dict[str, int] = {}
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.fetch_timeout_s, connect=10.0),
            follow_redirects=True,
            proxy=proxy,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=40),
            headers={
                "User-Agent": settings.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                # Deliberately NOT setting Accept-Encoding. httpx advertises
                # exactly the codecs it can decode (brotli and zstd only when
                # those extras are installed). Hardcoding "gzip, deflate, br"
                # makes servers send brotli that httpx then cannot decompress,
                # and the body arrives as binary garbage that still parses as
                # "HTML" — a silent corruption, not an error.
            },
        )

    async def __aenter__(self) -> Fetcher:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(self, url: str, *, retries: bool = True) -> FetchResult:
        """``retries=False``: one attempt only, so a 401/403/429 or a failure is never asked
        again (public-only salary research: a blocked page is recorded, not retried)."""
        started = time.monotonic()
        max_attempts = settings.max_attempts if retries else 1
        result = FetchResult(url=url, ok=False)

        if self.respect_robots:
            allowed, delay = await self._robots.allowed(self._client, url)
            self._gate.set_crawl_delay(host_of(url), delay)
            if not allowed:
                result.error = "blocked by robots.txt"
                result.elapsed_ms = int((time.monotonic() - started) * 1000)
                return result

        async with self._sem:
            for attempt in range(1, max_attempts + 1):
                result.attempts = attempt
                try:
                    async with self._gate.slot(url):
                        body, resp = await self._stream(url)
                    result.status = resp.status_code
                    result.final_url = str(resp.url)
                    result.content_type = (resp.headers.get("content-type") or "").split(";")[0]

                    if resp.status_code in _RETRY_STATUS and attempt < max_attempts:
                        raise _Retryable(resp.status_code, resp.headers.get("retry-after"))
                    if resp.status_code >= 400:
                        result.error = f"HTTP {resp.status_code}"
                        break

                    ctype = result.content_type or ""
                    if ctype and not ctype.startswith(_TEXTUAL):
                        result.error = f"non-textual content-type {ctype}"
                        break

                    if self.keep_raw:
                        result.raw = body
                    if ctype.startswith(_HTML_TYPES):
                        result.doc = extract(body, result.final_url or url)
                    else:
                        result.doc = Extracted(
                            url=result.final_url or url,
                            markdown=body[:40_000],
                            text=body[:40_000],
                            word_count=len(body.split()),
                            strategy="raw",
                        )
                    result.ok = True
                    break

                except _Retryable as exc:
                    wait = exc.retry_after or min(2**attempt + random.random(), 30)
                    log.warning("[fetch] %s HTTP %s; retrying in %.1fs", url, exc.status, wait)
                    await asyncio.sleep(wait)
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    result.error = f"{type(exc).__name__}: {exc}"
                    if attempt < max_attempts:
                        await asyncio.sleep(min(2**attempt, 20))
                    else:
                        log.warning("[fetch] %s gave up: %s", url, result.error)
                except Exception as exc:  # noqa: BLE001
                    result.error = f"{type(exc).__name__}: {exc}"
                    break

        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        return result

    async def _stream(self, url: str) -> tuple[str, httpx.Response]:
        """GET with a hard byte cap enforced during the download."""
        async with self._client.stream("GET", url) as resp:
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > settings.max_response_bytes:
                    log.debug("[fetch] %s exceeded byte cap; truncating", url)
                    break
                chunks.append(chunk)
            raw = b"".join(chunks)
            encoding = resp.charset_encoding or "utf-8"
            try:
                text = raw.decode(encoding, errors="replace")
            except LookupError:
                text = raw.decode("utf-8", errors="replace")
            return text, resp

    async def fetch_many(
        self,
        urls: Iterable[str],
        *,
        deadline_s: float | None = None,
        on_result=None,
        retries: bool = True,
    ) -> list[FetchResult]:
        """Fetch a batch, returning whatever finished when the deadline hits.

        ``on_result`` is awaited per completion, which is how the crawler
        checkpoints incrementally instead of losing everything on a crash.
        ``retries=False`` makes one attempt per URL (see :meth:`fetch`).
        """
        todo = list(dict.fromkeys(urls))
        if not todo:
            return []
        tasks = {
            asyncio.create_task(self.fetch(u) if retries else self.fetch(u, retries=False)): u
            for u in todo
        }
        done_results: list[FetchResult] = []

        pending = set(tasks)
        try:
            while pending:
                timeout = None
                if deadline_s is not None:
                    timeout = max(0.0, deadline_s)
                done, pending = await asyncio.wait(
                    pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                if not done and timeout is not None:
                    log.warning(
                        "[fetch] deadline hit with %d URLs outstanding; returning %d completed",
                        len(pending),
                        len(done_results),
                    )
                    break
                for task in done:
                    try:
                        res = task.result()
                    except Exception as exc:  # noqa: BLE001
                        res = FetchResult(url=tasks[task], ok=False, error=str(exc))
                    done_results.append(res)
                    if on_result is not None:
                        await on_result(res)
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        for task in pending:
            done_results.append(
                FetchResult(url=tasks[task], ok=False, error="cancelled: run deadline")
            )
        # Tasks finish out of order. Returning completion order makes a caller
        # that zips results to requested URLs attach evidence to the wrong page.
        # Callbacks still fire immediately above; only the final batch is put
        # back into stable request order.
        by_url = {result.url: result for result in done_results}
        return [by_url[url] for url in todo if url in by_url]

    async def check_urls(self, urls: Sequence[str], *, public_only: bool = False) -> dict[str, str]:
        """Liveness pass over URLs an agent claimed exist.

        This is the single highest-value verification step in the whole system:
        the vendor swarm found that LLM-reported URLs are wrong often enough that
        an unvalidated list poisons the output. GET rather than HEAD, because
        WAFs commonly block HEAD. The GET is streamed and no body is read: the
        status is taken and the response closed, so a slow-drip body cannot hold
        the check open.

        Labels: ``ok``, ``redirect_ok``, ``blocked_<401|403|429>``, ``dead_<404|410>``, ``invalid``, and
        ``unchecked_<timeout|network|redirects|code>`` for an answer that says nothing about whether
        the page exists. An unchecked URL is checked once more after a backoff, without the Range header
        (``url_check_retries``, a boolean); the whole retry pass is capped at ``url_check_retry_cap_s`` and
        a URL still pending then stays ``unchecked_timeout``. The counts of this call, all in URLs, are left
        in ``url_check_counts`` (checked, retried, recovered, unchecked).

        ``public_only`` (salary research): a salary-host URL, or a redirector, is checked
        against robots.txt first (always, whatever ``respect_robots`` says) and is never
        retried. A redirector whose target is in its query is checked at that target; an
        opaque shortener is ``blocked_redirector`` without a request, and a robots refusal
        is ``blocked_robots``.
        """
        todo = list(dict.fromkeys(urls))
        statuses: dict[str, str] = {}
        target_of: dict[str, str] = {}
        no_retry: set[str] = set()
        if public_only:
            for url in todo:
                if browser_allowed(url):
                    continue
                no_retry.add(url)
                target = unwrap_redirect(url)
                if target is None:
                    statuses[url] = "blocked_redirector"
                    continue
                allowed, _delay = await self._robots.allowed(self._client, target, force=True)
                if not allowed:
                    statuses[url] = "blocked_robots"
                    continue
                target_of[url] = target

        async def one(url: str, ranged: bool = True) -> tuple[str, str]:
            headers = {"Range": "bytes=0-2048"} if ranged else None
            target = target_of.get(url, url)
            try:
                async with self._gate.slot(target):
                    async with self._client.stream("GET", target, timeout=12.0, headers=headers) as resp:
                        code = resp.status_code   # status only; the body is never read
                if code < 300:
                    return url, "ok"
                if code < 400:
                    return url, "redirect_ok"
                if code in _BLOCKED_STATUS:
                    # Auth walls, bot blocks and rate limits say nothing about whether the
                    # page exists (census.gov answers bots with 403): blocked, not dead.
                    return url, f"blocked_{code}"
                if code in _DEAD_STATUS:
                    return url, f"dead_{code}"
                return url, f"unchecked_{code}"
            except httpx.TimeoutException:
                return url, "unchecked_timeout"
            except (httpx.InvalidURL, httpx.UnsupportedProtocol):
                return url, "invalid"
            except httpx.TransportError:
                return url, "unchecked_network"
            except httpx.TooManyRedirects:
                return url, "unchecked_redirects"
            # No DecodingError branch: the body is never read, so it cannot be decoded (or fail to be).
            except Exception:  # noqa: BLE001
                return url, "invalid"

        statuses.update(await asyncio.gather(*(one(u) for u in todo if u not in statuses)))
        again = [u for u in todo if statuses[u].startswith("unchecked") and u not in no_retry]
        if again and bool(getattr(settings, "url_check_retries", True)):
            base = float(getattr(settings, "url_check_backoff_s", 2.0))
            await _backoff(base + random.random() * base)
            tasks = {asyncio.create_task(one(u, ranged=False)): u for u in again}
            cap = float(getattr(settings, "url_check_retry_cap_s", 60.0))
            done, pending = await asyncio.wait(tasks, timeout=cap)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
                log.warning("[check] retry pass hit its %.0fs cap; %d URLs stay unchecked_timeout",
                            cap, len(pending))
            for task in pending:
                statuses[tasks[task]] = "unchecked_timeout"
            statuses.update(task.result() for task in done)
        else:
            again = []
        recovered = sum(1 for u in again if not statuses[u].startswith("unchecked"))
        self.url_check_counts = {
            "checked": len(todo),
            "retried": len(again),
            "recovered": recovered,
            "unchecked": sum(1 for s in statuses.values() if s.startswith("unchecked")),
        }
        if again:
            log.info(
                "[check] %d of %d URLs unchecked (timeout, network or 5xx); retried, %d recovered",
                len(again), len(todo), recovered,
            )
        return statuses


class _Retryable(Exception):
    def __init__(self, status: int, retry_after: str | None) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        try:
            self.retry_after = float(retry_after) if retry_after else None
        except ValueError:
            self.retry_after = None
