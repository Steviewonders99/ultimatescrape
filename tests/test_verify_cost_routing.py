"""Verification cost routing (OneTake Recruiter Brief cost plan, Part C items 1-6 + ledger).

Every test drives the real ``KimiClient`` and the real ``Swarm`` against an
``httpx.MockTransport``: the model, the tools, ``max_tokens`` and ``reasoning``
asserted here are what would have gone over the wire. No network, no LLM spend.
"""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest

from ultimatescrape import config as config_mod
from ultimatescrape.config import Settings
from ultimatescrape.fetch.extract import Extracted
from ultimatescrape.fetch.http import FetchResult
from ultimatescrape.llm import client as client_mod
from ultimatescrape.llm.budget import Ledger
from ultimatescrape.llm.client import KimiClient
from ultimatescrape.store.run import RunStore
from ultimatescrape.swarm import orchestrator as orch_mod
from ultimatescrape.swarm import prompts
from ultimatescrape.swarm.orchestrator import Swarm
from ultimatescrape.swarm.spec import Dimension, SwarmSpec, Target

CHECK = ["deepseek/deepseek-v4.1-flash", "google/gemma-4-31b-it"]
RESEARCH = ["moonshotai/kimi-k2.6", "moonshotai/kimi-k2.5"]

PAGE_TEXT = (
    "Labour force survey 2025. "
    + "Background paragraph about the survey design and sampling frame. " * 30
    + "Italian is the main language for 8.1% of the resident population of Switzerland. "
    + "Online panels in Ticino recruit participants through regional job boards such as jobs.ch. "
    + "Closing remarks and methodology notes. " * 20
)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    async def no_sleep(_s):
        return None

    monkeypatch.setattr(client_mod, "_sleep", no_sleep)


def _settings(monkeypatch, **over):
    fields = {"models": list(RESEARCH), "check_models": list(CHECK), "max_attempts": 3, **over}
    base = dataclasses.replace(config_mod.settings, **fields)
    for mod in (config_mod, client_mod, orch_mod):
        monkeypatch.setattr(mod, "settings", base)
    from ultimatescrape.llm import budget as budget_mod

    monkeypatch.setattr(budget_mod, "settings", base)
    return base


class Wire:
    """A scripted OpenRouter. ``reply(payload) -> (status, body)``."""

    def __init__(self, reply):
        self.reply = reply
        self.calls: list[dict] = []
        self.n = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": {"total_credits": 100, "total_usage": 0}})
        payload = json.loads(request.content)
        self.calls.append(payload)
        self.n += 1
        out = self.reply(payload)
        if isinstance(out, Exception):
            raise out
        status, body = out
        return httpx.Response(status, json=body)

    def verify_calls(self):
        return [c for c in self.calls if _system(c) == prompts.VERIFIER_SYSTEM]

    def research_calls(self):
        return [c for c in self.calls if _system(c) != prompts.VERIFIER_SYSTEM]


def _system(payload):
    return next((m["content"] for m in payload["messages"] if m["role"] == "system"), None)


def _user(payload):
    return next(m["content"] for m in payload["messages"] if m["role"] == "user")


