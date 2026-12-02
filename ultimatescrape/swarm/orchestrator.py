"""The swarm runner.

Pipeline, in order:

  1. pre-flight   credit check, backend health, work-matrix expansion, resume scan
  2. research     targets × dimensions fanned out under a semaphore, each result
                  checkpointed to disk the instant it lands
  3. merge        dedupe with corroboration counting and field back-fill
  4. validate     liveness-check every URL the agents claimed (deterministic)
  5. verify       N adversarial verifiers per finding, each with a distinct lens
  6. synthesize   one judgement pass over the verified set
  7. report       markdown + machine-readable JSON

Steps 4 and 5 are the difference between a swarm and a plausible-text generator.
Step 4 in particular is free, deterministic, and catches the failure mode that
does the most damage: confidently cited URLs that do not exist.

Every stage is skippable and every stage checkpoints, so a run can be killed and
resumed at any point with ``resume=True``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..config import settings
from ..fetch.http import Fetcher
from ..fetch.politeness import unwrap_redirect
from ..llm.budget import BudgetExceeded, Ledger
from ..llm.client import KimiClient, LLMError
from ..llm.json_util import JsonRecoveryError, coerce_dict
from ..store.run import RunStore, utcnow
from . import check, prompts
from .merge import dedupe_key, merge_findings
from .spec import Dimension, SwarmSpec, Target

log = logging.getLogger("uscrape.swarm")

ProgressFn = Callable[[str, dict], None]


#: The liveness labels that say a page is gone. Nothing else refutes a finding without a vote.
_DEAD_LABELS = frozenset({"dead_404", "dead_410", "invalid"})


def _is_dead(status: object) -> bool:
    """A URL that does not resolve: 404, 410 or an invalid URL. A timeout, a network error or a 5xx is
    ``unchecked`` (see ``_is_unchecked``), and blocked_401/403/429 is not dead either: the page may exist."""
    return str(status or "") in _DEAD_LABELS


#: Statuses that mean "this client may not read the page" (public-only runs count them as blocked).
_BLOCKED_HTTP = frozenset({401, 403, 429})
#: Phrases of bot-check and access-block interstitials, matched in the page head only, so an article
#: that merely discusses captchas further down is not mistaken for one.
_CAPTCHA_MARKERS = (
    "verify you are a human", "verify you are human", "are you a robot", "are you human",
    "complete the security check", "please complete the captcha", "captcha",
    "please enable js and disable any ad blocker", "attention required! | cloudflare",
    "access to this page has been denied", "access denied", "just a moment...",
    "unusual traffic from your computer",
)


def _blocked_page(res) -> bool:
    """A 401/403/429 answer, or a page whose head reads like a captcha or access block."""
    if getattr(res, "status", None) in _BLOCKED_HTTP:
        return True
    doc = getattr(res, "doc", None)
    if doc is None:
        return False
    head = " ".join(
        str(part or "") for part in (getattr(doc, "title", ""), (doc.text or doc.markdown or "")[:600])
    ).lower()
    return any(marker in head for marker in _CAPTCHA_MARKERS)


def _is_unchecked(status: object) -> bool:
    """A liveness answer that says nothing about the page: ``unchecked_*`` and, read from an older run store,
    ``dead_timeout``, ``dead_connect`` or any ``dead_<code>`` other than 404/410. Verified through search."""
    text = str(status or "")
    return text.startswith("unchecked") or (text.startswith("dead") and text not in _DEAD_LABELS)


def _norm_url(url: object) -> str:
    text = str(url or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        return ""
    return text.split("#", 1)[0].rstrip("/").lower()


def _citation_urls(citations: object) -> list[str] | None:
    """URLs of OpenRouter ``url_citation`` annotations (or plain citation URLs); None when the response
    carried no citation data at all (the provider does not report them)."""
    if not citations:
        return None
    out = []
    for c in citations if isinstance(citations, list) else []:
        if isinstance(c, str):
            out.append(_norm_url(c))
        elif isinstance(c, dict):
            inner = c.get("url_citation") if isinstance(c.get("url_citation"), dict) else c
            out.append(_norm_url(inner.get("url")))
    return [u for u in out if u] or None


#: Path endings whose page is chosen by the query (``/search?q=``, ``/view?id=``, ``/?p=``): the query stays.
_GENERIC_PAGES = frozenset({
    "", "search", "view", "index", "index.php", "index.html", "index.htm", "index.asp", "index.aspx",
    "default.aspx", "default.asp", "page", "item", "show", "detail", "details", "article", "results", "query",
    "find", "lookup", "display", "viewer", "doc", "document", "download", "file", "get", "content", "node",
})


def _page_key(url: object) -> str:
    """A URL with its scheme, a leading ``www.``, fragment and trailing slash removed, and its query too unless the
    path is generic (``_GENERIC_PAGES``: the query picks the page). Two URLs with the same page key are the same
    page for the purpose of "another page said it"."""
    text = _norm_url(url)
    if not text:
        return ""
    rest = text.split("://", 1)[1]
    path, _, query = rest.partition("?")
    path = path.rstrip("/")
    host, _, tail = path.partition("/")
    last = tail.rsplit("/", 1)[-1] if tail else ""
    host = host[4:] if host.startswith("www.") else host
    key = f"{host}/{tail}" if tail else host
    return f"{key}?{query}" if query and last in _GENERIC_PAGES else key


def _source_url(vote: dict | None, finding_url: str | None, unreachable: bool) -> str | None:
    """The URL a search-grounded supporting vote quoted, or None when it names none it can stand on. Fails closed.

    A vote must name an http(s) ``source_url``. When the search returned parseable citations, the URL must be
    one of them. For a finding whose own URL was unreachable at the liveness check (unchecked or dead), a vote
    can stand only on a URL the search itself cited: with no citation data (or annotations that do not parse),
    it cannot support at all; with citations, a variant of a URL (scheme, ``www.``, query or trailing slash) is
    that URL, so a variant of the original is accepted only when the search cited the original. An invented URL is never "confirmed" by a model naming another invented URL."""
    if not vote:
        return None
    raw = str(vote.get("source_url") or vote.get("url") or "").strip()
    url = _norm_url(raw)
    if not url:
        return None
    cited = vote.get("_cited")
    if cited is None:
        return None if unreachable else raw
    # Membership by page key, so a cited page's scheme/www/query variant is the same page. When the search cited
    # the very page the liveness check could not reach, the page exists and the quote is from it: accepted.
    return raw if _page_key(url) in {_page_key(c) for c in cited} else None


@dataclass
class SwarmResult:
    run_id: str
    spec: dict
    findings: list[dict] = field(default_factory=list)
    units: list[dict] = field(default_factory=list)
    synthesis: str = ""
    ledger: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    errors: list[dict] = field(default_factory=list)
    #: url -> page text fetched for page-mode verification (None: unreadable). Lets a
    #: caller reuse it instead of fetching the same source again.
    pages: dict[str, str | None] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "spec": self.spec,
            "stats": self.stats,
            "ledger": self.ledger,
            "synthesis": self.synthesis,
            "findings": self.findings,
            "errors": self.errors,
        }


class Swarm:
    def __init__(
        self,
        *,
        store: RunStore | None = None,
        ledger: Ledger | None = None,
        llm: KimiClient | None = None,
        fetcher: Fetcher | None = None,
        progress: ProgressFn | None = None,
    ) -> None:
        self.ledger = ledger or Ledger()
        self.store = store
        self._llm = llm
        self._owns_llm = llm is None
        self._fetcher = fetcher
        self._owns_fetcher = fetcher is None
        self.progress = progress or (lambda event, data: None)
        self._pages: dict[str, str | None] = {}
        self._page_stats: dict[str, int] = {}
        #: Set from ``spec.public_only`` at the start of each run.
        self._public_only = False
        self._url_counts: dict[str, int] = {}
        self._verifier_failures = 0

    async def __aenter__(self) -> Swarm:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_llm and self._llm is not None:
            await self._llm.aclose()
            self._llm = None
        if self._owns_fetcher and self._fetcher is not None:
            await self._fetcher.aclose()
            self._fetcher = None

    @property
    def llm(self) -> KimiClient:
        if self._llm is None:
            self._llm = KimiClient(self.ledger)
        return self._llm

    @property
    def fetcher(self) -> Fetcher:
        if self._fetcher is None:
            self._fetcher = Fetcher()
        return self._fetcher

    # ── main entry point ──────────────────────────────────────────────────────

    async def run(
        self,
        spec: SwarmSpec,
        *,
        resume: bool = False,
        validate_urls: bool = True,
        synthesize: bool = True,
        deadline_s: float | None = None,
    ) -> SwarmResult:
        started = time.monotonic()
        deadline = deadline_s or settings.run_deadline_s

        store = self.store or RunStore.create(spec.topic)
        self.store = store
        self._public_only = spec.public_only
        store.write_manifest(
            topic=spec.topic, spec=spec.as_dict(), status="running", started_at=utcnow()
        )

        try:
            credits = await self.llm.check_credits(strict_auth=True)
        except LLMError as exc:
            store.write_manifest(status="failed", finished_at=utcnow(), errors=[{"stage": "preflight", "error": str(exc)}])
            raise
        if credits:
            log.info("OpenRouter balance: $%.2f remaining", credits["remaining"])

        units = spec.work_units()
        keys = [spec.unit_key(t, d) for t, d in units]
        todo = [
            (t, d)
            for (t, d), key in zip(units, keys)
            if not (resume and store.has_unit(key))
        ]
        skipped = len(units) - len(todo)
        log.info(
            "swarm '%s': %d targets × %d dimensions = %d units (%d already done, %d to run)",
            spec.topic,
            len(spec.targets),
            len(spec.dimensions),
            len(units),
            skipped,
            len(todo),
        )
        self.progress(
            "plan",
            {"units": len(units), "todo": len(todo), "resumed": skipped, "run_id": store.run_id},
        )

        errors: list[dict] = []
        aborted = False
        if todo:
            aborted = await self._research(spec, todo, store, errors, deadline)

        raw_units = store.load_units()
        findings = self._collect(spec, raw_units)
        log.info("collected %d raw findings from %d units", len(findings), len(raw_units))

        merged = merge_findings(findings, dedupe_fields=spec.dedupe_fields)
        log.info("merged to %d unique findings", len(merged))
        self.progress("merged", {"raw": len(findings), "unique": len(merged)})

        if validate_urls and merged:
            await self._validate_urls(spec, merged)

        if spec.verifier_votes > 0 and merged and not aborted:
            try:
                await self._verify(spec, merged)
            except BudgetExceeded as exc:
                log.error("verification stopped: %s", exc)
                errors.append({"stage": "verify", "error": str(exc)})

        round2_units = 0
        if (
            spec.research_rounds > 1
            and spec.stop_after_supported > 0
            and spec.verifier_votes > 0
            and not aborted
            and not any(e.get("stage") == "verify" for e in errors)
        ):
            remaining = deadline - (time.monotonic() - started)
            round2_units, aborted = await self._next_round(
                spec, units, merged, store, errors, remaining, validate_urls
            )

        synthesis = ""
        if synthesize and merged and not aborted:
            try:
                synthesis = await self._synthesize(spec, merged)
            except (LLMError, BudgetExceeded, JsonRecoveryError) as exc:
                log.error("synthesis failed: %s", exc)
                errors.append({"stage": "synthesis", "error": str(exc)})

        stats = {
            "targets": len(spec.targets),
            "dimensions": len(spec.dimensions),
            "units_total": len(units),
            "units_completed": sum(1 for u in raw_units if not u.get("error")),
            "units_failed": sum(1 for u in raw_units if u.get("error")),
            "units_resumed": skipped,
            "findings_raw": len(findings),
            "findings_unique": len(merged),
            "findings_verified": sum(1 for f in merged if f.get("_verdict") == "supported"),
            "findings_refuted": sum(1 for f in merged if f.get("_verdict") == "refuted"),
            "urls_dead": sum(1 for f in merged if _is_dead(f.get("_url_status"))),
            "urls_blocked": sum(
                1 for f in merged if str(f.get("_url_status", "")).startswith("blocked")
            ),
            # timeout / network / 5xx after one retry: verified through search, never refuted for it.
            # Units: urls_dead, urls_blocked, urls_unchecked and unchecked_* count FINDINGS (by the status
            # of their primary URL); urls_retried and urls_recovered_on_retry count distinct URLs.
            "urls_unchecked": sum(1 for f in merged if _is_unchecked(f.get("_url_status"))),
            "urls_retried": self._url_counts.get("retried", 0),
            "urls_recovered_on_retry": self._url_counts.get("recovered", 0),
            "unchecked_search_verified": sum(
                1
                for f in merged
                if _is_unchecked(f.get("_url_status")) and f.get("_verify_mode") == "search"
            ),
            "unchecked_supported": sum(
                1
                for f in merged
                if _is_unchecked(f.get("_url_status")) and f.get("_verdict") == "supported"
            ),
            "findings_over_cap": sum(1 for f in merged if f.get("_over_cap")),
            "verify_calls": sum(int(f.get("_verify_calls") or 0) for f in merged),
            "verify_escalated": sum(1 for f in merged if f.get("_escalated")),
            "verify_skipped_dead": sum(
                1 for f in merged if f.get("_verify_mode") == "skipped_dead_url"
            ),
            "pages_fetched": self._page_stats.get("fetched", 0),
            "pages_readable": self._page_stats.get("readable", 0),
            "pages_blocked": self._page_stats.get("blocked", 0),
            "round2_units": round2_units,
            "elapsed_s": round(time.monotonic() - started, 1),
            "aborted": aborted,
        }

        result = SwarmResult(
            run_id=store.run_id,
            spec=spec.as_dict(),
            findings=merged,
            units=raw_units,
            synthesis=synthesis,
            ledger=self.ledger.summary(),
            stats=stats,
            errors=errors,
            pages=dict(self._pages),
        )
        store.write_manifest(
            status="aborted" if aborted else "complete",
            finished_at=utcnow(),
            stats=stats,
            # A summary on disk; the per-call log stays with the caller (SwarmResult.ledger).
            ledger=self.ledger.summary(include_calls=False),
            errors=errors,
        )
        store._atomic_write(store.root / "findings.json", {"findings": merged})
        self.progress("done", stats)
        return result

    # ── stage 2: research fan-out ─────────────────────────────────────────────

    async def _research(
        self,
        spec: SwarmSpec,
        todo: Sequence[tuple[Target, Dimension]],
        store: RunStore,
        errors: list[dict],
        deadline_s: float,
        *,
        round_no: int = 1,
        suffix: dict[str, str] | None = None,
    ) -> bool:
        """Returns True if the run was cut short by budget or deadline.

        Round 2+ units are stored under ``<target>::<dimension>::r<n>`` and keep the
        cell's target/dimension in ``_meta``, so their findings count for that cell.
        """
        sem = asyncio.Semaphore(settings.llm_concurrency)
        completed = 0
        aborted = False
        total = len(todo)

        async def one(target: Target, dimension: Dimension) -> None:
            nonlocal completed
            key = self._round_key(spec, target, dimension, round_no)
            async with sem:
                payload: dict[str, Any]
                try:
                    # The suffix is appended after render: it carries URLs, which
                    # must never pass through str.format.
                    prompt = (
                        dimension.render(target, spec.topic)
                        + (suffix or {}).get(key, "")
                        + prompts.JSON_CONTRACT_FOOTER.format(contract=spec.output_contract)
                    )
                    data, comp = await self.llm.complete_json(
                        prompt,
                        system=spec.system_prompt,
                        grounded=dimension.grounded,
                        max_tokens=dimension.max_tokens,
                        temperature=dimension.temperature,
                        label=key,
                        # batch-2 controls, opt-in: reasoning and the truncation re-ask
                        **(
                            {"reasoning": spec.unit_reasoning, "truncation_retries": 1}
                            if spec.unit_reasoning
                            else {}
                        ),
                    )
                    payload = coerce_dict(data, context=key)
                    payload["_meta"] = {
                        "target": target.key,
                        "target_label": target.label,
                        "dimension": dimension.key,
                        "model": comp.model,
                        "usage": comp.usage,
                        "cost_usd": round(comp.cost_usd, 6),
                        "attempts": comp.attempts,
                        "reasoning_fallback": comp.used_reasoning_fallback,
                        "round": round_no,
                        "retrieved": utcnow()[:10],
                    }
                except BudgetExceeded:
                    raise
                except Exception as exc:  # noqa: BLE001
                    payload = {
                        "error": f"{type(exc).__name__}: {exc}",
                        "_meta": {
                            "target": target.key,
                            "dimension": dimension.key,
                            "round": round_no,
                        },
                    }
                    errors.append({"unit": key, "error": str(exc)})
                    log.warning("[%s] failed: %s", key, exc)

                store.save_unit(key, payload)
                completed += 1
                self.progress(
                    "unit",
                    {
                        "key": key,
                        "done": completed,
                        "total": total,
                        "ok": "error" not in payload,
                        "cost_usd": round(self.ledger.cost_usd, 4),
                    },
                )

        tasks = [asyncio.create_task(one(t, d)) for t, d in todo]
        try:
            done, pending = await asyncio.wait(tasks, timeout=deadline_s)
            if pending:
                aborted = True
                log.error(
                    "run deadline (%ss) hit with %d units outstanding; keeping %d completed",
                    deadline_s,
                    len(pending),
                    completed,
                )
                errors.append({"stage": "research", "error": f"deadline: {len(pending)} units unrun"})
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if isinstance(exc, BudgetExceeded):
                    aborted = True
                    log.error("budget ceiling reached: %s", exc)
                    errors.append({"stage": "research", "error": str(exc)})
        except BudgetExceeded as exc:
            aborted = True
            errors.append({"stage": "research", "error": str(exc)})
            log.error("budget ceiling reached: %s", exc)
        return aborted

    # ── stage 3: collect ──────────────────────────────────────────────────────

    @staticmethod
    def _collect(spec: SwarmSpec, units: list[dict]) -> list[dict]:
        out: list[dict] = []
        for unit in units:
            if unit.get("error"):
                continue
            meta = unit.get("_meta") or {}
            agent = f"{meta.get('target', '?')}::{meta.get('dimension', '?')}"
            items = unit.get(spec.findings_key)
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                # The agent answered but used a different key. Salvage the first
                # list of objects rather than discarding a paid-for call.
                items = next(
                    (
                        v
                        for k, v in unit.items()
                        if not k.startswith("_")
                        and isinstance(v, list)
                        and v
                        and isinstance(v[0], dict)
                    ),
                    [],
                )
            cap = spec.max_findings_per_unit
            kept = 0
            for item in items:
                if isinstance(item, dict):
                    record = {
                        **item,
                        # Public-only research: the date the agent read the page, stamped by
                        # the run (never the model's word); a resumed unit keeps its own date.
                        **(
                            {"retrieved": meta.get("retrieved") or utcnow()[:10]}
                            if spec.public_only
                            else {}
                        ),
                        "_agent": agent,
                        "_target": meta.get("target"),
                        "_dimension": meta.get("dimension"),
                    }
                    # Past the asked-for cap: flagged and still verified. Agent order
                    # is not reliably strongest-first (backtest batch 1 had all three
                    # supported en_US rates findings at positions 9-13 of 14).
                    if cap and kept >= cap:
                        record["_over_cap"] = True
                    kept += 1
                    out.append(record)
        return out

    # ── stage 4: deterministic URL validation ─────────────────────────────────

    async def _validate_urls(self, spec: SwarmSpec, findings: list[dict]) -> None:
        urls: set[str] = set()
        for finding in findings:
            for field_name in spec.url_fields:
                value = finding.get(field_name)
                if isinstance(value, str) and value.startswith("http"):
                    urls.add(value)
                elif isinstance(value, list):
                    urls.update(v for v in value if isinstance(v, str) and v.startswith("http"))
        if not urls:
            return

        log.info("validating %d claimed URLs", len(urls))
        if self._public_only:
            statuses = await self.fetcher.check_urls(sorted(urls), public_only=True)
        else:
            statuses = await self.fetcher.check_urls(sorted(urls))
        dead = sum(1 for s in statuses.values() if _is_dead(s))
        for name, n in (getattr(self.fetcher, "url_check_counts", None) or {}).items():
            if name in ("retried", "recovered"):
                self._url_counts[name] = self._url_counts.get(name, 0) + int(n or 0)

        for finding in findings:
            per_field = {}
            for field_name in spec.url_fields:
                value = finding.get(field_name)
                if isinstance(value, str) and value in statuses:
                    per_field[field_name] = statuses[value]
            if per_field:
                finding["_url_checks"] = per_field
                primary = next(
                    (per_field[f] for f in spec.url_fields if f in per_field), None
                )
                finding["_url_status"] = primary

        unchecked = sum(1 for s in statuses.values() if _is_unchecked(s))
        log.info(
            "URL validation: %d of %d dead, %d unchecked (search verifies them)",
            dead, len(urls), unchecked,
        )
        self.progress("urls", {"checked": len(urls), "dead": dead, "unchecked": unchecked})

    # ── stage 5: adversarial verification ─────────────────────────────────────

    @staticmethod
    def _primary_url(spec: SwarmSpec, finding: dict) -> str | None:
        for name in spec.url_fields:
            value = finding.get(name)
            if isinstance(value, str) and value.startswith("http"):
                return value
        return None

    def _skip_dead(self, spec: SwarmSpec, findings: list[dict]) -> list[dict]:
        """Refute dead-URL findings without a verifier call; return the rest.

        A dead primary URL refutes a finding whatever the votes say, so voting on it
        only spends money (backtest batch 1: 13 + 7 findings, ~$0.55-1.13 per locale).
        """
        if not spec.skip_dead_urls:
            return list(findings)
        todo = []
        for finding in findings:
            status = str(finding.get("_url_status", ""))
            if _is_dead(status):
                finding["_verdict"] = "refuted"
                finding["_verify_calls"] = 0
                finding["_verify_mode"] = "skipped_dead_url"
                finding.setdefault("_problems", []).insert(
                    0, f"primary URL unreachable ({status}); not sent to verifiers"
                )
            else:
                todo.append(finding)
        return todo

    async def _verify(self, spec: SwarmSpec, findings: list[dict]) -> None:
        todo = self._skip_dead(spec, findings)
        self._verifier_failures = 0
        if spec.verify_mode == "page":
            await self._verify_checked(spec, todo)
        else:
            await self._verify_legacy(spec, todo)
        if self._verifier_failures:
            log.warning(
                "verification: %d verifier calls failed (no verdict); see warnings above",
                self._verifier_failures,
            )
        supported = sum(1 for f in findings if f.get("_verdict") == "supported")
        log.info("verification: %d supported, %d refuted", supported, len(findings) - supported)
        self.progress(
            "verified",
            {"supported": supported, "total": len(findings), "failed": self._verifier_failures},
        )

    def _vote_kwargs(self, spec: SwarmSpec, grounded: bool) -> dict:
        """How a verify call is made. ``spec.verifier_models`` opts in to the check chain
        (reasoning off, a sized budget, 4 search results, no empty-content retry);
        without it the legacy chain applies: the client's models, 2000 tokens, the
        default WEB_SEARCH_MAX_RESULTS."""
        if not spec.verifier_models:
            return {"max_tokens": 2000}
        return {
            "models": list(spec.verifier_models),
            "reasoning": settings.check_reasoning(),
            "max_tokens": settings.check_max_tokens,
            "empty_retry": False,
            "search_max_results": settings.verify_search_max_results if grounded else None,
            # One search per vote: max_results alone is per search, and the model
            # otherwise searches several times per call, each one billed.
            "search_max_uses": settings.verify_search_max_uses if grounded else None,
            "search_max_total_results": (
                settings.verify_search_max_total_results if grounded else None
            ),
            "truncation_retries": 1,
        }

    async def _cast(self, sem: asyncio.Semaphore, prompt: str, spec: SwarmSpec, grounded: bool):
        async with sem:
            try:
                data, completion = await self.llm.complete_json(
                    prompt,
                    system=prompts.VERIFIER_SYSTEM,
                    grounded=grounded,
                    temperature=0.0,
                    label="verify",
                    **self._vote_kwargs(spec, grounded),
                )
                vote = coerce_dict(data, context="verdict")
                if grounded and isinstance(vote, dict):
                    # The pages the search actually returned: a quoted source_url must be one of them.
                    vote["_cited"] = _citation_urls(getattr(completion, "citations", None))
                return vote
            except BudgetExceeded:
                raise
            except Exception as exc:  # noqa: BLE001
                self._verifier_failures += 1
                log.warning("verifier call failed: %s: %s", type(exc).__name__, str(exc)[:200])
                return None

    async def _verify_legacy(self, spec: SwarmSpec, findings: list[dict]) -> None:
        sem = asyncio.Semaphore(settings.llm_concurrency)
        lenses = spec.verifier_lenses[: spec.verifier_votes] or spec.verifier_lenses[:1]
        need = max(1, (len(lenses) // 2) + 1)
        log.info("verifying %d findings with %d lenses each", len(findings), len(lenses))

        async def judge(finding: dict) -> None:
            verdicts = await asyncio.gather(
                *(
                    self._cast(sem, prompts.verifier_prompt(finding, lens, spec.topic), spec, True)
                    for lens in lenses
                )
            )
            finding["_verify_calls"] = len(lenses)
            finding["_verify_mode"] = "search"
            live = [v for v in verdicts if v]
            if not live:
                finding["_verdict"] = "unverified"
                return
            supporting = sum(1 for v in live if v.get("supported"))
            finding["_verdict"] = "supported" if supporting >= need else "refuted"
            finding["_verdict_votes"] = f"{supporting}/{len(live)}"
            problems = [p for v in live for p in (v.get("problems") or [])]
            if problems:
                finding["_problems"] = problems[:6]
            url = self._primary_url(spec, finding)
            sourced = [
                src
                for v in live
                if v.get("supported")
                and str(v.get("quote") or "").strip()
                and (src := _source_url(
                    v, url, _is_unchecked(finding.get("_url_status")) or _is_dead(finding.get("_url_status"))
                ))
            ]
            if sourced:
                finding["_verified_url"] = sourced[0]
            if _is_unchecked(finding.get("_url_status")) and finding["_verdict"] == "supported" and not sourced:
                # No quote is needed in legacy mode, but an unreachable URL needs one vote that quotes a
                # page and names it; otherwise the finding stays unchecked.
                finding["_verdict"] = "unverified"
                finding.setdefault("_problems", []).insert(
                    0, f"primary URL unchecked ({finding['_url_status']}); no vote quoted and named a source"
                )
            # A URL that does not resolve overrides any amount of model agreement.
            if _is_dead(finding.get("_url_status")):
                finding["_verdict"] = "refuted"
                finding.setdefault("_problems", []).insert(
                    0, f"primary URL unreachable ({finding['_url_status']})"
                )

        await asyncio.gather(*(judge(f) for f in findings))

    async def _fetch_pages(self, urls: list[str]) -> None:
        """Fetch each URL once per run; later rounds reuse what is already held."""
        todo = [u for u in dict.fromkeys(urls) if u not in self._pages]
        if not todo:
            return
        # Public-only: a redirector is fetched at the target its query names (so robots is
        # checked on the real host); an opaque shortener is blocked without a request.
        target_of: dict[str, str] = {}
        if self._public_only:
            for url in todo:
                target = unwrap_redirect(url)
                if target is None:
                    self._pages[url] = None
                    self._page_stats["blocked"] = self._page_stats.get("blocked", 0) + 1
                elif target != url:
                    target_of[url] = target
            todo = [u for u in todo if u not in self._pages]
            if not todo:
                return
        source_of = {t: u for u, t in target_of.items()}
        try:
            if self._public_only:
                # HTTP only (robots respected, never a browser), one attempt per URL.
                results = await self.fetcher.fetch_many(
                    [target_of.get(u, u) for u in todo], retries=False
                )
            else:
                results = await self.fetcher.fetch_many(todo)
        except BudgetExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 - an unreadable page is a search-grounded check, not a failure
            log.warning("page fetch for verification failed (%s); search grounding for all", exc)
            results = []
        for res in results:
            text = None
            if res.ok and res.doc is not None:
                body = res.doc.text or res.doc.markdown or ""
                if len(body.split()) >= settings.verify_page_min_words:
                    text = body
            if self._public_only and _blocked_page(res):
                # Recorded once as not reachable; its URL is in self._pages, so no later
                # round asks again, and a captcha page is never read as evidence.
                text = None
                self._page_stats["blocked"] = self._page_stats.get("blocked", 0) + 1
            self._pages[source_of.get(res.url, res.url)] = text
        for url in todo:
            self._pages.setdefault(url, None)
        self._page_stats["fetched"] = self._page_stats.get("fetched", 0) + len(todo)
        self._page_stats["readable"] = sum(1 for v in self._pages.values() if v is not None)

    # ── page-mode verification: one finding ───────────────────────────────────

    @staticmethod
    def _support(
        v: dict | None,
        page: str | None,
        mode: str,
        url: str | None = None,
        unreachable: bool = False,
    ) -> tuple[bool, bool]:
        """(counts as support, quote found on the fetched page). A supporting vote must
        quote; in page mode the quote must be on the page; in search mode the vote must
        name the URL it quoted (``_source_url``)."""
        if not v or not v.get("supported"):
            return False, False
        quote = str(v.get("quote") or "").strip()
        if not quote:
            return False, False
        on_page = page is not None and check.quote_in_page(quote, page)
        if mode == "page":
            return on_page, on_page
        return _source_url(v, url, unreachable) is not None, on_page

    @classmethod
    def _contested(cls, v: dict | None, page: str | None, mode: str) -> bool:
        """A first vote that needs more votes: failed, low-confidence, support without a
        checkable quote or with corrections, or a refute that is not certain. (A refute of
        a page the verifier saw only part of goes to search in _decide.)"""
        if v is None:
            return True
        confidence = str(v.get("confidence") or "").lower()
        if confidence == "low":
            return True
        if v.get("supported"):
            return not cls._support(v, page, mode)[0] or bool(v.get("corrected"))
        return confidence != "high"

    async def _vote(self, sem, spec: SwarmSpec, finding: dict, i: int, url, page, grounded: bool):
        lenses = list(spec.verifier_lenses) or ["factual accuracy"]
        shown = None
        if page is not None:
            claim_text = " ".join(str(v) for v in prompts.compact_claim(finding).values())
            shown = check.excerpt(page, claim_text, limit=settings.verify_page_excerpt_chars)
        text = prompts.check_prompt(
            finding,
            lenses[i % len(lenses)],
            locale=str(finding.get("_target") or finding.get("locale") or ""),
            profile=spec.verifier_context or "",
            page=shown,
            url=url,
        )
        return await self._cast(sem, text, spec, grounded)

    async def _decide(self, sem, spec: SwarmSpec, finding: dict) -> dict:
        """Page-mode verdict for one finding (see ``_verify_checked``)."""
        base = max(1, spec.verifier_votes)
        full = max(base, spec.verifier_escalate_votes or base)
        url = self._primary_url(spec, finding)
        page = self._pages.get(url) if url else None
        truncated = page is not None and len(page) > settings.verify_page_excerpt_chars
        calls = 0
        escalated = False

        async def votes_of(rng, grounded):
            return list(
                await asyncio.gather(
                    *(self._vote(sem, spec, finding, i, url, page, grounded) for i in rng)
                )
            )

        if check.is_numeric(finding, spec.numeric_fields):
            mode = "search"
            votes = await votes_of(range(full), True)
            calls += full
        else:
            mode = "page" if page is not None else "search"
            grounded = mode == "search"
            votes = await votes_of(range(1), grounded)
            calls += 1
            first = votes[0]
            if mode == "page" and truncated and first is not None and not first.get("supported"):
                # The verifier saw an excerpt of a longer page: a refute may only mean the
                # supporting passage was not shown. Search decides.
                mode, escalated = "search", True
                votes = await votes_of(range(full), True)
                calls += full
            elif full > 1 and self._contested(first, page, mode):
                escalated = True
                votes += await votes_of(range(1, full), grounded)
                calls += full - 1
            if mode == "page":
                need = len(votes) // 2 + 1
                raw = sum(1 for v in votes if v and v.get("supported"))
                quoted = sum(self._support(v, page, mode)[0] for v in votes)
                # Search decides when the votes agree but cannot show it on the page, and
                # when the page refutes but the verifier saw only an excerpt of it.
                if (raw >= need and quoted < need) or (quoted < need and truncated):
                    mode, escalated = "search", True
                    votes = await votes_of(range(full), True)
                    calls += full
        out: dict[str, Any] = {"_verify_mode": mode, "_verify_calls": calls, "_escalated": escalated}
        live = [v for v in votes if v]
        if not live:
            out["_verdict"] = "unverified"
            return out
        need = len(votes) // 2 + 1
        unreachable = _is_unchecked(finding.get("_url_status")) or _is_dead(finding.get("_url_status"))
        judged = [(v, *self._support(v, page, mode, url, unreachable)) for v in live]
        supporting = sum(1 for _, ok, _ in judged if ok)
        out["_verdict"] = "supported" if supporting >= need else "refuted"
        out["_verdict_votes"] = f"{supporting}/{len(live)}"
        if mode == "search" and supporting < need:
            quoted = sum(1 for v in live if v.get("supported") and str(v.get("quote") or "").strip())
            if quoted >= need:
                # The votes agree and quote, but name no source we can cite: not supported, not refuted.
                out["_verdict"] = "unverified"
                out.setdefault("_problems", []).append(
                    "search support named no source URL it quoted; left unchecked"
                )
        quotes = [(str(v.get("quote")).strip(), on, v) for v, ok, on in judged if ok]
        if quotes:
            best = next((q for q in quotes if q[1]), quotes[0])
            out["_quote"], out["_quote_checked"] = best[0], best[1]
            out["_verified_url"] = url if mode == "page" else _source_url(best[2], url, unreachable)
        else:
            out["_quote_checked"] = False
        problems = [p for v in live for p in (v.get("problems") or [])]
        if problems:
            out["_problems"] = (out.get("_problems") or []) + problems[:6]
        return out

    async def _verify_checked(self, spec: SwarmSpec, findings: list[dict]) -> None:
        """Page-grounded verification with vote escalation (``verify_mode="page"``).

        * numeric finding: ``full`` search-grounded votes (the maths reads it);
        * readable page: one ungrounded vote against the page text, escalated to
          ``full`` page votes when it is low-confidence or contested; search-grounded
          votes decide instead when the votes agree but none can quote the page, or
          when the page is longer than the excerpt shown and the page votes refute;
        * unreadable page: the same, search-grounded.

        Identical claims on the same URL are checked once.
        """
        sem = asyncio.Semaphore(settings.llm_concurrency)
        urls = [u for f in findings if (u := self._primary_url(spec, f))]
        # A blocked URL (401/403/429 at the liveness check) cannot be fetched either, and an
        # unchecked one (timeout, network error or 5xx, twice) is not fetched a third time:
        # it is unreadable, so its claim is verified through search, never refuted for it.
        for f in findings:
            status = str(f.get("_url_status", ""))
            unreadable = status.startswith("blocked") or _is_unchecked(status)
            if unreadable and (u := self._primary_url(spec, f)):
                self._pages.setdefault(u, None)
        await self._fetch_pages(urls)
        log.info(
            "verifying %d findings (page mode, %d pages, %d readable)",
            len(findings),
            len(set(urls)),
            sum(1 for u in set(urls) if self._pages.get(u)),
        )
        memo: dict[str, asyncio.Future] = {}
        first_of: dict[str, dict] = {}

        def key_of(finding: dict) -> str:
            numbers = {k: finding.get(k) for k in spec.numeric_fields}
            return check.claim_key(finding, self._primary_url(spec, finding)) + repr(
                sorted(numbers.items())
            )

        async def judge(finding: dict) -> None:
            key = key_of(finding)
            if key not in memo:
                memo[key] = asyncio.ensure_future(self._decide(sem, spec, finding))
                first_of[key] = finding
            out = dict(await memo[key])
            if first_of[key] is not finding:
                out["_verify_calls"] = 0
                out["_claim_checked_with"] = first_of[key].get(
                    spec.dedupe_fields[0] if spec.dedupe_fields else "name"
                )
            finding.update(out)

        await asyncio.gather(*(judge(f) for f in findings))

    # ── stage 5b: stop rules and the next research round ──────────────────────

    @staticmethod
    def _round_key(spec: SwarmSpec, target: Target, dimension: Dimension, round_no: int) -> str:
        key = spec.unit_key(target, dimension)
        return key if round_no <= 1 else f"{key}::r{round_no}"

    @staticmethod
    def _cell_supported(spec: SwarmSpec, findings: list[dict], cell: str) -> list[dict]:
        return [
            f
            for f in findings
            if f.get("_verdict") == "supported"
            and (f.get("_agent") == cell or cell in (f.get("_sources") or []))
        ]

    def _satisfied(self, spec: SwarmSpec, findings: list[dict], target, dimension) -> bool:
        held = self._cell_supported(spec, findings, spec.unit_key(target, dimension))
        if len(held) >= spec.stop_after_supported:
            return True
        official = spec.stop_official_fields.get(dimension.key)
        return bool(official) and any(f.get(official) not in (None, "", [], {}) for f in held)

    async def _next_round(
        self,
        spec: SwarmSpec,
        units: list[tuple[Target, Dimension]],
        merged: list[dict],
        store: RunStore,
        errors: list[dict],
        remaining_s: float,
        validate_urls: bool,
    ) -> tuple[int, bool]:
        """Research again only the cells below ``stop_after_supported`` (round 2).

        Supported findings are never dropped to stop early: every finding already
        found is verified; the stop rule only decides whether to pay for more.
        """
        ran = 0
        aborted = False
        for round_no in range(2, spec.research_rounds + 1):
            below = [
                (t, d)
                for t, d in units
                if (spec.round_units is None or spec.unit_key(t, d) in spec.round_units)
                and not self._satisfied(spec, merged, t, d)
                and not store.has_unit(self._round_key(spec, t, d, round_no))
            ]
            if not below or remaining_s < 60:
                break
            suffix = {}
            for t, d in below:
                cell = spec.unit_key(t, d)
                held = sorted(
                    {
                        u
                        for f in merged
                        if (f.get("_agent") == cell or cell in (f.get("_sources") or []))
                        and (u := self._primary_url(spec, f))
                    }
                )
                suffix[self._round_key(spec, t, d, round_no)] = (
                    f"\n\nSECOND ROUND: a first pass for this cell found fewer than "
                    f"{spec.stop_after_supported} findings that survived verification. Find "
                    "additional, different primary sources. These sources are already held; "
                    "do not return them again:\n" + "\n".join(f"- {u}" for u in held[:40]) + "\n"
                )
            log.info("research round %d for %d cells below the stop rule", round_no, len(below))
            started = time.monotonic()
            aborted = await self._research(
                spec, below, store, errors, remaining_s, round_no=round_no, suffix=suffix
            )
            remaining_s -= time.monotonic() - started
            ran += len(below)
            new_units = [store.load_unit(self._round_key(spec, t, d, round_no)) for t, d in below]
            fresh_raw = self._collect(spec, [u for u in new_units if u])
            held_keys = {dedupe_key(f, spec.dedupe_fields) for f in merged}
            fresh = [
                f
                for f in merge_findings(fresh_raw, dedupe_fields=spec.dedupe_fields)
                if dedupe_key(f, spec.dedupe_fields) not in held_keys
            ]
            for f in fresh:
                f["_round"] = round_no
            if fresh and validate_urls:
                await self._validate_urls(spec, fresh)
            if fresh and not aborted:
                try:
                    await self._verify(spec, fresh)
                except BudgetExceeded as exc:
                    errors.append({"stage": "verify", "error": str(exc)})
                    aborted = True
            merged.extend(fresh)
            if aborted:
                break
        return ran, aborted

    # ── stage 6: synthesis ────────────────────────────────────────────────────

    async def _synthesize(self, spec: SwarmSpec, findings: list[dict]) -> str:
        import json

        ranked = sorted(
            findings,
            key=lambda f: (
                f.get("_verdict") != "supported",
                -f.get("_corroborations", 1),
            ),
        )
        payload = json.dumps(ranked[:200], indent=2, ensure_ascii=False, default=str)[:180_000]
        comp = await self.llm.complete(
            prompts.synthesis_prompt(spec.topic, payload, spec.synthesis_prompt),
            system=prompts.SYNTHESIS_SYSTEM,
            grounded=False,
            max_tokens=16_000,
            temperature=0.4,
            label="synthesis",
        )
        return comp.text
