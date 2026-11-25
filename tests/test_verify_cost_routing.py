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


def ok(content, *, gen="gen-x", cost=0.001, model=None):
    body = {
        "id": gen,
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "cost": cost},
    }
    if model:
        body["model"] = model
    return 200, body


def verdict(supported=True, confidence="high", quote="", corrected=None):
    return json.dumps(
        {
            "supported": supported,
            "confidence": confidence,
            "problems": [] if supported else ["not on the page"],
            "corrected": corrected or {},
            "quote": quote,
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
    ("label", "chain"),
    [
        ("verify", CHECK),
        ("verify:repair", CHECK),
        ("quote-check", CHECK),
        ("it_CH::supply:repair", CHECK),
        ("it_CH::supply", RESEARCH),
        ("it_CH::supply::r2", RESEARCH),
        ("synthesis", RESEARCH),
        ("recruiter-brief-report", RESEARCH),
        ("recruiter-brief-extract", RESEARCH),
    ],
)
async def test_each_label_routes_to_its_model_chain(monkeypatch, label, chain):
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(p["model"])
        return ok('{"a": 1}')

    llm = client(Wire(reply))
    await llm.complete("q", label=label)
    assert seen == [chain[0]]


def test_check_chain_and_labels_are_env_driven(monkeypatch):
    monkeypatch.setenv("USCRAPE_CHECK_MODELS", "a/one,b/two")
    monkeypatch.setenv("USCRAPE_CHECK_LABELS", "verify,extract")
    s = Settings()
    assert s.chain_for("verify") == ["a/one", "b/two"]
    assert s.chain_for("recruiter-brief-extract") == ["a/one", "b/two"]
    assert s.chain_for("quote") is None  # no longer routed once the label list is overridden
    monkeypatch.delenv("USCRAPE_CHECK_MODELS")
    monkeypatch.delenv("USCRAPE_CHECK_LABELS")
    d = Settings()
    assert d.chain_for("verify") == ["deepseek/deepseek-v4.1-flash", "google/gemma-4-31b-it"]
    assert d.check_reasoning() == {"enabled": False}
    assert d.verify_search_max_results == 4


def test_price_table_lists_the_check_chain():
    for model in ("deepseek/deepseek-v4.1-flash", "google/gemma-4-31b-it", "moonshotai/kimi-k2.6"):
        assert model in config_mod.PRICE_PER_MTOK
    # cheap means cheap: the verify chain is at least 4x cheaper than kimi on both sides
    kin, kout = config_mod.PRICE_PER_MTOK["moonshotai/kimi-k2.6"]
    din, dout = config_mod.PRICE_PER_MTOK["deepseek/deepseek-v4.1-flash"]
    assert din * 4 <= kin and dout * 4 <= kout


async def test_check_route_sends_reasoning_off_and_a_sized_budget(monkeypatch):
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(p)
        return ok('{"a": 1}')

    llm = client(Wire(reply))
    await llm.complete_json("q", label="verify", max_tokens=1500)
    assert seen[0]["reasoning"] == {"enabled": False}
    assert seen[0]["max_tokens"] == 1500
    await llm.complete_json("q", label="it_CH::supply", max_tokens=8000)
    assert "reasoning" not in seen[1]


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
    data, _ = await llm.complete_json("q", label="verify", max_tokens=1500)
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
        assert c["tools"][0]["parameters"]["max_results"] == 4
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
    assert call["tools"][0]["parameters"]["max_results"] == 4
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
    """Specs that do not opt in keep N grounded votes on the default verify chain, with the dead-URL skip."""
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"supply": [finding("k1", url, "Panels recruit in Ticino")]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high"))))
    spec = spec_of(
        findings_by_dim=fbd,
        page_mode=False,
        verifier_votes=3,
        verifier_escalate_votes=0,
        numeric_fields=(),
        verifier_context=None,
    )
    result = await run_swarm(tmp_path, spec, wire, PageFetcher(pages={url: PAGE_TEXT}))
    assert len(wire.verify_calls()) == 3
    assert all(c.get("tools") for c in wire.verify_calls())
    assert result.findings[0]["_verdict"] == "supported"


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
    assert call["tools"][0]["parameters"]["max_results"] == 4
    assert result.findings[0]["_verdict"] == "supported"
    assert result.findings[0]["_verify_mode"] == "search"