def ok(content, *, gen="gen-x", cost=0.001, model=None, annotations=None, raw_annotations=None):
    message = {"content": content}
    if annotations is not None:  # OpenRouter url_citation annotations of a web-search answer
        message["annotations"] = [{"type": "url_citation", "url_citation": {"url": u}} for u in annotations]
    if raw_annotations is not None:
        message["annotations"] = raw_annotations
    body = {
        "id": gen,
        "choices": [{"message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "cost": cost},
    }
    if model:
        body["model"] = model
    return 200, body


QUOTED_SOURCE = "https://source.example/quoted-page"


def verdict(supported=True, confidence="high", quote="", corrected=None, source_url=None):
    """A verifier verdict. A supporting vote with a quote names QUOTED_SOURCE unless told otherwise."""
    if source_url is None:
        source_url = QUOTED_SOURCE if supported and quote else ""
    return json.dumps(
        {
            "supported": supported,
            "confidence": confidence,
            "problems": [] if supported else ["not on the page"],
            "corrected": corrected or {},
            "quote": quote,
            "source_url": source_url,
            "note": "",
        }
    )


def client(wire, ledger=None):
    llm = KimiClient(ledger or Ledger(limit_usd=50), api_key="test-key-0000")
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(wire), base_url="https://x")
    return llm


class PageFetcher:
    """check_urls + fetch_many, counting fetches per URL."""

    def __init__(self, statuses=None, pages=None):
        self.statuses = statuses or {}
        self.pages = pages or {}
        self.fetched: list[str] = []

    async def check_urls(self, urls):
        return {u: self.statuses.get(u, "ok") for u in urls}

    async def fetch_many(self, urls, **_):
        out = []
        for u in urls:
            self.fetched.append(u)
            text = self.pages.get(u)
            if text is None:
                out.append(FetchResult(url=u, ok=False, error="HTTP 403"))
            else:
                out.append(
                    FetchResult(
                        url=u,
                        ok=True,
                        status=200,
                        doc=Extracted(
                            url=u, text=text, markdown=text, word_count=len(text.split())
                        ),
                    )
                )
        return out

    async def aclose(self):
        return None


def spec_of(*, findings_by_dim, page_mode=True, **over):
    dims = [Dimension(d, "Research {label} " + d) for d in findings_by_dim]
    kwargs = dict(  # noqa: C408
        topic="TOPIC-" + "x" * 5000,
        targets=[Target("it_CH", "it_CH")],
        dimensions=dims,
        system_prompt="RESEARCH-SYSTEM",
        output_contract='{"findings": []}',
        dedupe_fields=("evidence_key",),
        url_fields=("url",),
        verifier_votes=1,
        verifier_escalate_votes=3,
        verify_mode="page" if page_mode else "search",
        numeric_fields=("share", "stat", "rate_original"),
        verifier_context="Italian speakers 18+, audio recordings",
        verifier_models=tuple(CHECK),
        skip_dead_urls=True,
    )
    kwargs.update(over)
    return SwarmSpec(**kwargs)


def finding(key, url, summary, **extra):
    return {"evidence_key": key, "name": key, "summary": summary, "url": url, **extra}


def research_reply(findings_by_dim, verify):
    """Research calls answer from findings_by_dim (keyed by the unit's dimension); verify calls use verify(payload)."""

    def reply(payload):
        if _system(payload) == prompts.VERIFIER_SYSTEM:
            return verify(payload)
        prompt = _user(payload)
        for dim, items in findings_by_dim.items():
            if f"Research it_CH {dim}" in prompt:
                if "SECOND ROUND" in prompt:
                    return ok(json.dumps({"findings": [], "gaps": ["nothing new"]}))
                return ok(json.dumps({"findings": items, "gaps": []}))
        raise AssertionError(f"unexpected prompt: {prompt[:200]}")

    return reply


async def run_swarm(tmp_path, spec, wire, fetcher, ledger=None):
    llm = client(wire, ledger)
    store = RunStore.create("t", root=tmp_path)
    async with Swarm(store=store, ledger=llm.ledger, llm=llm, fetcher=fetcher) as swarm:
        return await swarm.run(spec, synthesize=False)


# ── 1. dead URLs make no verify call ─────────────────────────────────────────


async def test_dead_url_makes_no_verify_call(tmp_path, monkeypatch):
    _settings(monkeypatch)
    dead, live = "https://dead.example/a", "https://live.example/b"
    fbd = {
        "supply": [
            finding("k-dead", dead, "Italian is the main language for 8.1%"),
            finding("k-live", live, "Online panels in Ticino recruit participants"),
        ]
    }
    quote = "Online panels in Ticino recruit participants through regional job boards"
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", quote))))
    fetcher = PageFetcher(statuses={dead: "dead_404"}, pages={live: PAGE_TEXT})
    result = await run_swarm(tmp_path, spec_of(findings_by_dim=fbd), wire, fetcher)

    by_key = {f["evidence_key"]: f for f in result.findings}
    assert by_key["k-dead"]["_verdict"] == "refuted"
    assert by_key["k-dead"]["_verify_calls"] == 0
    assert "unreachable" in by_key["k-dead"]["_problems"][0]
    # Exactly one verify call, and it is about the live finding only.
    assert len(wire.verify_calls()) == 1
    assert live in _user(wire.verify_calls()[0]) and dead not in _user(wire.verify_calls()[0])
    assert dead not in fetcher.fetched


# ── 2. each label routes to the right model chain ───────────────────────────


@pytest.mark.parametrize(
    "label",
    [
        "verify",
        "verify:repair",
        "quote-check",
        "it_CH::supply",
        "synthesis",
        "recruiter-brief-extract",
    ],
)
async def test_no_call_is_routed_by_its_label(monkeypatch, label):
    """Routing is opt-in per spec: an unlabelled or unrouted caller always gets the client's own chain."""
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(p["model"])
        return ok('{"a": 1}')

    llm = client(Wire(reply))
    await llm.complete("q", label=label)
    await llm.complete_json("q", label=label)
    assert seen == [RESEARCH[0], RESEARCH[0]]


@pytest.mark.parametrize(
    ("parent_models", "repair_model"), [(CHECK, CHECK[0]), (None, RESEARCH[0])]
)
async def test_a_json_repair_runs_on_its_parent_calls_chain(
    monkeypatch, parent_models, repair_model
):
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(p["model"])
        return ok("not json at all") if len(seen) == 1 else ok('{"ok": true}')

    llm = client(Wire(reply))
    data, _ = await llm.complete_json("q", label="verify", models=parent_models)
    assert data == {"ok": True}
    assert seen[1] == repair_model


def test_check_chain_is_env_driven(monkeypatch):
    monkeypatch.setenv("USCRAPE_CHECK_MODELS", "a/one,b/two")
    assert Settings().check_models == ["a/one", "b/two"]
    monkeypatch.delenv("USCRAPE_CHECK_MODELS")
    d = Settings()
    assert d.check_models == ["deepseek/deepseek-v4.1-flash", "google/gemma-4-31b-it"]
    assert d.check_reasoning() == {"enabled": False}
    assert d.verify_search_max_results == 8  # batch-2 review: one search of up to 8 results
    assert not hasattr(d, "chain_for")


def test_price_table_lists_the_check_chain():
    for model in ("deepseek/deepseek-v4.1-flash", "google/gemma-4-31b-it", "moonshotai/kimi-k2.6"):
        assert model in config_mod.PRICE_PER_MTOK
    # cheap means cheap: the verify chain is at least 4x cheaper than kimi on both sides
    kin, kout = config_mod.PRICE_PER_MTOK["moonshotai/kimi-k2.6"]
    din, dout = config_mod.PRICE_PER_MTOK["deepseek/deepseek-v4.1-flash"]
    assert din * 4 <= kin and dout * 4 <= kout


async def test_opted_in_verify_sends_reasoning_off_and_a_sized_budget(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Online panels in Ticino recruit participants")]}
    quote = "Online panels in Ticino recruit participants through regional job boards"
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", quote))))
    await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    (v,) = wire.verify_calls()
    assert (
        v["reasoning"] == {"enabled": False} and v["max_tokens"] == 1500 and v["model"] == CHECK[0]
    )
    (u,) = wire.research_calls()
    assert "reasoning" not in u and u["model"] == RESEARCH[0]


# ── 2b. no retry on empty content (check route) ──────────────────────────────


async def test_no_same_model_retry_on_empty_content_for_check_route(monkeypatch):
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append((p["model"], p["max_tokens"]))
        if p["model"] == CHECK[0]:
            return 200, {
                "id": "gen-empty",
                "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 1500},
            }
        return ok('{"supported": true}')

    llm = client(Wire(reply))
    data, _ = await llm.complete_json(
        "q", label="verify", max_tokens=1500, models=CHECK, empty_retry=False
    )
    assert data == {"supported": True}
    # one call on the first model, never at a doubled budget; then the next model
    assert seen == [(CHECK[0], 1500), (CHECK[1], 1500)]


# ── 3. page-grounded verify; search only for numeric or unreadable ──────────


async def test_readable_page_is_verified_ungrounded_against_the_page(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {
        "supply": [finding("k1", url, "Online panels in Ticino recruit participants via jobs.ch")]
    }
    quote = (
        "Online panels in Ticino recruit participants through regional job boards such as jobs.ch."
    )
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", quote))))
    fetcher = PageFetcher(pages={url: PAGE_TEXT})
    result = await run_swarm(tmp_path, spec_of(findings_by_dim=fbd), wire, fetcher)

    (call,) = wire.verify_calls()
    assert "tools" not in call  # no search fee
    assert call["model"] == CHECK[0]
    assert "jobs.ch" in _user(call)  # the page excerpt is in the prompt
    f = result.findings[0]
    assert f["_verdict"] == "supported" and f["_verify_mode"] == "page"
    assert f["_quote"] == quote and f["_quote_checked"] is True


async def test_numeric_finding_gets_three_search_grounded_votes(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"incidence": [finding("k1", url, "Italian main language 8.1%", share=0.081)]}
    quote = "Italian is the main language for 8.1% of the resident population of Switzerland."
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", quote))))
    result = await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    calls = wire.verify_calls()
    assert len(calls) == 3
    for c in calls:
        assert c["tools"][0]["type"] == "openrouter:web_search"
        # batch-2 review: one search of up to 8 results (Exa bills $0.007 per search up to 10 results)
        assert c["tools"][0]["parameters"]["max_results"] == 8
        assert c["model"] == CHECK[0]
    assert result.findings[0]["_verdict"] == "supported"
    assert result.findings[0]["_verdict_votes"] == "3/3"
    assert result.findings[0]["_verify_mode"] == "search"


async def test_unreadable_page_falls_back_to_search_grounding(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://blocked.example/x"
    fbd = {"sourcing": [finding("k1", url, "Ticino job boards list study work")]}
    wire = Wire(
        research_reply(
            fbd, lambda p: ok(verdict(True, "high", "Ticino job boards list paid studies"))
        )
    )
    result = await run_swarm(tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={}))
    (call,) = wire.verify_calls()
    assert call["tools"][0]["parameters"]["max_results"] == 8
    assert result.findings[0]["_verify_mode"] == "search"
    assert result.findings[0]["_verdict"] == "supported"


async def test_each_url_is_fetched_once_and_each_claim_checked_once(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    same = "Online panels in Ticino recruit participants via jobs.ch"
    fbd = {
        "supply": [finding("k1", url, same), finding("k2", url, "Online panels in Ticino recruit")],
        "sourcing": [finding("k3", url, same)],
    }
    quote = (
        "Online panels in Ticino recruit participants through regional job boards such as jobs.ch."
    )
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", quote))))
    fetcher = PageFetcher(pages={url: PAGE_TEXT})
    result = await run_swarm(tmp_path, spec_of(findings_by_dim=fbd), wire, fetcher)
    assert fetcher.fetched == [url]
    # k1 and k3 are the same claim on the same URL: one check
    assert len(wire.verify_calls()) == 2
    assert {f["_verdict"] for f in result.findings} == {"supported"}


async def test_verifier_prompt_carries_locale_profile_and_claim_not_the_topic(
    tmp_path, monkeypatch
):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Online panels in Ticino recruit participants")]}
    quote = (
        "Online panels in Ticino recruit participants through regional job boards such as jobs.ch."
    )
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", quote))))
    await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    text = _user(wire.verify_calls()[0])
    assert "TOPIC-" not in text
    assert "it_CH" in text and "Italian speakers 18+" in text and "Online panels in Ticino" in text
    assert "_agent" not in text and "_url_status" not in text
    assert len(text) < 9000


# ── 4. votes 1 → 3 on low confidence or contest ─────────────────────────────

QUOTE = "Online panels in Ticino recruit participants"


@pytest.mark.parametrize(
    ("first", "calls", "verdict_out"),
    [
        ({"supported": True, "confidence": "high", "quote": QUOTE}, 1, "supported"),
        ({"supported": False, "confidence": "high"}, 1, "refuted"),
        ({"supported": True, "confidence": "low", "quote": QUOTE}, 3, "supported"),
        ({"supported": False, "confidence": "medium"}, 3, "supported"),
        # quote not on the page: contested
        (
            {"supported": True, "confidence": "high", "quote": "a sentence not there at all"},
            3,
            "supported",
        ),
        (
            {
                "supported": True,
                "confidence": "high",
                "quote": QUOTE,
                "corrected": {"summary": "x"},
            },
            3,
            "supported",
        ),
    ],
)
async def test_vote_escalation(tmp_path, monkeypatch, first, calls, verdict_out):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Online panels in Ticino recruit participants")]}
    good = verdict(
        True, "high", "Online panels in Ticino recruit participants through regional job boards"
    )
    n = {"v": 0}

    def verify(p):
        n["v"] += 1
        return ok(verdict(**first)) if n["v"] == 1 else ok(good)

    wire = Wire(research_reply(fbd, verify))
    result = await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    assert len(wire.verify_calls()) == calls
    f = result.findings[0]
    assert f["_verdict"] == verdict_out
    assert f["_escalated"] is (calls == 3)
    if calls == 3:
        # escalation stays page-grounded for a readable page and uses distinct lenses
        assert all("tools" not in c for c in wire.verify_calls())
        lenses = {_user(c).split("lens:")[1].split("\n")[0] for c in wire.verify_calls()}
        assert len(lenses) == 3


async def test_page_without_the_quote_falls_back_to_search_rather_than_losing_the_finding(
    tmp_path, monkeypatch
):
    """Three page votes say supported but none can quote the page: search decides, not the quote check."""
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Panels recruit in Ticino")]}

    def verify(p):
        if p.get("tools"):
            return ok(verdict(True, "high", "Ticino panels recruit via jobs.ch (search result)"))
        return ok(verdict(True, "high", "paraphrase not present on the page"))

    wire = Wire(research_reply(fbd, verify))
    result = await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    calls = wire.verify_calls()
    assert [bool(c.get("tools")) for c in calls] == [False, False, False, True, True, True]
    f = result.findings[0]
    assert f["_verdict"] == "supported" and f["_verify_mode"] == "search"
    assert f["_quote_checked"] is False


async def test_legacy_search_mode_is_unchanged(tmp_path, monkeypatch):
    """A spec that does not opt in: N grounded votes on the client's chain (kimi), 2000 tokens, the default
    WEB_SEARCH_MAX_RESULTS, no reasoning override, and a dead URL is still voted on, then overridden."""
    _settings(monkeypatch)
    url, dead = "https://bfs.example/lang", "https://dead.example/x"
    fbd = {"supply": [finding("k1", url, "Panels recruit in Ticino"), finding("k2", dead, "Gone")]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high"))))
    spec = SwarmSpec(
        topic="t",
        targets=[Target("it_CH", "it_CH")],
        dimensions=[Dimension("supply", "Research {label} supply")],
        system_prompt="RESEARCH-SYSTEM",
        output_contract="{}",
        dedupe_fields=("evidence_key",),
        url_fields=("url",),
        verifier_votes=3,
    )
    fetcher = PageFetcher(statuses={dead: "dead_404"}, pages={url: PAGE_TEXT})
    result = await run_swarm(tmp_path, spec, wire, fetcher)
    calls = wire.verify_calls()
    assert len(calls) == 6
    for c in calls:
        assert c["model"] == RESEARCH[0] and c["max_tokens"] == 2000 and "reasoning" not in c
        assert c["tools"][0]["parameters"]["max_results"] == config_mod.settings.search_max_results
        # batch-2 controls are opt-in: no search-count cap on a legacy vote
        assert "max_uses" not in c["tools"][0]["parameters"]
        assert "max_total_results" not in c["tools"][0]["parameters"]
    (unit,) = wire.research_calls()
    assert "reasoning" not in unit and "max_uses" not in unit["tools"][0]["parameters"]
    by_key = {f["evidence_key"]: f for f in result.findings}
    assert by_key["k1"]["_verdict"] == "supported"
    assert by_key["k2"]["_verdict"] == "refuted" and by_key["k2"]["_verify_calls"] == 3
    assert fetcher.fetched == []


def test_cost_controls_are_off_by_default():
    spec = SwarmSpec(topic="t", targets=[], dimensions=[], system_prompt="", output_contract="{}")
    assert spec.verify_mode == "search" and spec.verifier_models is None
    assert spec.skip_dead_urls is False and spec.verifier_escalate_votes == 0
    assert spec.research_rounds == 1 and spec.stop_after_supported == 0 and spec.round_units is None


async def test_a_refute_of_a_page_longer_than_the_excerpt_goes_to_search(tmp_path, monkeypatch):
    """The supporting passage sits outside the excerpt the verifier was shown: its confident refute is not final."""
    _settings(monkeypatch, verify_page_excerpt_chars=2000)
    url = "https://long.example/report"
    passage = "Lugano studios offer 30 francs for one-hour recordings."
    page = ("Ticino panels survey Ticino panels background. " * 120) + passage
    fbd = {"supply": [finding("k1", url, "Ticino panels survey recruit voice participants")]}

    def verify(p):
        if p.get("tools"):
            return ok(verdict(True, "high", passage))
        assert passage not in _user(p)  # the excerpt really left it out
        return ok(verdict(False, "high"))

    wire = Wire(research_reply(fbd, verify))
    result = await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: page})
    )
    assert [bool(c.get("tools")) for c in wire.verify_calls()] == [False, True, True, True]
    f = result.findings[0]
    assert (
        f["_verdict"] == "supported" and f["_verify_mode"] == "search" and f["_escalated"] is True
    )


async def test_a_confident_refute_of_a_fully_shown_page_is_final(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Panels in Ticino pay 90 francs")]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(False, "high"))))
    result = await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    assert len(wire.verify_calls()) == 1 and result.findings[0]["_verdict"] == "refuted"


async def test_verifier_failures_are_logged_at_warning_with_a_count(tmp_path, monkeypatch, caplog):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Panels in Ticino")]}
    wire = Wire(research_reply(fbd, lambda p: (500, {"error": {"message": "down"}})))
    with caplog.at_level("WARNING", logger="uscrape.swarm"):
        result = await run_swarm(
            tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
        )
    assert result.findings[0]["_verdict"] == "unverified"
    msgs = [r.getMessage() for r in caplog.records if r.name == "uscrape.swarm"]
    assert any("verifier call failed" in m for m in msgs)
    assert any(
        "3 verifier calls failed" in m for m in msgs
    )  # 1 vote, contested (None), escalated to 3


async def test_swarm_result_carries_the_fetched_pages(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url, blocked = "https://bfs.example/lang", "https://blocked.example/x"
    fbd = {
        "supply": [finding("k1", url, "Online panels in Ticino"), finding("k2", blocked, "Other")]
    }
    wire = Wire(
        research_reply(fbd, lambda p: ok(verdict(True, "high", "Online panels in Ticino recruit")))
    )
    result = await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    assert result.pages == {url: PAGE_TEXT, blocked: None}


def test_summary_can_leave_the_call_log_out():
    ledger = Ledger(limit_usd=1)
    ledger.log_call({"label": "verify", "status": "ok"})
    assert ledger.summary()["call_log"] == [{"label": "verify", "status": "ok"}]
    lean = ledger.summary(include_calls=False)
    assert "call_log" not in lean and lean["calls_attempted"] == 1


# ── 5. stop rules ────────────────────────────────────────────────────────────


def _quote_for(summary):
    return summary  # the page fixture below contains every summary verbatim


async def test_stop_rule_second_round_runs_only_below_n(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://page.example/p"
    rich = [finding(f"r{i}", url, f"Claim number {i} about Ticino panels") for i in range(4)]
    thin = [finding("t0", url, "Thin claim about Ticino rates")]
    stat = [
        finding("s0", url, "Official share 8.1 percent", share=0.081, stat={"source": "eurostat"})
    ]
    fbd = {"sourcing": rich, "rates": thin, "incidence": stat}
    page = PAGE_TEXT + " ".join(f["summary"] + "." for f in rich + thin + stat)

    def verify(p):
        claim = _user(p).split("CLAIM:")[1]
        summary = json.loads(claim.strip().split("\n\n")[0])["summary"]
        return ok(verdict(True, "high", summary))

    wire = Wire(research_reply(fbd, verify))
    spec = spec_of(
        findings_by_dim=fbd,
        stop_after_supported=3,
        stop_official_fields={"incidence": "stat"},
        research_rounds=2,
        max_findings_per_unit=8,
    )
    result = await run_swarm(tmp_path, spec, wire, PageFetcher(pages={url: page}))
    second = [c for c in wire.research_calls() if "SECOND ROUND" in _user(c)]
    # sourcing has 4 supported (>= 3), incidence has a supported official stat: only rates goes again
    assert len(second) == 1 and "Research it_CH rates" in _user(second[0])
    assert url in _user(second[0])  # the second round is told what it already has
    assert result.stats["round2_units"] == 1
    assert sum(f["_verdict"] == "supported" for f in result.findings) == 6


async def test_round_two_runs_only_for_eligible_cells(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://page.example/p"
    fbd = {
        "rates": [finding("t0", url, "Thin rates claim")],
        "supply": [finding("u0", url, "Thin supply")],
    }
    page = PAGE_TEXT + " Thin rates claim. Thin supply."

    def verify(p):
        summary = json.loads(_user(p).split("CLAIM:")[1].strip().split("\n\n")[0])["summary"]
        return ok(verdict(True, "high", summary))

    wire = Wire(research_reply(fbd, verify))
    spec = spec_of(
        findings_by_dim=fbd,
        stop_after_supported=3,
        research_rounds=2,
        round_units=frozenset({"it_CH::rates"}),
    )
    result = await run_swarm(tmp_path, spec, wire, PageFetcher(pages={url: page}))
    second = [c for c in wire.research_calls() if "SECOND ROUND" in _user(c)]
    assert len(second) == 1 and "Research it_CH rates" in _user(second[0])
    assert result.stats["round2_units"] == 1


async def test_over_cap_findings_are_flagged_not_dropped(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://page.example/p"
    many = [finding(f"m{i}", url, f"Claim number {i} about Ticino panels") for i in range(10)]
    page = PAGE_TEXT + " ".join(f["summary"] + "." for f in many)

    def verify(p):
        claim = _user(p).split("CLAIM:")[1]
        summary = json.loads(claim.strip().split("\n\n")[0])["summary"]
        return ok(verdict(True, "high", summary))

    wire = Wire(research_reply({"sourcing": many}, verify))
    spec = spec_of(findings_by_dim={"sourcing": many}, max_findings_per_unit=8)
    result = await run_swarm(tmp_path, spec, wire, PageFetcher(pages={url: page}))
    assert len(result.findings) == 10
    assert sum(1 for f in result.findings if f.get("_over_cap")) == 2
    assert result.stats["findings_over_cap"] == 2
    # a supported finding is never lost to the cap
    assert sum(f["_verdict"] == "supported" for f in result.findings) == 10


def test_new_spec_fields_round_trip():
    spec = spec_of(
        findings_by_dim={"supply": []},
        stop_after_supported=3,
        stop_official_fields={"incidence": "stat"},
        research_rounds=2,
        max_findings_per_unit=8,
        round_units=frozenset({"it_CH::rates"}),
    )
    rebuilt = SwarmSpec.from_dict(spec.as_dict())
    for name in (
        "verify_mode",
        "verifier_escalate_votes",
        "numeric_fields",
        "verifier_context",
        "stop_after_supported",
        "stop_official_fields",
        "research_rounds",
        "max_findings_per_unit",
        "skip_dead_urls",
        "verifier_models",
        "round_units",
    ):
        assert getattr(rebuilt, name) == getattr(spec, name), name


# ── ledger: every call, with its generation id ──────────────────────────────


async def test_ledger_captures_every_call_including_retries_failures_and_verify(
    tmp_path, monkeypatch
):
    _settings(monkeypatch, max_attempts=4)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Online panels in Ticino recruit participants")]}
    quote = "Online panels in Ticino recruit participants through regional job boards"
    state = {"research": 0}

    def reply(p):
        if _system(p) == prompts.VERIFIER_SYSTEM:
            return ok(verdict(True, "high", quote), gen="gen-verify")
        state["research"] += 1
        n = state["research"]
        if n == 1:  # reasoning ate the budget: billed, empty, retried at double
            return 200, {
                "id": "gen-empty",
                "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 8000, "cost": 0.02},
            }
        if n == 2:  # transient upstream error, retried
            return 502, {"error": {"message": "bad gateway"}}
        if n == 3:  # a timeout: no response at all
            return httpx.ReadTimeout("timed out")
        return ok(json.dumps({"findings": fbd["supply"], "gaps": []}), gen="gen-unit", cost=0.05)

    wire = Wire(reply)
    ledger = Ledger(limit_usd=50)
    await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT}), ledger
    )

    log = ledger.summary()["call_log"]
    assert len(log) == wire.n == 5  # every request that left the process
    assert [e["status"] for e in log] == ["empty", "http_502", "ReadTimeout", "ok", "ok"]
    assert [e["generation_id"] for e in log] == ["gen-empty", None, None, "gen-unit", "gen-verify"]
    assert [e["label"] for e in log][-1] == "verify"
    assert log[0]["max_tokens"] * 2 == log[3]["max_tokens"]
    assert log[0]["cost_usd"] > 0  # the empty answer was billed and is on the ledger
    assert ledger.summary()["calls_attempted"] == 5


async def test_a_failed_page_fetch_falls_back_to_search_grounding(tmp_path, monkeypatch):
    """A fetcher that raises (or has no fetch_many) never breaks verification: every page is unreadable."""
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Panels recruit in Ticino")]}

    class Broken(PageFetcher):
        async def fetch_many(self, urls, **_):
            raise RuntimeError("browser crashed")

    wire = Wire(
        research_reply(
            fbd, lambda p: ok(verdict(True, "high", "Panels recruit in Ticino via jobs.ch"))
        )
    )
    result = await run_swarm(tmp_path, spec_of(findings_by_dim=fbd), wire, Broken())
    (call,) = wire.verify_calls()
    assert call["tools"][0]["parameters"]["max_results"] == 8
    assert result.findings[0]["_verdict"] == "supported"
    assert result.findings[0]["_verify_mode"] == "search"


# ── blocked is not dead (incidence-math investigation: census.gov bot-block 403s) ──


@pytest.mark.parametrize(
    ("status", "label"),
    [
        (401, "blocked_401"),
        (403, "blocked_403"),
        (429, "blocked_429"),
        (404, "dead_404"),
        (410, "dead_410"),
    ],
)
async def test_check_urls_marks_401_403_429_blocked_and_404_410_dead(status, label):
    from ultimatescrape.fetch.http import Fetcher

    fetcher = Fetcher(respect_robots=False)
    await fetcher._client.aclose()
    fetcher._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(status))
    )
    try:
        assert await fetcher.check_urls(["https://www.census.gov/x"]) == {
            "https://www.census.gov/x": label
        }
    finally:
        await fetcher.aclose()


async def test_a_blocked_url_is_verified_through_search_and_never_forced_refuted(
    tmp_path, monkeypatch
):
    _settings(monkeypatch)
    blocked, dead = "https://www.census.gov/acs/lang", "https://gone.example/x"
    fbd = {
        "supply": [
            finding("k-blocked", blocked, "Census says 13% speak Spanish at home"),
            finding("k-dead", dead, "A page that no longer exists"),
        ]
    }
    wire = Wire(
        research_reply(fbd, lambda p: ok(verdict(True, "high", "13% speak Spanish at home")))
    )
    fetcher = PageFetcher(
        statuses={blocked: "blocked_403", dead: "dead_404"}, pages={blocked: PAGE_TEXT}
    )
    result = await run_swarm(tmp_path, spec_of(findings_by_dim=fbd), wire, fetcher)
    by_key = {f["evidence_key"]: f for f in result.findings}
    (call,) = wire.verify_calls()  # only the blocked finding is verified, and through search
    assert blocked in _user(call) and call["tools"][0]["type"] == "openrouter:web_search"
    assert blocked not in fetcher.fetched  # a blocked page is not fetched again
    assert by_key["k-blocked"]["_verdict"] == "supported"
    assert by_key["k-blocked"]["_verify_mode"] == "search"
    assert by_key["k-dead"]["_verdict"] == "refuted" and by_key["k-dead"]["_verify_calls"] == 0
    assert result.stats["urls_blocked"] == 1 and result.stats["urls_dead"] == 1


async def test_legacy_mode_does_not_override_a_blocked_url_to_refuted(tmp_path, monkeypatch):
    _settings(monkeypatch)
    blocked = "https://www.census.gov/acs/lang"
    fbd = {"supply": [finding("k1", blocked, "Census says 13% speak Spanish at home")]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high"))))
    spec = spec_of(
        findings_by_dim=fbd,
        page_mode=False,
        verifier_votes=3,
        verifier_models=None,
        skip_dead_urls=False,
        verifier_escalate_votes=0,
    )
    result = await run_swarm(tmp_path, spec, wire, PageFetcher(statuses={blocked: "blocked_403"}))
    assert result.findings[0]["_verdict"] == "supported"


async def test_an_invalid_url_is_treated_as_dead(tmp_path, monkeypatch):
    _settings(monkeypatch)
    bad = "https://bad host.example/x"
    fbd = {"supply": [finding("k1", bad, "A claim with an invalid URL")]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", "x"))))
    result = await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(statuses={bad: "invalid"})
    )
    assert wire.verify_calls() == []
    f = result.findings[0]
    assert f["_verdict"] == "refuted" and f["_verify_mode"] == "skipped_dead_url"
    assert result.stats["urls_dead"] == 1


async def test_legacy_mode_refutes_an_invalid_url_after_voting(tmp_path, monkeypatch):
    _settings(monkeypatch)
    bad = "https://bad host.example/x"
    fbd = {"supply": [finding("k1", bad, "A claim with an invalid URL")]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high"))))
    spec = spec_of(
        findings_by_dim=fbd,
        page_mode=False,
        verifier_votes=3,
        verifier_models=None,
        skip_dead_urls=False,
        verifier_escalate_votes=0,
    )
    result = await run_swarm(tmp_path, spec, wire, PageFetcher(statuses={bad: "invalid"}))
    assert result.findings[0]["_verdict"] == "refuted"


async def test_the_manifest_on_disk_carries_a_ledger_summary_not_the_call_log(
    tmp_path, monkeypatch
):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Online panels in Ticino recruit participants")]}
    quote = "Online panels in Ticino recruit participants through regional job boards"
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", quote))))
    result = await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    (manifest_path,) = list(tmp_path.glob("*/manifest.json"))
    manifest = json.loads(manifest_path.read_text())
    assert "call_log" not in manifest["ledger"] and manifest["ledger"]["calls_attempted"] == 2
    assert len(result.ledger["call_log"]) == 2  # still in memory for the caller


# ── a timeout, a network error or a 5xx is UNCHECKED, never dead (big batch P5/P6) ──
# P5 lost 149 of 247 findings and P6 72 of 164 to `dead_timeout` -> `skipped_dead_url`. Only 404, 410 and an
# invalid URL say a page is gone; anything else is retried once, then verified through search like a blocked URL.


def _liveness_fetcher(monkeypatch, handler):
    from ultimatescrape.fetch import http as http_mod
    from ultimatescrape.fetch.http import Fetcher
    from ultimatescrape.fetch.politeness import HostGate

    sleeps: list[float] = []

    async def no_backoff(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(http_mod, "_backoff", no_backoff)
    fetcher = Fetcher(respect_robots=False, gate=HostGate(delay_s=0))
    fetcher._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # never the network
    return fetcher, sleeps


@pytest.mark.parametrize(
    ("failure", "label"),
    [
        (httpx.ReadTimeout("slow"), "unchecked_timeout"),
        (httpx.ConnectTimeout("slow connect"), "unchecked_timeout"),
        (httpx.ConnectError("[Errno 8] nodename nor servname provided"), "unchecked_network"),
        (httpx.RemoteProtocolError("connection reset"), "unchecked_network"),
        (500, "unchecked_500"),
        (503, "unchecked_503"),
        (521, "unchecked_521"),
    ],
)
async def test_check_urls_retries_once_then_marks_timeouts_network_errors_and_5xx_unchecked(
    monkeypatch, failure, label
):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        if isinstance(failure, Exception):
            raise failure
        return httpx.Response(failure)

    fetcher, sleeps = _liveness_fetcher(monkeypatch, handler)
    try:
        url = "https://www.stats.gov.cn/x"
        assert await fetcher.check_urls([url]) == {url: label}
        assert len(calls) == 2 and len(sleeps) == 1 and sleeps[0] > 0  # one retry, after a backoff
        assert fetcher.url_check_counts == {"checked": 1, "retried": 1, "recovered": 0, "unchecked": 1}
    finally:
        await fetcher.aclose()


async def test_check_urls_keeps_a_url_that_answers_on_the_retry(monkeypatch):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200)

    fetcher, _ = _liveness_fetcher(monkeypatch, handler)
    try:
        url = "https://www.gso.gov.vn/x"
        assert await fetcher.check_urls([url]) == {url: "ok"}
        assert fetcher.url_check_counts == {"checked": 1, "retried": 1, "recovered": 1, "unchecked": 0}
    finally:
        await fetcher.aclose()


@pytest.mark.parametrize(("status", "label"), [(404, "dead_404"), (410, "dead_410")])
async def test_check_urls_404_and_410_are_dead_without_a_retry(monkeypatch, status, label):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(status)

    fetcher, sleeps = _liveness_fetcher(monkeypatch, handler)
    try:
        url = "https://gone.example/x"
        assert await fetcher.check_urls([url]) == {url: label}
        assert len(calls) == 1 and sleeps == []
    finally:
        await fetcher.aclose()


@pytest.mark.parametrize(
    "status",
    ["unchecked_timeout", "unchecked_network", "unchecked_503", "dead_timeout", "dead_connect", "dead_500"],
)
async def test_an_unchecked_url_is_verified_through_search_and_never_forced_refuted(
    tmp_path, monkeypatch, status
):
    """A timeout/network/5xx URL goes to search-grounded votes like a blocked one. The legacy labels
    (dead_timeout, dead_connect, dead_5xx from a resumed run store) are read the same way."""
    _settings(monkeypatch)
    slow, gone = "https://www.stats.gov.cn/tjsj/lang", "https://gone.example/x"
    fbd = {
        "supply": [
            finding("k-slow", slow, "Mandarin is spoken by most residents"),
            finding("k-gone", gone, "A page that no longer exists"),
        ]
    }
    wire = Wire(research_reply(
        fbd, lambda p: ok(verdict(True, "high", "Mandarin is spoken"), annotations=[QUOTED_SOURCE])
    ))
    fetcher = PageFetcher(statuses={slow: status, gone: "dead_404"}, pages={slow: PAGE_TEXT})
    result = await run_swarm(tmp_path, spec_of(findings_by_dim=fbd), wire, fetcher)
    by_key = {f["evidence_key"]: f for f in result.findings}
    (call,) = wire.verify_calls()  # only the unchecked finding is verified, and through search
    assert slow in _user(call) and call["tools"][0]["type"] == "openrouter:web_search"
    assert slow not in fetcher.fetched  # an unchecked page is not fetched a third time
    assert by_key["k-slow"]["_verdict"] == "supported" and by_key["k-slow"]["_verify_mode"] == "search"
    assert by_key["k-gone"]["_verdict"] == "refuted" and by_key["k-gone"]["_verify_mode"] == "skipped_dead_url"
    assert result.stats["urls_dead"] == 1 and result.stats["urls_unchecked"] == 1
    assert result.stats["unchecked_search_verified"] == 1 and result.stats["unchecked_supported"] == 1


async def test_legacy_mode_never_overrides_an_unchecked_url_to_refuted(tmp_path, monkeypatch):
    _settings(monkeypatch)
    slow = "https://www.dosm.gov.my/x"
    fbd = {"supply": [finding("k1", slow, "Malay is the national language")]}
    wire = Wire(research_reply(fbd, lambda p: ok(
        verdict(True, "high", "Malay is the national language"), annotations=[QUOTED_SOURCE]
    )))
    spec = spec_of(
        findings_by_dim=fbd,
        page_mode=False,
        verifier_votes=3,
        verifier_models=None,
        skip_dead_urls=True,
        verifier_escalate_votes=0,
    )
    result = await run_swarm(tmp_path, spec, wire, PageFetcher(statuses={slow: "unchecked_timeout"}))
    assert result.findings[0]["_verdict"] == "supported"
    assert len(wire.verify_calls()) == 3


async def test_run_stats_carry_the_fetchers_retry_counts(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://www.gso.gov.vn/x"
    fbd = {"supply": [finding("k1", url, "Online panels in Ticino recruit participants")]}
    quote = "Online panels in Ticino recruit participants through regional job boards"
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", quote))))
    fetcher = PageFetcher(pages={url: PAGE_TEXT})
    fetcher.url_check_counts = {"checked": 0, "retried": 0, "recovered": 0, "unchecked": 0}
    inner = fetcher.check_urls

    async def counting(urls):
        fetcher.url_check_counts = {"checked": len(urls), "retried": 1, "recovered": 1, "unchecked": 0}
        return await inner(urls)

    fetcher.check_urls = counting
    result = await run_swarm(tmp_path, spec_of(findings_by_dim=fbd), wire, fetcher)
    assert result.stats["urls_retried"] == 1 and result.stats["urls_recovered_on_retry"] == 1



# ── review round: a search-supported finding cites the page its quote came from ─────────────────────────
INVENTED = "https://stats.no-such-domain-xyz.invalid/report"


def _unchecked_run(tmp_path, monkeypatch, verify, *, page_mode=True, numeric=False, **spec_over):
    _settings(monkeypatch)
    extra = {"share": 0.42} if numeric else {}
    fbd = {"supply": [finding("k1", INVENTED, "42% of residents speak Malay at home", **extra)]}
    wire = Wire(research_reply(fbd, verify))
    spec = spec_of(findings_by_dim=fbd, page_mode=page_mode, **spec_over)
    fetcher = PageFetcher(statuses={INVENTED: "unchecked_network"})
    return wire, run_swarm(tmp_path, spec, wire, fetcher)


@pytest.mark.parametrize("numeric", [False, True])
async def test_an_invented_url_is_never_supported_by_a_vote_that_quotes_it_back(
    tmp_path, monkeypatch, numeric
):
    quote = "42% of residents speak Malay at home"
    _, run = _unchecked_run(
        tmp_path, monkeypatch, lambda p: ok(verdict(True, "high", quote, source_url=INVENTED)),
        numeric=numeric,
    )
    f = (await run).findings[0]
    assert f["_verdict"] == "unverified" and "_verified_url" not in f
    assert any("no source URL" in p for p in f["_problems"])


async def test_an_invented_url_is_supported_only_through_another_cited_page(tmp_path, monkeypatch):
    other = "https://www.dosm.gov.my/language-census-2020"
    quote = "42% of residents speak Malay at home"
    _, run = _unchecked_run(
        tmp_path, monkeypatch,
        lambda p: ok(verdict(True, "high", quote, source_url=other), annotations=[other]),
    )
    f = (await run).findings[0]
    assert f["_verdict"] == "supported" and f["_verified_url"] == other
    assert f["_url_status"] == "unchecked_network" and f["url"] == INVENTED


async def test_a_quoted_url_the_search_did_not_return_is_not_support(tmp_path, monkeypatch):
    quote = "42% of residents speak Malay at home"
    _, run = _unchecked_run(
        tmp_path, monkeypatch,
        lambda p: ok(verdict(True, "high", quote, source_url="https://made-up.example/x"),
                     annotations=["https://www.dosm.gov.my/real"]),
    )
    assert (await run).findings[0]["_verdict"] == "unverified"


async def test_a_supported_vote_without_a_source_url_leaves_the_finding_unchecked(tmp_path, monkeypatch):
    _, run = _unchecked_run(
        tmp_path, monkeypatch, lambda p: ok(verdict(True, "high", "42% speak Malay", source_url=""))
    )
    f = (await run).findings[0]
    assert f["_verdict"] == "unverified" and f["_verdict"] != "supported"


@pytest.mark.parametrize(("quote", "src", "cited", "expected"), [
    ("", "", None, "unverified"),                                   # legacy needs no quote, but unchecked does
    ("42% of residents speak Malay at home", INVENTED, None, "unverified"),   # quoting the invented URL back
    # fail closed: another URL with no citation data cannot support an unreachable finding
    ("42% of residents speak Malay at home", "https://www.dosm.gov.my/c", None, "unverified"),
    ("42% of residents speak Malay at home", "https://www.dosm.gov.my/c", ["https://www.dosm.gov.my/c"],
     "supported"),
])
async def test_legacy_mode_needs_one_quoted_and_sourced_vote_for_an_unchecked_url(
    tmp_path, monkeypatch, quote, src, cited, expected
):
    _, run = _unchecked_run(
        tmp_path, monkeypatch, lambda p: ok(verdict(True, "high", quote, source_url=src), annotations=cited),
        page_mode=False, verifier_votes=3, verifier_models=None, verifier_escalate_votes=0,
    )
    f = (await run).findings[0]
    assert f["_verdict"] == expected
    if expected == "supported":
        assert f["_verified_url"] == src


# ── review round: the retry streams, a wall cap, more labels ────────────────────────────────────────────


class _Drip(httpx.AsyncByteStream):
    """A body that drips one byte a minute: reading it would hang the check."""

    def __init__(self):
        self.read = 0

    async def __aiter__(self):
        import asyncio

        while True:
            self.read += 1
            yield b"x"
            await asyncio.sleep(60)


async def test_the_check_takes_the_status_of_a_slow_drip_body_without_reading_it(monkeypatch):
    import asyncio

    drip, calls = _Drip(), []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, stream=drip)

    fetcher, _ = _liveness_fetcher(monkeypatch, handler)
    try:
        url = "https://www.gso.gov.vn/x"
        out = await asyncio.wait_for(fetcher.check_urls([url]), timeout=5)
        assert out == {url: "ok"} and drip.read == 0
        assert "range" not in {k.lower() for k in calls[1].headers}      # the retry asks for the page itself
    finally:
        await fetcher.aclose()


async def test_the_retry_pass_is_wall_capped_and_pending_urls_stay_unchecked_timeout(monkeypatch):
    import asyncio

    from ultimatescrape.fetch import http as http_mod

    monkeypatch.setattr(http_mod, "settings", dataclasses.replace(http_mod.settings, url_check_retry_cap_s=0.2))
    calls = []

    async def handler(request):
        calls.append(request)
        if len(calls) <= 2:
            raise httpx.ConnectError("reset")
        if "fast" in str(request.url):
            return httpx.Response(200)
        await asyncio.sleep(30)                       # hangs past the cap
        return httpx.Response(200)

    fetcher, _ = _liveness_fetcher(monkeypatch, handler)
    try:
        hung, fast = "https://hung.example/x", "https://fast.example/x"
        out = await asyncio.wait_for(fetcher.check_urls([hung, fast]), timeout=5)
        assert out == {hung: "unchecked_timeout", fast: "ok"}
        assert fetcher.url_check_counts == {"checked": 2, "retried": 2, "recovered": 1, "unchecked": 1}
    finally:
        await fetcher.aclose()


@pytest.mark.parametrize(("failure", "label"), [
    (httpx.TooManyRedirects("loop"), "unchecked_redirects"),
    (416, "unchecked_416"),
])
async def test_redirect_loops_and_416_are_unchecked(monkeypatch, failure, label):
    def handler(request):
        if isinstance(failure, Exception):
            raise failure
        return httpx.Response(failure)

    fetcher, _ = _liveness_fetcher(monkeypatch, handler)
    try:
        assert await fetcher.check_urls(["https://a.example/x"]) == {"https://a.example/x": label}
    finally:
        await fetcher.aclose()


@pytest.mark.parametrize("bad", ["https://exa\x00mple.org/x", "https://exa\nmple.org/x"])
async def test_an_invalid_url_is_invalid_without_a_retry(monkeypatch, bad):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200)

    fetcher, sleeps = _liveness_fetcher(monkeypatch, handler)
    try:
        assert await fetcher.check_urls([bad]) == {bad: "invalid"}
        assert calls == [] and sleeps == []
    finally:
        await fetcher.aclose()


async def test_retries_off_checks_once(monkeypatch):
    from ultimatescrape.fetch import http as http_mod

    monkeypatch.setattr(http_mod, "settings", dataclasses.replace(http_mod.settings, url_check_retries=False))
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("slow")

    fetcher, sleeps = _liveness_fetcher(monkeypatch, handler)
    try:
        assert await fetcher.check_urls(["https://a.example/x"]) == {"https://a.example/x": "unchecked_timeout"}
        assert len(calls) == 1 and sleeps == []
        assert fetcher.url_check_counts["retried"] == 0
    finally:
        await fetcher.aclose()


@pytest.mark.parametrize(("raw", "expected"), [
    ("0", False), ("false", False), ("OFF", False), ("no", False),
    ("1", True), ("true", True), ("", True), ("junk", True),
])
def test_url_check_retries_is_a_boolean_env_var(monkeypatch, raw, expected):
    monkeypatch.setenv("USCRAPE_URL_CHECK_RETRIES", raw)
    assert Settings().url_check_retries is expected



# ── re-review: fail closed without citation data ─────────────────────────────────────────────────────────
QUOTE = "42% of residents speak Malay at home"


@pytest.mark.parametrize("numeric", [False, True])
async def test_no_annotations_and_a_different_made_up_url_is_unverified(tmp_path, monkeypatch, numeric):
    _, run = _unchecked_run(
        tmp_path, monkeypatch,
        lambda p: ok(verdict(True, "high", QUOTE, source_url="https://another-made-up.example/report")),
        numeric=numeric,
    )
    f = (await run).findings[0]
    assert f["_verdict"] == "unverified" and "_verified_url" not in f


@pytest.mark.parametrize("variant", [
    "http://stats.no-such-domain-xyz.invalid/report",
    "https://www.stats.no-such-domain-xyz.invalid/report",
    "https://stats.no-such-domain-xyz.invalid/report?q=1",
    "https://stats.no-such-domain-xyz.invalid/report/",
    "HTTPS://Stats.No-Such-Domain-XYZ.invalid/report#top",
])
@pytest.mark.parametrize("cited", [None, ["https://www.dosm.gov.my/census"]])
async def test_scheme_www_query_and_slash_variants_of_the_original_are_rejected(
    tmp_path, monkeypatch, variant, cited
):
    _, run = _unchecked_run(
        tmp_path, monkeypatch, lambda p: ok(verdict(True, "high", QUOTE, source_url=variant), annotations=cited)
    )
    assert (await run).findings[0]["_verdict"] == "unverified"


async def test_a_variant_of_a_page_the_search_cited_is_that_page(tmp_path, monkeypatch):
    _, run = _unchecked_run(
        tmp_path, monkeypatch,
        lambda p: ok(verdict(True, "high", QUOTE, source_url="http://dosm.gov.my/census/"),
                     annotations=["https://www.dosm.gov.my/census"]),
    )
    f = (await run).findings[0]
    assert f["_verdict"] == "supported" and f["_verified_url"] == "http://dosm.gov.my/census/"


@pytest.mark.parametrize("raw", [
    [{"type": "url_citation"}], [{"type": "url_citation", "url_citation": {"url": "not a url"}}], ["", None, 7],
])
async def test_annotations_that_do_not_parse_are_no_citations_and_fail_closed(tmp_path, monkeypatch, raw):
    _, run = _unchecked_run(
        tmp_path, monkeypatch,
        lambda p: ok(verdict(True, "high", QUOTE, source_url="https://www.dosm.gov.my/census"), raw_annotations=raw),
    )
    assert (await run).findings[0]["_verdict"] == "unverified"


@pytest.mark.parametrize("numeric", [False, True])
async def test_a_reachable_finding_without_citation_data_still_verifies_through_search(
    tmp_path, monkeypatch, numeric
):
    """Fail closed applies only to an unchecked or dead primary URL; a reachable one is not affected. The URL is
    ok at the liveness check but its page is unreadable (PageFetcher has no page for it), so the text claim is
    search-grounded too, and no vote carries citation data."""
    _settings(monkeypatch)
    url = "https://www.dosm.gov.my/census"
    extra = {"share": 0.42} if numeric else {}
    fbd = {"supply": [finding("k1", url, QUOTE, **extra)]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", QUOTE, source_url=url))))
    result = await run_swarm(tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(statuses={url: "ok"}))
    f = result.findings[0]
    assert f["_verify_mode"] == "search" and f["_url_status"] == "ok"
    assert all(c["tools"][0]["type"] == "openrouter:web_search" for c in wire.verify_calls())
    assert f["_verdict"] == "supported" and f["_verified_url"] == url


@pytest.mark.parametrize(("status", "expected"), [("unchecked_timeout", "unverified"), ("ok", "supported")])
async def test_legacy_mode_fails_closed_only_for_an_unreachable_url(tmp_path, monkeypatch, status, expected):
    """F1: legacy mode passes the finding's real reachability to _source_url (not a hard-coded True)."""
    _settings(monkeypatch)
    url = "https://www.dosm.gov.my/census"
    fbd = {"supply": [finding("k1", url, QUOTE)]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", QUOTE, source_url=url))))
    spec = spec_of(findings_by_dim=fbd, page_mode=False, verifier_votes=3, verifier_models=None,
                   verifier_escalate_votes=0)
    f = (await run_swarm(tmp_path, spec, wire, PageFetcher(statuses={url: status}))).findings[0]
    assert f["_verdict"] == expected
    assert (f.get("_verified_url") == url) is (expected == "supported")


@pytest.mark.parametrize(("a", "b", "same"), [
    ("https://x.example/report", "http://www.x.example/report/?utm=1", True),
    ("https://x.example/search?q=malay", "https://x.example/search?q=thai", False),
    ("https://x.example/view?id=1", "https://www.x.example/view/?id=2", False),
    ("https://x.example/?p=12", "https://x.example/?p=13", False),
    ("https://x.example/index.php?id=7", "http://x.example/index.php?id=7", True),
])
def test_a_generic_path_keeps_its_query_in_the_page_key(a, b, same):
    assert (orch_mod._page_key(a) == orch_mod._page_key(b)) is same
