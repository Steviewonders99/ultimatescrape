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

from tests.test_verify_cost_routing import (
    CHECK,
    PAGE_TEXT,
    PageFetcher,
    Wire,
    _settings,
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
from ultimatescrape.swarm.spec import SwarmSpec


def cut(content, *, gen="gen-cut"):
    return 200, {
        "id": gen,
        "choices": [{"message": {"content": content}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 8000, "cost": 0.01},
    }


# ── 1. verify searches once, with at most 4 results ─────────────────────────


async def test_a_search_grounded_vote_makes_one_search_of_at_most_four_results(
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
        assert params["max_results"] == 4
        assert params["max_uses"] == 1
        assert params["max_total_results"] == 4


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
    assert Settings().verify_search_max_uses == 1
    monkeypatch.setenv("USCRAPE_VERIFY_SEARCH_MAX_USES", "2")
    assert Settings().verify_search_max_uses == 2
    tool = web_search_tool(max_results=4, max_uses=2)
    assert tool["parameters"]["max_uses"] == 2 and tool["parameters"]["max_total_results"] == 8
    assert "max_uses" not in web_search_tool(max_results=4)["parameters"]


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
    data, _ = await llm.complete_json("unit prompt", label="it_CH::sourcing", max_tokens=8000)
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
    data, _ = await llm.complete_json("q", label="u::d", max_tokens=8000)
    assert data == {"findings": []} and seen == [8000, 16000]


async def test_a_truncated_answer_twice_raises_instead_of_returning_a_partial_document(monkeypatch):
    _settings(monkeypatch)
    seen = []

    def reply(p):
        seen.append(p["max_tokens"])
        return cut('{"findings": [{"name": "a"')

    llm = client(Wire(reply))
    try:
        await llm.complete_json("q", label="u::d", max_tokens=8000)
    except ValueError as exc:
        assert "truncated" in str(exc)
    else:  # pragma: no cover - the assertion is the point
        raise AssertionError("a truncated document must not be returned")
    assert seen == [8000, 16000]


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
