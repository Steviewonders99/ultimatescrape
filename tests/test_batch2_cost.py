"""Backtest batch 2 cost fixes (OneTake Recruiter Brief, 25 Nov 2026).

1. Search-grounded verify calls cap the NUMBER of searches, not only results per search: OpenRouter's
   ``openrouter:web_search`` lets the model search up to 30 times per request at ~$0.007 per search, and batch 2's
   verify calls searched 2-14 times (8-50 results at max_results 4).
2. Research units can send a reasoning setting (``SwarmSpec.unit_reasoning``); kimi spent 8-15K reasoning tokens
   per unit and returned empty content at an 8,000 cap.
3. A truncated JSON answer (finish_reason ``length``, or an unbalanced document) is re-asked with more room, never
   "repaired": a repair of a cut document can only return what was there (batch 2: the sourcing unit lost every
   finding after the cut).

Same harness as test_verify_cost_routing.py: the real KimiClient and Swarm over httpx.MockTransport.
"""

from __future__ import annotations

import json

import pytest

from tests.test_verify_cost_routing import (
    CHECK,
    PAGE_TEXT,
    PageFetcher,
    Wire,
    _settings,
    _system,
    _user,
    client,
    finding,
    ok,
    research_reply,
    run_swarm,
    spec_of,
    verdict,
)
from ultimatescrape.config import Settings
from ultimatescrape.llm.client import web_search_tool
from ultimatescrape.llm.json_util import JsonRecoveryError, strip_fences
from ultimatescrape.swarm import prompts
from ultimatescrape.swarm.spec import SwarmSpec


def cut(content, *, gen="gen-cut"):
    return 200, {
        "id": gen,
        "choices": [{"message": {"content": content}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 8000, "cost": 0.01},
    }


# ── 1. verify searches once, with at most 8 results ─────────────────────────


async def test_a_search_grounded_vote_makes_one_search_of_at_most_eight_results(
    tmp_path, monkeypatch
):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"incidence": [finding("k1", url, "Italian main language 8.1%", share=0.081)]}
    quote = "Italian is the main language for 8.1% of the resident population of Switzerland."
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", quote))))
    await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    calls = wire.verify_calls()
    assert len(calls) == 3
    for c in calls:
        params = c["tools"][0]["parameters"]
        assert params["max_results"] == 8
        assert params["max_uses"] == 1
        assert params["max_total_results"] == 8


