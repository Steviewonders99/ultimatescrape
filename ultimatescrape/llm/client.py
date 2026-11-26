"""The Kimi client every agent in the swarm calls.

This is the consolidation of six half-implementations found across three sibling
repositories. Each had one or two of these behaviours; none had all of them:

* model fallback chain, tried in order
* exponential backoff per model before demoting to the next
* empty-content recovery — Kimi spends its budget on reasoning tokens and
  returns ``content: ""`` with ``finish_reason: length``. That is a budget
  problem, so double ``max_tokens`` and retry the *same* model first. Only if
  the doubled attempt is still empty do we fall back to the reasoning text.
* server-side web search on OpenRouter (``openrouter:web_search`` — note that
  the plain ``web_search`` tool type used elsewhere in the fleet is not valid on
  any provider and 400s on vLLM)
* per-call usage recorded to a shared run ledger with a hard spend ceiling
* structured-output mode with schema validation, not bare ``json.loads``
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import settings
from .budget import BudgetExceeded, Ledger
from .json_util import JsonRecoveryError, parse_json_loose, strip_fences

log = logging.getLogger("uscrape.llm")

#: Backoff sleep, a module seam so tests do not wait out real backoff.
_sleep = asyncio.sleep

# Transient upstream conditions worth another attempt on the same model.
_RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class LLMError(RuntimeError):
    """Every model in the chain failed."""


@dataclass
class Completion:
    text: str
    model: str
    usage: dict
    cost_usd: float
    attempts: int
    finish_reason: str | None = None
    citations: list[dict] | None = None
    used_reasoning_fallback: bool = False
    #: The max_tokens of the request that produced this answer (after any empty-retry doubling).
    max_tokens: int | None = None


def web_search_tool(
    max_results: int | None = None,
    context_size: str | None = None,
    max_uses: int | None = None,
    max_total_results: int | None = None,
) -> dict:
    """OpenRouter's server-side web search tool.

    OpenRouter runs the search itself and folds the results into the prompt, so
    there is no client-side tool loop to write. The tool type must be exactly
    ``openrouter:web_search``.

    ``max_results`` is per search; the model may search many times in one request
    (default budget 30) and each search is billed. ``max_uses`` caps the number of
    searches, ``max_total_results`` the results across them (default
    ``max_uses * max_results``). Both are sent only when ``max_uses`` is set.
    """
    per = max_results or settings.search_max_results
    params: dict[str, Any] = {
        "max_results": per,
        "search_context_size": context_size or settings.search_context_size,
    }
    if max_uses:
        params["max_uses"] = max_uses
        params["max_total_results"] = max_total_results or max_uses * per
    return {"type": "openrouter:web_search", "parameters": params}


def _truncated(comp: Completion) -> bool:
    """The answer was cut off: no strictly valid JSON and either finish_reason length or an open document."""
    text = strip_fences(comp.text)
    try:
        json.loads(text)
        return False
    except (json.JSONDecodeError, ValueError):
        pass
    return comp.finish_reason == "length" or looks_truncated(text)


def looks_truncated(text: str) -> bool:
    """A JSON answer cut off mid-document: an unterminated string, or more openers than closers."""
    depth, in_str, esc = 0, False, False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
    return in_str or depth > 0


class KimiClient:
    """Async chat client with a model fallback chain and a shared spend ledger.

    Use as an async context manager so the underlying connection pool is closed:

        async with KimiClient(ledger) as llm:
            out = await llm.complete("...", grounded=True)
    """

    def __init__(
        self,
        ledger: Ledger | None = None,
        *,
        models: list[str] | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        concurrency: int | None = None,
    ) -> None:
        self.ledger = ledger or Ledger()
        self.models = models or settings.models
        self.base_url = (base_url or settings.llm_base_url).rstrip("/")
        self.api_key = api_key or settings.api_key
        if not self.api_key:
            raise LLMError(
                "no LLM key configured — set OPENROUTER_API_KEY (or KIMI_API_KEY) in .env"
            )
        self._sem = asyncio.Semaphore(concurrency or settings.llm_concurrency)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.agent_timeout_s, connect=15.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                # OpenRouter attribution; harmless on other providers.
                "HTTP-Referer": settings.referer,
                "X-Title": settings.app_title,
            },
        )

    async def __aenter__(self) -> KimiClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def check_credits(self, *, strict_auth: bool = False) -> dict | None:
        """Pre-flight balance check. Returns None when the endpoint is unavailable.

        Never blocks a run: a billing-endpoint hiccup must not stop research.
        It logs loudly and lets the caller decide. Authentication failures are
        different: when ``strict_auth`` is true they abort before a fan-out can
        turn one bad key into dozens of doomed model calls.
        """
        if not settings.is_openrouter:
            return None
        try:
            r = await self._client.get(f"{self.base_url}/credits", timeout=15.0)
            if strict_auth and r.status_code in (401, 403):
                raise LLMError(
                    f"OpenRouter authentication failed (HTTP {r.status_code}); refresh "
                    "OPENROUTER_API_KEY before starting the swarm"
                )
            r.raise_for_status()
            data = r.json().get("data", {})
            total = float(data.get("total_credits") or 0)
            used = float(data.get("total_usage") or 0)
            remaining = total - used
            if remaining < settings.min_credits_usd:
                log.error(
                    "OpenRouter balance $%.2f is below the $%.2f floor — the swarm will "
                    "start but may die mid-run",
                    remaining,
                    settings.min_credits_usd,
                )
            return {"total": total, "usage": used, "remaining": remaining}
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001 - network/billing failure is not fatal
            log.warning("credit check unavailable (%s); continuing", exc)
            return None

    async def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        grounded: bool = False,
        json_mode: bool = False,
        max_tokens: int = 8000,
        temperature: float = 0.3,
        label: str = "agent",
        models: list[str] | None = None,
        reasoning: dict | None = None,
        search_max_results: int | None = None,
        empty_retry: bool | None = None,
        search_max_uses: int | None = None,
        search_max_total_results: int | None = None,
    ) -> Completion:
        """One chat completion, walking the model chain until something works.

        ``models`` overrides this client's chain for one call; nothing is routed by
        label. ``empty_retry=False`` makes an empty answer demote to the next model
        instead of re-calling the same model at double the budget (backtest batch 1:
        ~70 billed empty-content retries per locale, all in verification); callers
        that pass a cheap check chain set it.
        """
        messages: list[dict] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        chain = models or self.models
        if empty_retry is None:
            empty_retry = True
        last_error: Exception | None = None

        async with self._sem:
            for model in chain:
                budget = max_tokens
                for attempt in range(1, settings.max_attempts + 1):
                    try:
                        return await self._one_call(
                            model=model,
                            messages=messages,
                            grounded=grounded,
                            json_mode=json_mode,
                            max_tokens=budget,
                            temperature=temperature,
                            attempt=attempt,
                            label=label,
                            reasoning=reasoning,
                            search_max_results=search_max_results,
                            search_max_uses=search_max_uses,
                            search_max_total_results=search_max_total_results,
                            salvage=empty_retry,
                        )
                    except BudgetExceeded:
                        raise  # a spend ceiling is never retryable
                    except _EmptyContent as exc:
                        last_error = exc
                        if not empty_retry:
                            log.warning(
                                "[%s] %s returned empty content (finish=%s); next model",
                                label,
                                model,
                                exc.finish_reason,
                            )
                            break
                        # Reasoning ate the completion budget. Doubling is the
                        # fix; demoting the model is not.
                        budget = min(budget * 2, 60_000)
                        log.warning(
                            "[%s] %s returned empty content (finish=%s); retrying at max_tokens=%d",
                            label,
                            model,
                            exc.finish_reason,
                            budget,
                        )
                    except Exception as exc:  # noqa: BLE001
                        last_error = exc
                        await self.ledger.note_failure()
                        if attempt < settings.max_attempts:
                            delay = 2**attempt
                            log.warning(
                                "[%s] %s attempt %d/%d failed (%s); retrying in %ds",
                                label,
                                model,
                                attempt,
                                settings.max_attempts,
                                exc,
                                delay,
                            )
                            await _sleep(delay)
                log.warning("[%s] %s exhausted; falling back", label, model)

        raise LLMError(f"[{label}] every model in {chain} failed; last error: {last_error}")

    async def complete_json(
        self,
        prompt: str,
        *,
        system: str | None = None,
        grounded: bool = False,
        max_tokens: int = 8000,
        temperature: float = 0.2,
        label: str = "agent",
        repair_attempts: int = 1,
        models: list[str] | None = None,
        reasoning: dict | None = None,
        search_max_results: int | None = None,
        empty_retry: bool | None = None,
        search_max_uses: int | None = None,
        search_max_total_results: int | None = None,
        truncation_retries: int = 0,
    ) -> tuple[Any, Completion]:
        """Completion whose output is parsed as JSON, with a repair round-trip.

        On an unparseable response the model is shown its own broken output and
        asked for JSON only. That recovers the common "prefixed a sentence"
        failure without burning a whole fresh research call.

        A TRUNCATED answer (finish_reason ``length`` with no strictly valid document,
        or an unterminated string / unclosed bracket) is never repaired: a repair can
        only return what was written before the cut, so findings after it are lost
        silently. Opt-in (``truncation_retries``, default 0 = the legacy repair): it
        is re-asked up to that many times at double the budget the call reached
        (capped at 60,000); still truncated, it raises :class:`JsonRecoveryError`.
        """
        budget = max_tokens
        for attempt in range(truncation_retries + 1):
            comp = await self.complete(
                prompt,
                system=system,
                grounded=grounded,
                json_mode=True,
                max_tokens=budget,
                temperature=temperature,
                label=label,
                models=models,
                reasoning=reasoning,
                search_max_results=search_max_results,
                empty_retry=empty_retry,
                search_max_uses=search_max_uses,
                search_max_total_results=search_max_total_results,
            )
            if truncation_retries <= 0 or not _truncated(comp):
                break  # legacy (opt-out): a truncated answer goes to the repair below, as before
            if attempt >= truncation_retries:
                raise JsonRecoveryError(
                    f"[{label}] JSON answer truncated (finish={comp.finish_reason}) at "
                    f"max_tokens={budget} after {attempt + 1} call(s); not repaired"
                )
            # double what the call actually reached (complete() may already have doubled it)
            budget = min(max(budget, comp.max_tokens or 0) * 2, 60_000)
            log.warning(
                "[%s] JSON answer truncated (finish=%s); re-asking at max_tokens=%d",
                label,
                comp.finish_reason,
                budget,
            )
        try:
            return parse_json_loose(comp.text), comp
        except Exception as exc:
            if repair_attempts <= 0:
                raise
            log.warning("[%s] JSON parse failed (%s); attempting repair", label, exc)
            repair = await self.complete(
                "The following was supposed to be a single valid JSON document but "
                "could not be parsed. Return the corrected JSON and nothing else — "
                "no prose, no code fences.\n\n" + comp.text[:20_000],
                json_mode=True,
                max_tokens=budget,
                temperature=0.0,
                label=f"{label}:repair",
                # The repair runs on the parent's chain: a check-routed call repairs
                # on the check chain, an unrouted one on this client's chain.
                models=models,
                reasoning=reasoning,
                empty_retry=empty_retry,
            )
            return parse_json_loose(repair.text), repair

    async def _one_call(
        self,
        *,
        model: str,
        messages: list[dict],
        grounded: bool,
        json_mode: bool,
        max_tokens: int,
        temperature: float,
        attempt: int,
        label: str,
        reasoning: dict | None = None,
        search_max_results: int | None = None,
        salvage: bool = True,
        search_max_uses: int | None = None,
        search_max_total_results: int | None = None,
    ) -> Completion:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if reasoning is not None:
            # OpenRouter reasoning control — heavy thinkers (kimi-k3) otherwise
            # burn the whole max_tokens budget before emitting content.
            payload["reasoning"] = reasoning
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if grounded:
            if not settings.is_openrouter:
                # vLLM-backed providers (NIM) only accept function tools and 400
                # on server-side search. Silently dropping the tool would return
                # ungrounded output that looks grounded.
                raise LLMError(
                    f"[{label}] grounded call requested but base_url {self.base_url} "
                    "does not support server-side web search; use OpenRouter"
                )
            payload["tools"] = [
                web_search_tool(
                    max_results=search_max_results,
                    max_uses=search_max_uses,
                    max_total_results=search_max_total_results,
                )
            ]

        # One ledger entry per request that leaves the process, whatever happens
        # to it: retries, HTTP errors, timeouts and empty answers included. The
        # generation id is what reconciles a run against OpenRouter's activity.
        entry: dict[str, Any] = {
            "label": label,
            "model": model,
            "attempt": attempt,
            "max_tokens": max_tokens,
            "grounded": grounded,
            "status": None,
            "generation_id": None,
            "cost_usd": None,
            "prompt_tokens": None,
            "completion_tokens": None,
        }
        try:
            resp = await self._client.post(f"{self.base_url}/chat/completions", json=payload)
        except Exception as exc:
            self._log_call(entry, status=type(exc).__name__)
            raise
        if resp.status_code >= 400:
            try:
                err_body = resp.json()
            except Exception:  # noqa: BLE001
                err_body = {}
            err_body = err_body if isinstance(err_body, dict) else {}
            gen = err_body.get("id") if isinstance(err_body.get("id"), str) else None
            self._log_call(entry, status=f"http_{resp.status_code}", generation_id=gen)
        if resp.status_code in _RETRY_STATUS:
            raise httpx.HTTPStatusError(
                f"HTTP {resp.status_code}: {resp.text[:300]}",
                request=resp.request,
                response=resp,
            )
        resp.raise_for_status()
        try:
            data = resp.json()
        except Exception:
            self._log_call(entry, status="bad_json")
            raise

        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        finish = choice.get("finish_reason")
        usage = data.get("usage") or {}
        gen_id = data.get("id") if isinstance(data.get("id"), str) else None
        entry.update(
            generation_id=gen_id,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
        )
        try:
            cost = await self.ledger.record(model, usage)
        except BudgetExceeded:
            self._log_call(entry, status="budget_exceeded")
            raise

        text = (msg.get("content") or "").strip()
        used_reasoning = False
        if not text:
            if not salvage or attempt < settings.max_attempts:
                self._log_call(entry, status="empty", cost_usd=cost)
                raise _EmptyContent(finish_reason=finish)
            # Out of retries: salvage the reasoning trace rather than lose the call.
            reasoning = msg.get("reasoning") or ""
            if not reasoning and msg.get("reasoning_details"):
                reasoning = "\n".join(
                    d.get("text", "") for d in msg["reasoning_details"] if isinstance(d, dict)
                )
            text = reasoning.strip()
            used_reasoning = bool(text)
            if not text:
                self._log_call(entry, status="empty", cost_usd=cost)
                raise _EmptyContent(finish_reason=finish)

        self._log_call(entry, status="ok", cost_usd=cost)
        return Completion(
            text=text,
            model=model,
            usage=usage,
            cost_usd=cost,
            attempts=attempt,
            finish_reason=finish,
            citations=msg.get("annotations") or data.get("citations"),
            used_reasoning_fallback=used_reasoning,
            max_tokens=max_tokens,
        )

    def _log_call(self, entry: dict, **fields: Any) -> None:
        log_call = getattr(self.ledger, "log_call", None)
        if log_call is not None:
            log_call({**entry, **fields})


class _EmptyContent(RuntimeError):
    def __init__(self, finish_reason: str | None = None) -> None:
        super().__init__(f"empty content (finish_reason={finish_reason})")
        self.finish_reason = finish_reason