async def test_research_units_keep_an_uncapped_search_count(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://bfs.example/lang"
    fbd = {"incidence": [finding("k1", url, "Italian main language 8.1%", share=0.081)]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", "x"))))
    await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    (unit,) = wire.research_calls()
    assert "max_uses" not in unit["tools"][0]["parameters"]
    assert "max_total_results" not in unit["tools"][0]["parameters"]


def test_the_verify_search_count_is_env_driven(monkeypatch):
    d = Settings()
    assert (
        d.verify_search_max_uses,
        d.verify_search_max_total_results,
        d.verify_search_max_results,
    ) == (1, 8, 8)
    monkeypatch.setenv("USCRAPE_VERIFY_SEARCH_MAX_USES", "2")
    monkeypatch.setenv("USCRAPE_VERIFY_SEARCH_MAX_TOTAL_RESULTS", "12")
    assert Settings().verify_search_max_uses == 2
    assert Settings().verify_search_max_total_results == 12
    tool = web_search_tool(max_results=8, max_uses=2, max_total_results=12)
    assert tool["parameters"]["max_uses"] == 2 and tool["parameters"]["max_total_results"] == 12
    assert "max_uses" not in web_search_tool(max_results=4)["parameters"]
    assert "max_total_results" not in web_search_tool(max_results=4)["parameters"]


# ── 2. research units send the spec's reasoning setting ─────────────────────


async def test_research_units_send_the_specs_unit_reasoning(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://jobs.example/x"
    fbd = {"sourcing": [finding("k1", url, "Ticino job boards list study work")]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", "Ticino job boards"))))
    spec = spec_of(findings_by_dim=fbd, unit_reasoning={"effort": "low"})
    await run_swarm(tmp_path, spec, wire, PageFetcher(pages={url: PAGE_TEXT}))
    (unit,) = wire.research_calls()
    assert unit["reasoning"] == {"effort": "low"}
    assert all(
        c.get("reasoning") != {"effort": "low"} for c in wire.verify_calls()
    )  # the check chain keeps its own


async def test_without_unit_reasoning_a_unit_sends_none(tmp_path, monkeypatch):
    _settings(monkeypatch)
    url = "https://jobs.example/x"
    fbd = {"sourcing": [finding("k1", url, "Ticino job boards list study work")]}
    wire = Wire(research_reply(fbd, lambda p: ok(verdict(True, "high", "Ticino job boards"))))
    await run_swarm(
        tmp_path, spec_of(findings_by_dim=fbd), wire, PageFetcher(pages={url: PAGE_TEXT})
    )
    (unit,) = wire.research_calls()
    assert "reasoning" not in unit


def test_unit_reasoning_survives_a_resume():
    spec = spec_of(findings_by_dim={"supply": []}, unit_reasoning={"effort": "low"})
    assert SwarmSpec.from_dict(spec.as_dict()).unit_reasoning == {"effort": "low"}
    assert (
        SwarmSpec.from_dict(spec_of(findings_by_dim={"supply": []}).as_dict()).unit_reasoning
        is None
    )


# ── 3. a truncated answer is re-asked, never repaired ───────────────────────


async def test_a_truncated_json_answer_is_reasked_with_more_room_not_repaired(monkeypatch):
    _settings(monkeypatch)
    seen = []
    whole = json.dumps({"findings": [{"name": f"f{i}"} for i in range(8)]})

    def reply(p):
        seen.append((p["max_tokens"], _user(p)[:40]))
        return cut(whole[:120]) if len(seen) == 1 else ok(whole)

    llm = client(Wire(reply))
    data, _ = await llm.complete_json(
        "unit prompt", label="it_CH::sourcing", max_tokens=8000, truncation_retries=1
    )
    assert len(data["findings"]) == 8
    assert [m for m, _ in seen] == [8000, 16000]
    assert all("supposed to be a single valid JSON" not in u for _, u in seen)  # no repair prompt
    labels = [c["label"] for c in llm.ledger.call_log]
    assert labels == ["it_CH::sourcing", "it_CH::sourcing"]


async def test_an_unbalanced_answer_with_finish_stop_is_also_reasked(monkeypatch):
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(p["max_tokens"])
        return (
            ok('{"findings": [{"name": "a", "summary": "cut mid str')
            if len(seen) == 1
            else ok('{"findings": []}')
        )

    llm = client(Wire(reply))
    data, _ = await llm.complete_json("q", label="u::d", max_tokens=8000, truncation_retries=1)
    assert data == {"findings": []} and seen == [8000, 16000]


async def test_a_truncated_answer_twice_raises_instead_of_returning_a_partial_document(monkeypatch):
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(p["max_tokens"])
        return cut('{"findings": [{"name": "a"')

    llm = client(Wire(reply))
    with pytest.raises(JsonRecoveryError, match="truncated"):
        await llm.complete_json("q", label="u::d", max_tokens=8000, truncation_retries=1)
    assert seen == [8000, 16000]


async def test_the_reask_doubles_the_budget_the_call_actually_reached(monkeypatch):
    """An empty first attempt already doubled 8000 to 16000 inside complete(): the re-ask goes to 32000."""
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(p["max_tokens"])
        if len(seen) == 1:
            return 200, {
                "id": "g",
                "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 8000, "cost": 0.01},
            }
        return cut('{"findings": [') if len(seen) == 2 else ok('{"findings": []}')

    llm = client(Wire(reply))
    await llm.complete_json("q", label="u::d", max_tokens=8000, truncation_retries=1)
    assert seen == [8000, 16000, 32000]


async def test_the_reask_budget_is_capped(monkeypatch):
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(p["max_tokens"])
        return cut('{"a": [') if len(seen) == 1 else ok('{"a": []}')

    llm = client(Wire(reply))
    await llm.complete_json("q", label="u::d", max_tokens=50_000, truncation_retries=1)
    assert seen == [50_000, 60_000]


async def test_by_default_a_truncated_answer_is_repaired_as_before(monkeypatch):
    """truncation_retries defaults to 0: every legacy caller keeps the old repair round-trip."""
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(_user(p))
        return cut('{"findings": [{"name": "a"') if len(seen) == 1 else ok('{"findings": []}')

    llm = client(Wire(reply))
    data, _ = await llm.complete_json("q", label="u::d", max_tokens=8000)
    assert data == {"findings": []}
    assert "supposed to be a single valid JSON" in seen[1]
    assert [c["label"] for c in llm.ledger.call_log] == ["u::d", "u::d:repair"]


async def test_a_legacy_unit_is_repaired_not_reasked(tmp_path, monkeypatch):
    _settings(monkeypatch)
    sent = []

    def reply(p):
        sent.append(p)
        if _system(p) == prompts.VERIFIER_SYSTEM:
            return ok(verdict(True, "high"))
        if len([x for x in sent if _system(x) != prompts.VERIFIER_SYSTEM]) == 1:
            return cut(
                '{"findings": [{"evidence_key": "k1", "name": "k1", "summary": "s", "url": "https://a.example/x"'
            )
        return ok(json.dumps({"findings": [], "gaps": []}))

    spec = spec_of(findings_by_dim={"supply": []}, verifier_models=None, verify_mode="search")
    await run_swarm(tmp_path, spec, Wire(reply), PageFetcher())
    research = [p for p in sent if _system(p) != prompts.VERIFIER_SYSTEM]
    assert "supposed to be a single valid JSON" in _user(research[1])  # repaired, as before
    assert research[1]["max_tokens"] == research[0]["max_tokens"]


async def test_an_opted_in_unit_is_reasked_not_repaired(tmp_path, monkeypatch):
    _settings(monkeypatch)
    sent = []

    def reply(p):
        sent.append(p)
        if _system(p) == prompts.VERIFIER_SYSTEM:
            return ok(verdict(True, "high"))
        if len([x for x in sent if _system(x) != prompts.VERIFIER_SYSTEM]) == 1:
            return cut('{"findings": [{"evidence_key": "k1"')
        return ok(json.dumps({"findings": [], "gaps": []}))

    spec = spec_of(findings_by_dim={"supply": []}, unit_reasoning={"effort": "low"})
    await run_swarm(tmp_path, spec, Wire(reply), PageFetcher())
    research = [p for p in sent if _system(p) != prompts.VERIFIER_SYSTEM]
    assert "supposed to be a single valid JSON" not in _user(research[1])
    assert research[1]["max_tokens"] == 2 * research[0]["max_tokens"]


async def test_a_prose_prefixed_answer_is_still_repaired(monkeypatch):
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(_user(p))
        return ok("Here are the results: {'ok': True}") if len(seen) == 1 else ok('{"ok": true}')

    llm = client(Wire(reply))
    data, _ = await llm.complete_json("q", label="verify", models=CHECK)
    assert data == {"ok": True}
    assert "supposed to be a single valid JSON" in seen[1]


def test_strip_fences_is_the_public_fence_helper():
    assert strip_fences('```json\n{"a": 1}\n```') == '{"a": 1}'
